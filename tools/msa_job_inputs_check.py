"""Compare the Git-tracked inputs reachable from a read-only job's entry points."""

from __future__ import annotations

import argparse
import ast
import gzip
import json
import os
import subprocess
import sys
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import cast

PROJECT_ROOTS = ("src", "tools", "tests")
TRACKED_INPUT_PATHS = (
    *PROJECT_ROOTS,
    "config",
    "data",
    "pyproject.toml",
    "pytest.ini",
    "setup.cfg",
    "tox.ini",
    "requirements.txt",
)
REPO_SENTINEL = Path("/__msa_repo__")
READ_CALL_NAMES = {
    "connect",
    "open",
    "read_bytes",
    "read_csv",
    "read_excel",
    "read_json",
    "read_pickle",
    "read_text",
    "read_yaml",
}
DYNAMIC_IMPORT_NAMES = {
    "__import__",
    "import_module",
    "find_spec",
    "spec_from_file_location",
}


@dataclass(frozen=True, slots=True)
class CheckResult:
    status: str
    computed_at_commit: str
    compared_to_commit: str
    changed_inputs: tuple[str, ...]
    unknown_reasons: tuple[str, ...]
    input_files: tuple[str, ...]
    working_tree_changes: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        return {"UNAFFECTED": 0, "AFFECTED": 3, "UNKNOWN": 2}[self.status]

    def as_json(self) -> dict[str, object]:
        value: dict[str, object] = {
            "tool": "msa_job_inputs_check",
            "status": self.status,
            "computed_at_commit": self.computed_at_commit,
            "compared_to_commit": self.compared_to_commit,
            "changed_inputs": list(self.changed_inputs),
            "unknown_reasons": list(self.unknown_reasons),
            "input_files": list(self.input_files),
            "working_tree_changes": list(self.working_tree_changes),
            "exit_code": self.exit_code,
        }
        return cast(dict[str, object], json.loads(json.dumps(value)))


def _git(
    repository: Path,
    arguments: list[str],
    *,
    input_bytes: bytes | None = None,
    timeout: float = 30.0,
) -> bytes:
    environment = os.environ.copy()
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), "-c", "core.fsmonitor=false", *arguments],
            input=input_bytes,
            capture_output=True,
            check=False,
            env=environment,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"git {' '.join(arguments)} failed: {exc}") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {' '.join(arguments)} failed: {detail}")
    return result.stdout


def _resolve_commit(repository: Path, revision: str) -> str:
    output = _git(repository, ["rev-parse", "--verify", f"{revision}^{{commit}}"])
    value = output.decode("ascii", errors="strict").strip()
    if not value or "\n" in value:
        raise ValueError(f"could not resolve commit: {revision}")
    return value


def _tree(repository: Path, commit: str) -> dict[str, str]:
    output = _git(
        repository,
        ["ls-tree", "-rz", "--full-tree", commit, "--", *TRACKED_INPUT_PATHS],
    )
    result: dict[str, str] = {}
    for raw_entry in output.split(b"\0"):
        if not raw_entry:
            continue
        metadata, separator, raw_path = raw_entry.partition(b"\t")
        if not separator:
            raise ValueError("git ls-tree returned a malformed entry")
        try:
            mode, object_type, object_id = metadata.decode("ascii").split()
            relative = raw_path.decode("utf-8")
        except (UnicodeError, ValueError) as exc:
            raise ValueError(f"git ls-tree returned an invalid entry: {exc}") from exc
        if object_type == "blob" and mode != "120000":
            result[relative] = object_id
    return result


def _tracked_blob(repository: Path, commit: str, relative: str) -> str | None:
    output = _git(
        repository,
        ["ls-tree", "-rz", "--full-tree", commit, "--", f":(literal){relative}"],
    )
    for raw_entry in output.split(b"\0"):
        if not raw_entry:
            continue
        metadata, separator, raw_path = raw_entry.partition(b"\t")
        if not separator or raw_path.decode("utf-8", errors="replace") != relative:
            continue
        try:
            mode, object_type, object_id = metadata.decode("ascii").split()
        except (UnicodeError, ValueError):
            return None
        if object_type == "blob" and mode != "120000":
            return object_id
    return None


def _cat_blobs(repository: Path, object_ids: set[str]) -> dict[str, bytes]:
    if not object_ids:
        return {}
    ordered = sorted(object_ids)
    request = b"".join(f"{object_id}\n".encode("ascii") for object_id in ordered)
    output = _git(repository, ["cat-file", "--batch"], input_bytes=request)
    result: dict[str, bytes] = {}
    position = 0
    for requested in ordered:
        newline = output.find(b"\n", position)
        if newline < 0:
            raise ValueError("git cat-file returned a truncated object header")
        fields = output[position:newline].split()
        position = newline + 1
        if len(fields) != 3 or fields[1] != b"blob":
            raise ValueError(f"git cat-file could not read blob {requested}")
        try:
            object_id = fields[0].decode("ascii")
            size = int(fields[2])
        except (UnicodeError, ValueError) as exc:
            raise ValueError(f"git cat-file returned an invalid header: {exc}") from exc
        end = position + size
        if object_id != requested or size < 0 or end >= len(output):
            raise ValueError(f"git cat-file returned a truncated blob {requested}")
        if output[end : end + 1] != b"\n":
            raise ValueError(f"git cat-file returned a malformed blob {requested}")
        result[object_id] = output[position:end]
        position = end + 1
    if position != len(output):
        raise ValueError("git cat-file returned unexpected trailing data")
    return result


@dataclass(slots=True)
class Snapshot:
    commit: str
    files: dict[str, str]
    python: dict[str, bytes]
    modules: dict[str, tuple[str, ...]]
    manifest_files: dict[str, bytes]


def _module_for_path(relative: str) -> tuple[str, ...]:
    path = PurePosixPath(relative)
    root = path.parts[0] if path.parts else ""
    if root not in PROJECT_ROOTS or path.suffix != ".py":
        return ()
    parts = list(path.parts[1:-1])
    if path.name != "__init__.py":
        parts.append(path.stem)
    logical = ".".join(parts)
    if not logical and root in {"tools", "tests"} and path.name == "__init__.py":
        logical = root
    if not logical:
        return ()
    if root == "src":
        return (logical,)
    return tuple(dict.fromkeys((logical, f"{root}.{logical}")))


class JobInputChecker:
    """Cache Git trees and blob contents while checking several job revisions."""

    def __init__(self, repository: Path) -> None:
        root = _git(repository, ["rev-parse", "--show-toplevel"]).decode().strip()
        self.repository = Path(root)
        self._snapshots: dict[str, Snapshot] = {}
        self._blob_cache: dict[str, bytes] = {}
        self._closures: dict[
            tuple[str, tuple[str, ...]], tuple[set[str], list[str]]
        ] = {}

    def _snapshot(self, commit: str) -> Snapshot:
        cached = self._snapshots.get(commit)
        if cached is not None:
            return cached
        files = _tree(self.repository, commit)
        python_paths = {
            path: object_id
            for path, object_id in files.items()
            if path.endswith(".py") and path.partition("/")[0] in PROJECT_ROOTS
        }
        manifest_paths = {
            path: object_id
            for path, object_id in files.items()
            if "manifest" in PurePosixPath(path).name.lower()
            and path.lower().endswith((".json", ".json.gz"))
        }
        needed_ids = set(python_paths.values()) | set(manifest_paths.values())
        missing_ids = needed_ids - self._blob_cache.keys()
        self._blob_cache.update(_cat_blobs(self.repository, missing_ids))
        python = {path: self._blob_cache[object_id] for path, object_id in python_paths.items()}
        manifest_contents = {
            path: self._blob_cache[object_id] for path, object_id in manifest_paths.items()
        }
        module_lists: dict[str, list[str]] = {}
        for path in python:
            for name in _module_for_path(path):
                module_lists.setdefault(name, []).append(path)
        modules = {
            name: tuple(sorted(paths, key=_module_path_priority))
            for name, paths in module_lists.items()
        }
        snapshot = Snapshot(commit, files, python, modules, manifest_contents)
        self._snapshots[commit] = snapshot
        return snapshot

    def _entry_path(self, raw_path: str) -> str:
        path = Path(raw_path)
        if path.is_absolute():
            try:
                return path.relative_to(self.repository).as_posix()
            except ValueError:
                try:
                    return path.relative_to(REPO_SENTINEL).as_posix()
                except ValueError:
                    raise ValueError(
                        f"path must be inside the repository: {raw_path}"
                    ) from None
        return path.as_posix()

    def check(
        self,
        computed_at: str,
        compared_to: str,
        entry_points: tuple[str, ...] | list[str],
        extra_inputs: tuple[str, ...] | list[str] = (),
    ) -> CheckResult:
        try:
            old_commit = _resolve_commit(self.repository, computed_at)
            new_commit = _resolve_commit(self.repository, compared_to)
            old = self._snapshot(old_commit)
            new = self._snapshot(new_commit)
            status_output = _git(
                self.repository,
                ["status", "--porcelain=v1", "--untracked-files=all"],
            ).decode("utf-8", errors="replace")
            working_tree_changes = tuple(
                line for line in status_output.splitlines() if line.strip()
            )
            entries = tuple(self._entry_path(value) for value in entry_points)
            if not entries:
                raise ValueError("at least one --entry-point is required")
            explicit = tuple(self._entry_path(value) for value in extra_inputs)
            for relative in explicit:
                for snapshot in (old, new):
                    if relative not in snapshot.files:
                        object_id = _tracked_blob(self.repository, snapshot.commit, relative)
                        if object_id is not None:
                            snapshot.files[relative] = object_id
        except (UnicodeError, ValueError) as exc:
            return CheckResult(
                "UNKNOWN", str(computed_at), str(compared_to), (), (str(exc),), ()
            )

        old_paths, old_unknown = self._get_closure(old, entries)
        new_paths, new_unknown = self._get_closure(new, entries)
        input_paths = set(old_paths) | set(new_paths) | set(explicit)
        unknown = list(dict.fromkeys((*old_unknown, *new_unknown)))
        dirty_paths = {
            line[3:].split(" -> ")[-1].strip('"')
            for line in working_tree_changes
            if len(line) >= 4
        }
        for relative in sorted(input_paths & dirty_paths):
            unknown.append(f"working tree input differs from Git commits: {relative}")

        for relative in explicit:
            if relative not in old.files and relative not in new.files:
                unknown.append(f"additional input is not tracked in either commit: {relative}")

        changed = tuple(
            sorted(
                path
                for path in input_paths
                if old.files.get(path) != new.files.get(path)
            )
        )
        input_list = tuple(sorted(input_paths))
        if unknown:
            return CheckResult(
                "UNKNOWN",
                old_commit,
                new_commit,
                changed,
                tuple(dict.fromkeys(unknown)),
                input_list,
                working_tree_changes,
            )
        if changed:
            return CheckResult(
                "AFFECTED", old_commit, new_commit, changed, (), input_list, working_tree_changes
            )
        return CheckResult(
            "UNAFFECTED", old_commit, new_commit, (), (), input_list, working_tree_changes
        )

    def _get_closure(
        self, snapshot: Snapshot, entries: tuple[str, ...]
    ) -> tuple[set[str], list[str]]:
        key = (snapshot.commit, entries)
        cached = self._closures.get(key)
        if cached is not None:
            return cached
        result = _closure(snapshot, entries)
        self._closures[key] = result
        return result


def _module_path_priority(relative: str) -> tuple[int, int, str]:
    root = relative.partition("/")[0]
    root_order = {"src": 0, "tools": 1, "tests": 2}.get(root, 3)
    # A package initializer wins over a same-name module, matching Python's
    # package lookup and catching package shadowing.
    package_order = 0 if relative.endswith("/__init__.py") else 1
    return root_order, package_order, relative


@lru_cache(maxsize=8192)
def _parse_source(source: bytes, filename: str) -> ast.Module:
    return ast.parse(source, filename=filename)


@lru_cache(maxsize=8192)
def _static_import_names_cached(source: bytes, filename: str) -> tuple[str, ...]:
    return _static_import_names(_parse_source(source, filename), filename)


def _static_import_names(tree: ast.Module, relative: str) -> tuple[str, ...]:
    names: set[str] = set()
    module_names = _module_for_path(relative)
    if not module_names:
        package = ""
    elif relative.startswith(("tools/", "tests/")):
        package = next(
            (name for name in module_names if name.startswith(("tools.", "tests."))),
            module_names[0],
        )
        if not relative.endswith("/__init__.py"):
            package = package.rpartition(".")[0]
    else:
        package = module_names[0]
        if not relative.endswith("/__init__.py"):
            package = package.rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".") if package else []
                remove = node.level - 1
                if remove > len(parts):
                    continue
                base_parts = parts[: len(parts) - remove]
                if node.module:
                    base_parts.extend(node.module.split("."))
                base = ".".join(base_parts)
            else:
                base = node.module or ""
            if base:
                names.add(base)
            for alias in node.names:
                if alias.name != "*":
                    names.add(f"{base}.{alias.name}" if base else alias.name)
    return tuple(sorted(name for name in names if name))


def _resolve_name(snapshot: Snapshot, name: str) -> tuple[str, ...]:
    paths = snapshot.modules.get(name, ())
    if not paths:
        return ()
    return (paths[0],)


def _module_prefixes(name: str) -> tuple[str, ...]:
    parts = name.split(".")
    return tuple(".".join(parts[:stop]) for stop in range(1, len(parts) + 1) if parts[stop - 1])


def _call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _call_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _literal_path(
    node: ast.expr, relative: str, constants: dict[str, str] | None = None
) -> Path | None:
    """Evaluate the common static pathlib/os.path forms without touching disk."""
    constants = constants or {}
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        value = Path(node.value)
        return value if value.is_absolute() else REPO_SENTINEL / value
    if isinstance(node, ast.Name) and node.id == "__file__":
        return REPO_SENTINEL / relative
    if isinstance(node, ast.Name) and node.id in constants:
        value = Path(constants[node.id])
        return value if value.is_absolute() else REPO_SENTINEL / value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _literal_path(node.left, relative, constants)
        right = _literal_path(node.right, relative, constants)
        if left is not None and right is not None:
            if right.is_absolute():
                try:
                    right = right.relative_to(REPO_SENTINEL)
                except ValueError:
                    return right
            return Path(os.path.normpath(left / right))
        return None
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        base = _literal_path(node.value, relative, constants)
        return base.parent if base is not None else None
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "parents"
    ):
        base = _literal_path(node.value.value, relative, constants)
        index_node = node.slice
        if (
            base is not None
            and isinstance(index_node, ast.Constant)
            and type(index_node.value) is int
        ):
            return base.parents[index_node.value]
    if isinstance(node, ast.Call):
        name = _call_name(node.func)
        if name in {"Path", "PurePath", "PosixPath", "WindowsPath"} and node.args:
            return _literal_path(node.args[0], relative, constants)
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"join", "joinpath"}:
            base = _literal_path(node.func.value, relative, constants)
            if base is not None:
                result = base
                for argument in node.args:
                    part = _literal_path(argument, relative, constants)
                    if part is None:
                        return None
                    result = result / (part.name if part.is_absolute() else part)
                return result
        if isinstance(node.func, ast.Attribute) and node.func.attr in {"resolve", "absolute"}:
            return _literal_path(node.func.value, relative, constants)
        if name in {"os.path.join", "posixpath.join"} and node.args:
            result = _literal_path(node.args[0], relative, constants)
            if result is None:
                return None
            for argument in node.args[1:]:
                part = _literal_path(argument, relative, constants)
                if part is None:
                    return None
                result = result / (part.name if part.is_absolute() else part)
            return result
    return None


def _literal_strings(tree: ast.AST) -> dict[str, str]:
    result: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            if isinstance(node.value.value, str):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        result[target.id] = node.value.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and isinstance(node.target, ast.Name)
        ):
            result[node.target.id] = node.value.value
    return result


def _resource_reference(
    node: ast.expr, relative: str, snapshot: Snapshot, constants: dict[str, str]
) -> tuple[set[str], list[str]] | None:
    """Resolve importlib.resources.files(package).joinpath(resource) reads."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return None
    if node.func.attr != "joinpath" or not isinstance(node.func.value, ast.Call):
        return None
    files_call = node.func.value
    if _call_name(files_call.func).rsplit(".", 1)[-1] != "files" or not files_call.args:
        return None
    package_node = files_call.args[0]
    if not isinstance(package_node, ast.Constant) or not isinstance(package_node.value, str):
        return set(), [f"dynamic importlib.resources package at {relative}"]
    package = package_node.value
    package_paths = _resolve_name(snapshot, package)
    if not package_paths:
        return set(), [f"resource package is not tracked: {package}"]
    package_file = package_paths[0]
    base = PurePosixPath(package_file).parent
    if len(node.args) == 1 and isinstance(node.args[0], ast.Constant) and isinstance(
        node.args[0].value, str
    ):
        target = (base / node.args[0].value).as_posix()
        if target in snapshot.files:
            return {target}, []
        return set(), [f"resource is not tracked: {target}"]
    if len(node.args) == 1 and isinstance(node.args[0], ast.Name):
        value = constants.get(node.args[0].id)
        if value is not None:
            target = (base / value).as_posix()
            if target in snapshot.files:
                return {target}, []
            return set(), [f"resource is not tracked: {target}"]
    candidates = {path for path in snapshot.files if path.startswith(f"{base.as_posix()}/")}
    if candidates:
        return candidates, []
    return set(), [f"cannot resolve resources in package: {package}"]


def _dynamic_candidates(
    node: ast.Call, relative: str, tree: ast.AST, snapshot: Snapshot
) -> tuple[tuple[str, ...], bool]:
    name = _call_name(node.func).rsplit(".", 1)[-1]
    if name not in DYNAMIC_IMPORT_NAMES:
        return (), False
    constants = _literal_strings(tree)
    if node.args and isinstance(node.args[0], ast.Name):
        value = constants.get(node.args[0].id)
        if value is not None:
            return (value,), False
    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(
        node.args[0].value, str
    ):
        value = node.args[0].value
        if name == "spec_from_file_location":
            return (), False
        return (value,), False
    if node.args and isinstance(node.args[0], ast.JoinedStr):
        pieces = node.args[0].values
        prefix = ""
        for piece in pieces:
            if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
                prefix += piece.value
            else:
                break
        matches = tuple(sorted(module for module in snapshot.modules if module.startswith(prefix)))
        if prefix and matches:
            return matches, False
    if any(
        isinstance(candidate, ast.Call)
        and _call_name(candidate.func).rsplit(".", 1)[-1] == "iter_modules"
        for candidate in ast.walk(tree)
    ):
        directory = PurePosixPath(relative).parent
        siblings = tuple(
            sorted(
                path
                for path in snapshot.python
                if PurePosixPath(path).parent == directory and path != relative
            )
        )
        if siblings:
            return tuple(
                name
                for path in siblings
                for name in _module_for_path(path)
                if name
            ), False
    return (), True


def _modules_from_value(value: str, snapshot: Snapshot) -> set[str]:
    candidate = value.strip().split(":", 1)[0]
    if candidate in snapshot.modules:
        return {candidate}
    if candidate.startswith("src/") and candidate.endswith(".py"):
        return set(_module_for_path(candidate))
    if candidate.endswith(".py") and "/" in candidate:
        return set(_module_for_path(candidate))
    return set()


def _dynamic_targets(snapshot: Snapshot, paths: set[str]) -> set[str]:
    field_names = {
        "adapter_path",
        "module",
        "module_name",
        "module_path",
        "source_file",
        "source_module",
        "source_path",
    }
    found: set[str] = set()
    for relative in paths:
        source = snapshot.python.get(relative)
        if source is None:
            continue
        try:
            tree = _parse_source(source, relative)
        except (SyntaxError, UnicodeError):
            continue
        for node in ast.walk(tree):
            value_node: ast.expr | None = None
            if isinstance(node, ast.keyword) and node.arg in field_names:
                value_node = node.value
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, str) and any(
                    isinstance(target, ast.Name) and target.id in field_names
                    for target in node.targets
                ):
                    value_node = node.value
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)
                and isinstance(node.target, ast.Name)
                and node.target.id in field_names
            ):
                value_node = node.value
            if isinstance(value_node, ast.Constant) and isinstance(value_node.value, str):
                found.update(_modules_from_value(value_node.value, snapshot))
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if (
                        isinstance(key, ast.Constant)
                        and isinstance(key.value, str)
                        and key.value in field_names
                        and isinstance(value, ast.Constant)
                        and isinstance(value.value, str)
                    ):
                        found.update(_modules_from_value(value.value, snapshot))

    for relative in paths & snapshot.manifest_files.keys():
        raw = snapshot.manifest_files[relative]
        try:
            if relative.endswith(".gz"):
                raw = gzip.decompress(raw)
            payload: object = json.loads(raw)
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue

        def walk(value: object, key_name: str = "") -> None:
            if isinstance(value, dict):
                for key, child in cast(dict[str, object], value).items():
                    walk(child, key)
            elif isinstance(value, list):
                for child in cast(list[object], value):
                    walk(child, key_name)
            elif isinstance(value, str) and key_name in field_names:
                found.update(_modules_from_value(value, snapshot))

        walk(payload)
    return found


def _contains_name(node: ast.AST, name: str) -> bool:
    return any(isinstance(item, ast.Name) and item.id == name for item in ast.walk(node))


def _read_paths(
    tree: ast.AST, relative: str, snapshot: Snapshot
) -> tuple[set[str], list[str]]:
    found: set[str] = set()
    unknown: list[str] = []
    constants = _literal_strings(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func)
        if name.rsplit(".", 1)[-1] == "spec_from_file_location":
            if len(node.args) < 2:
                unknown.append(
                    f"unresolved dynamic file module at {relative}:"
                    f"{getattr(node, 'lineno', '?')}"
                )
                continue
            evaluated_spec_path = _literal_path(node.args[1], relative, constants)
            if evaluated_spec_path is None:
                if _contains_name(node.args[1], "__file__"):
                    unknown.append(
                        f"dynamic project file module at {relative}:"
                        f"{getattr(node, 'lineno', '?')}"
                    )
                continue
            try:
                spec_path = evaluated_spec_path.relative_to(REPO_SENTINEL).as_posix()
            except ValueError:
                continue
            if spec_path in snapshot.files:
                found.add(spec_path)
            elif spec_path.startswith(("src/", "tools/", "tests/")):
                unknown.append(f"dynamic file module is not tracked: {spec_path}")
            continue
        final_name = name.rsplit(".", 1)[-1]
        if final_name not in READ_CALL_NAMES:
            continue
        candidate: ast.expr | None = None
        if final_name in {"read_text", "read_bytes"} and isinstance(node.func, ast.Attribute):
            candidate = node.func.value
        elif node.args:
            candidate = node.args[0]
        else:
            for keyword in node.keywords:
                if keyword.arg in {"path", "file", "database", "filename"}:
                    candidate = keyword.value
                    break
        if candidate is None:
            continue
        resource = _resource_reference(candidate, relative, snapshot, constants)
        if resource is not None:
            resource_paths, resource_unknown = resource
            found.update(resource_paths)
            unknown.extend(resource_unknown)
            continue
        evaluated = _literal_path(candidate, relative, constants)
        if evaluated is None:
            # Runtime CLI paths belong to the job data and can be named with --input.
            # A path derived from __file__ is a project input and must be traceable.
            if _contains_name(candidate, "__file__"):
                unknown.append(
                    f"dynamic project file input at {relative}:"
                    f"{getattr(node, 'lineno', '?')}"
                )
            continue
        try:
            input_path = evaluated.relative_to(REPO_SENTINEL).as_posix()
        except ValueError:
            continue
        if input_path in snapshot.files:
            found.add(input_path)
        elif input_path.startswith(("config/", "tests/fixtures/", "src/", "data/")):
            unknown.append(f"project file input is not tracked: {input_path}")
    return found, unknown


def _closure(snapshot: Snapshot, entries: tuple[str, ...]) -> tuple[set[str], list[str]]:
    pending: deque[str] = deque(entries)
    visited: set[str] = set()
    unknown: list[str] = []
    deferred_dynamic: list[tuple[str, int, str]] = []
    union_known_names = set(snapshot.modules)
    while True:
        while pending:
            relative = pending.popleft()
            if relative in visited:
                continue
            visited.add(relative)
            source = snapshot.python.get(relative)
            if source is None:
                unknown.append(f"entry or imported module is missing from commit: {relative}")
                continue
            try:
                tree = _parse_source(source, relative)
            except (SyntaxError, UnicodeError) as exc:
                unknown.append(f"cannot parse {relative}: {exc}")
                continue
            read_paths, read_unknown = _read_paths(tree, relative, snapshot)
            visited.update(read_paths)
            unknown.extend(read_unknown)
            import_names = _static_import_names_cached(source, relative)
            for imported in import_names:
                if imported not in union_known_names:
                    continue
                for prefix in _module_prefixes(imported):
                    pending.extend(_resolve_name(snapshot, prefix))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    dynamic_name = _call_name(node.func).rsplit(".", 1)[-1]
                    if dynamic_name in DYNAMIC_IMPORT_NAMES:
                        dynamic_modules, unresolved = _dynamic_candidates(
                            node, relative, tree, snapshot
                        )
                        if unresolved:
                            argument = node.args[0] if node.args else None
                            variable = (
                                argument.id
                                if isinstance(argument, ast.Name)
                                else argument.attr
                                if isinstance(argument, ast.Attribute)
                                else ""
                            )
                            deferred_dynamic.append(
                                (relative, getattr(node, "lineno", 0), variable)
                            )
                        for dynamic_module in dynamic_modules:
                            for prefix in _module_prefixes(dynamic_module):
                                module_paths = _resolve_name(snapshot, prefix)
                                if module_paths:
                                    pending.extend(module_paths)

        if not deferred_dynamic:
            break
        dynamic_targets = _dynamic_targets(snapshot, visited)
        resolvable_fields = {"adapter_path", "module", "module_name", "module_path", "source_path"}
        still_deferred: list[tuple[str, int, str]] = []
        added_paths = False
        for relative, line, variable in deferred_dynamic:
            if dynamic_targets and variable in resolvable_fields:
                for target in dynamic_targets:
                    for prefix in _module_prefixes(target):
                        paths = _resolve_name(snapshot, prefix)
                        for path in paths:
                            if path not in visited:
                                pending.append(path)
                                added_paths = True
            else:
                still_deferred.append((relative, line, variable))
        if still_deferred and not added_paths:
            unknown.extend(
                f"unresolved dynamic module load at {relative}:{line}"
                for relative, line, _variable in still_deferred
            )
            break
        if not pending:
            break
        deferred_dynamic = still_deferred
    return visited, list(dict.fromkeys(unknown))


def check_job_inputs(
    repository: Path,
    computed_at: str,
    compared_to: str,
    entry_points: tuple[str, ...] | list[str],
    extra_inputs: tuple[str, ...] | list[str] = (),
) -> CheckResult:
    return JobInputChecker(repository).check(computed_at, compared_to, entry_points, extra_inputs)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Compare a read-only job's Git-tracked Python, config, and fixture inputs "
            "between two commits. Exit 0=unaffected, 3=affected, 2=unknown."
        )
    )
    parser.add_argument("--computed-at", "--from-commit", required=True, dest="computed_at")
    parser.add_argument("--compare-to", default="refs/remotes/origin/main")
    parser.add_argument("--entry-point", action="append", required=True)
    parser.add_argument("--input", "--extra-input", action="append", default=[])
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = JobInputChecker(Path.cwd()).check(
            args.computed_at,
            args.compare_to,
            args.entry_point,
            args.input,
        )
    except (OSError, ValueError) as exc:
        result = CheckResult("UNKNOWN", args.computed_at, args.compare_to, (), (str(exc),), ())
    payload = result.as_json()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"{result.status}: computed at {result.computed_at_commit}; "
            f"compared to {result.compared_to_commit}"
        )
        for path in result.changed_inputs:
            print(f"  changed: {path}")
        for reason in result.unknown_reasons:
            print(f"  unknown: {reason}")
        if result.working_tree_changes:
            print("Working tree changes are not included in the Git commit comparison:")
            for change in result.working_tree_changes:
                print(f"  {change}")
        print(f"Inputs checked: {len(result.input_files)}; exit={result.exit_code}")
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
