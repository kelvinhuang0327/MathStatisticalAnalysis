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
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_THRESHOLD_MB = 500
MIB = 1024 * 1024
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
    )
    common_dir = Path(common_result.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = project_root / common_dir
    return project_root, common_dir.resolve().parent


def _git_output(project_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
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
    )


def collect_worktrees(project_root: Path) -> tuple[list[WorktreeState], bool]:
    """Find scratch-owning worktrees and whether each HEAD is in origin/main."""
    listing = _git_output(project_root, "worktree", "list", "--porcelain")
    if listing.returncode != 0:
        return [], False
    main_result = _git_output(project_root, "rev-parse", "--verify", "origin/main^{commit}")
    main_head = main_result.stdout.strip() if main_result.returncode == 0 else ""
    worktrees: list[WorktreeState] = []
    for block in listing.stdout.strip().split("\n\n"):
        values: dict[str, str] = {}
        for line in block.splitlines():
            key, separator, value = line.partition(" ")
            if separator:
                values[key] = value
        raw_path = values.get("worktree")
        head = values.get("HEAD")
        if raw_path is None or head is None:
            continue
        merged: bool | None = None
        if main_head:
            ancestor = _git_output(
                project_root,
                "merge-base",
                "--is-ancestor",
                head,
                main_head,
            )
            if ancestor.returncode in (0, 1):
                merged = ancestor.returncode == 0
        worktree_path = Path(raw_path).resolve()
        status = _git_output(worktree_path, "status", "--porcelain", "--untracked-files=normal")
        clean = status.returncode == 0 and not status.stdout.strip()
        if status.returncode != 0:
            clean = None
        worktrees.append(WorktreeState(worktree_path, head, merged, clean))
    return worktrees, bool(main_head)


def probe_active_processes(directory: Path) -> tuple[list[int] | None, str]:
    """Use lsof read-only; ``None`` means process ownership could not be checked."""
    lsof = shutil.which("lsof")
    if lsof is None:
        return None, "lsof_unavailable"
    try:
        result = subprocess.run(
            [lsof, "-nP", "-t", "+D", str(directory)],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return None, "lsof_timeout"
    except OSError:
        return None, "lsof_error"
    if result.returncode not in (0, 1):
        return None, "lsof_error"
    if result.returncode == 1 and result.stderr.strip():
        return None, "lsof_error"
    pids = sorted({int(line) for line in result.stdout.splitlines() if line.strip().isdigit()})
    return pids, "checked"


def _regular_files(root: Path) -> tuple[list[tuple[Path, int]], list[str]]:
    """List regular files recursively without following symlinks."""
    files: list[tuple[Path, int]] = []
    errors: list[str] = []
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            size = entry.stat(follow_symlinks=False).st_size
                            files.append((Path(entry.path), size))
                    except OSError as exc:
                        errors.append(f"{entry.path}: {type(exc).__name__}")
        except OSError as exc:
            errors.append(f"{directory}: {type(exc).__name__}")
    return files, errors


def _worktree_for(
    directory: Path, worktrees: list[WorktreeState]
) -> WorktreeState | None:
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
) -> dict[str, Any]:
    """Return a JSON-compatible report without writing to any inspected path."""
    scratch_root = scratch_root.resolve()
    if worktrees is None:
        if project_root is None:
            worktrees = []
            worktree_inventory_known = False
        else:
            worktrees, worktree_inventory_known = collect_worktrees(project_root)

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
    try:
        with os.scandir(scratch_root) as entries:
            top_entries = list(entries)
    except OSError as exc:
        raise OSError(f"cannot scan scratch root: {scratch_root}") from exc

    for entry in top_entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                directory = Path(entry.path).resolve()
                files, errors = _regular_files(directory)
                scan_errors.extend(errors)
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
                if total_bytes <= threshold_bytes:
                    continue
                active_pids, process_status = process_probe(directory)
                tree = _worktree_for(directory, worktrees)
                if tree is None:
                    worktree_status = "unassociated"
                    unmerged_worktree = False
                elif tree.merged_into_main is None or tree.working_tree_clean is None:
                    worktree_status = "unknown"
                    unmerged_worktree = True
                elif not tree.merged_into_main:
                    worktree_status = "unmerged"
                    unmerged_worktree = True
                elif not tree.working_tree_clean:
                    worktree_status = "dirty"
                    unmerged_worktree = True
                else:
                    worktree_status = "merged"
                    unmerged_worktree = False
                scan_complete = not any(
                    error == f"{directory}" or error.startswith(f"{directory}/")
                    for error in errors
                )
                candidate = (
                    scan_complete
                    and active_pids == []
                    and process_status == "checked"
                    and worktree_inventory_known
                    and not unmerged_worktree
                )
                oversized_directories.append(
                    {
                        "path": str(directory),
                        "name": directory.name,
                        "total_bytes": total_bytes,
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
                        "active_pids": active_pids,
                        "process_check": process_status,
                        "worktree_status": worktree_status,
                        "cleanup_candidate": candidate,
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
        except OSError as exc:
            scan_errors.append(f"{entry.path}: {type(exc).__name__}")

    oversized_files.sort(key=lambda item: (-item["size_bytes"], item["path"]))
    oversized_directories.sort(key=lambda item: (-item["total_bytes"], item["path"]))
    candidates = [
        item["path"] for item in oversized_directories if item["cleanup_candidate"]
    ]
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
        "worktree_inventory_known": worktree_inventory_known,
        "scan_errors": scan_errors,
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
                if alias.name in {"copy", "copy2"}:
                    function_aliases[alias.asname or alias.name] = alias.name
    return shutil_aliases, function_aliases


def _copy_kind(
    function: ast.expr, shutil_aliases: set[str], function_aliases: dict[str, str]
) -> str | None:
    if isinstance(function, ast.Name):
        return function_aliases.get(function.id)
    if (
        isinstance(function, ast.Attribute)
        and function.attr in {"copy", "copy2"}
        and isinstance(function.value, ast.Name)
        and function.value.id in shutil_aliases
    ):
        return function.attr
    return None


def _formal_database_literals(node: ast.AST) -> set[str]:
    found: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            filename = PurePosixPath(child.value.replace("\\", "/")).name
            if filename in FORMAL_DATABASE_NAMES:
                found.add(filename)
    return found


def scan_code_copies(project_root: Path) -> tuple[list[dict[str, Any]], list[str], int]:
    """AST-scan tools/ and src/lottolab/ for copies naming a formal DB file."""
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
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                kind = _copy_kind(node.func, shutil_aliases, function_aliases)
                if kind is None:
                    continue
                literals = _formal_database_literals(node)
                for database_name in sorted(literals):
                    violations.append(
                        {
                            "path": relative,
                            "line": node.lineno,
                            "copy_function": f"shutil.{kind}",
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
    ]
    details = report["oversized_subdirectories"]
    shown = details[:14]
    lines.extend(
        f"- {item['path']} bytes={item['total_bytes']} max={item['maximum_file']} "
        f"sqlite={item['suspected_sqlite']} process={item['process_check']} "
        f"worktree={item['worktree_status']} candidate={item['cleanup_candidate']}"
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
        report = inspect_scratch(
            scratch_root,
            database,
            threshold_bytes,
            project_root=project_root,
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
