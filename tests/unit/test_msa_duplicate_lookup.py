"""Exercise duplicate lookup using temporary guards and a fake gh command."""
# ruff: noqa: RUF001 -- Assert the documented Chinese CLI punctuation literally.

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from tools import msa_duplicate_lookup as lookup


class FakeRunner:
    def __init__(
        self,
        repo: Path,
        *,
        pull_requests: list[dict[str, object]],
        fail_gh: bool = False,
    ) -> None:
        self.repo = repo
        self.pull_requests = pull_requests
        self.fail_gh = fail_gh
        self.calls: list[list[str]] = []

    def __call__(
        self, command: Sequence[str], *, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        arguments = list(command)
        self.calls.append(arguments)
        if arguments[:2] == ["git", "rev-parse"]:
            return subprocess.CompletedProcess(arguments, 0, str(self.repo / ".git"), "")
        if arguments[:3] == ["git", "remote", "get-url"]:
            return subprocess.CompletedProcess(
                arguments, 0, "https://github.com/example/project.git", ""
            )
        if arguments[:3] == ["gh", "pr", "list"]:
            if self.fail_gh:
                return subprocess.CompletedProcess(arguments, 1, "", "network unavailable")
            return subprocess.CompletedProcess(
                arguments, 0, json.dumps(self.pull_requests), ""
            )
        if arguments[:3] == ["gh", "pr", "view"]:
            if self.fail_gh:
                return subprocess.CompletedProcess(arguments, 1, "", "network unavailable")
            matching = [
                item
                for item in self.pull_requests
                if item.get("number") == int(arguments[3])
            ]
            if not matching:
                return subprocess.CompletedProcess(arguments, 1, "", "HTTP 404")
            return subprocess.CompletedProcess(arguments, 0, json.dumps(matching[0]), "")
        raise AssertionError(f"unexpected command: {arguments}")


def _pr(
    *,
    number: int = 725,
    branch: str = "codex/ag1-agents-pr-ownership",
    repo: str = "example/project",
) -> dict[str, object]:
    return {
        "number": number,
        "url": f"https://github.com/example/project/pull/{number}",
        "state": "MERGED",
        "isDraft": False,
        "headRefName": branch,
        "headRepository": {"nameWithOwner": repo, "name": repo.split("/")[-1]},
        "headRepositoryOwner": {"login": repo.split("/")[0]},
        "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
    }


def _make_guard(tmp_path: Path, date_dir: str) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    guard = repo / ".task-data" / "_scratch" / date_dir / "branch-codex__ag1-agents-pr-ownership"
    guard.mkdir(parents=True)
    (guard / "owner.json").write_text(
        json.dumps(
            {
                "code": "ag1-agents-pr-ownership",
                "created_at": "2026-12-14T15:03:00+08:00",
                "branch": "codex/ag1-agents-pr-ownership",
                "pr": None,
                "goal": "msa-agent-ownership",
            }
        ),
        encoding="utf-8",
    )
    return repo, guard


@pytest.mark.parametrize("date_dir", ["run-guard-20261214", "run-guard-2026-12-14"])
def test_branch_only_guard_finds_unique_same_repo_pr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], date_dir: str
) -> None:
    repo, guard = _make_guard(tmp_path, date_dir)
    fake = FakeRunner(repo, pull_requests=[_pr()])

    assert lookup.run(str(guard), tmp_path / "worktree", fake) == 0

    output = capsys.readouterr().out
    assert "code=ag1-agents-pr-ownership" in output
    assert "PR：#725 https://github.com/example/project/pull/725" in output
    assert "狀態：MERGED" in output
    assert "codex/ag1-agents-pr-ownership @ example/project" in output
    assert "SUCCESS=1" in output
    assert "PR 已合併" in output
    gh_calls = [call for call in fake.calls if call[0] == "gh"]
    assert len(gh_calls) == 1
    assert gh_calls[0][:9] == [
        "gh",
        "pr",
        "list",
        "--state",
        "all",
        "--head",
        "codex/ag1-agents-pr-ownership",
        "--repo",
        "example/project",
    ]
    assert "--json" in gh_calls[0]
    assert all(
        call[:2] in (["git", "rev-parse"], ["git", "remote"]) or call[0] == "gh"
        for call in fake.calls
    )


def test_branch_without_unique_match_preserves_local_guard_and_marks_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, guard = _make_guard(tmp_path, "run-guard-20261214")
    fake = FakeRunner(repo, pull_requests=[])

    assert lookup.run(str(guard), tmp_path / "worktree", fake) == 0

    output = capsys.readouterr().out
    assert "code=ag1-agents-pr-ownership" in output
    assert "PR 狀態：UNKNOWN" in output
    assert "找不到同 repo 的分支 PR" in output
    assert "不接手" in output


def test_github_failure_preserves_guard_fields_and_marks_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, guard = _make_guard(tmp_path, "run-guard-20261214")
    fake = FakeRunner(repo, pull_requests=[], fail_gh=True)

    assert lookup.run(str(guard), tmp_path / "worktree", fake) == 0

    output = capsys.readouterr().out
    assert "code=ag1-agents-pr-ownership" in output
    assert "PR 狀態：UNKNOWN（gh PR 查詢失敗：network unavailable）" in output
    assert "不接手" in output


def test_empty_github_name_with_owner_uses_explicit_owner_and_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, guard = _make_guard(tmp_path, "run-guard-20261214")
    pr = _pr()
    pr["headRepository"] = {"nameWithOwner": "", "name": "project"}
    fake = FakeRunner(repo, pull_requests=[pr])

    assert lookup.run(str(guard), tmp_path / "worktree", fake) == 0

    output = capsys.readouterr().out
    assert "身分配對：MATCH" in output
    assert "example/project" in output


def test_guard_outside_allowed_root_is_rejected_before_github_query(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _ = _make_guard(tmp_path, "run-guard-20261214")
    outside = repo / ".task-data" / "other" / "owner"
    outside.mkdir(parents=True)
    fake = FakeRunner(repo, pull_requests=[_pr()])

    assert lookup.run(str(outside), tmp_path / "worktree", fake) == 0

    output = capsys.readouterr().out
    assert "guard must be one direct child" in output
    assert not any(call[0] == "gh" for call in fake.calls)


def test_symlink_guard_is_rejected_before_github_query(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, guard = _make_guard(tmp_path, "run-guard-20261214")
    link = guard.parent / "branch-codex__linked"
    link.symlink_to(guard, target_is_directory=True)
    fake = FakeRunner(repo, pull_requests=[_pr()])

    assert lookup.run(str(link), tmp_path / "worktree", fake) == 0

    output = capsys.readouterr().out
    assert "symlink path component is not allowed" in output
    assert not any(call[0] == "gh" for call in fake.calls)


def test_pr_number_lookup_reports_conflicting_branch_as_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, guard = _make_guard(tmp_path, "run-guard-20261214")
    owner_path = guard / "owner.json"
    owner = json.loads(owner_path.read_text(encoding="utf-8"))
    owner["pr"] = 725
    owner_path.write_text(json.dumps(owner), encoding="utf-8")
    pr = _pr(branch="some-other-branch")
    fake = FakeRunner(repo, pull_requests=[pr])

    assert lookup.run(str(guard), tmp_path / "worktree", fake) == 0

    output = capsys.readouterr().out
    assert "PR：#725" in output
    assert "身分配對：UNKNOWN（PR 分支與 guard 不一致）" in output
    assert "身分配對未知" in output
    gh_calls = [call for call in fake.calls if call[0] == "gh"]
    assert len(gh_calls) == 1
    assert gh_calls[0][0:5] == ["gh", "pr", "view", "725", "--repo"]
