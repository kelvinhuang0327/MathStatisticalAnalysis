"""Report candidate changes to frozen assertions in changed Python tests.

The tool reads Python source from Git objects and parses it with ``ast``. It
never imports or executes the revisions being compared. Findings are review
leads, not authorization decisions or proof that every semantic change was
detected.
"""

from __future__ import annotations

import argparse
import ast
import copy
import difflib
import json
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class Finding:
    category: str
    path: str
    test: str
    old_line: int | None
    new_line: int | None
    old: str | None
    new: str | None
    reason: str


@dataclass(frozen=True)
class Unknown:
    path: str
    revision: str
    reason: str
    test: str | None = None
    line: int | None = None


@dataclass(frozen=True)
class _TestMark:
    kind: str
    signature: str
    node: ast.expr
    scope: str
    api: str
    active: bool | None
    unknown_reason: str | None = None


@dataclass(frozen=True)
class Report:
    base: str
    merge_base: str
    head: str
    changed_python_tests: int
    findings: tuple[Finding, ...]
    unknown: tuple[Unknown, ...]


def _git(root: str, *arguments: str) -> str:
    completed = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "diff.external=",
            *arguments,
        ],
        cwd=root,
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode:
        detail = completed.stderr.strip() or f"git exited {completed.returncode}"
        raise ValueError(detail)
    return completed.stdout


def _resolve_commit(root: str, revision: str) -> str:
    return _git(root, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").strip()


def _source(root: str, revision: str, path: str) -> str | None:
    completed = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "show",
            f"{revision}:{path}",
        ],
        cwd=root,
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode:
        return None
    return completed.stdout


def _changed_test_paths(
    root: str, base: str, head: str
) -> tuple[tuple[str | None, str | None], ...]:
    output = _git(
        root,
        "diff",
        "--no-ext-diff",
        "--find-renames",
        "--name-status",
        "-z",
        base,
        head,
        "--",
        "tests/",
    )
    fields = output.split("\0")
    paths: set[tuple[str | None, str | None]] = set()
    index = 0
    while index < len(fields) and fields[index]:
        status = fields[index]
        index += 1
        count = 2 if status.startswith(("R", "C")) else 1
        changed = fields[index : index + count]
        index += count
        if count == 2:
            old_path, new_path = changed
            old_is_test = _is_python_test(old_path)
            new_is_test = _is_python_test(new_path)
            if status.startswith("R") and old_is_test and new_is_test:
                paths.add((old_path, new_path))
            elif new_is_test:
                paths.add((None, new_path))
            elif old_is_test:
                paths.add((old_path, None))
        else:
            changed_path = changed[0]
            if _is_python_test(changed_path):
                paths.add(
                    (changed_path, None)
                    if status.startswith("D")
                    else (None, changed_path)
                    if status.startswith("A")
                    else (changed_path, changed_path)
                )
    return tuple(sorted(paths, key=lambda pair: (pair[0] or "", pair[1] or "")))


def _is_python_test(path: str) -> bool:
    candidate = PurePosixPath(path)
    return candidate.suffix == ".py" and candidate.parts[:1] == ("tests",)


def _short(node: ast.AST | None, source: str | None) -> str | None:
    if node is None or source is None:
        return None
    text = ast.get_source_segment(source, node)
    if text is None:
        return ast.dump(node, include_attributes=False)
    return " ".join(text.split())[:240]


def _test_functions(
    tree: ast.Module,
) -> dict[str, tuple[ast.FunctionDef | ast.AsyncFunctionDef, ...]]:
    result: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}

    def visit_body(body: Sequence[ast.stmt], prefix: tuple[str, ...]) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit_body(node.body, (*prefix, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test_"
            ):
                result.setdefault(".".join((*prefix, node.name)), []).append(node)

    visit_body(tree.body, ())
    return {name: tuple(definitions) for name, definitions in result.items()}


def _module_constants(tree: ast.Module) -> dict[str, ast.stmt]:
    result: dict[str, ast.stmt] = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id.isupper():
                result[target.id] = statement
    return result


class _TestContents(ast.NodeVisitor):
    def __init__(self, root: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.root = root
        self.assertions: list[ast.Assert] = []
        self.skips: list[ast.AST] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node is self.root:
            for statement in node.body:
                self.visit(statement)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        if node is self.root:
            for statement in node.body:
                self.visit(statement)

    def visit_Assert(self, node: ast.Assert) -> None:
        self.assertions.append(node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if _is_pytest_skip(node.func):
            self.skips.append(node)
        self.generic_visit(node)


def _is_pytest_skip(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "skip"
        and isinstance(node.value, ast.Name)
        and node.value.id == "pytest"
    )


def _assertions_referencing(
    test: ast.FunctionDef | ast.AsyncFunctionDef, name: str
) -> tuple[ast.Assert, ...]:
    contents = _TestContents(test)
    contents.visit(test)
    return tuple(
        assertion
        for assertion in contents.assertions
        if any(isinstance(node, ast.Name) and node.id == name for node in ast.walk(assertion))
    )


def _import_aliases(tree: ast.Module) -> dict[str, str | None]:
    aliases: dict[str, str | None] = {}
    for node in ast.walk(tree):
        imported: list[tuple[str, str]] = []
        if isinstance(node, ast.Import):
            imported.extend(
                (item.asname or item.name.split(".")[0], item.name)
                for item in node.names
            )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported.extend(
                (item.asname or item.name, f"{module}.{item.name}" if module else item.name)
                for item in node.names
            )
        for local_name, qualified in imported:
            if local_name not in aliases:
                aliases[local_name] = qualified
            elif aliases[local_name] != qualified:
                aliases[local_name] = None
    return aliases


def _qualified_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _qualified_name(node.value)
        return f"{parent}.{node.attr}" if parent is not None else None
    return None


def _resolve_qualified_name(node: ast.expr, aliases: dict[str, str | None]) -> str | None:
    raw = _qualified_name(node)
    if raw is None:
        return None
    root, separator, remainder = raw.partition(".")
    if root not in aliases:
        return raw
    imported = aliases[root]
    if imported is None:
        return None
    return f"{imported}.{remainder}" if separator else imported


def _condition_expression(
    api: str, kind: str, call: ast.Call | None
) -> ast.expr | None:
    if call is None:
        return None
    positional = call.args[:1]
    conditions = [*positional, *(item.value for item in call.keywords if item.arg == "condition")]
    if len(conditions) > 1:
        return None
    if not conditions and kind == "xfail":
        return ast.Constant(value=True)
    if not conditions:
        return None
    condition = conditions[0]
    if api == "unittest.skipUnless":
        if isinstance(condition, ast.Constant) and isinstance(condition.value, bool):
            return ast.Constant(value=not condition.value)
        return ast.UnaryOp(op=ast.Not(), operand=condition)
    return condition


def _marker_active(kind: str, condition: ast.expr | None) -> bool | None:
    if kind == "skip":
        return True
    if condition is None:
        return None
    if isinstance(condition, ast.Constant) and isinstance(condition.value, bool):
        return condition.value
    return None


def _inspect_test_mark(
    decorator: ast.expr, aliases: dict[str, str | None], scope: str
) -> _TestMark | None:
    call = decorator if isinstance(decorator, ast.Call) else None
    target = call.func if call is not None else decorator
    raw_api = _qualified_name(target)
    api = _resolve_qualified_name(target, aliases)
    kinds = {
        "pytest.mark.skip": "skip",
        "pytest.mark.skipif": "skipif",
        "pytest.mark.xfail": "xfail",
        "unittest.skip": "skip",
        "unittest.skipIf": "skipif",
        "unittest.skipUnless": "skipif",
        "unittest.expectedFailure": "xfail",
    }
    kind = kinds.get(api or "")
    unknown_reason: str | None = None
    if kind is None:
        suffix = (api or raw_api or "").rsplit(".", 1)[-1]
        possible_kinds = {
            "skip": "skip",
            "skipif": "skipif",
            "skipIf": "skipif",
            "skipUnless": "skipif",
            "xfail": "xfail",
            "expectedFailure": "xfail",
        }
        possible_kind = possible_kinds.get(suffix)
        if possible_kind is None:
            return None
        kind = possible_kind
        unknown_reason = (
            f"Unrecognized skip/expected-failure decorator "
            f"{raw_api or ast.dump(target, include_attributes=False)}; its behavior "
            "cannot be resolved from the AST alone."
        )
    condition = _condition_expression(api or "", kind, call)
    active = _marker_active(kind, condition)
    if unknown_reason is None and kind in {"skipif", "xfail"} and active is None:
        condition_text = (
            ast.dump(condition, include_attributes=False)
            if condition is not None
            else "<missing condition>"
        )
        unknown_reason = (
            f"{api} has a dynamic or missing condition ({condition_text}); "
            "the condition was not evaluated."
        )
    return _TestMark(
        kind,
        ast.dump(decorator, include_attributes=False),
        decorator,
        scope,
        api or raw_api or "unresolved decorator",
        active,
        unknown_reason,
    )


def _test_class_contexts(
    tree: ast.Module,
) -> dict[str, tuple[tuple[ast.ClassDef, ...], ...]]:
    result: dict[str, list[tuple[ast.ClassDef, ...]]] = {}

    def visit_body(
        body: Sequence[ast.stmt],
        prefix: tuple[str, ...],
        classes: tuple[ast.ClassDef, ...],
    ) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                visit_body(node.body, (*prefix, node.name), (*classes, node))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test_"
            ):
                name = ".".join((*prefix, node.name))
                result.setdefault(name, []).append(classes)

    visit_body(tree.body, (), ())
    return {name: tuple(contexts) for name, contexts in result.items()}


def _test_marks(
    classes: tuple[ast.ClassDef, ...],
    test: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: dict[str, str | None],
) -> dict[str, _TestMark]:
    result: dict[str, _TestMark] = {}
    for class_node in classes:
        for decorator in class_node.decorator_list:
            mark = _inspect_test_mark(decorator, aliases, "class")
            if mark is not None:
                result.setdefault(mark.signature, mark)
    for decorator in test.decorator_list:
        mark = _inspect_test_mark(decorator, aliases, "test")
        if mark is not None:
            result.setdefault(mark.signature, mark)
    return result


def _mark_decorator(decorator: ast.expr, aliases: dict[str, str | None]) -> bool:
    return _inspect_test_mark(decorator, aliases, "class") is not None


def _compare_test_marks(
    path: str,
    test: str,
    old_source: str,
    new_source: str,
    old_marks: dict[str, _TestMark],
    new_marks: dict[str, _TestMark],
    revision: str,
) -> tuple[list[Finding], list[Unknown]]:
    findings: list[Finding] = []
    unknown: list[Unknown] = []
    kinds = sorted(
        {mark.kind for mark in old_marks.values()}
        | {mark.kind for mark in new_marks.values()}
    )
    categories = {
        "skip": ("test_skip_added", "test_skip_removed", "test_skip_changed"),
        "skipif": ("test_skipif_added", "test_skipif_removed", "test_skipif_changed"),
        "xfail": ("test_xfail_added", "test_xfail_removed", "test_xfail_changed"),
    }
    labels = {"skip": "skip", "skipif": "conditional skip", "xfail": "expected-failure"}
    for kind in kinds:
        old_group = {key: mark for key, mark in old_marks.items() if mark.kind == kind}
        new_group = {key: mark for key, mark in new_marks.items() if mark.kind == kind}
        changed_uncertain: list[tuple[_TestMark | None, _TestMark | None]] = []
        for key in sorted(old_group.keys() | new_group.keys()):
            old_mark = old_group.get(key)
            new_mark = new_group.get(key)
            old_reason = old_mark.unknown_reason if old_mark is not None else None
            new_reason = new_mark.unknown_reason if new_mark is not None else None
            if old_reason != new_reason and (old_reason is not None or new_reason is not None):
                changed_uncertain.append((old_mark, new_mark))
        if changed_uncertain:
            old_mark, new_mark = changed_uncertain[0]
            mark = new_mark or old_mark
            assert mark is not None
            detail = mark.unknown_reason
            if detail is None and old_mark is not None:
                detail = old_mark.unknown_reason
            unknown.append(
                Unknown(
                    path,
                    revision,
                    f"{detail or 'The mark could not be resolved statically.'} "
                    f"A changed {kind} mark affects this test; "
                    "its runtime effect is UNKNOWN.",
                    test,
                    mark.node.lineno,
                )
            )
        old_known = {
            key: mark
            for key, mark in old_group.items()
            if mark.active is not None and mark.unknown_reason is None
        }
        new_known = {
            key: mark
            for key, mark in new_group.items()
            if mark.active is not None and mark.unknown_reason is None
        }
        removed = [old_known[key] for key in sorted(old_known.keys() - new_known.keys())]
        added = [new_known[key] for key in sorted(new_known.keys() - old_known.keys())]
        changed_count = min(len(removed), len(added))
        add_category, remove_category, change_category = categories.get(
            kind, ("test_mark_added", "test_mark_removed", "test_mark_changed")
        )
        for index in range(changed_count):
            old = removed[index]
            new = added[index]
            if old.active is False and new.active is False:
                continue
            findings.append(
                Finding(
                    change_category,
                    path,
                    test,
                    old.node.lineno,
                    new.node.lineno,
                    _short(old.node, old_source),
                    _short(new.node, new_source),
                    f"The effective {labels.get(kind, kind)} mark changed "
                    f"({old.scope}-level to {new.scope}-level syntax); review the new behavior.",
                )
            )
        for mark in removed[changed_count:]:
            if mark.active is False:
                continue
            findings.append(
                Finding(
                    remove_category,
                    path,
                    test,
                    mark.node.lineno,
                    None,
                    _short(mark.node, old_source),
                    None,
                    f"The effective {labels.get(kind, kind)} mark was removed from this test.",
                )
            )
        for mark in added[changed_count:]:
            if mark.active is False:
                continue
            findings.append(
                Finding(
                    add_category,
                    path,
                    test,
                    None,
                    mark.node.lineno,
                    None,
                    _short(mark.node, new_source),
                    f"An effective {labels.get(kind, kind)} mark was added at the "
                    f"{mark.scope} level for this test.",
                )
            )
    return findings, unknown


def _canonical(node: ast.AST) -> str:
    return ast.dump(node, include_attributes=False)


def _constants(node: ast.AST) -> Counter[str]:
    return Counter(
        repr(item.value) for item in ast.walk(node) if isinstance(item, ast.Constant)
    )


def _comparisons(node: ast.AST) -> tuple[tuple[str, ...], ...]:
    return tuple(
        tuple(type(operator).__name__ for operator in item.ops)
        for item in ast.walk(node)
        if isinstance(item, ast.Compare)
    )


def _logic(node: ast.AST) -> tuple[str, ...]:
    return tuple(
        type(item.op).__name__
        for item in ast.walk(node)
        if isinstance(item, ast.BoolOp)
    )


def _weaker_comparison(old: ast.AST, new: ast.AST) -> bool:
    weakening = {("Gt", "GtE"), ("Lt", "LtE")}
    old_ops = tuple(op for chain in _comparisons(old) for op in chain)
    new_ops = tuple(op for chain in _comparisons(new) for op in chain)
    return any(pair in weakening for pair in zip(old_ops, new_ops, strict=False))


class _CoveredSyntax(ast.NodeTransformer):
    """Remove only the assertion/skip syntax explicitly handled elsewhere."""

    def __init__(self, aliases: dict[str, str | None]) -> None:
        self.aliases = aliases

    def visit_Assert(self, node: ast.Assert) -> None:
        return None

    def visit_Expr(self, node: ast.Expr) -> ast.stmt | None:
        if isinstance(node.value, ast.Call) and _is_pytest_skip(node.value.func):
            return None
        self.generic_visit(node)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        node.decorator_list = [
            decorator
            for decorator in node.decorator_list
            if not _mark_decorator(decorator, self.aliases)
        ]
        self.generic_visit(node)
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AsyncFunctionDef:
        node.decorator_list = [
            decorator
            for decorator in node.decorator_list
            if not _mark_decorator(decorator, self.aliases)
        ]
        self.generic_visit(node)
        return node


class _RemoveTestFunctions(ast.NodeTransformer):
    """Keep module-level changes visible while comparing test functions separately."""

    def __init__(self, constant_names: set[str], aliases: dict[str, str | None]) -> None:
        self.constant_names = constant_names
        self.aliases = aliases

    def _is_constant_assignment(self, node: ast.stmt) -> bool:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            return False
        return any(
            isinstance(target, ast.Name) and target.id in self.constant_names
            for target in targets
        )

    def visit_Module(self, node: ast.Module) -> ast.Module:
        node.body = [
            item
            for item in (self.visit(stmt) for stmt in node.body)
            if item is not None and not self._is_constant_assignment(item)
        ]
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef | None:
        node.decorator_list = [
            decorator
            for decorator in node.decorator_list
            if not _mark_decorator(decorator, self.aliases)
        ]
        node.body = [item for item in (self.visit(stmt) for stmt in node.body) if item is not None]
        if not node.body:
            return None
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef | None:
        if node.name.startswith("test_"):
            return None
        return node

    def visit_AsyncFunctionDef(
        self, node: ast.AsyncFunctionDef
    ) -> ast.AsyncFunctionDef | None:
        if node.name.startswith("test_"):
            return None
        return node


def _assertion_findings(
    path: str,
    test: str,
    old_source: str,
    new_source: str,
    old_nodes: list[ast.Assert],
    new_nodes: list[ast.Assert],
) -> list[Finding]:
    old_keys = [_canonical(node) for node in old_nodes]
    new_keys = [_canonical(node) for node in new_nodes]
    findings: list[Finding] = []
    matcher = difflib.SequenceMatcher(a=old_keys, b=new_keys, autojunk=False)
    for operation, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if operation == "equal":
            continue
        old_group = old_nodes[old_start:old_end]
        new_group = new_nodes[new_start:new_end]
        if operation == "delete":
            for old in old_group:
                findings.append(
                    Finding(
                        "assertion_removed",
                        path,
                        test,
                        old.lineno,
                        None,
                        _short(old, old_source),
                        None,
                        "A previously present assert statement is absent in the new test.",
                    )
                )
            continue
        if operation == "insert":
            continue
        pairs = min(len(old_group), len(new_group))
        for offset in range(pairs):
            old = old_group[offset]
            new = new_group[offset]
            if _constants(old) != _constants(new):
                category = "pinned_value_changed"
                reason = "One or more literal values inside an assert changed."
            elif _comparisons(old) != _comparisons(new):
                category = "comparison_changed"
                reason = (
                    "The comparison operator changed and may weaken the check."
                    if _weaker_comparison(old, new)
                    else "The comparison operator changed; review its effect."
                )
            elif _logic(old) != _logic(new):
                category = "logic_changed"
                reason = "A boolean operator inside an assert changed."
            else:
                category = "assertion_changed"
                reason = "An assert expression changed structurally."
            findings.append(
                Finding(
                    category,
                    path,
                    test,
                    old.lineno,
                    new.lineno,
                    _short(old, old_source),
                    _short(new, new_source),
                    reason,
                )
            )
        for old in old_group[pairs:]:
            findings.append(
                Finding(
                    "assertion_removed",
                    path,
                    test,
                    old.lineno,
                    None,
                    _short(old, old_source),
                    None,
                    "A previously present assert statement is absent in the new test.",
                )
            )
        # New assertions are deliberately not reported as regressions.
    return findings


def _analyze_path(
    root: str,
    merge_base: str,
    head: str,
    old_path: str | None,
    new_path: str | None,
) -> tuple[list[Finding], list[Unknown]]:
    path = new_path or old_path or "<unknown-test-path>"
    old_source = _source(root, merge_base, old_path) if old_path is not None else None
    new_source = _source(root, head, new_path) if new_path is not None else None
    if old_source is None and new_source is None:
        return [], [
            Unknown(path, f"{merge_base} and {head}", "Source is absent at both revisions.")
        ]
    try:
        old_tree = (
            ast.parse(old_source, filename=path)
            if old_source is not None
            else ast.Module(body=[], type_ignores=[])
        )
        new_tree = (
            ast.parse(new_source, filename=path)
            if new_source is not None
            else ast.Module(body=[], type_ignores=[])
        )
    except SyntaxError as exc:
        return [], [
            Unknown(
                path,
                head if new_source is not None else merge_base,
                f"Python syntax error at line {exc.lineno}.",
            )
        ]

    old_definitions = _test_functions(old_tree)
    new_definitions = _test_functions(new_tree)
    old_class_contexts = _test_class_contexts(old_tree)
    new_class_contexts = _test_class_contexts(new_tree)
    old_aliases = _import_aliases(old_tree)
    new_aliases = _import_aliases(new_tree)
    old_constants = _module_constants(old_tree)
    new_constants = _module_constants(new_tree)
    findings: list[Finding] = []
    unknown: list[Unknown] = []

    ambiguous_tests: set[str] = set()
    for test in sorted(old_definitions.keys() | new_definitions.keys()):
        old_group = old_definitions.get(test, ())
        new_group = new_definitions.get(test, ())
        if len(old_group) > 1 or len(new_group) > 1:
            ambiguous_tests.add(test)
            if tuple(_canonical(node) for node in old_group) != tuple(
                _canonical(node) for node in new_group
            ):
                unknown.append(
                    Unknown(
                        path,
                        head,
                        f"Duplicate same-scope test definitions for {test} changed; "
                        "the definitions cannot be uniquely mapped.",
                    )
                )

    old_tests = {
        name: definitions[0]
        for name, definitions in old_definitions.items()
        if len(definitions) == 1 and name not in ambiguous_tests
    }
    new_tests = {
        name: definitions[0]
        for name, definitions in new_definitions.items()
        if len(definitions) == 1 and name not in ambiguous_tests
    }

    for name in sorted(old_constants.keys() & new_constants.keys()):
        old_constant = old_constants[name]
        new_constant = new_constants[name]
        if _canonical(old_constant) != _canonical(new_constant):
            findings.append(
                Finding(
                    "pinned_value_changed",
                    path,
                    f"(module constant {name})",
                    old_constant.lineno,
                    new_constant.lineno,
                    _short(old_constant, old_source),
                    _short(new_constant, new_source),
                    "A module-level constant changed; review whether a pinned value was relaxed.",
                )
            )

    for name in sorted(old_constants.keys() - new_constants.keys()):
        old_constant = old_constants[name]
        for test in sorted(ambiguous_tests & new_definitions.keys()):
            if any(
                _assertions_referencing(definition, name)
                for definition in new_definitions[test]
            ):
                unknown.append(
                    Unknown(
                        path,
                        head,
                        f"Deleted constant {name} is referenced by ambiguous duplicate "
                        f"test definitions for {test}; its replacement value cannot be "
                        "resolved statically.",
                    )
                )
        for test in sorted(old_tests.keys() & new_tests.keys()):
            for assertion in _assertions_referencing(new_tests[test], name):
                findings.append(
                    Finding(
                        "pinned_value_changed",
                        path,
                        test,
                        old_constant.lineno,
                        assertion.lineno,
                        _short(old_constant, old_source),
                        _short(assertion, new_source),
                        f"Module-level constant {name} was deleted while this remaining "
                        "assert still references it; its replacement value is UNKNOWN.",
                    )
                )
                unknown.append(
                    Unknown(
                        path,
                        head,
                        f"The remaining assertion references deleted constant {name}; "
                        "the replacement binding/value cannot be resolved statically.",
                    )
                )
    for test in sorted(old_tests.keys() - new_tests.keys()):
        old = old_tests[test]
        findings.append(
            Finding(
                "test_removed",
                path,
                test,
                old.lineno,
                None,
                _short(old, old_source),
                None,
                "The complete test function no longer exists.",
            )
        )
    for test in sorted(new_tests.keys() - old_tests.keys()):
        new = new_tests[test]
        contents = _TestContents(new)
        contents.visit(new)
        classes = new_class_contexts.get(test, ((),))[0]
        marks = _test_marks(classes, new, new_aliases)
        _, mark_unknown = _compare_test_marks(
            path, test, "", new_source or "", {}, marks, head
        )
        unknown.extend(mark_unknown)
        effective_skips = [
            mark
            for mark in marks.values()
            if mark.kind in {"skip", "skipif"} and mark.active is True
        ]
        effective_xfails = [
            mark for mark in marks.values() if mark.kind == "xfail" and mark.active is True
        ]
        if effective_skips or contents.skips:
            mark = effective_skips[0] if effective_skips else None
            findings.append(
                Finding(
                    "test_added_skipped",
                    path,
                    test,
                    None,
                    mark.node.lineno if mark is not None else new.lineno,
                    None,
                    _short(mark.node, new_source) if mark is not None else _short(new, new_source),
                    "A newly added test is skipped and therefore provides no active check.",
                )
            )
        elif effective_xfails:
            mark = effective_xfails[0]
            findings.append(
                Finding(
                    "test_added_xfailed",
                    path,
                    test,
                    None,
                    mark.node.lineno,
                    None,
                    _short(mark.node, new_source),
                    "A newly added test is marked as an expected failure.",
                )
            )
        # New-test mark candidates use the existing added-test categories above;
        # only the explicit UNKNOWNs from dynamic or unresolved marks are needed here.
    for test in sorted(old_tests.keys() & new_tests.keys()):
        old_node = old_tests[test]
        new_node = new_tests[test]
        old_contents = _TestContents(old_node)
        new_contents = _TestContents(new_node)
        old_contents.visit(old_node)
        new_contents.visit(new_node)
        findings.extend(
            _assertion_findings(
                path,
                test,
                old_source or "",
                new_source or "",
                old_contents.assertions,
                new_contents.assertions,
            )
        )
        old_classes = old_class_contexts.get(test, ((),))[0]
        new_classes = new_class_contexts.get(test, ((),))[0]
        old_marks = _test_marks(old_classes, old_node, old_aliases)
        new_marks = _test_marks(new_classes, new_node, new_aliases)
        mark_findings, mark_unknown = _compare_test_marks(
            path, test, old_source or "", new_source or "", old_marks, new_marks, head
        )
        findings.extend(mark_findings)
        unknown.extend(mark_unknown)
        if len(new_contents.skips) > len(old_contents.skips):
            findings.append(
                Finding(
                    "test_skip_added",
                    path,
                    test,
                    None,
                    new_node.lineno,
                    None,
                    _short(new_node, new_source),
                    "A skip decorator or pytest.skip call was added to this test.",
                )
            )
        old_projection = _CoveredSyntax(old_aliases).visit(copy.deepcopy(old_node))
        new_projection = _CoveredSyntax(new_aliases).visit(copy.deepcopy(new_node))
        if ast.dump(old_projection, include_attributes=False) != ast.dump(
            new_projection, include_attributes=False
        ):
            unknown.append(
                Unknown(
                    path,
                    head,
                    f"Test {test} changed outside the assertion and skip patterns "
                    "covered by this first version.",
                )
            )
    if old_source is not None and new_source is not None:
        changed_constants = set(old_constants) | set(new_constants)
        old_residual = _RemoveTestFunctions(changed_constants, old_aliases).visit(
            copy.deepcopy(old_tree)
        )
        new_residual = _RemoveTestFunctions(changed_constants, new_aliases).visit(
            copy.deepcopy(new_tree)
        )
        if ast.dump(old_residual, include_attributes=False) != ast.dump(
            new_residual, include_attributes=False
        ):
            unknown.append(
                Unknown(
                    path,
                    head,
                    "The module changed outside the matched test assertion/skip patterns.",
                )
            )
    return findings, unknown


def compare(root: str, base_ref: str, head_ref: str) -> Report:
    base = _resolve_commit(root, base_ref)
    head = _resolve_commit(root, head_ref)
    merge_base = _git(root, "merge-base", base, head).strip()
    paths = _changed_test_paths(root, merge_base, head)
    findings: list[Finding] = []
    unknown: list[Unknown] = []
    for old_path, new_path in paths:
        found, unresolved = _analyze_path(root, merge_base, head, old_path, new_path)
        findings.extend(found)
        unknown.extend(unresolved)
    return Report(base, merge_base, head, len(paths), tuple(findings), tuple(unknown))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Report candidate frozen-assertion changes from Git objects."
    )
    parser.add_argument(
        "--base", default="origin/main", help="base commit or ref (default: origin/main)"
    )
    parser.add_argument("--head", default="HEAD", help="head commit or ref (default: HEAD)")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    return parser


def _render_text(report: Report) -> str:
    lines = [
        "Review leads only. This first version does not prove complete semantic coverage "
        "or authorization.",
        f"base={report.base}",
        f"merge_base={report.merge_base}",
        f"head={report.head}",
        f"changed_python_tests={report.changed_python_tests}",
        f"candidate_findings={len(report.findings)} unknown={len(report.unknown)}",
    ]
    for finding in report.findings:
        location = f"{finding.path}:{finding.new_line or finding.old_line or 1} [{finding.test}]"
        lines.append(f"CANDIDATE {finding.category} {location}: {finding.reason}")
        if finding.old is not None:
            lines.append(f"  before: {finding.old}")
        if finding.new is not None:
            lines.append(f"  after:  {finding.new}")
    for item in report.unknown:
        location = item.path
        if item.line is not None:
            location += f":{item.line}"
        if item.test is not None:
            location += f" [{item.test}]"
        lines.append(f"UNKNOWN {location} at {item.revision}: {item.reason}")
    if not report.findings and not report.unknown:
        lines.append("No candidate differences detected in the covered AST patterns.")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        root = _git(".", "rev-parse", "--show-toplevel").strip()
        report = compare(root, args.base, args.head)
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(asdict(report), ensure_ascii=False, indent=2))
    else:
        print(_render_text(report))
    return 0 if not report.unknown else 1


if __name__ == "__main__":
    raise SystemExit(main())
