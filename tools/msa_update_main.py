#!/usr/bin/env python3
"""Fast-forward the primary checkout to origin/main after safety checks."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO


def _run(args: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)


def _git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return _run(["git", *args], cwd=cwd)


def find_main_checkout(script_path: Path | None = None) -> Path:
    """Find the primary worktree by following this checkout's common Git dir."""
    script = (script_path or Path(__file__)).resolve()
    repo_hint = script.parent.parent if script.is_file() else script
    common = _git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=repo_hint)
    if common.returncode != 0:
        raise ValueError(common.stderr.strip() or "cannot find the Git common dir")
    common_dir = Path(common.stdout.strip()).resolve()
    listing = _run(
        ["git", f"--git-dir={common_dir}", "worktree", "list", "--porcelain"],
        cwd=repo_hint,
    )
    if listing.returncode == 0:
        for line in listing.stdout.splitlines():
            if line.startswith("worktree "):
                return Path(line.removeprefix("worktree ")).resolve()
    if common_dir.name == ".git":
        return common_dir.parent.resolve()
    raise ValueError("cannot identify the primary checkout from the Git common dir")


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _cwd_for_pid(pid: int) -> Path | None:
    result = _run(["lsof", "-a", "-d", "cwd", "-p", str(pid), "-Fn"], cwd=Path.cwd())
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("n"):
            return Path(line[1:])
    return None


def _process_kind(comm: str, command_line: str) -> str | None:
    executable_names = [Path(comm).name.lower()]
    command_executable = command_line.split(maxsplit=1)
    if command_executable:
        executable_names.append(Path(command_executable[0]).name.lower())
    if any(
        re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable) for executable in executable_names
    ):
        return "python"
    names = {Path(token).name.lower() for token in command_line.split()[:3]}
    if "pytest" in names or any(name.startswith("pytest-") for name in names):
        return "pytest"
    if "uvicorn" in names or any(name.startswith("uvicorn-") for name in names):
        return "uvicorn"
    return None


def _parse_ps_column(output: str) -> dict[int, str]:
    values: dict[int, str] = {}
    for line in output.splitlines():
        fields = line.strip().split(maxsplit=1)
        if not fields:
            continue
        try:
            pid = int(fields[0])
        except ValueError:
            continue
        values[pid] = fields[1] if len(fields) == 2 else ""
    return values


def list_relevant_processes(main_checkout: Path) -> list[str]:
    """List Python, pytest, and uvicorn processes touching the primary checkout."""
    process_names = _run(["ps", "-axo", "pid=,comm="], cwd=main_checkout)
    if process_names.returncode != 0:
        raise OSError(process_names.stderr.strip() or "cannot inspect running processes")
    command_lines = _run(["ps", "-axo", "pid=,args="], cwd=main_checkout)
    if command_lines.returncode != 0:
        raise OSError(command_lines.stderr.strip() or "cannot inspect running processes")
    names_by_pid = _parse_ps_column(process_names.stdout)
    commands_by_pid = _parse_ps_column(command_lines.stdout)
    found: list[str] = []
    for pid, command_line in commands_by_pid.items():
        if pid == os.getpid():
            continue
        comm = names_by_pid.get(pid, "")
        kind = _process_kind(comm, command_line)
        if kind is None:
            continue
        cwd = _cwd_for_pid(pid)
        if cwd is not None and _is_inside(cwd, main_checkout):
            found.append(f"pid={pid} type={kind} cwd={cwd} command={command_line}")
        elif str(main_checkout) in command_line:
            found.append(f"pid={pid} type={kind} cwd={cwd or 'unknown'} command={command_line}")
    return found


def _git_output(args: Sequence[str], main_checkout: Path) -> str:
    result = _git(args, main_checkout)
    if result.returncode != 0:
        raise ValueError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def _clean_checkout(main_checkout: Path) -> bool:
    status = _git(
        [
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "status",
            "--porcelain",
            "--untracked-files=all",
            "-z",
        ],
        main_checkout,
    )
    if status.returncode != 0:
        print(
            f"refusing fast-forward: cannot inspect main checkout: {status.stderr.strip()}",
            file=sys.stderr,
        )
        return False
    entries = _parse_porcelain_status(status.stdout)
    if entries:
        print(
            "refusing fast-forward: main checkout has modified or untracked files; "
            "no changes were made",
            file=sys.stderr,
        )
        all_found = True
        sources: list[tuple[str, str] | None] = []
        for state, relative in entries:
            source = _committed_content_source(main_checkout, relative)
            sources.append(source)
            if source is None:
                all_found = False
                content = "內容只在這裡 (沒有 ref 可還原)"
            else:
                commit, branch = source
                content = f"內容已在提交 {commit[:12]} (分支 {branch})"
            print(f"  {relative}: 狀態 {state}; {content}", file=sys.stderr)
        if all_found:
            print("Safe restore commands (content matches a reachable commit):", file=sys.stderr)
            for (_state, relative), source in zip(entries, sources, strict=True):
                assert source is not None
                commit, _branch = source
                print(
                    f"  git restore --source={commit[:12]} -- {shlex.quote(relative)}",
                    file=sys.stderr,
                )
        else:
            print(
                "No restore or deletion commands printed because at least one file has "
                "content only here.",
                file=sys.stderr,
            )
        return False
    return True


def _parse_porcelain_status(output: str) -> list[tuple[str, str]]:
    """Parse NUL-delimited porcelain status, including paths with whitespace."""
    entries: list[tuple[str, str]] = []
    fields = output.split("\0")
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if not field:
            continue
        if len(field) < 4:
            continue
        state, path = field[:2], field[3:]
        entries.append((state, path))
        if "R" in state or "C" in state:
            index += 1
    return entries


def _committed_content_source(main_checkout: Path, relative: str) -> tuple[str, str] | None:
    path = main_checkout / relative
    if path.is_file():
        hashed = _git(["hash-object", "--no-filters", "--", relative], main_checkout)
        blob = hashed.stdout.strip() if hashed.returncode == 0 else ""
    else:
        indexed = _git(["rev-parse", f"HEAD:{relative}"], main_checkout)
        blob = indexed.stdout.strip() if indexed.returncode == 0 else ""
    if not blob:
        return None
    commits = _git(["log", "--all", "--format=%H", "--", relative], main_checkout)
    if commits.returncode != 0:
        return None
    for commit in commits.stdout.splitlines():
        committed_blob = _git(["rev-parse", "--verify", f"{commit}:{relative}"], main_checkout)
        if committed_blob.returncode != 0 or committed_blob.stdout.strip() != blob:
            continue
        branches = _git(
            ["branch", "-a", "--contains", commit, "--format=%(refname:short)"], main_checkout
        )
        branch = next(
            (line.strip() for line in branches.stdout.splitlines() if line.strip()),
            "<reachable ref>",
        )
        return commit, branch
    return None


def _can_fast_forward(main_checkout: Path) -> bool:
    try:
        head = _git_output(["rev-parse", "HEAD"], main_checkout)
        remote = _git_output(["rev-parse", "--verify", "refs/remotes/origin/main"], main_checkout)
    except ValueError as exc:
        print(f"refusing fast-forward: {exc}; no changes were made", file=sys.stderr)
        return False
    result = _git(["merge-base", "--is-ancestor", head, remote], main_checkout)
    if result.returncode == 0:
        return True
    print(
        "refusing fast-forward: main checkout HEAD is not an ancestor of origin/main; "
        "no changes were made",
        file=sys.stderr,
    )
    return False


def _pending_update(main_checkout: Path) -> tuple[int, list[str]] | None:
    commit_count = int(
        _git_output(["rev-list", "--count", "HEAD..refs/remotes/origin/main"], main_checkout)
    )
    if commit_count == 0:
        return None
    changed_files = _git_output(
        ["diff", "--name-only", "HEAD", "refs/remotes/origin/main"], main_checkout
    ).splitlines()
    return commit_count, changed_files


def _print_pending_update(pending_update: tuple[int, list[str]], stdout: TextIO) -> None:
    commit_count, changed_files = pending_update
    category_files: dict[str, list[str]] = {
        "src/": [],
        "tools/": [],
        "tests/": [],
        "docs/": [],
        "其他": [],
    }
    for filename in changed_files:
        category = next(
            (name for name in ("src/", "tools/", "tests/", "docs/") if filename.startswith(name)),
            "其他",
        )
        category_files[category].append(filename)

    print(
        f"Pending origin/main updates: commits={commit_count} changed_files={len(changed_files)}",
        file=stdout,
    )
    print("Changed files by top-level directory:", file=stdout)
    for category, filenames in category_files.items():
        print(f"  {category}: {len(filenames)}", file=stdout)

    for category in ("src/", "其他"):
        filenames = category_files[category]
        if not filenames:
            continue
        print(f"  {category} files (up to 20):", file=stdout)
        for filename in filenames[:20]:
            print(f"    {filename}", file=stdout)
        if len(filenames) > 20:
            print(f"    ... and {len(filenames) - 20} more", file=stdout)

    src_count = len(category_files["src/"])
    if src_count:
        print(
            f"src/ 有 {src_count} 個檔案改動：背景程序之後若載入新模組，"  # noqa: RUF001
            "可能混用新舊程式碼",
            file=stdout,
        )
    else:
        print(
            "src/ 未改動：列出的程序不會載入新的 lottolab 程式碼",  # noqa: RUF001
            file=stdout,
        )


def _parse_worktrees(output: str) -> list[dict[str, str | bool]]:
    worktrees: list[dict[str, str | bool]] = []
    current: dict[str, str | bool] = {}
    for line in output.splitlines():
        if not line:
            if current:
                worktrees.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "locked":
            current["locked"] = True
        elif key == "prunable":
            current["prunable"] = True
        elif key in {"worktree", "HEAD"}:
            current[key] = value
    if current:
        worktrees.append(current)
    return worktrees


def _protected_worktree_paths(main_checkout: Path) -> list[tuple[Path, bool]]:
    protected_file = main_checkout / "tools" / "protected_paths.txt"
    lines = protected_file.read_text(encoding="utf-8").splitlines()
    scratch_root = (main_checkout / ".task-data" / "_scratch").resolve()
    paths: list[tuple[Path, bool]] = []
    for raw_line in lines:
        value = raw_line.strip()
        if not value or value.startswith("#"):
            continue
        path = Path(value)
        if path.is_absolute():
            container = path.name in {".task-data", ".worktrees"} or path.resolve() == scratch_root
            paths.append((path, container))
    return paths


def _recent_merge_second_parents(main_checkout: Path) -> tuple[set[str], set[str]]:
    main_ref = "refs/remotes/origin/main"
    cutoff = int((datetime.now(UTC) - timedelta(days=30)).timestamp())
    merges = _git_output(
        ["log", "--merges", f"--since=@{cutoff}", "--format=%ct %H %P", main_ref],
        main_checkout,
    )
    second_parents: set[str] = set()
    for line in merges.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        try:
            commit_time = int(fields[0])
        except ValueError:
            continue
        if commit_time >= cutoff:
            second_parents.add(fields[3])

    first_parent_output = _git_output(["rev-list", "--first-parent", main_ref], main_checkout)
    first_parent_chain = set(first_parent_output.splitlines())
    return second_parents, first_parent_chain


def _clean_worktree_status(path: Path, main_checkout: Path) -> bool:
    result = _git(
        [
            "-c",
            "core.fsmonitor=false",
            "--no-optional-locks",
            "-C",
            str(path),
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=normal",
        ],
        main_checkout,
    )
    if result.returncode != 0:
        raise ValueError(f"cannot inspect worktree status for {path}: {result.stderr.strip()}")
    return not result.stdout


def _load_msa_delete_module():
    if __package__:
        from . import msa_delete
    else:
        tools_dir = Path(__file__).resolve().parent
        if not (tools_dir / "msa_delete.py").is_file():
            raise ImportError(f"cannot find {tools_dir / 'msa_delete.py'}")
        sys.path.insert(0, str(tools_dir.parent))
        from tools import msa_delete
    return msa_delete


def _merged_clean_worktrees(main_checkout: Path) -> list[Path]:
    msa_delete = _load_msa_delete_module()
    listing = _git_output(["worktree", "list", "--porcelain"], main_checkout)
    second_parents, first_parent_chain = _recent_merge_second_parents(main_checkout)
    protected = msa_delete.ProtectionSnapshot(
        paths=[
            msa_delete.ProtectedPath(path, "tools/protected_paths.txt", container)
            for path, container in _protected_worktree_paths(main_checkout)
        ]
    )
    prepared_protections = msa_delete.prepare_protected_paths(protected)
    primary = main_checkout.resolve()
    candidates: list[Path] = []
    for record in _parse_worktrees(listing):
        raw_path = record.get("worktree")
        head = record.get("HEAD")
        if not isinstance(raw_path, str) or not isinstance(head, str):
            continue
        path = Path(raw_path).resolve()
        if path == primary:
            continue
        if record.get("locked") or record.get("prunable"):
            continue
        if head not in second_parents or head in first_parent_chain:
            continue
        if msa_delete.protected_overlap(path, protected, prepared_protections) is not None:
            continue
        if _clean_worktree_status(path, main_checkout):
            candidates.append(path)
    return sorted(candidates, key=str)


def _worktree_du_bytes(path: Path) -> int | None:
    try:
        result = subprocess.run(
            ["du", "-sk", str(path)],
            cwd=path.parent,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.split(maxsplit=1)[0]) * 1024
    except (IndexError, ValueError):
        return None


def _candidate_du_total(candidates: list[Path]) -> tuple[int, int]:
    if not candidates:
        return 0, 0
    with ThreadPoolExecutor(max_workers=min(64, len(candidates))) as executor:
        sizes = list(executor.map(_worktree_du_bytes, candidates))
    known = [size for size in sizes if size is not None]
    return sum(known), len(sizes) - len(known)


def _write_reclaim_list(main_checkout: Path, candidates: list[Path]) -> Path:
    reclaim_root = main_checkout / ".task-data" / "_scratch" / "post-merge-reclaim"
    reclaim_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    output_dir = reclaim_root / timestamp
    output_dir.mkdir(exist_ok=False)
    listing = output_dir / "worktrees-delete.txt"
    listing.write_text("".join(f"{path}\n" for path in candidates), encoding="utf-8")
    return listing


def _print_reclaim_hint(main_checkout: Path, stdout: TextIO) -> None:
    candidates = _merged_clean_worktrees(main_checkout)
    if not candidates:
        print("Reclaim hint: candidates=0; no clean merged worktrees are eligible.", file=stdout)
        return

    total_bytes, unknown_count = _candidate_du_total(candidates)
    listing = _write_reclaim_list(main_checkout, candidates)
    root = main_checkout.resolve()
    command = " ".join(
        [
            shlex.quote(str(root / ".venv/bin/python")),
            "-B",
            shlex.quote(str(root / "tools/msa_delete.py")),
            "--execute",
            "--from-list",
            shlex.quote(str(listing.resolve())),
        ]
    )
    print(
        f"Reclaim hint: candidates={len(candidates)} du_total_bytes={total_bytes} "
        f"du_unknown={unknown_count}",
        file=stdout,
    )
    print(f"List: {listing.resolve()}", file=stdout)
    print(f"Owner command: {command}", file=stdout)
    print(
        "msa_delete 會在 y 前重新預覽，被擋的項目會自動略過；執行期間不要合併 PR；"  # noqa: RUF001
        "y 要在同一分頁輸入。",
        file=stdout,
    )


def _safe_print_reclaim_hint(main_checkout: Path, stdout: TextIO) -> None:
    try:
        _print_reclaim_hint(main_checkout, stdout)
    except Exception as exc:
        print(f"WARN: reclaim hint failed: {exc}", file=sys.stderr)


def _hint_only(main_checkout: Path | None, stdout: TextIO) -> int:
    if main_checkout is None:
        try:
            main_checkout = find_main_checkout()
        except Exception as exc:
            print(f"WARN: reclaim hint failed: {exc}", file=sys.stderr)
            return 0
    _safe_print_reclaim_hint(main_checkout, stdout)
    return 0


def _confirm_idle_processes(main_checkout: Path, stdin: TextIO, stdout: TextIO) -> bool:
    processes = list_relevant_processes(main_checkout)
    if not processes:
        return True
    print("Processes using the main checkout:", file=stdout)
    for process in processes:
        print(f"  {process}", file=stdout)
    try:
        pending_update = _pending_update(main_checkout)
    except ValueError as exc:
        print(
            f"refusing fast-forward: cannot inspect pending update files: {exc}; "
            "no changes were made",
            file=sys.stderr,
        )
        return False
    if pending_update is not None:
        _print_pending_update(pending_update, stdout)
    if not stdin.isatty() or not stdout.isatty():
        print(
            "refusing fast-forward: an interactive terminal is required to continue",
            file=sys.stderr,
        )
        return False
    print("Continue with fast-forward? [y/N] ", end="", file=stdout, flush=True)
    return stdin.readline().strip() == "y"


def main(
    argv: Sequence[str] | None = None,
    *,
    script_path: Path | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    input_stream = stdin or sys.stdin
    output_stream = stdout or sys.stdout
    arguments = list(argv or ())
    usage = "usage: msa_update_main.py [-h | --help] [--no-reclaim-hint | --reclaim-hint-only]"
    no_reclaim_hint = "--no-reclaim-hint" in arguments
    reclaim_hint_only = "--reclaim-hint-only" in arguments
    if arguments:
        if len(arguments) == 1 and arguments[0] in {"-h", "--help"}:
            print(usage, file=output_stream)
            return 0
        unknown = [
            argument
            for argument in arguments
            if argument not in {"--no-reclaim-hint", "--reclaim-hint-only"}
        ]
        if (
            unknown
            or len(arguments) != len(set(arguments))
            or (no_reclaim_hint and reclaim_hint_only)
        ):
            message = (
                f"error: unrecognized arguments: {' '.join(unknown)}"
                if unknown
                else "error: reclaim hint options cannot be combined or repeated"
            )
            print(message, file=sys.stderr)
            print(usage, file=sys.stderr)
            return 2

    if reclaim_hint_only:
        try:
            main_checkout = find_main_checkout(script_path)
        except Exception as exc:
            print(f"WARN: reclaim hint failed: {exc}", file=sys.stderr)
            return 0
        return _hint_only(main_checkout, output_stream)

    try:
        main_checkout = find_main_checkout(script_path)
    except (OSError, ValueError) as exc:
        print(f"refusing fast-forward: cannot find main checkout: {exc}", file=sys.stderr)
        return 1

    if not _clean_checkout(main_checkout):
        return 1
    if not _can_fast_forward(main_checkout):
        return 1
    try:
        remote_before_fetch = _git_output(
            ["rev-parse", "--verify", "refs/remotes/origin/main"], main_checkout
        )
    except ValueError as exc:
        print(f"refusing fast-forward: {exc}; no changes were made", file=sys.stderr)
        return 1
    if not _confirm_idle_processes(main_checkout, input_stream, output_stream):
        return 1

    before = _git_output(["rev-parse", "HEAD"], main_checkout)
    fetched = _git(["fetch", "origin"], main_checkout)
    if fetched.returncode != 0:
        print(
            f"refusing fast-forward: git fetch origin failed: {fetched.stderr.strip()}",
            file=sys.stderr,
        )
        return 1
    if not _clean_checkout(main_checkout) or not _can_fast_forward(main_checkout):
        return 1
    try:
        remote_after_fetch = _git_output(
            ["rev-parse", "--verify", "refs/remotes/origin/main"], main_checkout
        )
    except ValueError as exc:
        print(f"refusing fast-forward: {exc}; no changes were made", file=sys.stderr)
        return 1
    if remote_after_fetch != remote_before_fetch:
        if not _confirm_idle_processes(main_checkout, input_stream, output_stream):
            return 1
        if not _clean_checkout(main_checkout) or not _can_fast_forward(main_checkout):
            return 1

    merged = _git(["merge", "--ff-only", "origin/main"], main_checkout)
    if merged.returncode != 0:
        print(
            f"fast-forward failed: {merged.stderr.strip() or merged.stdout.strip()}",
            file=sys.stderr,
        )
        return 1
    after = _git_output(["rev-parse", "HEAD"], main_checkout)
    changed = _git(["diff", "--name-only", before, after], main_checkout)
    if changed.returncode != 0:
        print(
            f"fast-forward completed, but changed-file count failed: {changed.stderr.strip()}",
            file=sys.stderr,
        )
        return 1
    changed_count = len([line for line in changed.stdout.splitlines() if line])
    print(
        f"Fast-forward complete: before={before} after={after} changed_files={changed_count}",
        file=output_stream,
    )
    if not no_reclaim_hint:
        _safe_print_reclaim_hint(main_checkout, output_stream)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
