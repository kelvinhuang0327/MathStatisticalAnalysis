"""P7: stacked pull requests must be retargeted once their base is merged."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from tools import msa_stacked_pr_guard as guard


class FakeGit:
    def __init__(self, responses: dict[str, int] | None = None) -> None:
        self.responses = responses or {}
        self.calls: list[list[str]] = []

    def __call__(self, arguments: Sequence[str]) -> int:
        self.calls.append(list(arguments))
        return self.responses.get(arguments[0], 0)


def test_main_base_and_push_events_pass_without_git() -> None:
    fake = FakeGit()
    assert guard.check_base("main", git=fake).ok
    assert guard.check_base("", git=fake).ok
    assert fake.calls == []


def test_open_stacked_base_is_allowed() -> None:
    fake = FakeGit({"merge-base": 1})
    result = guard.check_base("v2/feature", git=fake)
    assert result.ok
    assert "still open" in result.message
    assert [call[0] for call in fake.calls] == ["ls-remote", "fetch", "merge-base"]


def test_merged_base_fails_with_retarget_message(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGit({"merge-base": 0})
    assert guard.main(["--base-ref", "v2/feature"], git=fake) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    error = captured.err
    assert "already merged into main" in error
    assert "retarget this pull request to main" in error
    assert ["merge-base", "--is-ancestor", "origin/v2/feature", "origin/main"] in fake.calls


@pytest.mark.parametrize(
    ("returncode", "expected_ok", "message"),
    [
        (0, True, "still open"),
        (2, False, "no longer exists"),
        (1, False, "ls-remote exited with code 1"),
        (128, False, "ls-remote exited with code 128"),
    ],
)
def test_ls_remote_distinguishes_found_missing_and_error(
    returncode: int, expected_ok: bool, message: str
) -> None:
    fake = FakeGit({"ls-remote": returncode, "merge-base": 1})
    result = guard.check_base("v2/feature", git=fake)
    assert result.ok is expected_ok
    assert message in result.message
    if returncode not in (0, 2):
        assert "no longer exists" not in result.message
    assert [call[0] for call in fake.calls] == (
        ["ls-remote", "fetch", "merge-base"] if returncode == 0 else ["ls-remote"]
    )


@pytest.mark.parametrize("returncode", [0, 1, 128])
def test_fetch_failures_stop_before_merge_base(returncode: int) -> None:
    fake = FakeGit({"fetch": returncode, "merge-base": 1})
    result = guard.check_base("v2/feature", git=fake)
    if returncode == 0:
        assert result.ok
        assert "still open" in result.message
        assert [call[0] for call in fake.calls] == ["ls-remote", "fetch", "merge-base"]
    else:
        assert not result.ok
        assert f"fetch exited with code {returncode}" in result.message
        assert "still open" not in result.message
        assert "no longer exists" not in result.message
        assert [call[0] for call in fake.calls] == ["ls-remote", "fetch"]


@pytest.mark.parametrize(
    ("returncode", "expected_ok", "message"),
    [
        (0, False, "already merged into main"),
        (1, True, "still open"),
        (2, False, "merge-base exited with code 2"),
        (128, False, "merge-base exited with code 128"),
        (-9, False, "merge-base exited with code -9"),
    ],
)
def test_merge_base_distinguishes_ancestor_non_ancestor_and_errors(
    returncode: int, expected_ok: bool, message: str
) -> None:
    fake = FakeGit({"merge-base": returncode})
    result = guard.check_base("v2/feature", git=fake)
    assert result.ok is expected_ok
    assert message in result.message
    if returncode not in (0, 1):
        assert "still open" not in result.message
        assert "no longer exists" not in result.message
    assert [call[0] for call in fake.calls] == ["ls-remote", "fetch", "merge-base"]


def test_cli_query_error_uses_stderr_and_nonzero_exit(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGit({"fetch": 128})
    assert guard.main(["--base-ref", "v2/feature"], git=fake) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error: could not fetch main and v2/feature; fetch exited with code 128" in captured.err
    assert "still open" not in captured.err
    assert "no longer exists" not in captured.err
    assert [call[0] for call in fake.calls] == ["ls-remote", "fetch"]


def test_cli_open_base_uses_stdout_and_zero_exit(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeGit({"merge-base": 1})
    assert guard.main(["--base-ref", "v2/feature"], git=fake) == 0
    captured = capsys.readouterr()
    assert "ok: base branch v2/feature is still open" in captured.out
    assert captured.err == ""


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
