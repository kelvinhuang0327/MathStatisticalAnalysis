#!/usr/bin/env python3
"""Fast-forward the primary checkout to origin/main after safety checks."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Sequence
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
    common = _git(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=repo_hint
    )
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
        re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable)
        for executable in executable_names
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
        ],
        main_checkout,
    )
    if status.returncode != 0:
        print(
            f"refusing fast-forward: cannot inspect main checkout: {status.stderr.strip()}",
            file=sys.stderr,
        )
        return False
    if status.stdout:
        print(
            "refusing fast-forward: main checkout has modified or untracked files; "
            "no changes were made",
            file=sys.stderr,
        )
        return False
    return True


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
        _git_output(
            ["rev-list", "--count", "HEAD..refs/remotes/origin/main"], main_checkout
        )
    )
    if commit_count == 0:
        return None
    changed_files = _git_output(
        ["diff", "--name-only", "HEAD", "refs/remotes/origin/main"], main_checkout
    ).splitlines()
    return commit_count, changed_files


def _print_pending_update(
    pending_update: tuple[int, list[str]], stdout: TextIO
) -> None:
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
        f"Pending origin/main updates: commits={commit_count} "
        f"changed_files={len(changed_files)}",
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


def _confirm_idle_processes(
    main_checkout: Path, stdin: TextIO, stdout: TextIO
) -> bool:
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
    usage = "usage: msa_update_main.py [-h | --help]"
    if arguments:
        if len(arguments) == 1 and arguments[0] in {"-h", "--help"}:
            print(usage, file=output_stream)
            return 0
        print(
            f"error: unrecognized arguments: {' '.join(arguments)}",
            file=sys.stderr,
        )
        print(usage, file=sys.stderr)
        return 2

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
        f"Fast-forward complete: before={before} after={after} "
        f"changed_files={changed_count}",
        file=output_stream,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
