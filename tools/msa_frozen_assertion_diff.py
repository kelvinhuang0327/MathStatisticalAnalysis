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


def _skip_decorators(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, ...]:
    skips: list[str] = []
    for decorator in node.decorator_list:
        dump = ast.dump(decorator, include_attributes=False)
        if ("pytest" in dump or "unittest" in dump) and any(
            marker in dump for marker in ("skip", "skipif")
        ):
            skips.append(dump)
    return tuple(skips)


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
            if ast.dump(decorator, include_attributes=False)
            not in _skip_decorators(node)
        ]
        self.generic_visit(node)
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AsyncFunctionDef:
        node.decorator_list = [
            decorator
            for decorator in node.decorator_list
            if ast.dump(decorator, include_attributes=False)
            not in _skip_decorators(node)
        ]
        self.generic_visit(node)
        return node


class _RemoveTestFunctions(ast.NodeTransformer):
    """Keep module-level changes visible while comparing test functions separately."""

    def __init__(self, constant_names: set[str]) -> None:
        self.constant_names = constant_names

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
        if _skip_decorators(new) or contents.skips:
            findings.append(
                Finding(
                    "test_added_skipped",
                    path,
                    test,
                    None,
                    new.lineno,
                    None,
                    _short(new, new_source),
                    "A newly added test is skipped and therefore provides no active check.",
                )
            )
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
        old_skips = set(_skip_decorators(old_node))
        new_skips = set(_skip_decorators(new_node))
        if (new_skips - old_skips) or (len(new_contents.skips) > len(old_contents.skips)):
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
        old_projection = _CoveredSyntax().visit(copy.deepcopy(old_node))
        new_projection = _CoveredSyntax().visit(copy.deepcopy(new_node))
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
        old_residual = _RemoveTestFunctions(changed_constants).visit(copy.deepcopy(old_tree))
        new_residual = _RemoveTestFunctions(changed_constants).visit(copy.deepcopy(new_tree))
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
        lines.append(f"UNKNOWN {item.path} at {item.revision}: {item.reason}")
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
