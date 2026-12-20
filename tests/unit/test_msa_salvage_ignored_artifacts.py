"""Synthetic-repository checks for Git-ignored artifacts in worktree reclaim."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from tools import msa_delete
from tools import msa_worktree_salvage as salvage

IGNORE_PATTERNS = ".task-data/\n.fable/\n.claude/\n.venv\nfrontend/dist/\n.DS_Store\n__pycache__/\n"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def ignored_lines(tree: Path) -> tuple[str, ...]:
    out = git(tree, "status", "--porcelain", "--untracked-files=all", "--ignored=matching")
    return tuple(line for line in out.splitlines() if line.startswith("!! "))


def age(tree: Path, hours: int = 72) -> None:
    stamp = time.time() - hours * 3600
    for root, dirs, files in os.walk(tree):
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in files:
            target = Path(root) / name
            if not target.is_symlink():
                os.utime(target, (stamp, stamp))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[msa_delete.Runtime, Path, Path]:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Synthetic")
    git(repo, "config", "user.email", "synthetic@example.invalid")
    (repo / "tracked.txt").write_bytes(b"original\n")
    (repo / ".gitignore").write_text(IGNORE_PATTERNS, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    tree = tmp_path / ".codex" / "worktrees" / "source"
    tree.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-b", "task", str(tree), "main")
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )
    protections = msa_delete.ProtectionSnapshot()

    def collect(_m: Any, _t: Path | None = None) -> msa_delete.ProtectionSnapshot:
        return protections

    def no_recent(_m: Any, _t: str, **_k: object) -> None:
        return None

    def closed(_t: Path) -> bool:
        return False

    def no_busy(_r: Path) -> set[str]:
        return set()

    monkeypatch.setattr(msa_delete.DeleteManager, "_collect_protections", collect)
    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", collect)
    monkeypatch.setattr(msa_delete, "_recent_use_block", no_recent)
    monkeypatch.setattr(salvage, "is_open", closed)
    monkeypatch.setattr(salvage, "busy_branches", no_busy)
    return runtime, repo, tree


def make_venv(tree: Path, *, config: bool = True) -> None:
    (tree / ".venv" / "bin").mkdir(parents=True)
    (tree / ".venv" / "bin" / "python").write_bytes(b"x")
    if config:
        (tree / ".venv" / "pyvenv.cfg").write_text("home = /x\n", encoding="utf-8")


def test_three_rebuildable_kinds_are_allowed_by_msa_delete(
    env: tuple[msa_delete.Runtime, Path, Path],
) -> None:
    runtime, _repo, tree = env
    make_venv(tree)
    (tree / "frontend" / "dist").mkdir(parents=True)
    (tree / "frontend" / "dist" / "app.js").write_text("x", encoding="utf-8")
    (tree / "sub").mkdir()
    (tree / "sub" / ".DS_Store").write_bytes(b"x")
    (tree / ".DS_Store").write_bytes(b"x")
    assert len(ignored_lines(tree)) == 4
    states = msa_delete.DeleteManager(runtime)._worktree_states(tree)  # pyright: ignore[reportPrivateUsage]
    assert states[0].ignored_artifacts == ()


def test_venv_symlink_or_missing_pyvenv_cfg_still_blocks(
    env: tuple[msa_delete.Runtime, Path, Path],
) -> None:
    runtime, _repo, tree = env
    manager = msa_delete.DeleteManager(runtime)
    make_venv(tree, config=False)
    blocked = manager._worktree_states(tree)[0].ignored_artifacts  # pyright: ignore[reportPrivateUsage]
    assert blocked == ("!! .venv/",)
    (tree / ".venv" / "pyvenv.cfg").write_text("x", encoding="utf-8")
    assert manager._worktree_states(tree)[0].ignored_artifacts == ()  # pyright: ignore[reportPrivateUsage]
    real = tree / "realvenv"
    (tree / ".venv" / "pyvenv.cfg").rename(tree / "cfg.keep")
    (tree / "cfg.keep").unlink()
    for path in sorted((tree / ".venv").rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    (tree / ".venv").rmdir()
    real.mkdir()
    (real / "pyvenv.cfg").write_text("x", encoding="utf-8")
    (tree / ".venv").symlink_to(real)
    blocked = manager._worktree_states(tree)[0].ignored_artifacts  # pyright: ignore[reportPrivateUsage]
    assert any(".venv" in line for line in blocked)


def test_other_ignored_names_and_dist_outside_frontend_still_block(
    env: tuple[msa_delete.Runtime, Path, Path],
) -> None:
    runtime, _repo, tree = env
    (tree / ".task-data").mkdir()
    (tree / ".task-data" / "a.db").write_bytes(b"a")
    (tree / ".fable").mkdir()
    (tree / ".fable" / "a").write_bytes(b"a")
    (tree / ".claude").mkdir()
    (tree / ".claude" / "a").write_bytes(b"a")
    lines = ignored_lines(tree)
    blocked = msa_delete.DeleteManager(runtime)._worktree_states(tree)[0].ignored_artifacts  # pyright: ignore[reportPrivateUsage]
    assert set(blocked) == set(lines) == {"!! .task-data/", "!! .fable/", "!! .claude/"}
    other_dist = "!! other/frontend/dist/"
    assert not msa_delete._is_ignored_regenerable_cache_entry(other_dist, tree)  # pyright: ignore[reportPrivateUsage]


def test_dist_and_ds_store_symlinks_are_not_rebuildable(
    env: tuple[msa_delete.Runtime, Path, Path],
) -> None:
    _runtime, _repo, tree = env
    target = tree / "elsewhere"
    target.mkdir()
    (tree / "frontend").mkdir()
    (tree / "frontend" / "dist").symlink_to(target)
    (tree / ".DS_Store").symlink_to(target / "nothing")
    for line in ("!! frontend/dist", "!! .DS_Store"):
        assert not msa_delete._is_ignored_regenerable_cache_entry(line, tree)  # pyright: ignore[reportPrivateUsage]
    (tree / "frontend" / "dist").unlink()
    (tree / "frontend" / "dist").mkdir()
    (tree / "frontend" / "dist" / "link").symlink_to(tree / "tracked.txt")
    assert not msa_delete._is_ignored_regenerable_cache_entry("!! frontend/dist/link", tree)  # pyright: ignore[reportPrivateUsage]


def test_salvage_packs_task_data_and_fable_and_makes_candidate(
    env: tuple[msa_delete.Runtime, Path, Path], tmp_path: Path
) -> None:
    runtime, _repo, tree = env
    (tree / ".task-data").mkdir()
    (tree / ".task-data" / "a.db").write_bytes(b"data-a")
    (tree / ".task-data" / "__pycache__").mkdir()
    (tree / ".task-data" / "__pycache__" / "m.pyc").write_bytes(b"cache")
    (tree / ".fable").mkdir()
    (tree / ".fable" / "note.md").write_bytes(b"note")
    make_venv(tree)
    age(tree)
    assert msa_delete.DeleteManager(runtime)._worktree_states(tree)[0].ignored_artifacts  # pyright: ignore[reportPrivateUsage]
    result = salvage.preview(runtime)
    assert result["kept"] == {}
    assert [row["path"] for row in result["candidates"]] == [str(tree)]
    files = result["candidates"][0]["ignored_files"]
    assert [f["path"] for f in files] == [".fable/note.md", ".task-data/a.db"]
    assert files[1]["sha256"] == hashlib.sha256(b"data-a").hexdigest()

    item = result["candidates"][0]
    saved = tmp_path / "saved"
    salvage.prepare_one(item, saved, salvage.Budget())
    meta = json.loads((saved / "meta.json").read_text(encoding="utf-8"))
    assert meta["ignored_files"] == files
    assert "ignored.tar.gz" in meta["artifacts"]


def test_limits_symlinks_and_dotdot_keep_worktree(
    env: tuple[msa_delete.Runtime, Path, Path],
) -> None:
    _runtime, _repo, tree = env
    (tree / ".task-data").mkdir()
    big = tree / ".task-data" / "big.bin"
    with big.open("wb") as output:
        output.truncate(50 * 1024**2 + 1)
    files, reasons = salvage.plan_ignored(tree, ignored_lines(tree))
    assert files == []
    assert any("over 50 MiB" in reason for reason in reasons)
    big.unlink()

    for index in range(3):
        with (tree / ".task-data" / f"part{index}.bin").open("wb") as output:
            output.truncate(40 * 1024**2)
    files, reasons = salvage.plan_ignored(tree, ignored_lines(tree))
    assert files == []
    assert reasons == ["ignored files over 100 MiB"]
    for index in range(3):
        (tree / ".task-data" / f"part{index}.bin").unlink()

    (tree / ".task-data" / "link").symlink_to(tree / "tracked.txt")
    files, reasons = salvage.plan_ignored(tree, ignored_lines(tree))
    assert files == []
    assert reasons == ["ignored symlink: .task-data/link"]
    (tree / ".task-data" / "link").unlink()

    for bad in ("!! ../outside", "!! /etc/passwd"):
        files, reasons = salvage.plan_ignored(tree, (bad,))
        assert files == []
        assert reasons == [f"ignored unsafe path: {bad}"]

    (tree / ".fable").symlink_to(tree / ".task-data")
    files, reasons = salvage.plan_ignored(tree, ("!! .fable",))
    assert files == [] and reasons == ["ignored symlink: .fable"]
    (tree / ".fable").unlink()

    (tree / ".task-data" / ".DS_Store").symlink_to(tree / "tracked.txt")
    files, reasons = salvage.plan_ignored(tree, ignored_lines(tree))
    assert files == []
    assert reasons == ["ignored symlink: .task-data/.DS_Store"]
    (tree / ".task-data" / ".DS_Store").unlink()


def test_changed_packed_file_is_skipped_at_execute_check_and_restore_matches(
    env: tuple[msa_delete.Runtime, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, repo, tree = env
    (tree / ".task-data").mkdir()
    (tree / ".task-data" / "a.db").write_bytes(b"data-a")
    age(tree)
    monkeypatch.setattr(salvage, "SALVAGE_ROOT", tmp_path / "salvage")
    root = tmp_path / "batch"
    manifest = salvage.prepare(runtime, root)
    assert [row["path"] for row in manifest["candidates"]] == [str(tree)]
    manifest_path = Path(manifest["manifest"])
    batch = salvage.assess_batch(runtime, manifest_path)
    assert len(batch.executable) == 1 and batch.skipped == []

    directory = Path(manifest["candidates"][0]["directory"])
    restored = tmp_path / "scratch" / "restored"
    restored.parent.mkdir()
    salvage.restore(repo, directory, restored)
    assert (restored / ".task-data" / "a.db").read_bytes() == b"data-a"
    meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    for entry in meta["ignored_files"]:
        assert salvage.sha(restored / entry["path"]) == entry["sha256"]

    (tree / ".task-data" / "a.db").write_bytes(b"data-B")
    age(tree)
    changed = salvage.assess_batch(runtime, manifest_path)
    assert changed.executable == []
    assert [row["reason"] for row in changed.skipped] == ["狀態已改變: 忽略檔雜湊不符"]


def test_changed_packed_file_after_confirm_is_skipped_by_execute(
    env: tuple[msa_delete.Runtime, Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _repo, tree = env
    (tree / ".task-data").mkdir()
    (tree / ".task-data" / "a.db").write_bytes(b"data-a")
    age(tree)
    monkeypatch.setattr(salvage, "SALVAGE_ROOT", tmp_path / "salvage")
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")

    def noop_main(_repo: Path) -> None:
        return None

    monkeypatch.setattr(salvage, "main_is_current", noop_main)

    class FakeStdin:
        def isatty(self) -> bool:
            return True

    def confirm_and_tamper(_stream: Any) -> str:
        (tree / ".task-data" / "a.db").write_bytes(b"tampered-after-prompt")
        age(tree)
        return "y\n"

    monkeypatch.setattr(salvage.sys, "stdin", FakeStdin())
    monkeypatch.setattr(msa_delete, "_read_confirmation", confirm_and_tamper)
    manifest = salvage.prepare(runtime, tmp_path / "batch")
    rc = salvage.execute(runtime, Path(manifest["manifest"]))
    assert rc == 1
    assert tree.exists()
    assert (tree / ".task-data" / "a.db").read_bytes() == b"tampered-after-prompt"


def test_existing_protections_are_not_relaxed(
    env: tuple[msa_delete.Runtime, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime, _repo, tree = env
    (tree / ".task-data").mkdir()
    (tree / ".task-data" / "a.db").write_bytes(b"data-a")
    # Fresh file: kept by the 48 hour rule.
    assert salvage.preview(runtime)["kept"][str(tree)] == ["file modified within 48 hours"]
    age(tree)
    assert len(salvage.preview(runtime)["candidates"]) == 1

    snapshot = msa_delete.ProtectionSnapshot(
        paths=[msa_delete.ProtectedPath(tree, "synthetic protection")]
    )

    def protect(_m: Any, _t: Path | None = None) -> msa_delete.ProtectionSnapshot:
        return snapshot

    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", protect)
    result = salvage.preview(runtime)
    assert result["candidates"] == []
    assert "protected" in result["kept"][str(tree)][0]


def test_cache_only_or_no_ignored_worktree_is_unchanged(
    env: tuple[msa_delete.Runtime, Path, Path],
) -> None:
    runtime, _repo, tree = env
    (tree / "__pycache__").mkdir()
    (tree / "__pycache__" / "m.pyc").write_bytes(b"x")
    age(tree)
    result = salvage.preview(runtime)
    assert result["candidates"] == [] and result["kept"] == {}
