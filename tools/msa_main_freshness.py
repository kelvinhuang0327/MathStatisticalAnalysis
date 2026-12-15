"""Reject official write commands from an outdated checkout."""

from __future__ import annotations

import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

MAIN_CHECKOUT = "/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis"
MAIN_PYTHON = f"{MAIN_CHECKOUT}/.venv/bin/python"
MAIN_CHECKOUT_COMMAND = f"cd {MAIN_CHECKOUT} && {MAIN_PYTHON} tools/msa_update_main.py"
ORIGIN_MAIN = "refs/remotes/origin/main"


def _git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )


def _primary_worktree(repo_path: Path) -> tuple[Path, Path]:
    top_result = _git(["rev-parse", "--show-toplevel"], repo_path)
    if top_result.returncode != 0:
        raise ValueError(top_result.stderr.strip() or "not inside a Git worktree")
    top = Path(top_result.stdout.strip()).resolve()

    common_result = _git(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"], repo_path
    )
    if common_result.returncode != 0:
        raise ValueError(common_result.stderr.strip() or "cannot find the Git common dir")
    common_dir = Path(common_result.stdout.strip()).resolve()

    worktrees = subprocess.run(
        ["git", f"--git-dir={common_dir}", "worktree", "list", "--porcelain"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if worktrees.returncode == 0:
        for line in worktrees.stdout.splitlines():
            if line.startswith("worktree "):
                return top, Path(line.removeprefix("worktree ")).resolve()
    if common_dir.name == ".git":
        return top, common_dir.parent.resolve()
    raise ValueError("cannot identify the primary checkout from the Git common dir")


def _is_write_action(tool_name: str, args: Sequence[str]) -> bool:
    if tool_name == "msa_merge":
        return not ("--install-lineage-schema" in args and "--check" in args)
    if tool_name in {"msa_delete", "msa_backup_retention"}:
        return "--execute" in args
    # Every valid promotion run can append a holdout check to the ledger.
    return tool_name == "msa_promote"


def _source_check_command(args: Sequence[str]) -> str | None:
    """Build a read-only source preflight command only for known arguments."""
    source: str | None = None
    allow_identical_overlap = False
    index = 0
    while index < len(args):
        argument = args[index]
        if argument == "--source":
            if source is not None or index + 1 >= len(args):
                return None
            source = args[index + 1]
            index += 2
            continue
        if argument.startswith("--source="):
            if source is not None:
                return None
            source = argument.partition("=")[2]
            index += 1
            continue
        if argument == "--allow-identical-overlap":
            if allow_identical_overlap:
                return None
            allow_identical_overlap = True
            index += 1
            continue
        if argument == "--check":
            index += 1
            continue
        return None

    if source is None or not source or any(not character.isprintable() for character in source):
        return None
    source_path = Path(source)
    if not source_path.is_absolute() or ".." in source_path.parts:
        return None

    command = [
        MAIN_PYTHON,
        "tools/msa_merge.py",
        f"--source={source}",
        "--check",
    ]
    if allow_identical_overlap:
        command.append("--allow-identical-overlap")
    return f"{shlex.join(['cd', MAIN_CHECKOUT])} && {shlex.join(command)}"


def _ref_timestamp(repo_path: Path) -> str:
    reflog = _git(["reflog", "show", "-1", "--format=%gI", ORIGIN_MAIN], repo_path)
    if reflog.returncode == 0 and reflog.stdout.strip():
        return f"{reflog.stdout.strip()} (ref reflog)"
    commit = _git(["show", "-s", "--format=%cI", ORIGIN_MAIN], repo_path)
    if commit.returncode == 0 and commit.stdout.strip():
        return f"{commit.stdout.strip()} (origin/main commit)"
    return "unavailable"


def check_main_freshness(
    tool_name: str,
    args: Sequence[str] | None = None,
    *,
    repo_path: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Return 2 only when an outdated primary checkout attempts a write."""
    output = stdout or sys.stdout
    errors = stderr or sys.stderr
    action_args = list(args if args is not None else sys.argv[1:])
    writes = _is_write_action(tool_name, action_args)
    checkout = (repo_path or Path(__file__).resolve().parent.parent).resolve()

    try:
        current_worktree, primary_worktree = _primary_worktree(checkout)
    except (OSError, ValueError) as exc:
        print(f"msa freshness warning: cannot identify checkout: {exc}", file=errors)
        return 2 if writes else 0

    fetched = _git(["fetch", "origin"], current_worktree)
    if fetched.returncode != 0:
        print(
            "msa freshness warning: git fetch origin failed; using local "
            f"{ORIGIN_MAIN} (time: {_ref_timestamp(current_worktree)}). "
            f"{fetched.stderr.strip() or 'no error details'}",
            file=errors,
        )

    remote = _git(["rev-parse", "--verify", ORIGIN_MAIN], current_worktree)
    if remote.returncode != 0:
        print(
            f"msa freshness warning: {ORIGIN_MAIN} is unavailable; freshness is unknown.",
            file=errors,
        )
        return 2 if writes else 0
    remote_head = remote.stdout.strip()
    head_result = _git(["rev-parse", "HEAD"], current_worktree)
    if head_result.returncode != 0:
        print("msa freshness warning: cannot read checkout HEAD.", file=errors)
        return 2 if writes else 0
    head = head_result.stdout.strip()

    incorporated = _git(
        ["merge-base", "--is-ancestor", remote_head, head], current_worktree
    )
    if incorporated.returncode == 0:
        return 0

    behind_result = _git(
        ["rev-list", "--count", f"HEAD..{ORIGIN_MAIN}"], current_worktree
    )
    ahead_result = _git(
        ["rev-list", "--count", f"{ORIGIN_MAIN}..HEAD"], current_worktree
    )
    behind = behind_result.stdout.strip() if behind_result.returncode == 0 else "unknown"
    ahead = ahead_result.stdout.strip() if ahead_result.returncode == 0 else "unknown"

    if current_worktree != primary_worktree:
        print(
            "msa freshness warning: this worktree does not contain origin/main "
            f"(origin/main ahead by {behind} commit(s); local ahead by {ahead}).",
            file=errors,
        )
        return 0

    message = (
        "msa freshness warning: the main checkout does not contain origin/main "
        f"(origin/main ahead by {behind} commit(s); local ahead by {ahead}). "
        f"Run: {MAIN_CHECKOUT_COMMAND}"
    )
    if writes and tool_name == "msa_merge":
        source_check = _source_check_command(action_args)
        if source_check is not None:
            message += (
                "\nAfter the update completes, rerun the read-only source preflight with: "
                f"{source_check}"
            )
    print(message, file=errors if writes else output)
    if writes:
        print("refusing write because the main checkout is outdated", file=errors)
        return 2
    return 0
