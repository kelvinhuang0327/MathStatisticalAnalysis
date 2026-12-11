#!/usr/bin/env python3
"""List registered worktrees whose contents have landed in origin/main.

The command fetches ``origin main`` first. It prints one absolute worktree
path per line; use ``--summary`` for condition counts on stderr.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import cast

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]
_COMMAND_TIMEOUT_SECONDS = 120
_MAX_CONCURRENT_GH_REQUESTS = 8
_ORIGIN_MAIN = "origin/main"


@dataclass(frozen=True)
class Worktree:
    path: Path
    head: str
    branch: str | None
    locked: bool = False
    bare: bool = False


@dataclass(frozen=True)
class Candidate:
    path: Path
    condition: str


@dataclass(frozen=True)
class CandidateReport:
    candidates: tuple[Candidate, ...]

    @property
    def condition_a_count(self) -> int:
        return sum(candidate.condition == "a" for candidate in self.candidates)

    @property
    def condition_b_count(self) -> int:
        return sum(candidate.condition == "b" for candidate in self.candidates)


def _default_command_runner(
    argv: list[str], *, cwd: Path, timeout: int
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )


def _run(
    runner: CommandRunner,
    argv: list[str],
    *,
    cwd: Path,
    acceptable_returncodes: frozenset[int] = frozenset({0}),
) -> subprocess.CompletedProcess[str]:
    completed = runner(argv, cwd=cwd, timeout=_COMMAND_TIMEOUT_SECONDS)
    if completed.returncode not in acceptable_returncodes:
        detail = completed.stderr.strip() or completed.stdout.strip()
        command = " ".join(argv)
        raise RuntimeError(f"command failed ({completed.returncode}): {command}: {detail}")
    return completed


def parse_worktree_list(output: str) -> list[Worktree]:
    """Parse ``git worktree list --porcelain`` output."""
    worktrees: list[Worktree] = []
    fields: dict[str, str | bool] = {}

    def append_current() -> None:
        if not fields:
            return
        raw_path = fields.get("path")
        head = fields.get("head")
        if not isinstance(raw_path, str) or not isinstance(head, str):
            raise ValueError("git worktree output is missing a path or HEAD")
        path = Path(raw_path)
        if not path.is_absolute():
            raise ValueError(f"git worktree path is not absolute: {raw_path}")
        raw_branch = fields.get("branch")
        branch: str | None = raw_branch if isinstance(raw_branch, str) else None
        worktrees.append(
            Worktree(
                path=path,
                head=head,
                branch=branch,
                locked=fields.get("locked") is True,
                bare=fields.get("bare") is True,
            )
        )

    for line in output.splitlines():
        if not line:
            append_current()
            fields = {}
        elif line.startswith("worktree "):
            if fields:
                append_current()
            fields = {"path": line.removeprefix("worktree ")}
        elif line.startswith("HEAD "):
            fields["head"] = line.removeprefix("HEAD ")
        elif line.startswith("branch "):
            branch_ref = line.removeprefix("branch ")
            fields["branch"] = branch_ref.removeprefix("refs/heads/")
        elif line == "locked" or line.startswith("locked "):
            fields["locked"] = True
        elif line == "bare":
            fields["bare"] = True

    append_current()
    return worktrees


def _main_checkout(repo_root: Path, runner: CommandRunner) -> Path:
    result = _run(
        runner,
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=repo_root,
    )
    common_dir = Path(result.stdout.strip())
    if not common_dir.is_absolute():
        common_dir = (repo_root / common_dir).resolve()
    if common_dir.name != ".git":
        raise RuntimeError(f"cannot locate the primary checkout from {common_dir}")
    return common_dir.parent.resolve()


def _is_ancestor(
    head: str, *, repo_root: Path, runner: CommandRunner
) -> bool:
    result = _run(
        runner,
        ["git", "merge-base", "--is-ancestor", head, _ORIGIN_MAIN],
        cwd=repo_root,
        acceptable_returncodes=frozenset({0, 1}),
    )
    return result.returncode == 0


def _merged_pr_head_oids(
    branch: str, *, repo_root: Path, runner: CommandRunner
) -> set[str]:
    result = _run(
        runner,
        [
            "gh",
            "pr",
            "list",
            "--state",
            "merged",
            "--head",
            branch,
            "--json",
            "headRefOid",
            "--limit",
            "1000",
        ],
        cwd=repo_root,
    )
    try:
        parsed: object = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh returned invalid JSON for branch {branch}: {exc}") from exc
    if not isinstance(parsed, list):
        raise RuntimeError(f"gh returned a non-list PR result for branch {branch}")

    rows = cast(list[object], parsed)
    oids: set[str] = set()
    for row_value in rows:
        if not isinstance(row_value, dict):
            raise RuntimeError(f"gh returned an invalid PR row for branch {branch}")
        row = cast(dict[str, object], row_value)
        oid = row.get("headRefOid")
        if isinstance(oid, str):
            oids.add(oid.lower())
    return oids


def collect_candidates(
    repo_root: Path, *, command_runner: CommandRunner = _default_command_runner
) -> CandidateReport:
    """Fetch main and classify registered worktrees using the requested rules."""
    repo_root = repo_root.resolve()
    _run(command_runner, ["git", "fetch", "origin", "main"], cwd=repo_root)
    main_checkout = _main_checkout(repo_root, command_runner)
    listed = _run(
        command_runner,
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo_root,
    )
    worktrees = parse_worktree_list(listed.stdout)
    eligible_worktrees = [
        worktree
        for worktree in worktrees
        if worktree.path.resolve() != main_checkout
        and not worktree.locked
        and not worktree.bare
    ]
    branch_names = list(
        dict.fromkeys(
            worktree.branch
            for worktree in eligible_worktrees
            if worktree.branch is not None
        )
    )
    merged_heads_by_branch: dict[str, set[str]] = {}
    if branch_names:
        worker_count = min(_MAX_CONCURRENT_GH_REQUESTS, len(branch_names))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = {
                executor.submit(
                    _merged_pr_head_oids,
                    branch,
                    repo_root=repo_root,
                    runner=command_runner,
                ): branch
                for branch in branch_names
            }
            for future in as_completed(futures):
                merged_heads_by_branch[futures[future]] = future.result()

    candidates: list[Candidate] = []
    for worktree in eligible_worktrees:
        if worktree.branch is not None:
            merged_heads = merged_heads_by_branch[worktree.branch]
            if not merged_heads:
                continue
            if worktree.head.lower() in merged_heads or _is_ancestor(
                worktree.head, repo_root=repo_root, runner=command_runner
            ):
                candidates.append(Candidate(worktree.path.resolve(), "a"))
        elif _is_ancestor(worktree.head, repo_root=repo_root, runner=command_runner):
            candidates.append(Candidate(worktree.path.resolve(), "b"))

    return CandidateReport(tuple(candidates))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        help="write the candidate paths to this file instead of stdout",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="print condition counts to stderr",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    command_runner: CommandRunner = _default_command_runner,
) -> int:
    args = build_parser().parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    try:
        report = collect_candidates(repo_root, command_runner=command_runner)
        text = "".join(f"{candidate.path}\n" for candidate in report.candidates)
        if args.output is None:
            sys.stdout.write(text)
        else:
            output_path = args.output
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(text, encoding="utf-8")
        if args.summary:
            print(
                f"a={report.condition_a_count} b={report.condition_b_count} "
                f"total={len(report.candidates)}",
                file=sys.stderr,
            )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
