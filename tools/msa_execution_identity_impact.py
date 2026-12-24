"""Advisory comparison of replay execution identity using Git objects only."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import NoReturn, cast

IDENTITY_MODULE = "src/lottolab/interfaces/cli/replay_backfill.py"
PACKAGE_ROOT = "src/lottolab"
NATIVE_SOURCE_REPLAY = "src/lottolab/application/native_source_replay.py"
NATIVE_SOURCE_MANIFEST = "src/lottolab/strategies/data/l8a1_native_source_manifest_v1.json"


class UnknownAnalysis(Exception):
    """The source identity cannot be proved from the available Git objects."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class TreeEntry:
    mode: bytes
    kind: bytes
    object_id: bytes


@dataclass(frozen=True)
class SourceSpec:
    kind: str
    path: str


def _git(repo: Path, *args: str) -> bytes:
    environment = os.environ.copy()
    environment["GIT_OPTIONAL_LOCKS"] = "0"
    environment["GIT_NO_REPLACE_OBJECTS"] = "1"
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        env=environment,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise UnknownAnalysis(f"git_{args[0].replace('-', '_')}_failed: {detail}")
    return result.stdout


def _resolve_commit(repo: Path, revision: str) -> str:
    output = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}")
    commit = output.decode("ascii", errors="strict").strip()
    if not commit:
        raise UnknownAnalysis("missing_git_commit")
    return commit


def _resolve_object_id(repo: Path, revision: str, *, label: str) -> str:
    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision) is None:
        raise UnknownAnalysis(f"{label}_must_be_a_full_commit_sha")
    return _resolve_commit(repo, revision)


def _tree(repo: Path, commit: str) -> dict[str, TreeEntry]:
    output = _git(repo, "ls-tree", "-r", "-z", "--full-tree", commit)
    entries: dict[str, TreeEntry] = {}
    for record in output.split(b"\0"):
        if not record:
            continue
        try:
            metadata, path_bytes = record.split(b"\t", maxsplit=1)
            mode, kind, object_id = metadata.split(b" ", maxsplit=2)
            path = os.fsdecode(path_bytes)
        except ValueError as exc:
            raise UnknownAnalysis("invalid_git_tree_record") from exc
        entries[path] = TreeEntry(mode=mode, kind=kind, object_id=object_id)
    return entries


def _changed_paths(before: dict[str, TreeEntry], after: dict[str, TreeEntry]) -> list[str]:
    return sorted(
        path
        for path in before.keys() | after.keys()
        if before.get(path) != after.get(path)
    )


def _function(tree: ast.Module, name: str) -> ast.FunctionDef | None:
    matches = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    ]
    if len(matches) > 1:
        raise UnknownAnalysis(f"duplicate_{name}_definition")
    return matches[0] if matches else None


def _without_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def _is_expression(node: ast.AST, expression: str) -> bool:
    expected = ast.parse(expression, mode="eval").body
    return ast.dump(node, include_attributes=False) == ast.dump(
        expected, include_attributes=False
    )


def _safe_relative_path(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not value
        or path.is_absolute()
        or str(path) != value
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise UnknownAnalysis("unsupported_source_path")
    return value


def _package_relative_expression(node: ast.AST) -> str | None:
    if (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.left, ast.Name)
        and node.left.id == "package"
        and isinstance(node.right, ast.Constant)
        and isinstance(node.right.value, str)
    ):
        return _safe_relative_path(node.right.value)
    return None


def _native_source_generator(node: ast.AST) -> bool:
    if not isinstance(node, ast.Starred) or not isinstance(node.value, ast.GeneratorExp):
        return False
    generator = node.value
    if len(generator.generators) != 1:
        return False
    clause = generator.generators[0]
    expected_element = ast.parse(
        'package / "application" / f"{spec.module}.py"', mode="eval"
    ).body
    return (
        ast.dump(generator.elt, include_attributes=False)
        == ast.dump(expected_element, include_attributes=False)
        and isinstance(clause.target, ast.Name)
        and clause.target.id == "spec"
        and _is_expression(clause.iter, "native_source_specs()")
        and not clause.ifs
        and clause.is_async == 0
    )


def _source_spec(node: ast.AST, module_path: str, module: ast.Module) -> SourceSpec:
    if _is_expression(node, "Path(__file__)"):
        return SourceSpec("file", module_path)

    relative = _package_relative_expression(node)
    if relative is not None:
        return SourceSpec("file", f"{PACKAGE_ROOT}/{relative}")

    if isinstance(node, ast.Starred) and isinstance(node.value, ast.Call):
        call = node.value
        if (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "glob"
            and len(call.args) == 1
            and not call.keywords
            and isinstance(call.args[0], ast.Constant)
            and isinstance(call.args[0].value, str)
        ):
            directory = _package_relative_expression(call.func.value)
            pattern = call.args[0].value
            if (
                directory is not None
                and pattern
                and "/" not in pattern
                and "\\" not in pattern
            ):
                return SourceSpec("file_glob", f"{PACKAGE_ROOT}/{directory}/{pattern}")
        if (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "rglob"
            and len(call.args) == 1
            and not call.keywords
            and isinstance(call.args[0], ast.Constant)
            and call.args[0].value == "*.py"
        ):
            directory = _package_relative_expression(call.func.value)
            if directory is not None:
                return SourceSpec("python_glob", f"{PACKAGE_ROOT}/{directory}")
    if _native_source_generator(node):
        imports = [
            alias
            for statement in module.body
            if isinstance(statement, ast.ImportFrom)
            and statement.module == "lottolab.application.native_source_replay"
            for alias in statement.names
            if alias.name == "native_source_specs"
        ]
        if len(imports) == 1 and imports[0].asname is None:
            return SourceSpec("native_source_manifest", NATIVE_SOURCE_MANIFEST)
    raise UnknownAnalysis("unsupported_source_expression")


def _source_specs(
    expression: ast.expr, module_path: str, module: ast.Module
) -> tuple[SourceSpec, ...]:
    if not isinstance(expression, ast.List):
        raise UnknownAnalysis("unsupported_source_collection")
    if not expression.elts:
        raise UnknownAnalysis("empty_source_collection")
    return tuple(_source_spec(element, module_path, module) for element in expression.elts)


def _manifest_constants(module: ast.Module) -> tuple[str, str]:
    values: dict[str, str] = {}
    for statement in module.body:
        if (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
            and statement.targets[0].id in {"_MANIFEST", "_MANIFEST_SHA256"}
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        ):
            values[statement.targets[0].id] = statement.value.value
    if set(values) != {"_MANIFEST", "_MANIFEST_SHA256"}:
        raise UnknownAnalysis("unsupported_native_source_manifest_binding")
    return values["_MANIFEST"], values["_MANIFEST_SHA256"]


def _native_source_specs_function_is_supported(module: ast.Module) -> bool:
    expected = ast.parse(
        '''@lru_cache(maxsize=1)
def native_source_specs() -> tuple[NativeSourceSpec, ...]:
    raw = files("lottolab.strategies.data").joinpath(_MANIFEST).read_bytes()
    if hashlib.sha256(raw).hexdigest() != _MANIFEST_SHA256:
        raise ValueError("native source manifest checksum mismatch")
    return tuple(NativeSourceSpec(**row) for row in cast(list[dict[str, Any]], json.loads(raw)))
'''
    ).body[0]
    actual = _function(module, "native_source_specs")
    return actual is not None and ast.dump(actual, include_attributes=False) == ast.dump(
        expected, include_attributes=False
    )


def _read_tree_blob(repo: Path, tree: dict[str, TreeEntry], path: str) -> bytes:
    entry = tree.get(path)
    if entry is None:
        raise UnknownAnalysis(f"missing_identity_source:{path}")
    if entry.mode == b"120000":
        raise UnknownAnalysis(f"symlink_identity_source:{path}")
    if entry.kind != b"blob" or entry.mode not in {b"100644", b"100755"}:
        raise UnknownAnalysis(f"unsupported_identity_source_type:{path}")
    return _git(repo, "cat-file", "blob", entry.object_id.decode("ascii"))


def _native_manifest_modules(
    repo: Path, tree: dict[str, TreeEntry], manifest_path: str
) -> tuple[str, ...]:
    try:
        module_source = _read_tree_blob(repo, tree, NATIVE_SOURCE_REPLAY)
        manifest_source = _read_tree_blob(repo, tree, manifest_path)
        native_module = ast.parse(module_source.decode("utf-8"))
        manifest_name, expected_digest = _manifest_constants(native_module)
    except (SyntaxError, UnicodeDecodeError) as exc:
        raise UnknownAnalysis("invalid_native_source_manifest_binding") from exc
    if (
        manifest_name != PurePosixPath(manifest_path).name
        or not _native_source_specs_function_is_supported(native_module)
        or hashlib.sha256(manifest_source).hexdigest() != expected_digest
    ):
        raise UnknownAnalysis("unsupported_native_source_manifest_binding")
    try:
        rows: object = json.loads(manifest_source)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UnknownAnalysis("invalid_native_source_manifest") from exc
    if not isinstance(rows, list):
        raise UnknownAnalysis("invalid_native_source_manifest")
    modules: set[str] = set()
    for candidate in cast(list[object], rows):
        if not isinstance(candidate, dict) or not all(
            isinstance(key, str) for key in cast(dict[object, object], candidate)
        ):
            raise UnknownAnalysis("invalid_native_source_manifest")
        row = cast(dict[str, object], candidate)
        module_name = row.get("module")
        if not isinstance(module_name, str) or re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*", module_name
        ) is None:
            raise UnknownAnalysis("invalid_native_source_module_name")
        modules.add(module_name)
    if not modules:
        raise UnknownAnalysis("empty_native_source_manifest")
    return tuple(sorted(modules))


def _has_expected_imports(module: ast.Module) -> bool:
    hashlib_bindings = [
        alias
        for node in module.body
        if isinstance(node, ast.Import)
        for alias in node.names
        if (alias.asname or alias.name.split(".", maxsplit=1)[0]) == "hashlib"
    ]
    path_bindings = [
        alias
        for node in module.body
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if (alias.asname or alias.name) == "Path"
    ]
    return (
        len(hashlib_bindings) == 1
        and hashlib_bindings[0].name == "hashlib"
        and hashlib_bindings[0].asname is None
        and len(path_bindings) == 1
        and path_bindings[0].name == "Path"
        and path_bindings[0].asname is None
        and any(
            isinstance(node, ast.ImportFrom)
            and node.module == "pathlib"
            and node.level == 0
            and path_bindings[0] in node.names
            for node in module.body
        )
    )


def _validate_static_bindings(module: ast.Module) -> None:
    critical_names = {
        "Path",
        "hashlib",
        "execution_source_files",
        "execution_source_identity",
    }
    for statement in module.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if statement.name in critical_names and getattr(statement, "decorator_list", []):
                raise UnknownAnalysis(f"decorated_identity_binding:{statement.name}")
            if any(
                isinstance(node, ast.Global)
                and critical_names.intersection(node.names)
                for node in ast.walk(statement)
            ):
                raise UnknownAnalysis("dynamic_identity_global_binding")
            continue
        for node in ast.walk(statement):
            if isinstance(node, ast.Name) and node.id in critical_names and isinstance(
                node.ctx, ast.Store
            ):
                raise UnknownAnalysis(f"dynamic_identity_binding:{node.id}")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"exec", "eval"}
            ):
                raise UnknownAnalysis("dynamic_module_execution")


def _identity_specs(source: bytes) -> tuple[SourceSpec, ...]:
    try:
        module = ast.parse(source.decode("utf-8"))
    except (UnicodeDecodeError, SyntaxError) as exc:
        raise UnknownAnalysis("identity_module_is_not_supported_python") from exc

    if not _has_expected_imports(module):
        raise UnknownAnalysis("unsupported_identity_imports")
    _validate_static_bindings(module)

    identity = _function(module, "execution_source_identity")
    if identity is None or identity.returns is None or not _is_expression(identity.returns, "str"):
        raise UnknownAnalysis("execution_source_identity_missing_or_changed")

    identity_body = _without_docstring(identity.body)
    if not identity_body or not isinstance(identity_body[0], ast.Assign):
        raise UnknownAnalysis("unsupported_identity_body")
    package_assignment = identity_body[0]
    if (
        len(package_assignment.targets) != 1
        or not isinstance(package_assignment.targets[0], ast.Name)
        or package_assignment.targets[0].id != "package"
        or not _is_expression(package_assignment.value, "Path(__file__).resolve().parents[2]")
    ):
        raise UnknownAnalysis("unsupported_package_root_rule")

    helper = _function(module, "execution_source_files")
    if helper is None:
        if len(identity_body) != 5:
            raise UnknownAnalysis("unsupported_identity_body")
        files_assignment = identity_body[1]
        if not isinstance(files_assignment, ast.Assign) or not (
            len(files_assignment.targets) == 1
            and isinstance(files_assignment.targets[0], ast.Name)
            and files_assignment.targets[0].id == "files"
        ):
            raise UnknownAnalysis("unsupported_source_collection")
        specs = _source_specs(files_assignment.value, IDENTITY_MODULE, module)
        digest_assignment, loop, returned = identity_body[2:]
        expected_iterable = "sorted(set(files))"
    else:
        helper_body = _without_docstring(helper.body)
        if len(helper_body) != 3:
            raise UnknownAnalysis("unsupported_execution_source_files_helper")
        helper_package, files_assignment, helper_return = helper_body
        if not isinstance(helper_package, ast.Assign) or not (
            len(helper_package.targets) == 1
            and isinstance(helper_package.targets[0], ast.Name)
            and helper_package.targets[0].id == "package"
            and _is_expression(
                helper_package.value, "Path(__file__).resolve().parents[2]"
            )
        ):
            raise UnknownAnalysis("unsupported_helper_package_root_rule")
        if not isinstance(files_assignment, ast.Assign) or not (
            len(files_assignment.targets) == 1
            and isinstance(files_assignment.targets[0], ast.Name)
            and files_assignment.targets[0].id == "files"
        ):
            raise UnknownAnalysis("unsupported_helper_source_collection")
        if not isinstance(helper_return, ast.Return) or helper_return.value is None:
            raise UnknownAnalysis("unsupported_helper_return")
        if not _is_expression(helper_return.value, "tuple(sorted(set(files)))"):
            raise UnknownAnalysis("unsupported_helper_ordering_rule")
        specs = _source_specs(files_assignment.value, IDENTITY_MODULE, module)
        if len(identity_body) != 4:
            raise UnknownAnalysis("unsupported_identity_body")
        digest_assignment, loop, returned = identity_body[1:]
        expected_iterable = "execution_source_files()"

    if not isinstance(digest_assignment, ast.Assign) or not (
        len(digest_assignment.targets) == 1
        and isinstance(digest_assignment.targets[0], ast.Name)
        and digest_assignment.targets[0].id == "digest"
        and _is_expression(digest_assignment.value, "hashlib.sha256()")
    ):
        raise UnknownAnalysis("unsupported_identity_hash_algorithm")

    if not isinstance(loop, ast.For) or not (
        isinstance(loop.target, ast.Name)
        and loop.target.id == "file"
        and _is_expression(loop.iter, expected_iterable)
        and not loop.orelse
        and len(loop.body) == 1
    ):
        raise UnknownAnalysis("unsupported_identity_iteration_rule")
    loop_statement = loop.body[0]
    if not isinstance(loop_statement, ast.Expr) or not _is_expression(
        loop_statement.value,
        'digest.update(str(file.relative_to(package)).encode() + b"\\x00" + file.read_bytes())',
    ):
        raise UnknownAnalysis("unsupported_identity_digest_input_rule")
    if not isinstance(returned, ast.Return) or returned.value is None or not _is_expression(
        returned.value, "digest.hexdigest()"
    ):
        raise UnknownAnalysis("unsupported_identity_return_rule")

    if not any(spec.kind == "file" and spec.path == IDENTITY_MODULE for spec in specs):
        raise UnknownAnalysis("identity_module_not_in_source_set")
    if any(spec.kind == "native_source_manifest" for spec in specs) and (
        not any(spec.kind == "file" and spec.path == NATIVE_SOURCE_REPLAY for spec in specs)
        or not any(
            spec.kind == "file" and spec.path == NATIVE_SOURCE_MANIFEST for spec in specs
        )
    ):
        raise UnknownAnalysis("native_source_manifest_not_in_source_set")
    return specs


def _expand_source_specs(
    repo: Path, specs: tuple[SourceSpec, ...], tree: dict[str, TreeEntry]
) -> tuple[str, ...]:
    selected: set[str] = set()
    for spec in specs:
        if spec.kind == "file":
            entry = tree.get(spec.path)
            if entry is None:
                raise UnknownAnalysis(f"missing_identity_source:{spec.path}")
            if entry.mode == b"120000":
                raise UnknownAnalysis(f"symlink_identity_source:{spec.path}")
            if entry.kind != b"blob" or entry.mode not in {b"100644", b"100755"}:
                raise UnknownAnalysis(f"unsupported_identity_source_type:{spec.path}")
            selected.add(spec.path)
            continue

        if spec.kind == "native_source_manifest":
            for module_name in _native_manifest_modules(repo, tree, spec.path):
                path = f"{PACKAGE_ROOT}/application/{module_name}.py"
                entry = tree.get(path)
                if entry is None:
                    raise UnknownAnalysis(f"missing_identity_source:{path}")
                if entry.mode == b"120000":
                    raise UnknownAnalysis(f"symlink_identity_source:{path}")
                if entry.kind != b"blob" or entry.mode not in {b"100644", b"100755"}:
                    raise UnknownAnalysis(f"unsupported_identity_source_type:{path}")
                selected.add(path)
            continue
        if spec.kind == "file_glob":
            parent = str(PurePosixPath(spec.path).parent)
            pattern = PurePosixPath(spec.path).name
            prefix = f"{parent}/"
            matches: list[str] = []
            matching_directories: set[str] = set()
            for path in tree:
                if not path.startswith(prefix):
                    continue
                relative = path[len(prefix) :]
                first_child, separator, _remainder = relative.partition("/")
                if not fnmatch.fnmatchcase(first_child, pattern):
                    continue
                if separator:
                    matching_directories.add(first_child)
                else:
                    matches.append(path)
            if matching_directories:
                name = sorted(matching_directories)[0]
                raise UnknownAnalysis(f"file_glob_contains_directory:{parent}/{name}")
            if not matches:
                raise UnknownAnalysis(f"empty_identity_file_glob:{spec.path}")
            for path in matches:
                entry = tree[path]
                if entry.mode == b"120000":
                    raise UnknownAnalysis(f"symlink_identity_source:{path}")
                if entry.kind != b"blob" or entry.mode not in {b"100644", b"100755"}:
                    raise UnknownAnalysis(f"unsupported_identity_source_type:{path}")
                selected.add(path)
            continue

        if spec.kind == "python_file_glob":
            pattern_path = PurePosixPath(spec.path)
            parent = str(pattern_path.parent)
            pattern = pattern_path.name
            matching_directories: set[str] = set()
            for path, entry in tree.items():
                prefix = f"{parent}/"
                if not path.startswith(prefix):
                    continue
                relative = path[len(prefix) :]
                first_child, separator, _remainder = relative.partition("/")
                if not fnmatch.fnmatchcase(first_child, pattern):
                    continue
                if separator:
                    matching_directories.add(first_child)
                    continue
                if entry.mode == b"120000":
                    raise UnknownAnalysis(f"symlink_identity_source:{path}")
                if entry.kind != b"blob" or entry.mode not in {b"100644", b"100755"}:
                    raise UnknownAnalysis(f"unsupported_identity_source_type:{path}")
                selected.add(path)
            if matching_directories:
                name = sorted(matching_directories)[0]
                raise UnknownAnalysis(f"python_file_glob_contains_directory:{parent}/{name}")
            continue

        if spec.kind != "python_glob":
            raise UnknownAnalysis("unsupported_source_collection_kind")
        directory_entry = tree.get(spec.path)
        if directory_entry is not None:
            raise UnknownAnalysis(f"source_glob_root_is_not_directory:{spec.path}")
        prefix = f"{spec.path}/"
        for path, entry in tree.items():
            if not path.startswith(prefix):
                continue
            relative_parts = path[len(prefix) :].split("/")
            if any(part.endswith(".py") for part in relative_parts[:-1]):
                raise UnknownAnalysis(f"python_glob_contains_matching_directory:{path}")
            if entry.kind == b"commit":
                raise UnknownAnalysis(f"submodule_under_source_glob:{path}")
            if not path.endswith(".py"):
                continue
            if entry.mode == b"120000":
                raise UnknownAnalysis(f"symlink_identity_source:{path}")
            if entry.kind != b"blob" or entry.mode not in {b"100644", b"100755"}:
                raise UnknownAnalysis(f"unsupported_identity_source_type:{path}")
            selected.add(path)
    if not selected:
        raise UnknownAnalysis("empty_identity_source_set")
    return tuple(sorted(selected, key=lambda path: tuple(path.split("/"))))


def _identity_digest(
    repo: Path, tree: dict[str, TreeEntry]
) -> tuple[str, tuple[str, ...]]:
    module_entry = tree.get(IDENTITY_MODULE)
    if (
        module_entry is None
        or module_entry.kind != b"blob"
        or module_entry.mode not in {b"100644", b"100755"}
    ):
        raise UnknownAnalysis("identity_module_missing_or_not_regular")
    module_source = _git(repo, "cat-file", "blob", module_entry.object_id.decode("ascii"))
    specs = _identity_specs(module_source)
    paths = _expand_source_specs(repo, specs, tree)
    digest = hashlib.sha256()
    for relative_path in paths:
        try:
            package_prefix = f"{PACKAGE_ROOT}/"
            if not relative_path.startswith(package_prefix):
                raise UnknownAnalysis("identity_source_outside_package")
            package_relative_path = relative_path[len(package_prefix) :]
            encoded_path = package_relative_path.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise UnknownAnalysis("identity_path_is_not_utf8") from exc
        entry = tree[relative_path]
        contents = _git(repo, "cat-file", "blob", entry.object_id.decode("ascii"))
        digest.update(encoded_path + b"\x00" + contents)
    return digest.hexdigest(), paths


def analyze_commits(
    repo: Path,
    base_revision: str,
    head_revision: str,
    event_base_revision: str | None = None,
) -> dict[str, object]:
    """Compare a PR head with its actual merge base and report base drift."""
    try:
        base = _resolve_commit(repo, base_revision)
        head = _resolve_object_id(repo, head_revision, label="pr_head")
        event_base = (
            _resolve_object_id(repo, event_base_revision, label="event_base")
            if event_base_revision is not None
            else None
        )
        try:
            merge_base = _git(repo, "merge-base", base, head).decode("ascii").strip()
        except UnknownAnalysis as exc:
            if exc.reason.startswith("git_merge_base_failed:"):
                raise UnknownAnalysis("no_common_merge_base") from exc
            raise
        if not merge_base:
            raise UnknownAnalysis("no_common_merge_base")

        base_tree = _tree(repo, base)
        head_tree = _tree(repo, head)
        merge_base_tree = _tree(repo, merge_base)
        pr_paths = _changed_paths(merge_base_tree, head_tree)
        base_drift_paths = _changed_paths(merge_base_tree, base_tree)
        candidate_paths = sorted(
            path
            for path in pr_paths
            if path == IDENTITY_MODULE or path.startswith(f"{PACKAGE_ROOT}/")
        )

        before_digest, before_paths = _identity_digest(repo, merge_base_tree)
        after_digest, after_paths = _identity_digest(repo, head_tree)
        direct_paths = sorted(set(pr_paths) & (set(before_paths) | set(after_paths)))
        return {
            "status": "CHANGED" if before_digest != after_digest else "UNCHANGED",
            "comparison": "merge_base_to_pr_head",
            "current_base": base,
            "event_base": event_base,
            "base_changed_since_event": event_base is not None and base != event_base,
            "merge_base": merge_base,
            "pr_head": head,
            "merge_base_digest": before_digest,
            "pr_head_digest": after_digest,
            "merge_base_source_count": len(before_paths),
            "pr_head_source_count": len(after_paths),
            "direct_identity_paths": direct_paths,
            "base_drift_paths": base_drift_paths,
            "candidate_paths": candidate_paths,
        }
    except UnknownAnalysis as exc:
        return {
            "status": "UNKNOWN",
            "reason": exc.reason,
        }
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError) as exc:
        return {
            "status": "UNKNOWN",
            "reason": f"analysis_error:{type(exc).__name__}",
        }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare replay execution identity from Git objects only",
        allow_abbrev=False,
    )
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--base-ref", required=True, help="exact current base ref")
    parser.add_argument("--head", required=True, help="pull_request.head.sha")
    parser.add_argument("--event-base", help="pull_request.base.sha for context")
    return parser


def main() -> NoReturn:
    args = _build_parser().parse_args()
    report = analyze_commits(args.repo, args.base_ref, args.head, args.event_base)
    print(json.dumps(report, ensure_ascii=True, separators=(",", ":"), sort_keys=True))
    raise SystemExit(0)


if __name__ == "__main__":
    main()
