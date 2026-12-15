#!/usr/bin/env python3
"""Fail a pull request whose base branch has already been merged or deleted (plan task P7).

A stacked PR targets another feature branch instead of ``main``. If that base
branch is merged into ``main`` (or deleted) first, merging the stacked PR only
updates the old branch and the change never reaches ``main``. This guard runs
in CI on pull requests and stops with a clear message so the PR is retargeted
to ``main`` before anyone merges it.

Usage (CI passes the base branch through the environment):
    BASE_REF=v2/some-branch python tools/msa_stacked_pr_guard.py [--default-branch main]

Read-only: it only runs ``git ls-remote``, ``git fetch`` of the two refs and
``git merge-base --is-ancestor``. Branches merged by squash are not detected,
because their commits never become ancestors of ``main``; this repository
merges with merge commits.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import cast

type GitRunner = Callable[[Sequence[str]], int]


@dataclass(frozen=True, slots=True)
class GuardResult:
    ok: bool
    message: str


def _run_git(arguments: Sequence[str]) -> int:
    completed = subprocess.run(["git", *arguments], capture_output=True, text=True, check=False)
    return completed.returncode


def check_base(
    base_ref: str,
    *,
    default_branch: str = "main",
    remote: str = "origin",
    git: GitRunner = _run_git,
) -> GuardResult:
    """Decide whether a PR targeting ``base_ref`` may proceed."""
    base = base_ref.strip()
    if not base:
        return GuardResult(True, "not a pull request; nothing to check")
    if base == default_branch:
        return GuardResult(True, f"base is {default_branch}")
    retarget = f"retarget this pull request to {default_branch} before merging"
    listed = git(["ls-remote", "--exit-code", "--heads", remote, base])
    if listed == 2:
        return GuardResult(False, f"base branch {base} no longer exists; {retarget}")
    if listed != 0:
        return GuardResult(
            False, f"could not query base branch {base}; ls-remote exited with code {listed}"
        )
    fetch = git(["fetch", "--quiet", remote, default_branch, base])
    if fetch != 0:
        return GuardResult(
            False, f"could not fetch {default_branch} and {base}; fetch exited with code {fetch}"
        )
    merged = git(["merge-base", "--is-ancestor", f"{remote}/{base}", f"{remote}/{default_branch}"])
    if merged == 0:
        return GuardResult(
            False, f"base branch {base} is already merged into {default_branch}; {retarget}"
        )
    if merged == 1:
        return GuardResult(True, f"base branch {base} is still open; stacked PR allowed")
    failure = (
        f"could not check whether base branch {base} is merged; "
        f"merge-base exited with code {merged}"
    )
    return GuardResult(False, failure)


def main(argv: Sequence[str] | None = None, *, git: GitRunner = _run_git) -> int:
    parser = argparse.ArgumentParser(description="Stacked pull request base guard")
    parser.add_argument("--base-ref", default=os.environ.get("BASE_REF", ""))
    parser.add_argument("--default-branch", default="main")
    parser.add_argument("--remote", default="origin")
    args = parser.parse_args(argv)
    result = check_base(
        cast(str, args.base_ref),
        default_branch=cast(str, args.default_branch),
        remote=cast(str, args.remote),
        git=git,
    )
    stream = sys.stdout if result.ok else sys.stderr
    prefix = "ok" if result.ok else "error"
    print(f"{prefix}: {result.message}", file=stream)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
