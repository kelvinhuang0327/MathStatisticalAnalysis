from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from tools.msa_branch_adopt import Repo


def git(repo: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if check:
        assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "global-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Test Author")
    git(path, "config", "user.email", "author@example.invalid")
    (path / "shared.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "base")
    git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(path, "checkout", "-qb", "local")
    (path / "local.txt").write_text("local\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "local")
    return path


def main_advance(repo: Path) -> str:
    git(repo, "checkout", "-q", "main")
    (repo / "main.txt").write_text("main\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "main advance")
    oid = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/remotes/origin/main", oid)
    git(repo, "checkout", "-q", "local")
    return oid


def make_merge(repo: Path, second: str, *, extra: bool = False, author: str = "Test Author") -> str:
    git(repo, "merge", "--no-commit", "--no-ff", second)
    if extra:
        (repo / "extra.txt").write_text("extra\n", encoding="utf-8")
        git(repo, "add", ".")
    git(
        repo,
        "-c",
        f"user.name={author}",
        "-c",
        "user.email=spoof@example.invalid",
        "commit",
        "-qm",
        "merge",
    )
    return git(repo, "rev-parse", "HEAD")


def test_clean_main_merge_is_accepted_and_author_is_not_evidence(repo: Path) -> None:
    main = main_advance(repo)
    merge = make_merge(repo, main, author="GitHub")
    check = Repo(repo).validate_merge(merge, main)
    assert check.valid


@pytest.mark.parametrize(
    "kind",
    [
        "ordinary",
        "other_branch",
        "extra_change",
        "spoof_author",
        "rewrite",
        "squash",
        "second_not_main",
        "resolved_conflict",
        "octopus",
    ],
)
def test_nine_negative_shapes_are_rejected(repo: Path, kind: str) -> None:
    main = main_advance(repo)
    if kind == "ordinary":
        git(
            repo,
            "-c",
            "user.name=GitHub",
            "-c",
            "user.email=x@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "merge main",
        )
        oid = git(repo, "rev-parse", "HEAD")
    elif kind == "other_branch":
        git(repo, "checkout", "-qb", "other", "main")
        (repo / "other.txt").write_text("other\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "other")
        other = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "local")
        oid = make_merge(repo, other)
    elif kind == "extra_change":
        oid = make_merge(repo, main, extra=True)
    elif kind == "spoof_author":
        git(
            repo,
            "-c",
            "user.name=GitHub",
            "-c",
            "user.email=x@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "masquerade",
        )
        oid = git(repo, "rev-parse", "HEAD")
    elif kind == "rewrite":
        # The merge's first parent is the baseline, which is not an ancestor of local.
        git(repo, "checkout", "-q", "main")
        (repo / "remote.txt").write_text("remote\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "remote")
        remote_parent = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "local")
        oid = make_merge(repo, remote_parent)
    elif kind == "squash":
        (repo / "squash.txt").write_text("combined\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "squash")
        oid = git(repo, "rev-parse", "HEAD")
    elif kind == "second_not_main":
        git(repo, "checkout", "-qb", "side", "main")
        (repo / "side.txt").write_text("side\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "side")
        side_oid = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "local")
        oid = make_merge(repo, side_oid)
    elif kind == "resolved_conflict":
        # Both parents change the same line; the manually resolved tree is not the clean merge tree.
        git(repo, "checkout", "-q", "main")
        (repo / "shared.txt").write_text("main value\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "main conflict")
        conflict_main = git(repo, "rev-parse", "HEAD")
        git(repo, "update-ref", "refs/remotes/origin/main", conflict_main)
        git(repo, "checkout", "-q", "local")
        (repo / "shared.txt").write_text("local value\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "local conflict")
        git(repo, "merge", "--no-commit", "--no-ff", conflict_main, check=False)
        (repo / "shared.txt").write_text("resolved\n", encoding="utf-8")
        git(repo, "add", ".")
        git(
            repo,
            "-c",
            "user.name=GitHub",
            "-c",
            "user.email=x@example.invalid",
            "commit",
            "-qm",
            "resolved",
        )
        oid = git(repo, "rev-parse", "HEAD")
        main = conflict_main
    else:
        # An octopus merge has three parents.
        git(repo, "checkout", "-qb", "side", "main")
        (repo / "side.txt").write_text("side\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "side")
        side = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "local")
        (repo / "third.txt").write_text("third\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "third")
        git(repo, "merge", "--no-ff", "-m", "octopus", main, side)
        oid = git(repo, "rev-parse", "HEAD")
    assert not Repo(repo).validate_merge(oid, main).valid


def test_dirty_tree_is_detected(repo: Path) -> None:
    (repo / "untracked").write_text("x", encoding="utf-8")
    assert Repo(repo).dirty()
