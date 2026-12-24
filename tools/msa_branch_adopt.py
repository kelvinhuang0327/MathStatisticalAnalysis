#!/usr/bin/env python3
"""Safely adopt remote branch commits that only merge origin/main.

This command never pushes or changes pull request settings. Preview is the
 default; --apply fast-forwards or creates a merge commit when validation passes.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

SYNCED: Final = 0
ADOPTED: Final = 1
READY: Final = 2
OTHER_COMMITS: Final = 3
DIRTY: Final = 4
CONFLICT: Final = 5
REMOTE_MISSING: Final = 6
ERROR: Final = 7
_HASH_LEN: Final = 40


@dataclass(frozen=True)
class CommitCheck:
    oid: str
    valid: bool
    paths: tuple[str, ...]
    reason: str


class GitFailure(RuntimeError):
    pass


class Repo:
    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd
        self.env = os.environ.copy()
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            self.env.pop(key, None)
        self.env["GIT_OPTIONAL_LOCKS"] = "0"
        self.git_dir = Path(self.run("rev-parse", "--absolute-git-dir").stdout.strip())

    def run(
        self, *args: str, check: bool = True, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        p = subprocess.run(
            ["git", *args],
            cwd=self.cwd,
            env=env or self.env,
            text=True,
            capture_output=True,
            check=False,
        )
        if check and p.returncode:
            raise GitFailure(
                p.stderr.strip() or p.stdout.strip() or f"git {' '.join(args)}: {p.returncode}"
            )
        return p

    def dirty(self) -> bool:
        return bool(self.run("status", "--porcelain", "--untracked-files=all").stdout.strip())

    def validate_merge(self, oid: str, main: str, local_head: str = "HEAD") -> CommitCheck:
        parents = self.run("rev-list", "--parents", "-n", "1", oid).stdout.split()
        paths = tuple(
            filter(
                None,
                self.run(
                    "diff-tree", "--no-commit-id", "--name-only", "-r", oid
                ).stdout.splitlines(),
            )
        )
        if len(parents) != 3:
            return CommitCheck(oid, False, paths, "not exactly two parents")
        first, second = parents[1:]
        if self.run("merge-base", "--is-ancestor", first, local_head, check=False).returncode:
            return CommitCheck(oid, False, paths, "first parent is not in local history")
        if self.run("merge-base", "--is-ancestor", second, main, check=False).returncode:
            return CommitCheck(oid, False, paths, "second parent is not in origin/main")
        with tempfile.TemporaryDirectory(prefix="msa-branch-adopt-") as tmp:
            obj = Path(tmp) / "objects"
            obj.mkdir()
            common = self.run(
                "rev-parse", "--path-format=absolute", "--git-common-dir"
            ).stdout.strip()
            env = self.env.copy()
            env["GIT_OBJECT_DIRECTORY"] = str(obj)
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(Path(common) / "objects")
            tree = self.run("merge-tree", "--write-tree", first, second, env=env, check=False)
            if tree.returncode != 0:
                return CommitCheck(oid, False, paths, "parents have a merge conflict")
            expected = tree.stdout.splitlines()[0].strip()
        actual = self.run("rev-parse", f"{oid}^{{tree}}").stdout.strip()
        if expected != actual:
            diff = self.run("diff-tree", "--no-commit-id", "--name-only", "-r", expected, actual)
            return CommitCheck(
                oid,
                False,
                tuple(filter(None, diff.stdout.splitlines())),
                f"tree differs from clean merge ({expected} != {actual})",
            )
        return CommitCheck(oid, True, paths, "valid clean merge of main")


def _remote_oid(repo: Repo, remote: str) -> str | None:
    p = repo.run("ls-remote", "--heads", "origin", remote, check=False)
    if p.returncode:
        raise GitFailure(p.stderr.strip() or "cannot query origin")
    row = p.stdout.strip().splitlines()
    if not row:
        return None
    oid = row[0].split()[0]
    fetched = repo.run("fetch", "--no-tags", "--no-write-fetch-head", "origin", oid, check=False)
    if fetched.returncode:
        raise GitFailure(fetched.stderr.strip() or "cannot fetch remote commit")
    return oid


def _remote_only(repo: Repo, head: str, remote_oid: str) -> list[str] | None:
    if repo.run("merge-base", "--is-ancestor", head, remote_oid, check=False).returncode == 0:
        revs = repo.run(
            "rev-list", "--first-parent", "--reverse", f"{head}..{remote_oid}"
        ).stdout.splitlines()
        return revs
    if repo.run("merge-base", "--is-ancestor", remote_oid, head, check=False).returncode == 0:
        return []
    # Diverged: only commits not reachable from HEAD are candidates.
    return repo.run(
        "rev-list", "--first-parent", "--reverse", f"{head}..{remote_oid}"
    ).stdout.splitlines()


def _next(code: int, apply: bool, branch: str) -> str:
    if code == READY:
        return f"NEXT: tools/msa_branch_adopt.py --remote {branch} --apply"
    if code in (SYNCED, ADOPTED):
        return f"NEXT: git push origin HEAD:{branch}"
    return f"NEXT: inspect the reported cause; rerun tools/msa_branch_adopt.py --remote {branch}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remote", help="remote branch name; defaults to current branch")
    parser.add_argument(
        "--apply", action="store_true", help="apply a validated fast-forward or merge"
    )
    parser.add_argument(
        "--remote-oid", help="validate a pinned remote commit (for deterministic audits)"
    )
    parser.add_argument("--check-commit", help="validate one exact commit without syncing a branch")
    parser.add_argument(
        "--local-head", help="local commit used for --check-commit parent validation"
    )
    args = parser.parse_args(argv)
    code = ERROR
    try:
        repo = Repo(Path.cwd())
        if args.check_commit:
            head = args.local_head or repo.run("rev-parse", "HEAD").stdout.strip()
            main = repo.run("rev-parse", "origin/main").stdout.strip()
            result = repo.validate_merge(args.check_commit, main, head)
            if (
                result.valid
                and repo.run(
                    "merge-base", "--is-ancestor", f"{args.check_commit}^1", head, check=False
                ).returncode
            ):
                result = CommitCheck(
                    args.check_commit,
                    False,
                    result.paths,
                    "first parent is not in selected local history",
                )
            print(f"{'MAIN_MERGE' if result.valid else 'REJECTED'} {result.oid}: {result.reason}")
            if not result.valid:
                print("  paths: " + (", ".join(result.paths) if result.paths else "(none)"))
            print(f"NEXT: inspect commit {args.check_commit} and its parent/tree evidence")
            return READY if result.valid else OTHER_COMMITS
        branch = args.remote or repo.run("branch", "--show-current").stdout.strip()
        if not branch:
            print("ERROR: detached HEAD requires --remote", file=sys.stderr)
            code = ERROR
        else:
            ref = f"refs/heads/{branch}"
            check = repo.run("check-ref-format", ref, check=False)
            if check.returncode:
                print(f"ERROR: invalid branch name: {branch}", file=sys.stderr)
                code = ERROR
            elif repo.dirty():
                print("DIRTY: working tree or index has changes")
                code = DIRTY
            else:
                remote_oid = args.remote_oid or _remote_oid(repo, branch)
                if remote_oid is None:
                    print(f"REMOTE_MISSING: origin/{branch}")
                    code = REMOTE_MISSING
                else:
                    head = repo.run("rev-parse", "HEAD").stdout.strip()
                    marker = repo.git_dir / "msa-branch-adopt-in-progress"
                    if marker.exists():
                        if (
                            repo.run(
                                "rev-parse", "--verify", "-q", "MERGE_HEAD", check=False
                            ).returncode
                            == 0
                        ):
                            repo.run("merge", "--abort", check=False)
                        marker.unlink(missing_ok=True)
                        head = repo.run("rev-parse", "HEAD").stdout.strip()
                    main = repo.run("rev-parse", "origin/main").stdout.strip()
                    commits = _remote_only(repo, head, remote_oid)
                    if commits is None:
                        print(
                            f"OTHER_COMMITS: branch histories diverged; local={head} "
                            f"remote={remote_oid}"
                        )
                        code = OTHER_COMMITS
                    elif not commits:
                        print(
                            f"SYNCED: local HEAD {head} already contains origin/{branch} "
                            f"{remote_oid}"
                        )
                        code = SYNCED
                    else:
                        checks = [repo.validate_merge(oid, main) for oid in commits]
                        bad = [item for item in checks if not item.valid]
                        for item in checks:
                            print(
                                f"{'MAIN_MERGE' if item.valid else 'REJECTED'} "
                                f"{item.oid}: {item.reason}"
                            )
                            if not item.valid:
                                print(
                                    "  paths: "
                                    + (", ".join(item.paths) if item.paths else "(none)")
                                )
                        if bad:
                            code = OTHER_COMMITS
                        else:
                            fast_forward = (
                                repo.run(
                                    "merge-base", "--is-ancestor", head, remote_oid, check=False
                                ).returncode
                                == 0
                            )
                            if not args.apply:
                                print(
                                    f"READY: {len(checks)} validated main merge(s); "
                                    f"mode={'fast-forward' if fast_forward else 'merge'}"
                                )
                                code = READY
                            else:
                                if fast_forward:
                                    repo.run("update-ref", "HEAD", remote_oid, head)
                                    repo.run("read-tree", "--reset", "-u", remote_oid)
                                else:
                                    marker.write_text(f"{head}\n{remote_oid}\n", encoding="ascii")
                                    merge = repo.run(
                                        "merge", "--no-edit", "--no-ff", remote_oid, check=False
                                    )
                                    if merge.returncode:
                                        repo.run("merge", "--abort", check=False)
                                        marker.unlink(missing_ok=True)
                                        print("CONFLICT: merge failed and was aborted")
                                        code = CONFLICT
                                    else:
                                        marker.unlink(missing_ok=True)
                                        code = ADOPTED
                                if code != CONFLICT:
                                    print(f"ADOPTED: origin/{branch} {remote_oid}")
        print(_next(code, args.apply, branch if "branch" in locals() else "<branch>"))
        return code
    except (GitFailure, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        print("NEXT: verify Git remote connectivity and repository state")
        return ERROR


if __name__ == "__main__":
    raise SystemExit(main())
