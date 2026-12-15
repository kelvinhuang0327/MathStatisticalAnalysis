"""Exercise duplicate lookup using temporary guards and a fake gh command."""
# ruff: noqa: RUF001 -- Assert the documented Chinese CLI punctuation literally.

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from tools import msa_duplicate_lookup as lookup

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=ZoneInfo("Asia/Taipei"))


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


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (tmp_path / "worktree").mkdir()
    return repo


def _make_continuation_node(
    repo: Path,
    date_dir: str,
    code: str,
    *,
    continued_from: str | None = None,
    branch: str | None = None,
    pr: int | None = None,
    created_at: str = "2026-12-15T10:00:00+08:00",
    released: bool = False,
    goal_raw: str = "Track continued from in duplicate lookup",
) -> Path:
    guard = repo / ".task-data" / "_scratch" / date_dir / code
    guard.mkdir(parents=True, exist_ok=True)
    normalized_goal = "track-continued-from-in-duplicate-lookup"
    (guard / "owner.json").write_text(
        json.dumps(
            {
                "code": code,
                "created_at": created_at,
                "branch": branch,
                "pr": pr,
                "goal": normalized_goal,
                "goal_normalized": normalized_goal,
                "goal_raw": goal_raw,
                "continued_from": continued_from,
                "pid": 12345,
            }
        ),
        encoding="utf-8",
    )
    if released:
        (guard / "RELEASED").write_text('{"reason":"test"}\n', encoding="utf-8")
    return guard


def _tree_snapshot(root: Path) -> tuple[list[str], dict[str, bytes]]:
    paths = sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))
    files = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }
    return paths, files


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


def test_continuations_reads_compact_and_dashed_roots_without_writes_or_network(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path)
    root = repo / ".task-data" / "_scratch"
    start = _make_continuation_node(
        repo,
        "run-guard-20261215",
        "I1",
        branch="codex/i1",
        goal_raw="Ｔｒａｃｋ Continued From in duplicate lookup",
    )
    child = _make_continuation_node(
        repo,
        "run-guard-2026-12-14",
        "I1R",
        continued_from="I1",
        branch="codex/i1r",
        pr=782,
        created_at="2026-12-14T10:00:00+08:00",
    )
    fake = FakeRunner(repo, pull_requests=[], fail_gh=True)
    before = _tree_snapshot(root)

    assert lookup.run(
        str(start),
        tmp_path / "worktree",
        fake,
        continuations=True,
        now=_NOW,
    ) == 0

    output = capsys.readouterr().out
    assert "起點：I1 @ 2026-12-15T10:00:00+08:00" in output
    assert "I1R @ 2026-12-14T10:00:00+08:00" in output
    assert "continued_from=null" in output
    assert "PR=#782" in output
    assert "target=track-continued-from-in-duplicate-lookup" in output
    assert "released=no" in output
    assert "資料狀態：KNOWN" in output
    assert "未查 GitHub" in output
    assert child.exists()
    assert not any(call[0] == "gh" for call in fake.calls)
    assert _tree_snapshot(root) == before


def test_continuations_reports_multiple_children_and_released_markers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path)
    _make_continuation_node(repo, "run-guard-20261215", "I1")
    start = _make_continuation_node(
        repo,
        "run-guard-20261214",
        "I1R",
        continued_from="I1",
        released=True,
        branch="codex/i1r",
        created_at="2026-12-14T09:00:00+08:00",
    )
    _make_continuation_node(
        repo,
        "run-guard-2026-12-14",
        "I1R2",
        continued_from="I1",
        branch="codex/i1r2",
        created_at="2026-12-14T11:00:00+08:00",
    )
    fake = FakeRunner(repo, pull_requests=[])

    assert lookup.run(
        str(start), tmp_path / "worktree", fake, continuations=True, now=_NOW
    ) == 0

    output = capsys.readouterr().out
    assert "起點：I1R @" in output
    assert "起點父節點：I1 @" in output
    assert "分支：\n  I1 -> I1R, I1R2" in output
    assert "released=yes" in output
    assert "資料狀態：DIVERGED" in output
    assert "葉節點" in output
    assert not any(call[0] == "gh" for call in fake.calls)


def test_continuations_marks_duplicate_codes_and_missing_owner_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path)
    start = _make_continuation_node(repo, "run-guard-20261215", "I1")
    _make_continuation_node(repo, "run-guard-20261214", "I1")
    missing = repo / ".task-data" / "_scratch" / "run-guard-20261215" / "I1R"
    missing.mkdir()
    fake = FakeRunner(repo, pull_requests=[])

    assert lookup.run(
        str(start), tmp_path / "worktree", fake, continuations=True, now=_NOW
    ) == 0

    output = capsys.readouterr().out
    assert "資料狀態：UNKNOWN" in output
    assert "same code appears on multiple guard paths" in output
    assert "owner.json is missing" in output
    assert not any(call[0] == "gh" for call in fake.calls)


def test_continuations_does_not_read_out_of_window_parent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path)
    _make_continuation_node(
        repo,
        "run-guard-20261215",
        "I1R",
        continued_from="OLD",
    )
    outside = _make_continuation_node(
        repo,
        "run-guard-20261207",
        "OLD",
        created_at="2026-12-07T10:00:00+08:00",
    )
    fake = FakeRunner(repo, pull_requests=[])

    assert lookup.run(
        str(repo / ".task-data" / "_scratch" / "run-guard-20261215" / "I1R"),
        tmp_path / "worktree",
        fake,
        continuations=True,
        now=_NOW,
    ) == 0

    output = capsys.readouterr().out
    assert "parent OLD not found within the 7-day window" in output
    assert "OLD @" not in output
    assert "資料狀態：UNKNOWN" in output
    assert outside.exists()
    assert not any(call[0] == "gh" for call in fake.calls)


def test_continuations_rejects_symlink_and_oversized_owner_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path)
    start = _make_continuation_node(repo, "run-guard-20261215", "I1")
    root = repo / ".task-data" / "_scratch" / "run-guard-20261215"
    target = tmp_path / "outside"
    target.mkdir()
    (target / "owner.json").write_text(
        json.dumps({"code": "LINK", "continued_from": "I1"}), encoding="utf-8"
    )
    (root / "LINK").symlink_to(target, target_is_directory=True)
    oversized = root / "LARGE"
    oversized.mkdir()
    (oversized / "owner.json").write_text(
        json.dumps({"code": "LARGE", "padding": "x" * 70_000}), encoding="utf-8"
    )
    fake = FakeRunner(repo, pull_requests=[])

    assert lookup.run(
        str(start), tmp_path / "worktree", fake, continuations=True, now=_NOW
    ) == 0

    output = capsys.readouterr().out
    assert "資料狀態：UNKNOWN" in output
    assert "guard entry cannot be opened safely" in output
    assert "owner.json exceeds 64 KiB" in output
    assert not any(call[0] == "gh" for call in fake.calls)


def test_continuations_detects_cycles_from_explicit_edges(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path)
    first = _make_continuation_node(
        repo,
        "run-guard-20261215",
        "I1",
        continued_from="I1R",
    )
    _make_continuation_node(
        repo,
        "run-guard-20261214",
        "I1R",
        continued_from="I1",
    )
    fake = FakeRunner(repo, pull_requests=[])

    assert lookup.run(
        str(first), tmp_path / "worktree", fake, continuations=True, now=_NOW
    ) == 0

    output = capsys.readouterr().out
    assert "continuation cycle detected" in output
    assert "資料狀態：UNKNOWN" in output
    assert not any(call[0] == "gh" for call in fake.calls)


def test_continuations_validates_shared_component_claim_copies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo(tmp_path)
    start = _make_continuation_node(
        repo,
        "run-guard-20261215",
        "I1",
        branch="codex/i1",
    )
    child = _make_continuation_node(
        repo,
        "run-guard-2026-12-14",
        "I1R",
        continued_from="I1",
        branch="codex/i1r",
    )
    shared = repo / ".task-data" / "_scratch" / "run-guard-2026-12-14" / "branch-codex__i1r"
    claim = shared / "claims" / "I1R"
    claim.mkdir(parents=True)
    (claim / "owner.json").write_bytes((child / "owner.json").read_bytes())
    fake = FakeRunner(repo, pull_requests=[])

    assert lookup.run(
        str(start), tmp_path / "worktree", fake, continuations=True, now=_NOW
    ) == 0

    output = capsys.readouterr().out
    assert "I1R @" in output
    assert "資料狀態：KNOWN" in output
    assert not any(call[0] == "gh" for call in fake.calls)
