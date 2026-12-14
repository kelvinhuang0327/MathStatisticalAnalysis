"""Synthetic-repository checks for worktree salvage."""

from __future__ import annotations

import io
import json
import os
import subprocess
import time
from pathlib import Path

import pytest
from tools import msa_delete
from tools import msa_worktree_salvage as salvage


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Synthetic")
    git(repo, "config", "user.email", "synthetic@example.invalid")
    (repo / "tracked.txt").write_bytes(b"original\n")
    (repo / "binary.bin").write_bytes(b"\0\xff original")
    (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    tree = tmp_path / ".codex" / "worktrees" / "source"
    tree.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-b", "task", str(tree), "main")
    return repo, tree


def test_prepare_restore_staged_unstaged_binary_untracked_and_commits(
    repos: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    repo, tree = repos
    (tree / "commit.txt").write_bytes(b"local commit\n")
    git(tree, "add", "commit.txt")
    git(tree, "commit", "-m", "local only")
    (tree / "tracked.txt").write_bytes(b"staged version\n")
    git(tree, "add", "tracked.txt")
    (tree / "tracked.txt").write_bytes(b"unstaged version\n")
    (tree / "binary.bin").write_bytes(b"\0\xff changed\xfe")
    (tree / "new.txt").write_bytes(b"untracked\0")
    (tree / "ignored").mkdir()
    (tree / "ignored" / "discard.txt").write_bytes(b"ignored")
    original = salvage.snapshot(tree)
    item = {"path": str(tree), "snapshot": original, "size": 10, "ignored_count": 1}
    saved = tmp_path / "saved"
    salvage.prepare_one(item, saved, salvage.Budget())
    assert (saved / "commits.bundle").is_file()
    restored = tmp_path / "restored"
    salvage.restore(repo, saved, restored)
    after = salvage.snapshot(restored)
    assert after["files"] == original["files"]
    assert after["index_sha256"] == original["index_sha256"]
    assert after["head"] == original["head"]
    assert not (restored / "ignored").exists()


def test_recent_file_and_fake_lsof(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos
    assert salvage.recent_file(tree)
    old = time.time() - 60 * 3600
    for root, dirs, files in os.walk(tree):
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in files:
            if name != ".git":
                os.utime(Path(root) / name, (old, old))
    assert not salvage.recent_file(tree)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    lsof = bin_dir / "lsof"
    lsof.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    lsof.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    assert salvage.is_open(tree)
    lsof.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    assert not salvage.is_open(tree)


def test_prepare_rejects_changed_content(repos: tuple[Path, Path], tmp_path: Path) -> None:
    _, tree = repos
    (tree / "tracked.txt").write_bytes(b"first")
    snapshot = salvage.snapshot(tree)
    item = {"path": str(tree), "snapshot": snapshot, "size": 10, "ignored_count": 0}
    (tree / "tracked.txt").write_bytes(b"second")
    with pytest.raises(RuntimeError, match="changed since preview"):
        salvage.prepare_one(item, tmp_path / "saved", salvage.Budget())
    assert tree.exists()


def test_execute_requires_terminal_and_lock(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    log = tmp_path / "log"
    monkeypatch.setattr(salvage, "LOG_ROOT", log)
    monkeypatch.setattr(salvage.sys, "stdin", io.StringIO("y\n"))
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=log,
        main_checkout=repo,
    )
    with pytest.raises(RuntimeError, match="interactive terminal"):
        salvage.execute(runtime, tmp_path / "saved")
    assert tree.exists()
    descriptor = os.open(log / "execute.lock", os.O_RDWR)
    try:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert salvage.execute(runtime, tmp_path / "saved") == 3
    finally:
        os.close(descriptor)
    assert tree.exists()


def test_preview_retains_large_recent_and_open_worktree(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    (tree / "tracked.txt").write_bytes(b"changed")
    big = tree / "large.bin"
    with big.open("wb") as output:
        output.truncate(50 * 1024**2 + 1)

    def protection(
        _manager: msa_delete.DeleteManager, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def no_recent(_manager: msa_delete.DeleteManager, _target: str, **_kwargs: object) -> None:
        return None

    def always_true(_target: Path) -> bool:
        return True

    monkeypatch.setattr(msa_delete.DeleteManager, "_collect_protections", protection)
    monkeypatch.setattr(msa_delete, "_recent_use_block", no_recent)
    monkeypatch.setattr(salvage, "recent_file", always_true)
    monkeypatch.setattr(salvage, "is_open", always_true)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )
    result = salvage.preview(runtime)
    reasons = result["kept"][str(tree)]
    assert "file modified within 48 hours" in reasons

    def not_recent(_target: Path) -> bool:
        return False

    monkeypatch.setattr(salvage, "recent_file", not_recent)
    result = salvage.preview(runtime)
    reasons = result["kept"][str(tree)]
    assert "open files" in reasons
    assert "untracked file over 50 MiB" in reasons
    assert result["candidates"] == []

    big.unlink()
    def not_open(_target: Path) -> bool:
        return False

    def oversized(_target: Path) -> int:
        return salvage.GIB + 1

    monkeypatch.setattr(salvage, "is_open", not_open)
    monkeypatch.setattr(salvage, "du_size", oversized)
    result = salvage.preview(runtime)
    assert result["kept"][str(tree)] == ["worktree exceeds 1 GiB; not saved"]
    assert result["candidates"] == []


def test_existing_protection_applies_to_dirty_worktree(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    repo, tree = repos
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )
    protections = msa_delete.ProtectionSnapshot(
        paths=[msa_delete.ProtectedPath(tree, "synthetic protection")],
    )
    manager = salvage.ReviewManager(runtime, protections)
    manager.current = [msa_delete.Worktree(tree, "deadbeef", "task", True, True)]
    decision = manager.evaluate(str(tree))
    assert not decision.allowed
    assert "synthetic protection" in decision.reason


def test_no_confirmation_never_removes(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    log = tmp_path / "log"
    monkeypatch.setattr(salvage, "LOG_ROOT", log)

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(salvage.sys, "stdin", Terminal("n\n"))

    def current(_source: Path) -> None:
        return None

    def verified(_runtime: msa_delete.Runtime, _root: Path) -> tuple[list[dict[str, str]], int]:
        return ([{"path": str(tree), "directory": str(tmp_path)}], 1)

    monkeypatch.setattr(salvage, "main_is_current", current)
    monkeypatch.setattr(salvage, "verify_batch", verified)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=log,
        main_checkout=repo,
    )
    assert salvage.execute(runtime, tmp_path / "saved") == 1
    assert tree.is_dir()


def test_execute_rejects_changes_after_preparation(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos
    (tree / "tracked.txt").write_bytes(b"first")
    item = {"path": str(tree), "snapshot": salvage.snapshot(tree), "size": 10, "ignored_count": 0}
    root = tmp_path / "batch"
    root.mkdir()
    saved = root / "one"
    record = salvage.prepare_one(item, saved, salvage.Budget())
    (root / "manifest.json").write_text(
        json.dumps({"format": 1, "candidates": [record]}), encoding="utf-8"
    )
    (tree / "tracked.txt").write_bytes(b"changed")
    changed = {**item, "snapshot": salvage.snapshot(tree)}

    def changed_preview(_runtime: msa_delete.Runtime) -> dict[str, object]:
        return {"candidates": [changed]}

    monkeypatch.setattr(salvage, "preview", changed_preview)
    runtime = msa_delete.Runtime(
        repo=tree,
        protected_file=tree / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=tree,
    )
    with pytest.raises(RuntimeError, match="state changed"):
        salvage.verify_batch(runtime, root)
    assert tree.is_dir()


def test_unsupported_index_flags_are_retained(repos: tuple[Path, Path]) -> None:
    _, tree = repos
    git(tree, "update-index", "--assume-unchanged", "tracked.txt")
    with pytest.raises(ValueError, match="unsupported index flags"):
        salvage.snapshot(tree)


def test_intent_to_add_is_not_silently_lost(repos: tuple[Path, Path], tmp_path: Path) -> None:
    _, tree = repos
    (tree / "intent.txt").write_bytes(b"content")
    git(tree, "add", "--intent-to-add", "intent.txt")
    item = {"path": str(tree), "snapshot": salvage.snapshot(tree), "size": 10, "ignored_count": 0}
    with pytest.raises(RuntimeError, match="index patch does not preserve"):
        salvage.prepare_one(item, tmp_path / "saved", salvage.Budget())
    assert tree.is_dir()


def test_preview_does_not_inspect_protected_worktree(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos

    def protections(
        _manager: msa_delete.DeleteManager,
        _target: Path | None = None,
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot(paths=[msa_delete.ProtectedPath(tree, "protected")])

    def forbidden(_manager: msa_delete.DeleteManager, _target: Path) -> list[msa_delete.Worktree]:
        raise AssertionError("protected worktree must not be inspected")

    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", protections)
    monkeypatch.setattr(msa_delete.DeleteManager, "_worktree_states", forbidden)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )
    result = salvage.preview(runtime)
    assert result["kept"][str(tree)] == ["msa_delete: protected: protected"]


def test_preview_ignores_worktrees_outside_four_candidate_roots(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    outside = tmp_path / "outside-source"
    git(repo, "worktree", "add", "-b", "outside", str(outside), "main")
    (outside / "tracked.txt").write_text("outside change\n", encoding="utf-8")

    def protections(
        _manager: msa_delete.DeleteManager, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def no_recent(
        _manager: msa_delete.DeleteManager, _target: str, **_kwargs: object
    ) -> None:
        return None

    def not_recent(_target: Path) -> bool:
        return False

    def not_open(_target: Path) -> bool:
        return False

    monkeypatch.setattr(msa_delete.DeleteManager, "_collect_protections", protections)
    monkeypatch.setattr(msa_delete, "_recent_use_block", no_recent)
    monkeypatch.setattr(salvage, "recent_file", not_recent)
    monkeypatch.setattr(salvage, "is_open", not_open)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )
    result = salvage.preview(runtime)
    assert outside not in [Path(row["path"]) for row in result["candidates"]]
    assert str(outside) not in result["kept"]
    assert tree.is_dir()


def test_round_trip_crlf_file_and_permissions(repos: tuple[Path, Path], tmp_path: Path) -> None:
    repo, first_tree = repos
    (repo / ".gitattributes").write_text("*.txt text eol=crlf\n", encoding="utf-8")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-m", "line endings")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    tree = tmp_path / "crlf-source"
    git(repo, "worktree", "add", "-b", "crlf", str(tree), "main")
    del first_tree
    (tree / "tracked.txt").write_bytes(b"first\r\nsecond\r\n")
    (tree / "tracked.txt").chmod(0o600)
    original = salvage.snapshot(tree)
    item = {"path": str(tree), "snapshot": original, "size": 10, "ignored_count": 0}
    saved = tmp_path / "saved-crlf"
    salvage.prepare_one(item, saved, salvage.Budget())
    restored = tmp_path / "restored-crlf"
    salvage.restore(repo, saved, restored)
    assert salvage.snapshot(restored)["files"] == original["files"]


def test_multiple_preparations_keep_previous_batch(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    (tree / "tracked.txt").write_bytes(b"changed")
    item = {"path": str(tree), "snapshot": salvage.snapshot(tree), "size": 10, "ignored_count": 0}

    def assessed(_runtime: msa_delete.Runtime) -> dict[str, object]:
        return {"candidates": [item], "kept": {}}

    monkeypatch.setattr(salvage, "preview", assessed)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )
    first = salvage.prepare(runtime, tmp_path / "batches")
    second = salvage.prepare(runtime, tmp_path / "batches")
    assert first["manifest"] != second["manifest"]
    assert Path(first["manifest"]).is_file()
    assert Path(second["manifest"]).is_file()
    assert first["candidates"][0]["directory"] != second["candidates"][0]["directory"]
    assert salvage.verify_batch(runtime, Path(first["manifest"]))[0] == first["candidates"]


def test_prepare_uses_separate_sub_gib_batches_per_worktree(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    other = tmp_path / "second-source"
    git(repo, "worktree", "add", "-b", "task-2", str(other), "main")
    (tree / "tracked.txt").write_text("first change\n", encoding="utf-8")
    (other / "tracked.txt").write_text("second change\n", encoding="utf-8")
    candidates = [
        {"path": str(item), "snapshot": salvage.snapshot(item), "size": 10, "ignored_count": 0}
        for item in (tree, other)
    ]

    def assessed(_runtime: msa_delete.Runtime) -> dict[str, object]:
        return {"candidates": candidates, "kept": {}}

    monkeypatch.setattr(salvage, "preview", assessed)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )
    root = tmp_path / "split-batches"
    result = salvage.prepare(runtime, root)
    directories = [Path(row["directory"]) for row in result["candidates"]]
    assert len(directories) == 2
    assert directories[0].parent != directories[1].parent
    assert all(salvage.du_size(directory) < salvage.MAX_BATCH_BYTES for directory in directories)
    assert salvage.verify_batch(runtime, Path(result["manifest"]))[0] == result["candidates"]


def test_worktree_status_does_not_refresh_index(repos: tuple[Path, Path], tmp_path: Path) -> None:
    repo, tree = repos
    calls: list[list[str]] = []

    def runner(
        argv: list[str], *, cwd: Path | None = None, timeout: int = 30
    ) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, check=False, timeout=timeout
        )

    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
        command_runner=runner,
    )
    manager = msa_delete.DeleteManager(runtime)
    manager._worktree_states(tree)  # pyright: ignore[reportPrivateUsage]
    commands = [argv for argv in calls if "status" in argv]
    assert len(commands) == 1
    assert "--no-optional-locks" in commands[0]
    assert "core.fsmonitor=false" in commands[0]


def test_restore_imports_bundle_when_commit_is_absent(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    repo, tree = repos
    (tree / "local.txt").write_bytes(b"only in the bundle")
    git(tree, "add", "local.txt")
    git(tree, "commit", "-m", "unpublished")
    snapshot = salvage.snapshot(tree)
    item = {"path": str(tree), "snapshot": snapshot, "size": 10, "ignored_count": 0}
    saved = tmp_path / "saved-bundle"
    salvage.prepare_one(item, saved, salvage.Budget())
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    git(fresh, "init", "-b", "main")
    git(fresh, "fetch", str(repo), "refs/heads/main:refs/remotes/origin/main")
    destination = tmp_path / "fresh-restored"
    salvage.restore(fresh, saved, destination)
    assert git(destination, "rev-parse", "HEAD") == snapshot["head"]
    assert (destination / "local.txt").read_bytes() == b"only in the bundle"
