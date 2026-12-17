"""Synthetic repositories for the read-only open PR merge planner."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from tools import msa_pr_merge_plan as planner


def _git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Merge Planner Test",
            "-c",
            "user.email=merge-planner@example.invalid",
            *arguments,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


class SyntheticRepo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")
        self.write("shared.txt", "first\nmiddle\nlast\n")
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", "baseline")
        self.update_main_tracking_ref()

    def write(self, relative: str, content: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def update_main_tracking_ref(self) -> str:
        oid = _git(self.root, "rev-parse", "main")
        _git(self.root, "update-ref", "refs/remotes/origin/main", oid)
        return oid

    def add_pr(
        self,
        *,
        number: int,
        branch: str,
        changes: dict[str, str],
        draft: bool = False,
    ) -> dict[str, Any]:
        _git(self.root, "checkout", "-q", "main")
        _git(self.root, "checkout", "-q", "-b", branch)
        for relative, content in changes.items():
            self.write(relative, content)
        _git(self.root, "add", "-A")
        _git(self.root, "commit", "-qm", f"PR {number}")
        oid = _git(self.root, "rev-parse", "HEAD")
        _git(self.root, "update-ref", f"refs/remotes/origin/{branch}", oid)
        _git(self.root, "checkout", "-q", "main")
        return {
            "number": number,
            "title": f"PR {number}",
            "isDraft": draft,
            "headRefName": branch,
            "headRefOid": oid,
            "baseRefName": "main",
        }

    def object_file_list(self) -> tuple[str, ...]:
        object_dir = self.root / ".git" / "objects"
        return tuple(
            sorted(
                path.relative_to(object_dir).as_posix()
                for path in object_dir.rglob("*")
                if path.is_file()
            )
        )


@pytest.fixture
def isolated_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_DIR", raising=False)
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    monkeypatch.delenv("GIT_COMMON_DIR", raising=False)
    monkeypatch.delenv("GIT_OBJECT_DIRECTORY", raising=False)
    monkeypatch.delenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", raising=False)
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)


def _gh_mock(
    records: Sequence[dict[str, Any]],
) -> planner.CommandRunner:
    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        assert list(argv[:4]) == ["gh", "pr", "list", "--state"]
        assert "--json" in argv
        return subprocess.CompletedProcess(
            list(argv),
            0,
            stdout=json.dumps(list(records)),
            stderr="",
        )

    return run


def _run_json_plan(
    repo: SyntheticRepo,
    records: Sequence[dict[str, Any]],
    capsys: pytest.CaptureFixture[str],
    *,
    paths: Sequence[str] | None = None,
) -> tuple[int, dict[str, Any]]:
    argv = ["--json"]
    if paths:
        argv.extend(["--paths", *paths])
    rc = planner.main(argv, gh_runner=_gh_mock(records), cwd=repo.root)
    output = capsys.readouterr()
    assert output.err == ""
    return rc, json.loads(output.out)


def test_disjoint_prs_are_reported_and_clean_merge_tree_writes_are_isolated(
    tmp_path: Path, isolated_git_config: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = SyntheticRepo(tmp_path / "repo")
    prs = [
        repo.add_pr(number=11, branch="pr/alpha", changes={"alpha.txt": "alpha\n"}),
        repo.add_pr(number=12, branch="pr/beta", changes={"beta.txt": "beta\n"}),
    ]
    before = repo.object_file_list()

    rc, report = _run_json_plan(repo, prs, capsys)

    assert rc == 0
    assert [row["changed_file_count"] for row in report["pull_requests"]] == [1, 1]
    assert report["pairs"] == [
        {
            "pr_a": 11,
            "pr_b": 12,
            "status": "DISJOINT",
            "shared_files": [],
            "conflicts": [],
        }
    ]
    assert repo.object_file_list() == before


def test_same_file_with_independent_edits_is_overlap_clean(
    tmp_path: Path, isolated_git_config: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = SyntheticRepo(tmp_path / "repo")
    prs = [
        repo.add_pr(
            number=21,
            branch="pr/upper",
            changes={"shared.txt": "first-a\nmiddle\nlast\n"},
        ),
        repo.add_pr(
            number=22,
            branch="pr/lower",
            changes={"shared.txt": "first\nmiddle\nlast-b\n"},
        ),
    ]

    rc, report = _run_json_plan(repo, prs, capsys)

    assert rc == 0
    pair = report["pairs"][0]
    assert pair["status"] == "OVERLAP_CLEAN"
    assert pair["shared_files"] == ["shared.txt"]
    assert pair["conflicts"] == []


def test_conflicting_pair_lists_paths_and_ready_first_merge_order(
    tmp_path: Path, isolated_git_config: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = SyntheticRepo(tmp_path / "repo")
    prs = [
        repo.add_pr(
            number=31,
            branch="pr/draft",
            changes={"shared.txt": "draft-edit\nmiddle\nlast\n"},
            draft=True,
        ),
        repo.add_pr(
            number=40,
            branch="pr/ready",
            changes={"shared.txt": "ready-edit\nmiddle\nlast\n"},
        ),
    ]
    before = repo.object_file_list()

    rc, report = _run_json_plan(repo, prs, capsys)

    assert rc == 1
    pair = report["pairs"][0]
    assert pair["status"] == "CONFLICT"
    assert pair["conflicts"] == ["shared.txt"]
    assert report["suggested_order"] == [
        {
            "kind": "conflict_pair",
            "merge_first": 40,
            "rebase_then_merge": 31,
            "conflicts": ["shared.txt"],
        },
        {"kind": "draft_last", "prs": [31]},
    ]
    assert repo.object_file_list() == before


def test_equal_ready_conflict_pair_uses_smaller_pr_number_first(
    tmp_path: Path, isolated_git_config: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = SyntheticRepo(tmp_path / "repo")
    prs = [
        repo.add_pr(
            number=9,
            branch="pr/higher",
            changes={"shared.txt": "higher-edit\nmiddle\nlast\n"},
        ),
        repo.add_pr(
            number=5,
            branch="pr/lower",
            changes={"shared.txt": "lower-edit\nmiddle\nlast\n"},
        ),
    ]

    rc, report = _run_json_plan(repo, prs, capsys)

    assert rc == 1
    conflict_order = report["suggested_order"][0]
    assert conflict_order["merge_first"] == 5
    assert conflict_order["rebase_then_merge"] == 9


def test_main_conflict_marks_needs_rebase(
    tmp_path: Path, isolated_git_config: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = SyntheticRepo(tmp_path / "repo")
    pr = repo.add_pr(
        number=50,
        branch="pr/behind",
        changes={"shared.txt": "pr-edit\nmiddle\nlast\n"},
    )
    _git(repo.root, "checkout", "-q", "main")
    repo.write("shared.txt", "main-edit\nmiddle\nlast\n")
    _git(repo.root, "commit", "-qam", "main moved")
    repo.update_main_tracking_ref()

    rc, report = _run_json_plan(repo, [pr], capsys)

    assert rc == 1
    row = report["pull_requests"][0]
    assert row["needs_rebase"] is True
    assert row["rebase_conflicts"] == ["shared.txt"]
    assert report["suggested_order"][0] == {"kind": "needs_rebase", "prs": [50]}


def test_stale_remote_tracking_sha_is_reported_and_fetch_is_recommended(
    tmp_path: Path, isolated_git_config: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = SyntheticRepo(tmp_path / "repo")
    pr = repo.add_pr(number=61, branch="pr/stale", changes={"stale.txt": "content\n"})
    pr["headRefOid"] = "f" * 40

    rc, report = _run_json_plan(repo, [pr], capsys)

    assert rc == 0
    assert report["pull_requests"][0]["stale_ref"] is True
    assert report["pull_requests"][0]["changed_file_count"] is None
    assert report["suggested_order"] == [
        {"kind": "stale_ref", "prs": [61], "action": "git fetch origin"}
    ]
    assert "git fetch origin" in report["warnings"][0]


@pytest.mark.parametrize("requested", ["tools", "tools/nested"])
def test_paths_matches_parent_and_nested_directories(
    requested: str,
    tmp_path: Path,
    isolated_git_config: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = SyntheticRepo(tmp_path / "repo")
    prs = [
        repo.add_pr(number=71, branch="pr/tool", changes={"tools/nested/thing.py": "x = 1\n"}),
        repo.add_pr(number=72, branch="pr/other", changes={"docs/guide.md": "guide\n"}),
    ]

    rc, report = _run_json_plan(repo, prs, capsys, paths=[requested])

    assert rc == 0
    assert [row["number"] for row in report["pull_requests"]] == [71]
    assert report["pull_requests"][0]["changed_files"] == ["tools/nested/thing.py"]
    assert report["pairs"] == []


def test_paths_matches_exact_file_and_child_path_prefix(
    tmp_path: Path, isolated_git_config: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = SyntheticRepo(tmp_path / "repo")
    pr = repo.add_pr(number=73, branch="pr/tool", changes={"tools/nested/thing.py": "x = 1\n"})

    rc, report = _run_json_plan(repo, [pr], capsys, paths=["tools/nested/thing.py"])

    assert rc == 0
    assert [row["number"] for row in report["pull_requests"]] == [73]


def test_paths_rejects_absolute_and_parent_traversal(
    tmp_path: Path, isolated_git_config: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = SyntheticRepo(tmp_path / "repo")

    rc = planner.main(
        ["--paths", "../outside", "--json"],
        gh_runner=_gh_mock([]),
        cwd=repo.root,
    )
    output = capsys.readouterr()

    assert rc == 2
    assert "--paths must contain safe repository-relative paths" in output.err
    assert output.out == ""


def test_gh_query_error_returns_input_error(
    tmp_path: Path, isolated_git_config: None, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = SyntheticRepo(tmp_path / "repo")

    def failed_gh(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(argv), 1, stdout="", stderr="not logged in")

    assert planner.main([], gh_runner=failed_gh, cwd=repo.root) == 2
    assert "not logged in" in capsys.readouterr().err
