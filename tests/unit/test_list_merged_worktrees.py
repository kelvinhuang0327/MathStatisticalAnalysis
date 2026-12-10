from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tools import list_merged_worktrees


def _new_calls() -> list[list[str]]:
    return []


@dataclass
class FakeGitAndGh:
    repo: Path
    worktree_output: str
    ancestry: dict[str, bool]
    merged_pr_heads: dict[str, list[str]]
    calls: list[list[str]] = field(default_factory=_new_calls)

    def run(
        self, argv: list[str], *, cwd: Path, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if argv == ["git", "fetch", "origin", "main"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv == ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]:
            return subprocess.CompletedProcess(argv, 0, str(self.repo / ".git"), "")
        if argv == ["git", "worktree", "list", "--porcelain"]:
            return subprocess.CompletedProcess(argv, 0, self.worktree_output, "")
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            head = argv[3]
            return subprocess.CompletedProcess(
                argv, 0 if self.ancestry[head] else 1, "", ""
            )
        if argv[:3] == ["gh", "pr", "list"]:
            branch = argv[argv.index("--head") + 1]
            rows = [
                {"headRefOid": oid}
                for oid in self.merged_pr_heads.get(branch, [])
            ]
            return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
        raise AssertionError(f"unexpected command: {argv}")


def _fixture() -> tuple[Path, FakeGitAndGh, list[Path]]:
    repo = Path("/repo")
    paths = {
        name: Path(f"/repo/.task-worktrees/{name}")
        for name in (
            "merged-ancestor",
            "merged-head-match",
            "unmerged-ancestor",
            "merged-outside-main",
            "detached-ancestor",
            "detached-outside-main",
            "locked",
        )
    }
    lines = [
        f"worktree {repo}",
        "HEAD primary-head",
        "branch refs/heads/main",
        "",
        f"worktree {paths['merged-ancestor']}",
        "HEAD ancestor-head",
        "branch refs/heads/feature/merged-ancestor",
        "",
        f"worktree {paths['merged-head-match']}",
        "HEAD exact-pr-head",
        "branch refs/heads/feature/merged-head-match",
        "",
        f"worktree {paths['unmerged-ancestor']}",
        "HEAD unmerged-head",
        "branch refs/heads/feature/unmerged",
        "",
        f"worktree {paths['merged-outside-main']}",
        "HEAD outside-head",
        "branch refs/heads/feature/merged-outside-main",
        "",
        f"worktree {paths['detached-ancestor']}",
        "HEAD detached-main-head",
        "detached",
        "",
        f"worktree {paths['detached-outside-main']}",
        "HEAD detached-outside-head",
        "detached",
        "",
        f"worktree {paths['locked']}",
        "HEAD locked-head",
        "branch refs/heads/feature/locked",
        "locked in use",
        "",
    ]
    fake = FakeGitAndGh(
        repo=repo,
        worktree_output="\n".join(lines),
        ancestry={
            "ancestor-head": True,
            "exact-pr-head": False,
            "unmerged-head": True,
            "outside-head": False,
            "detached-main-head": True,
            "detached-outside-head": False,
        },
        merged_pr_heads={
            "feature/merged-ancestor": ["different-pr-head"],
            "feature/merged-head-match": ["EXACT-PR-HEAD"],
            "feature/merged-outside-main": ["different-pr-head"],
        },
    )
    expected = [
        paths["merged-ancestor"],
        paths["merged-head-match"],
        paths["detached-ancestor"],
    ]
    return repo, fake, expected


def test_collect_candidates_applies_pr_ancestry_detached_and_exclusions() -> None:
    repo, fake, expected = _fixture()

    report = list_merged_worktrees.collect_candidates(repo, command_runner=fake.run)

    assert [candidate.path for candidate in report.candidates] == expected
    assert [candidate.condition for candidate in report.candidates] == ["a", "a", "b"]
    assert report.condition_a_count == 2
    assert report.condition_b_count == 1
    assert fake.calls[0] == ["git", "fetch", "origin", "main"]
    queried_branches = [
        call[call.index("--head") + 1]
        for call in fake.calls
        if call[:3] == ["gh", "pr", "list"]
    ]
    assert "main" not in queried_branches
    assert "feature/locked" not in queried_branches
    assert "feature/unmerged" in queried_branches


def test_main_prints_one_absolute_candidate_per_line(capsys: Any) -> None:
    repo, fake, expected = _fixture()
    del repo

    exit_code = list_merged_worktrees.main([], command_runner=fake.run)

    captured = capsys.readouterr()
    assert exit_code == 0
    assert captured.out == "".join(f"{path}\n" for path in expected)
    assert captured.err == ""


def test_main_writes_file_and_summary_without_polluting_path_output(
    tmp_path: Path, capsys: Any
) -> None:
    repo, fake, expected = _fixture()
    del repo
    output = tmp_path / "nested" / "candidates.txt"

    exit_code = list_merged_worktrees.main(
        ["--output", str(output), "--summary"], command_runner=fake.run
    )

    captured = capsys.readouterr()
    assert exit_code == 0
    assert output.read_text(encoding="utf-8") == "".join(
        f"{path}\n" for path in expected
    )
    assert captured.out == ""
    assert captured.err == "a=2 b=1 total=3\n"
