"""P7: stacked pull requests must be retargeted once their base is merged."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from tools import msa_stacked_pr_guard as guard


class FakeGit:
    def __init__(self, *, exists: bool = True, merged: bool = False) -> None:
        self.exists = exists
        self.merged = merged
        self.calls: list[list[str]] = []

    def __call__(self, arguments: Sequence[str]) -> int:
        self.calls.append(list(arguments))
        if arguments[0] == "ls-remote":
            return 0 if self.exists else 2
        if arguments[0] == "merge-base":
            return 0 if self.merged else 1
        return 0


def test_main_base_and_push_events_pass_without_git() -> None:
    fake = FakeGit()
    assert guard.check_base("main", git=fake).ok
    assert guard.check_base("", git=fake).ok
    assert fake.calls == []


def test_open_stacked_base_is_allowed() -> None:
    result = guard.check_base("v2/feature", git=FakeGit())
    assert result.ok
    assert "still open" in result.message


def test_merged_base_fails_with_retarget_message(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGit(merged=True)
    assert guard.main(["--base-ref", "v2/feature"], git=fake) == 1
    error = capsys.readouterr().err
    assert "already merged into main" in error
    assert "retarget this pull request to main" in error
    assert ["merge-base", "--is-ancestor", "origin/v2/feature", "origin/main"] in fake.calls


def test_deleted_base_fails() -> None:
    result = guard.check_base("v2/gone", git=FakeGit(exists=False))
    assert not result.ok
    assert "no longer exists" in result.message


def _git(cwd: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def test_real_git_repository_detects_merged_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    _git(work, "checkout", "-q", "-b", "main")
    _git(work, "commit", "-q", "--allow-empty", "-m", "root")
    _git(work, "push", "-q", "origin", "main")
    _git(work, "checkout", "-q", "-b", "v2/base")
    _git(work, "commit", "-q", "--allow-empty", "-m", "base work")
    _git(work, "push", "-q", "origin", "v2/base")
    monkeypatch.chdir(work)
    assert guard.check_base("v2/base").ok
    _git(work, "checkout", "-q", "main")
    _git(work, "merge", "-q", "--no-ff", "-m", "merge base", "v2/base")
    _git(work, "push", "-q", "origin", "main")
    result = guard.check_base("v2/base")
    assert not result.ok
    assert "already merged" in result.message
