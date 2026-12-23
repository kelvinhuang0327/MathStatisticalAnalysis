#!/usr/bin/env python3
"""Read-only inventory of oversized scratch files and risky database copies.

The audit never removes or edits discovered files. ``--write-list`` is the
only output option that writes, and it creates one new plain-text candidate
list without replacing an existing path.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_THRESHOLD_MB = 500
MIB = 1024 * 1024
DEFAULT_AUDIT_BUDGET_SECONDS = 420.0
DEFAULT_DIRECTORY_BUDGET_SECONDS = 5.0
MAX_DIRECTORY_ENTRIES = 100_000
GIT_COMMAND_TIMEOUT_SECONDS = 2.0
SQLITE_SUFFIXES = frozenset({".sqlite3", ".db"})
FORMAL_DATABASE_NAMES = frozenset({"replay-backfill.sqlite3", "lottolab.db"})

# These modules implement deliberate backup flows. Tests are outside the scan
# roots, so they are excluded without a broad name-based test exemption.
CODE_COPY_WHITELIST = frozenset(
    {
        "tools/msa_archive_backup.py",
        "tools/msa_merge_safety.py",
        "src/lottolab/interfaces/cli/optional_backup.py",
    }
)


@dataclass(frozen=True, slots=True)
class WorktreeState:
    path: Path
    head: str
    merged_into_main: bool | None
    working_tree_clean: bool | None = True


ProcessProbe = Callable[[Path], tuple[list[int] | None, str]]
ProgressCallback = Callable[[str], None]
TRUSTED_NO_ACTIVE_PROCESSES = "trusted_no_active_processes"


def discover_project_roots() -> tuple[Path, Path]:
    """Return (invoked worktree root, primary checkout root) via Git metadata."""
    project_result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "rev-parse",
            "--show-toplevel",
        ],
        cwd=PROJECT_ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    project_root = Path(project_result.stdout.strip()).resolve()
    common_result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "rev-parse",
            "--git-common-dir",
        ],
        cwd=project_root,
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    common_dir = Path(common_result.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = project_root / common_dir
    return project_root, common_dir.resolve().parent


def _git_output(
    project_root: Path, *args: str, timeout: float | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(project_root),
            *args,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def collect_worktrees(
    project_root: Path,
    *,
    deadline: float | None = None,
    progress: ProgressCallback | None = None,
) -> tuple[list[WorktreeState], bool]:
    """Find scratch-owning worktrees and whether each HEAD is in origin/main."""

    def git_call(*args: str) -> subprocess.CompletedProcess[str] | None:
        timeout = None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            timeout = min(GIT_COMMAND_TIMEOUT_SECONDS, remaining)
        try:
            if timeout is None:
                return _git_output(project_root, *args)
            return _git_output(project_root, *args, timeout=timeout)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return None

    try:
        listing = git_call("worktree", "list", "--porcelain", "-z")
    except (OSError, UnicodeError):
        return [], False
    if listing is None or listing.returncode != 0 or not listing.stdout.endswith("\0\0"):
        return [], False
    main_result = git_call("rev-parse", "--verify", "origin/main^{commit}")
    main_head = (
        main_result.stdout.strip()
        if main_result is not None and main_result.returncode == 0
        else ""
    )
    worktrees: list[WorktreeState] = []
    inventory_known = bool(main_head)
    next_progress = time.monotonic() + 15.0
    for block in listing.stdout.removesuffix("\0\0").split("\0\0"):
        if deadline is not None and time.monotonic() >= deadline:
            inventory_known = False
        if progress is not None and time.monotonic() >= next_progress:
            progress(f"worktree inventory: {len(worktrees)} records examined")
            next_progress = time.monotonic() + 15.0
        fields = block.split("\0")
        paths = [
            field.removeprefix("worktree ") for field in fields if field.startswith("worktree ")
        ]
        heads = [field.removeprefix("HEAD ") for field in fields if field.startswith("HEAD ")]
        if len(paths) != 1 or not Path(paths[0]).is_absolute() or "\n" in paths[0]:
            # Text-mode subprocess output cannot distinguish CR from LF.
            inventory_known = False
            continue
        try:
            worktree_path = Path(paths[0]).resolve(strict=True)
        except (OSError, RuntimeError):
            inventory_known = False
            continue
        if len(heads) != 1 or not heads[0].strip():
            inventory_known = False
            worktrees.append(WorktreeState(worktree_path, "", None, None))
            continue
        head = heads[0]
        merged: bool | None = None
        if main_head and (deadline is None or time.monotonic() < deadline):
            ancestor = git_call("merge-base", "--is-ancestor", head, main_head)
            if ancestor is not None and ancestor.returncode in (0, 1):
                merged = ancestor.returncode == 0
        status = (
            git_call("status", "--porcelain", "--untracked-files=normal")
            if deadline is None or time.monotonic() < deadline
            else None
        )
        clean = status is not None and status.returncode == 0 and not status.stdout.strip()
        if status is None or status.returncode != 0:
            clean = None
            inventory_known = False
        worktrees.append(WorktreeState(worktree_path, head, merged, clean))
    return worktrees, inventory_known


def probe_active_processes(directory: Path) -> tuple[list[int] | None, str]:
    """Use lsof read-only; an empty result cannot prove process ownership is clear."""
    lsof = shutil.which("lsof")
    if lsof is None:
        return None, "lsof_unavailable"

    def observed_pids(output: str | bytes | None) -> tuple[list[int], bool]:
        if output is None:
            return [], True
        if isinstance(output, bytes):
            try:
                text = output.decode("ascii")
            except UnicodeDecodeError:
                return [], False
        else:
            text = output
        if not text:
            return [], True
        lines = text.splitlines()
        complete_output = text.endswith(("\n", "\r"))
        if not lines or not complete_output or any(not line.isdecimal() for line in lines):
            valid = [int(line) for line in lines if line.isdecimal()]
            return sorted({pid for pid in valid if pid > 0}), False
        pids = [int(line) for line in lines]
        if any(pid <= 0 for pid in pids):
            return sorted({pid for pid in pids if pid > 0}), False
        return sorted(set(pids)), True

    try:
        result = subprocess.run(
            [lsof, "-nP", "-t", "+D", str(directory)],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired as exc:
        pids, _ = observed_pids(exc.stdout)
        return pids or None, "lsof_timeout"
    except OSError:
        return None, "lsof_error"
    pids, parse_complete = observed_pids(result.stdout)
    if result.returncode != 0:
        return pids or None, "lsof_nonzero"
    if result.stderr.strip():
        return pids or None, "lsof_warning"
    if not parse_complete:
        return pids or None, "lsof_parse_incomplete"
    if pids:
        return pids, "active_pid_observed"
    return None, "empty_result_unverified"


def _regular_files(
    root: Path,
    *,
    deadline: float,
    audit_deadline: float,
    max_entries: int = MAX_DIRECTORY_ENTRIES,
) -> tuple[list[tuple[Path, int]], list[str], int, str | None]:
    """List regular files and manifests without following symlinks."""
    files: list[tuple[Path, int]] = []
    errors: list[str] = []
    merge_pending_count = 0
    visited_entries = 0
    partial_reason: str | None = None
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if time.monotonic() >= deadline:
                        partial_reason = (
                            "audit_time_budget_exhausted"
                            if deadline == audit_deadline
                            else "subdirectory_time_limit_exceeded"
                        )
                        errors.append(f"{directory}: {partial_reason}")
                        break
                    if visited_entries >= max_entries:
                        partial_reason = "directory_entry_limit_exceeded"
                        errors.append(f"{directory}: {partial_reason}")
                        break
                    visited_entries += 1
                    try:
                        if entry.name == "MERGE_PENDING.json":
                            merge_pending_count += 1
                        if entry.is_symlink():
                            errors.append(f"{entry.path}: SymlinkNotFollowed")
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            size = entry.stat(follow_symlinks=False).st_size
                            files.append((Path(entry.path), size))
                        else:
                            errors.append(f"{entry.path}: UnsupportedEntryType")
                    except OSError as exc:
                        errors.append(f"{entry.path}: {type(exc).__name__}")
                if partial_reason is not None:
                    break
        except OSError as exc:
            errors.append(f"{directory}: {type(exc).__name__}")
    return files, errors, merge_pending_count, partial_reason


def _worktree_for(directory: Path, worktrees: list[WorktreeState]) -> WorktreeState | None:
    matches = [tree for tree in worktrees if directory.is_relative_to(tree.path)]
    return max(matches, key=lambda tree: len(tree.path.parts)) if matches else None


def inspect_scratch(
    scratch_root: Path,
    formal_database: Path,
    threshold_bytes: int,
    *,
    project_root: Path | None = None,
    process_probe: ProcessProbe = probe_active_processes,
    worktrees: list[WorktreeState] | None = None,
    worktree_inventory_known: bool = True,
    audit_budget_seconds: float = DEFAULT_AUDIT_BUDGET_SECONDS,
    directory_budget_seconds: float = DEFAULT_DIRECTORY_BUDGET_SECONDS,
    progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Return a JSON-compatible report without writing to any inspected path."""
    if scratch_root.is_symlink():
        raise OSError(f"scratch root is a symlink: {scratch_root}")
    scratch_root = scratch_root.resolve()
    audit_deadline = time.monotonic() + max(0.0, audit_budget_seconds)
    if worktrees is None:
        if project_root is None:
            worktrees = []
            worktree_inventory_known = False
        else:
            worktrees, worktree_inventory_known = collect_worktrees(
                project_root, deadline=audit_deadline, progress=progress
            )

    try:
        disk_free_bytes = shutil.disk_usage(scratch_root).free
    except OSError as exc:
        raise OSError(f"cannot inspect scratch filesystem: {scratch_root}") from exc
    try:
        database_bytes: int | None = formal_database.stat().st_size
    except OSError:
        database_bytes = None
    merge_required_bytes = 2 * database_bytes if database_bytes is not None else 0
    shortfall_bytes = max(0, merge_required_bytes - disk_free_bytes)

    oversized_files: list[dict[str, Any]] = []
    oversized_directories: list[dict[str, Any]] = []
    scan_errors: list[str] = []
    partial_subdirectories: list[dict[str, Any]] = []
    merge_pending_manifest_count = 0
    merge_pending_top_level_directories: set[str] = set()
    manifest_scan_complete = True
    root_scan_complete = True
    try:
        top_entries: list[os.DirEntry[str]] = []
        with os.scandir(scratch_root) as entries:
            for entry in entries:
                if time.monotonic() >= audit_deadline:
                    root_scan_complete = False
                    scan_errors.append(
                        f"{scratch_root}: audit_time_budget_exhausted_during_root_scan"
                    )
                    break
                if len(top_entries) >= MAX_DIRECTORY_ENTRIES:
                    root_scan_complete = False
                    scan_errors.append(f"{scratch_root}: root_entry_limit_exceeded")
                    break
                top_entries.append(entry)
    except OSError as exc:
        raise OSError(f"cannot scan scratch root: {scratch_root}") from exc

    next_progress = time.monotonic() + 15.0
    for entry_index, entry in enumerate(top_entries):
        if progress is not None and time.monotonic() >= next_progress:
            progress(f"scratch scan: {entry_index}/{len(top_entries)} top-level entries")
            next_progress = time.monotonic() + 15.0
        try:
            if entry.name == "MERGE_PENDING.json":
                merge_pending_manifest_count += 1
            if entry.is_symlink():
                scan_errors.append(f"{entry.path}: SymlinkNotFollowed")
                manifest_scan_complete = False
                continue
            if entry.is_dir(follow_symlinks=False):
                directory = Path(entry.path).resolve()
                if time.monotonic() >= audit_deadline:
                    files: list[tuple[Path, int]] = []
                    errors = []
                    merge_pending_count = 0
                    partial_reason = "audit_time_budget_exhausted_before_directory_scan"
                else:
                    directory_deadline = min(
                        audit_deadline,
                        time.monotonic() + max(0.0, directory_budget_seconds),
                    )
                    files, errors, merge_pending_count, partial_reason = _regular_files(
                        directory,
                        deadline=directory_deadline,
                        audit_deadline=audit_deadline,
                    )
                scan_errors.extend(errors)
                merge_pending_manifest_count += merge_pending_count
                if merge_pending_count:
                    merge_pending_top_level_directories.add(str(directory))
                if errors:
                    manifest_scan_complete = False
                total_bytes = sum(size for _, size in files)
                largest = max(files, key=lambda item: (item[1], str(item[0])), default=None)
                over_files = [(path, size) for path, size in files if size > threshold_bytes]
                for path, size in over_files:
                    oversized_files.append(
                        {
                            "path": str(path),
                            "top_level_directory": str(directory),
                            "size_bytes": size,
                            "suspected_sqlite": path.suffix.lower() in SQLITE_SUFFIXES,
                        }
                    )
                if partial_reason is not None:
                    partial_subdirectories.append(
                        {
                            "path": str(directory),
                            "name": directory.name,
                            "status": "PARTIAL",
                            "reason": partial_reason,
                            "files_scanned": len(files),
                            "observed_bytes_lower_bound": total_bytes,
                        }
                    )
                    manifest_scan_complete = False
                if total_bytes <= threshold_bytes and partial_reason is None:
                    continue
                remaining = audit_deadline - time.monotonic()
                if partial_reason is not None or remaining <= 5.0:
                    active_pids, process_status = None, "audit_time_budget_exhausted"
                    if partial_reason is None:
                        partial_reason = "audit_time_budget_exhausted_before_process_probe"
                        partial_subdirectories.append(
                            {
                                "path": str(directory),
                                "name": directory.name,
                                "status": "PARTIAL",
                                "reason": partial_reason,
                                "files_scanned": len(files),
                                "observed_bytes_lower_bound": total_bytes,
                            }
                        )
                        manifest_scan_complete = False
                else:
                    active_pids, process_status = process_probe(directory)
                tree = _worktree_for(directory, worktrees)
                if tree is None:
                    worktree_status = "unassociated"
                elif tree.merged_into_main is None or tree.working_tree_clean is None:
                    worktree_status = "unknown"
                elif not tree.merged_into_main:
                    worktree_status = "unmerged"
                elif not tree.working_tree_clean:
                    worktree_status = "dirty"
                else:
                    worktree_status = "merged"
                scan_complete = partial_reason is None and not any(
                    error == f"{directory}" or error.startswith(f"{directory}/") for error in errors
                )
                exclusion_reasons: list[str] = []
                if merge_pending_count:
                    exclusion_reasons.append("merge_pending_manifest")
                if not scan_complete:
                    exclusion_reasons.append("scan_incomplete")
                if active_pids:
                    exclusion_reasons.append("active_process")
                elif active_pids is None or process_status != TRUSTED_NO_ACTIVE_PROCESSES:
                    exclusion_reasons.append("process_status_unknown")
                if any(directory in registered.path.parents for registered in worktrees):
                    exclusion_reasons.append("contains_registered_worktree")
                if not worktree_inventory_known or worktree_status == "unknown":
                    exclusion_reasons.append("worktree_status_unknown")
                elif worktree_status in {"unmerged", "dirty"}:
                    exclusion_reasons.append(f"worktree_{worktree_status}")
                candidate = not exclusion_reasons
                oversized_directories.append(
                    {
                        "path": str(directory),
                        "name": directory.name,
                        "total_bytes": total_bytes,
                        "total_bytes_is_lower_bound": partial_reason is not None,
                        "maximum_file": (
                            {
                                "path": str(largest[0]),
                                "name": largest[0].name,
                                "size_bytes": largest[1],
                            }
                            if largest is not None
                            else None
                        ),
                        "over_threshold_file_count": len(over_files),
                        "suspected_sqlite": any(
                            path.suffix.lower() in SQLITE_SUFFIXES for path, _ in files
                        ),
                        "scan_complete": scan_complete,
                        "scan_status": "COMPLETE" if scan_complete else "PARTIAL",
                        "partial_reason": partial_reason,
                        "merge_pending_manifest_count": merge_pending_count,
                        "active_pids": active_pids,
                        "process_check": process_status,
                        "worktree_status": worktree_status,
                        "cleanup_candidate": candidate,
                        "cleanup_exclusion_reasons": exclusion_reasons,
                    }
                )
            elif entry.is_file(follow_symlinks=False):
                size = entry.stat(follow_symlinks=False).st_size
                if size > threshold_bytes:
                    path = Path(entry.path)
                    oversized_files.append(
                        {
                            "path": str(path),
                            "top_level_directory": None,
                            "size_bytes": size,
                            "suspected_sqlite": path.suffix.lower() in SQLITE_SUFFIXES,
                        }
                    )
            else:
                scan_errors.append(f"{entry.path}: UnsupportedEntryType")
                manifest_scan_complete = False
        except OSError as exc:
            scan_errors.append(f"{entry.path}: {type(exc).__name__}")
            manifest_scan_complete = False

    oversized_files.sort(key=lambda item: (-item["size_bytes"], item["path"]))
    oversized_directories.sort(key=lambda item: (-item["total_bytes"], item["path"]))
    candidates = [item["path"] for item in oversized_directories if item["cleanup_candidate"]]
    return {
        "scratch_root": str(scratch_root),
        "threshold_bytes": threshold_bytes,
        "disk_free_bytes": disk_free_bytes,
        "formal_database_bytes": database_bytes,
        "merge_required_bytes": merge_required_bytes,
        "shortfall_bytes": shortfall_bytes,
        "oversized_files": oversized_files,
        "oversized_file_count": len(oversized_files),
        "oversized_subdirectories": oversized_directories,
        "oversized_subdirectory_count": len(oversized_directories),
        "cleanup_candidates": candidates,
        "cleanup_candidate_count": len(candidates),
        "merge_pending_manifest_count": merge_pending_manifest_count,
        "merge_pending_top_level_directory_count": len(merge_pending_top_level_directories),
        "manifest_scan_complete": manifest_scan_complete and root_scan_complete,
        "worktree_inventory_known": worktree_inventory_known,
        "scan_errors": scan_errors,
        "partial_subdirectories": partial_subdirectories,
        "partial_subdirectory_count": len(partial_subdirectories),
        "root_scan_complete": root_scan_complete,
        "status": "PARTIAL" if partial_subdirectories or not root_scan_complete else "COMPLETE",
    }


def _copy_imports(tree: ast.Module) -> tuple[set[str], dict[str, str]]:
    shutil_aliases: set[str] = set()
    function_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "shutil":
                    shutil_aliases.add(alias.asname or "shutil")
        elif isinstance(node, ast.ImportFrom) and node.module == "shutil":
            for alias in node.names:
                if alias.name in {"copy", "copy2", "copyfile", "copytree", "copyfileobj"}:
                    function_aliases[alias.asname or alias.name] = alias.name
    return shutil_aliases, function_aliases


def _copy_kind(
    function: ast.expr, shutil_aliases: set[str], function_aliases: dict[str, str]
) -> str | None:
    if isinstance(function, ast.Name):
        return function_aliases.get(function.id)
    if (
        isinstance(function, ast.Attribute)
        and function.attr in {"copy", "copy2", "copyfile", "copytree", "copyfileobj"}
        and isinstance(function.value, ast.Name)
        and function.value.id in shutil_aliases
    ):
        return function.attr
    return None


def _resolved_literals(node: ast.AST, bindings: dict[str, ast.AST]) -> set[str]:
    """Follow simple local assignments; this is intentionally not full data flow."""
    result: set[str] = set()
    seen: set[str] = set()
    pending = [node]
    while pending:
        for child in ast.walk(pending.pop()):
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                result.add(child.value)
            elif isinstance(child, ast.Name) and child.id in bindings and child.id not in seen:
                seen.add(child.id)
                pending.append(bindings[child.id])
    return result


def _local_bindings(scope: ast.AST) -> dict[str, ast.AST]:
    bindings: dict[str, ast.AST] = {}
    for item in ast.walk(scope):
        if isinstance(item, ast.Assign):
            for target in item.targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = item.value
        elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            if item.value is not None:
                bindings[item.target.id] = item.value
        elif isinstance(item, ast.withitem) and isinstance(item.optional_vars, ast.Name):
            bindings[item.optional_vars.id] = item.context_expr
    return bindings


def _subprocess_copy_kind(
    node: ast.Call, literals: set[str], modules: set[str], functions: set[str]
) -> str | None:
    method_names = {"run", "call", "check_call", "check_output", "Popen", "system"}
    is_module_call = (
        isinstance(node.func, ast.Attribute)
        and node.func.attr in method_names
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in modules
    )
    is_imported_call = isinstance(node.func, ast.Name) and node.func.id in functions
    if not is_module_call and not is_imported_call:
        return None
    words = {word for value in literals for word in value.split()}
    if any(PurePosixPath(word).name == "cp" for word in words):
        return "subprocess.cp"
    if "sqlite3" in words and any(".backup" in value for value in literals):
        return "subprocess.sqlite3.backup"
    return None


def scan_code_copies(project_root: Path) -> tuple[list[dict[str, Any]], list[str], int]:
    """Find common literal/locally assigned formal DB and scratch copy patterns."""
    violations: list[dict[str, Any]] = []
    errors: list[str] = []
    scanned = 0
    for relative_root in (Path("tools"), Path("src/lottolab")):
        scan_root = project_root / relative_root
        if not scan_root.is_dir():
            continue
        for path in sorted(scan_root.rglob("*.py")):
            relative = path.relative_to(project_root).as_posix()
            if relative in CODE_COPY_WHITELIST:
                continue
            scanned += 1
            try:
                source = path.read_text(encoding="utf-8")
                tree = ast.parse(source, filename=relative)
            except (OSError, SyntaxError, UnicodeError) as exc:
                errors.append(f"{relative}: {type(exc).__name__}")
                continue
            shutil_aliases, function_aliases = _copy_imports(tree)
            command_modules: set[str] = set()
            command_functions: set[str] = set()
            for imported in ast.walk(tree):
                if isinstance(imported, ast.Import):
                    command_modules.update(
                        alias.asname or alias.name
                        for alias in imported.names
                        if alias.name in {"os", "subprocess"}
                    )
                elif isinstance(imported, ast.ImportFrom) and imported.module in {
                    "os",
                    "subprocess",
                }:
                    command_functions.update(alias.asname or alias.name for alias in imported.names)
            parents = {
                child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
            }
            scope_bindings: dict[ast.AST, dict[str, ast.AST]] = {}
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                kind = _copy_kind(node.func, shutil_aliases, function_aliases)
                scope: ast.AST = node
                while scope in parents and not isinstance(
                    scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)
                ):
                    scope = parents[scope]
                if scope not in scope_bindings:
                    scope_bindings[scope] = _local_bindings(scope)
                bindings = scope_bindings[scope]
                literals = _resolved_literals(node, bindings)
                if kind is not None:
                    kind = f"shutil.{kind}"
                elif isinstance(node.func, ast.Attribute) and node.func.attr == "backup":
                    kind = "sqlite3.backup"
                else:
                    kind = _subprocess_copy_kind(node, literals, command_modules, command_functions)
                if kind is None:
                    continue
                databases = {PurePosixPath(value.replace("\\", "/")).name for value in literals}
                databases &= FORMAL_DATABASE_NAMES
                if not databases and any("_scratch" in value for value in literals):
                    databases.add("_scratch")
                for database_name in sorted(databases):
                    violations.append(
                        {
                            "path": relative,
                            "line": node.lineno,
                            "copy_function": kind,
                            "database": database_name,
                        }
                    )
    violations.sort(key=lambda item: (item["path"], item["line"], item["database"]))
    return violations, errors, scanned


def _format_text(report: dict[str, Any]) -> str:
    lines = [
        f"scratch_root: {report['scratch_root']}",
        f"disk_free_bytes: {report['disk_free_bytes']}",
        f"merge_required_bytes: {report['merge_required_bytes']}",
        f"shortfall_bytes: {report['shortfall_bytes']}",
        f"oversized_files: {report['oversized_file_count']}",
        f"oversized_subdirectories: {report['oversized_subdirectory_count']}",
        f"cleanup_candidates: {report['cleanup_candidate_count']}",
        f"merge_pending_manifests: {report['merge_pending_manifest_count']}",
        f"manifest_scan_complete: {report['manifest_scan_complete']}",
        f"status: {report['status']}",
        f"partial_subdirectories: {report['partial_subdirectory_count']}",
    ]
    details = report["oversized_subdirectories"]
    shown = details[:14]
    lines.extend(
        f"- {item['path']} bytes={item['total_bytes']} max={item['maximum_file']} "
        f"sqlite={item['suspected_sqlite']} process={item['process_check']} "
        f"worktree={item['worktree_status']} candidate={item['cleanup_candidate']} "
        f"excluded={','.join(item['cleanup_exclusion_reasons']) or 'none'}"
        for item in shown
    )
    if len(details) > len(shown):
        lines.append(f"... {len(details) - len(shown)} subdirectories omitted")
    return "\n".join(lines)


def _write_candidate_list(path: Path, candidates: list[str]) -> None:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
        for candidate in candidates:
            output.write(f"{candidate}\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only _scratch size and copy audit")
    parser.add_argument("--scratch-root", type=Path)
    parser.add_argument("--threshold-mb", type=float, default=DEFAULT_THRESHOLD_MB)
    parser.add_argument("--format", choices=("json", "text"), default="text")
    parser.add_argument("--write-list", type=Path)
    parser.add_argument("--check-code-copies", action="store_true")
    args = parser.parse_args(argv)
    if args.threshold_mb <= 0:
        parser.error("--threshold-mb must be greater than zero")
    threshold_bytes = int(args.threshold_mb * MIB)

    if args.check_code_copies:
        violations, errors, scanned = scan_code_copies(PROJECT_ROOT)
        payload = {
            "files_scanned": scanned,
            "violations": violations,
            "parse_errors": errors,
        }
        if args.format == "json":
            print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        else:
            print(f"files_scanned: {scanned}")
            print(f"violations: {len(violations)}")
            for item in violations:
                print(f"- {item['path']}:{item['line']} {item['copy_function']} {item['database']}")
            for error in errors:
                print(f"parse_error: {error}")
        return 1 if violations or errors else 0

    try:
        project_root, main_root = discover_project_roots()
        scratch_root = args.scratch_root or main_root / ".task-data" / "_scratch"
        database = main_root / "data" / "databases" / "replay-backfill.sqlite3"
        print(
            f"msa_scratch_audit: scanning _scratch with a "
            f"{DEFAULT_AUDIT_BUDGET_SECONDS:.0f}s total budget; "
            f"each directory has a {DEFAULT_DIRECTORY_BUDGET_SECONDS:.0f}s budget",
            file=sys.stderr,
            flush=True,
        )
        report = inspect_scratch(
            scratch_root,
            database,
            threshold_bytes,
            project_root=project_root,
            process_probe=probe_active_processes,
            progress=lambda message: print(
                f"msa_scratch_audit: {message}", file=sys.stderr, flush=True
            ),
        )
        if args.write_list is not None:
            _write_candidate_list(args.write_list, report["cleanup_candidates"])
            report["write_list_path"] = str(args.write_list)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, separators=(",", ":")))
    else:
        print(_format_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
