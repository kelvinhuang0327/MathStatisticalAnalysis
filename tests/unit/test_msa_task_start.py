"""Exercise the exact task prompt against a stale primary and a linked worktree."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REF = "refs/remotes/origin/main"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, text=True, capture_output=True, check=True
    ).stdout.strip()


@pytest.fixture
def primary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in list(os.environ):
        if key.startswith("GIT_") or key == "MSA_RUN_GUARD_ROOT":
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    repo = tmp_path / "MSA repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "tools").mkdir()
    (repo / "tools" / "old").write_text("old")
    git(repo, "add", "tools")
    git(repo, "commit", "-m", "Before the guard existed")

    # Leave the primary and caller at the old commit. Only the remote ref has the CLI.
    source = tmp_path / "source"
    git(repo, "worktree", "add", "--detach", str(source), "HEAD")
    shutil.copyfile(ROOT / "tools/msa_run_guard.py", source / "tools/msa_run_guard.py")
    git(source, "add", "tools")
    git(source, "commit", "-m", "Add guard")
    git(repo, "update-ref", REF, git(source, "rev-parse", "HEAD"))
    git(repo, "worktree", "add", "--detach", str(tmp_path / "caller"), "HEAD")
    (repo / ".venv/bin").mkdir(parents=True)
    (repo / ".venv/bin/python").symlink_to(sys.executable)
    return repo


def start(repo: Path, *args: str, shell: str = "bash") -> subprocess.CompletedProcess[str]:
    # Use the published command, substituting only this test's private checkout.
    doc = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    block = doc.split("```bash\nmsa_start() (\n", 1)[1].split("\n```", 1)[0]
    block, count = re.subn(
        r"(?m)^    cd -P .*?/tools ",
        lambda _: f"    cd -P {shlex.quote(str(repo / 'tools'))} ",
        block,
    )
    assert count == 1
    command = "msa_start() (\n" + block + '\nmsa_start "$@"'
    options = ["-f"] if shell == "zsh" else ["--noprofile", "--norc"]
    return subprocess.run(
        [shell, *options, "-c", command, "test", *args],
        cwd=repo.parent / "caller",
        check=False,
        text=True,
        capture_output=True,
    )


@pytest.mark.parametrize("shell", ["bash", "zsh"] if shutil.which("zsh") else ["bash"])
def test_missing_guard_at_both_checkouts(primary: Path, shell: str) -> None:
    params = ("test1", "--pr", "662", "--branch", "codex/test1", "--goal", "my-goal")
    head = git(primary, "rev-parse", "HEAD")
    preview = start(primary, "--check-only", *params, shell=shell)
    assert preview.returncode == 0, preview.stderr
    assert "CHECK_ONLY" in preview.stdout
    assert not (primary / ".task-data").exists()
    first = start(primary, *params, shell=shell)
    assert first.returncode == 0, first.stderr
    scratch = primary / ".task-data/_scratch"
    assert len(list(scratch.glob("run-guard-*/*/owner.json"))) == 4
    assert not (primary.parent / "caller/.task-data").exists()
    assert not (primary / "tools/msa_run_guard.py").exists()
    assert git(primary, "rev-parse", "HEAD") == head
    assert start(primary, "--check-only", *params).returncode == 3
    assert start(primary, "test2", "--pr", "662").returncode == 3
    assert start(primary, "test3", "--branch", "codex/test1").returncode == 3
    assert start(primary, "test4", "--goal", "my-goal").returncode == 3
    assert len(list(scratch.glob("run-guard-*/*/owner.json"))) == 4


def test_stale_file_and_concurrent_claims(primary: Path) -> None:
    stale = primary / "tools/msa_run_guard.py"
    stale.write_text("raise SystemExit(42)\n")
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(start, primary, code, "--goal", "shared") for code in ("a", "b")]
        results = [job.result() for job in jobs]
    assert sorted(r.returncode for r in results) == [0, 3]
    assert stale.read_text() == "raise SystemExit(42)\n"
    assert len(list(primary.glob(".task-data/_scratch/run-guard-*/*/owner.json"))) == 2


def test_missing_blob_never_means_success(primary: Path) -> None:
    git(primary, "update-ref", REF, "HEAD")
    result = start(primary, "test")
    assert result.returncode == 1
    assert "msa_run_guard.py" in result.stderr
    assert not (primary / ".task-data").exists()


def test_reject_override_and_bad_args(primary: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert start(primary, "test", "--pr", "0").returncode == 2
    override = primary / "other-root"
    monkeypatch.setenv("MSA_RUN_GUARD_ROOT", str(override))
    assert start(primary, "test").returncode == 1
    assert not override.exists()
    assert not (primary / ".task-data").exists()


def test_reject_parent_repository_if_primary_missing(primary: Path) -> None:
    nested = primary / "nested"
    (nested / "tools").mkdir(parents=True)
    (primary / "caller").mkdir()
    result = start(nested, "test")
    assert result.returncode == 1
    assert "Wrong main checkout" in result.stderr
    assert not (primary / ".task-data").exists()
