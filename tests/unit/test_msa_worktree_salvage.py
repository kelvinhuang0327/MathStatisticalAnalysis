"""Synthetic-repository checks for worktree salvage."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any, cast

import pytest
from tools import msa_delete, msa_stale_clones
from tools import msa_worktree_salvage as salvage

LOCKED_REASON_PREFIX = "git 鎖定\N{FULLWIDTH COLON}"
UNSUPPORTED_REASON_PREFIX = "不支援的內容\N{FULLWIDTH COLON}"
OLD_SYNTHETIC_MTIME = 1_000_000_000.0


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def save_candidate(
    tree: Path, root: Path, size: int = 10
) -> tuple[dict[str, object], dict[str, object]]:
    root.mkdir(parents=True, exist_ok=True)
    item: dict[str, object] = {
        "path": str(tree),
        "snapshot": salvage.snapshot(tree),
        "size": size,
        "ignored_count": 0,
    }
    budget = salvage.Budget()
    record = salvage.prepare_one(item, root / f"saved-{tree.name}", budget)
    record["saved_bytes"] = budget.total
    return item, record


def write_manifest(root: Path, rows: list[dict[str, object]]) -> Path:
    path = root / "manifest.json"
    path.write_text(json.dumps({"format": 1, "candidates": rows}), encoding="utf-8")
    return path


def porcelain_listing(paths: list[Path], locked: dict[Path, str] | None = None) -> bytes:
    locks = locked or {}
    records: list[bytes] = []
    for index, path in enumerate(paths):
        fields = [
            b"worktree " + os.fsencode(path),
            f"HEAD {index:040x}".encode(),
            f"branch refs/heads/synthetic-{index}".encode(),
        ]
        if path in locks:
            fields.append(b"locked " + os.fsencode(locks[path]))
        records.append(b"\0".join(fields))
    return b"\0\0".join(records) + b"\0\0"


def fake_worktree_list(monkeypatch: pytest.MonkeyPatch, output: bytes) -> None:
    original_git = salvage.git

    def fake_git(repo: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
        if args == ("worktree", "list", "--porcelain", "-z"):
            return output
        return original_git(repo, *args, env=env)

    monkeypatch.setattr(salvage, "git", fake_git)


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def no_processes(
        paths: Collection[Path],
    ) -> dict[Path, list[msa_delete.msa_update_main.ProcessAssessment]]:
        return {path.resolve(): [] for path in paths}

    monkeypatch.setattr(
        msa_delete.msa_update_main,
        "inspect_processes_by_checkout",
        no_processes,
    )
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
    old = 1.0
    for root, dirs, files in os.walk(tree):
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in files:
            if name != ".git":
                os.utime(Path(root) / name, (old, old))
    assert not salvage.recent_file(tree)
    monkeypatch.setattr(salvage.os, "getuid", lambda: 501)
    calls: list[list[str]] = []

    def runner(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        sentinel = next(tmp_path.glob(".msa-lsof-sentinel-*"))
        output = (
            f"p{os.getpid()}\nf1\nn{sentinel}\np{os.getpid() + 1}\nf2\nn{tree / 'tracked.txt'}\n"
        )
        return subprocess.CompletedProcess(argv, 0, output, "")

    assert salvage.is_open(tree, runner=runner, sentinel_directory=tmp_path)
    assert calls == [["lsof", "-nP", "-w", "-F", "pn", "-u", "501"]]


def _lsof_runner(
    tmp_path: Path,
    *,
    names: list[tuple[int, Path]],
    returncode: int = 0,
    stderr: str = "",
    terminate: bool = True,
    omit_sentinel: bool = False,
) -> msa_stale_clones.LsofExecutor:
    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        fields: list[str] = []
        if not omit_sentinel:
            sentinel = next(tmp_path.glob(".msa-lsof-sentinel-*"))
            fields.extend(
                [
                    f"p{os.getpid()}",
                    "f1",
                    f"n{sentinel.resolve()}",
                ]
            )
        for pid, name in names:
            fields.extend([f"p{pid}", "f2", f"n{name}"])
        output = "\n".join(fields) + ("\n" if terminate and fields else "")
        return subprocess.CompletedProcess(argv, returncode, output, stderr)

    return run


def _enable_complete_lsof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(salvage.os, "getuid", lambda: 501)


def test_nonroot_per_user_lsof_listing_with_visible_sentinel_authorizes_clear(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos
    _enable_complete_lsof(monkeypatch)
    sibling = tree.with_name(tree.name + "-suffix") / "file with space.txt"
    runner = _lsof_runner(tmp_path, names=[(os.getpid() + 1, sibling)])
    assert not salvage.is_open(tree, runner=runner, sentinel_directory=tmp_path)


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (subprocess.CompletedProcess([], 1, "", ""), "非零退出碼"),
        (subprocess.CompletedProcess([], 0, "p1\nf1\nn/other\n", "warning"), "stderr"),
        (subprocess.CompletedProcess([], 0, "p1\nf1\nn/other", ""), "格式無效"),
        (subprocess.CompletedProcess([], 0, "p1\nf1\nn/other\n", ""), "哨兵"),
    ],
)
def test_lsof_incomplete_or_ambiguous_result_is_unknown(
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result: subprocess.CompletedProcess[str],
    message: str,
) -> None:
    _, tree = repos
    _enable_complete_lsof(monkeypatch)

    def runner(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, result.returncode, result.stdout, result.stderr)

    with pytest.raises(RuntimeError, match=message):
        salvage.is_open(tree, runner=runner, sentinel_directory=tmp_path)


def test_lsof_target_and_descendant_are_open_but_prefix_collision_is_clear(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos
    _enable_complete_lsof(monkeypatch)
    for target in (tree, tree / "tracked.txt", tree / "folder with space" / "期別.txt"):
        if target != tree and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("synthetic", encoding="utf-8")
        runner = _lsof_runner(tmp_path, names=[(4321, target)])
        assert salvage.is_open(tree, runner=runner, sentinel_directory=tmp_path)


def test_lsof_missing_binary_and_timeout_are_unknown(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos

    def missing(_argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("lsof")

    with pytest.raises(RuntimeError, match="找不到 lsof"):
        salvage.is_open(tree, runner=missing, sentinel_directory=tmp_path)

    _enable_complete_lsof(monkeypatch)

    def timeout(_argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired("lsof", 15)

    with pytest.raises(RuntimeError, match="逾時"):
        salvage.is_open(tree, runner=timeout, sentinel_directory=tmp_path)


def test_lsof_rechecks_worktree_identity_after_listing(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos
    _enable_complete_lsof(monkeypatch)
    moved = tree.with_name("moved-worktree")

    def replace_tree(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        tree.rename(moved)
        tree.mkdir()
        sentinel = next(tmp_path.glob(".msa-lsof-sentinel-*"))
        output = f"p{os.getpid()}\nf1\nn{sentinel.resolve()}\n"
        return subprocess.CompletedProcess(argv, 0, output, "")

    with pytest.raises(RuntimeError, match=r"查詢期間消失或被替換|path changed"):
        salvage.is_open(tree, runner=replace_tree, sentinel_directory=tmp_path)


def test_lsof_symlink_worktree_path_is_unknown(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos
    _enable_complete_lsof(monkeypatch)
    alias = tmp_path / "worktree-alias"
    alias.symlink_to(tree, target_is_directory=True)
    with pytest.raises(RuntimeError, match="worktree path is a symlink"):
        salvage.is_open(
            alias,
            runner=_lsof_runner(tmp_path, names=[]),
            sentinel_directory=tmp_path,
        )


def test_execute_does_not_remove_when_single_tree_recheck_detects_open_worktree(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    (tree / "tracked.txt").write_text("synthetic dirty worktree", encoding="utf-8")
    _, record = save_candidate(tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    def no_main(_source: Path) -> None:
        return None

    assessment = salvage.BatchAssessment(
        executable=[
            {
                "path": str(tree),
                "directory": str(record["directory"]),
                "meta_sha256": salvage.sha(Path(cast(str, record["directory"])) / "meta.json"),
            }
        ],
        skipped=[],
        new_candidates=[],
        executable_bytes=1,
        skipped_bytes=0,
        skipped_unknown_sizes=0,
        new_candidate_bytes=0,
    )
    assert (
        salvage.snapshot(tree)
        == salvage.read_meta(Path(cast(str, record["directory"])))["snapshot"]
    )
    removals: list[list[str]] = []

    def assess(
        _runtime: msa_delete.Runtime,
        _root: Path,
        *,
        scope_to_manifest: bool = False,
    ) -> salvage.BatchAssessment:
        return assessment

    def protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def allowed_review(
        _manager: salvage.ReviewManager,
        target: str,
        *,
        files_only_preview: bool = False,
    ) -> msa_delete.Decision:
        return msa_delete.Decision(True, target, Path(target), "none", None, "synthetic")

    def recent(_target: Path) -> bool:
        return False

    def open_worktree(_target: Path) -> bool:
        return True

    original_git = salvage.git

    def record_git(source: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
        if args[:2] == ("worktree", "remove"):
            removals.append(list(args))
            return b""
        return original_git(source, *args, env=env)

    monkeypatch.setattr(salvage, "assess_batch", assess)
    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", protections)
    monkeypatch.setattr(salvage.ReviewManager, "evaluate", allowed_review)
    monkeypatch.setattr(salvage, "recent_file", recent)
    monkeypatch.setattr(salvage, "is_open", open_worktree)
    monkeypatch.setattr(salvage, "main_is_current", no_main)
    monkeypatch.setattr(salvage, "git", record_git)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    with pytest.raises(RuntimeError, match="worktree protection changed before removal"):
        salvage.execute(runtime, manifest)
    assert removals == []
    assert tree.is_dir()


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


def test_preview_output_matches_pre_refactor_contract(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    (tree / "tracked.txt").write_text("synthetic dirty worktree", encoding="utf-8")

    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def allowed_review(
        _manager: salvage.ReviewManager,
        target: str,
        *,
        files_only_preview: bool = False,
    ) -> msa_delete.Decision:
        return msa_delete.Decision(True, target, Path(target), "none", None, "synthetic")

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    def no_recent_file(_target: Path) -> bool:
        return False

    def no_open_file(_target: Path) -> bool:
        return False

    def fixed_size(_target: Path) -> int:
        return 123

    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage.ReviewManager, "evaluate", allowed_review)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    monkeypatch.setattr(salvage, "recent_file", no_recent_file)
    monkeypatch.setattr(salvage, "is_open", no_open_file)
    monkeypatch.setattr(salvage, "du_size", fixed_size)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    result = salvage.preview(runtime)
    observed_at = result["observed_at"]
    result["observed_at"] = "<observed_at>"
    assert result == {
        "observed_at": "<observed_at>",
        "candidates": [
            {
                "path": str(tree),
                "snapshot": salvage.snapshot(tree),
                "size": 123,
                "ignored_count": 0,
            }
        ],
        "kept": {},
        "root_summary": [
            {
                "root": str(root),
                "registered": int(index == 0),
                "candidates": int(index == 0),
                "kept": 0,
            }
            for index, root in enumerate(salvage.candidate_roots(runtime))
        ],
    }
    assert isinstance(observed_at, str)


def test_preview_shares_conversation_and_worktree_scans(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    changed = tree / "tracked.txt"
    changed.write_text("old synthetic change\n", encoding="utf-8")
    os.utime(changed, (OLD_SYNTHETIC_MTIME, OLD_SYNTHETIC_MTIME))
    counts = {"worktree_list": 0, "conversation_scan": 0}
    original_scan = msa_delete._recent_conversation_path_matches  # pyright: ignore[reportPrivateUsage]
    original_git = salvage.git

    def count_scan(
        manager: msa_delete.DeleteManager, targets: set[str], *, now_ns: int
    ) -> tuple[set[str], str | None]:
        counts["conversation_scan"] += 1
        return original_scan(manager, targets, now_ns=now_ns)

    def count_git(
        git_repo: Path, *args: str, env: dict[str, str] | None = None
    ) -> bytes:
        if args == ("worktree", "list", "--porcelain", "-z"):
            counts["worktree_list"] += 1
        return original_git(git_repo, *args, env=env)

    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def allowed_review(
        _manager: salvage.ReviewManager,
        target: str,
        *,
        files_only_preview: bool = False,
    ) -> msa_delete.Decision:
        return msa_delete.Decision(True, target, Path(target), "none", None, "synthetic")

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    def no_recent_file(_target: Path) -> bool:
        return False

    def no_open_files(_target: Path) -> bool:
        return False

    def synthetic_du_size(_target: Path) -> int:
        return 10

    monkeypatch.setattr(msa_delete, "_recent_conversation_path_matches", count_scan)
    monkeypatch.setattr(salvage, "git", count_git)
    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage.ReviewManager, "evaluate", allowed_review)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    monkeypatch.setattr(salvage, "recent_file", no_recent_file)
    monkeypatch.setattr(salvage, "is_open", no_open_files)
    monkeypatch.setattr(salvage, "du_size", synthetic_du_size)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    result = salvage.preview(runtime, only_paths=[tree])

    assert [item["path"] for item in result["candidates"]] == [str(tree)]
    assert counts == {"worktree_list": 1, "conversation_scan": 1}


def test_review_round_refreshes_registration_after_removal_and_conversations_after_300_seconds(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    counts = {"worktree_list": 0, "conversation_scan": 0}
    original_scan = msa_delete._recent_conversation_path_matches  # pyright: ignore[reportPrivateUsage]
    original_git = salvage.git

    def count_scan(
        manager: msa_delete.DeleteManager, targets: set[str], *, now_ns: int
    ) -> tuple[set[str], str | None]:
        counts["conversation_scan"] += 1
        return original_scan(manager, targets, now_ns=now_ns)

    def count_git(
        git_repo: Path, *args: str, env: dict[str, str] | None = None
    ) -> bytes:
        if args == ("worktree", "list", "--porcelain", "-z"):
            counts["worktree_list"] += 1
        return original_git(git_repo, *args, env=env)

    monkeypatch.setattr(msa_delete, "_recent_conversation_path_matches", count_scan)
    monkeypatch.setattr(salvage, "git", count_git)
    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    review_round = salvage.ReviewRound(runtime, [tree])
    review_round.refresh_registration()
    review_round.conversation_scanned_at = time.monotonic() - 301
    review_round.ensure_recent_conversations([tree])

    assert counts == {"worktree_list": 2, "conversation_scan": 2}


def test_preview_accepts_workspace_sibling_worktrees_and_rejects_root_and_outside(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = repos
    root = repo.parent / ".worktrees"
    target = root / "candidate"
    root.mkdir()
    git(repo, "worktree", "add", "-b", "sibling-worktree", str(target), "main")
    (target / "tracked.txt").write_text("workspace sibling change\n", encoding="utf-8")
    outside = tmp_path / "outside-source"
    git(repo, "worktree", "add", "-b", "outside-source", str(outside), "main")
    (outside / "tracked.txt").write_text("outside change\n", encoding="utf-8")

    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def allowed_review(
        _manager: salvage.ReviewManager,
        target_path: str,
        *,
        files_only_preview: bool = False,
    ) -> msa_delete.Decision:
        return msa_delete.Decision(True, target_path, Path(target_path), "none", None, "synthetic")

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    def no_recent_file(_target: Path) -> bool:
        return False

    def no_open_file(_target: Path) -> bool:
        return False

    def fixed_size(_target: Path) -> int:
        return 123

    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage.ReviewManager, "evaluate", allowed_review)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    monkeypatch.setattr(salvage, "recent_file", no_recent_file)
    monkeypatch.setattr(salvage, "is_open", no_open_file)
    monkeypatch.setattr(salvage, "du_size", fixed_size)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    accepted = salvage.preview(runtime, only_paths=[target])
    root_result = salvage.preview(runtime, only_paths=[root])
    outside_result = salvage.preview(runtime, only_paths=[outside])

    assert [row["path"] for row in accepted["candidates"]] == [str(target)]
    assert root_result["kept"][str(root)] == ["worktree unavailable"]
    assert outside_result["kept"][str(outside)] == ["worktree unavailable"]
    assert next(
        row for row in accepted["root_summary"] if Path(row["root"]) == root
    ) == {
        "root": str(root),
        "registered": 1,
        "candidates": 1,
        "kept": 0,
    }


def test_preview_keeps_git_locked_worktree_from_porcelain_output(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    reason = "B649_K20_CCZ_TWO_TIED_PROFILES_R1"
    fake_worktree_list(monkeypatch, porcelain_listing([repo, tree], {tree: reason}))

    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    assessed: list[Path] = []

    def assess_unlocked_source(
        _runtime: msa_delete.Runtime, checked_tree: Path, **_kwargs: Any
    ) -> tuple[dict[str, Any] | None, list[str] | None]:
        assessed.append(checked_tree)
        if checked_tree == tree:
            pytest.fail("locked worktree must be kept before candidate assessment")
        return None, None

    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    monkeypatch.setattr(salvage, "assess_worktree", assess_unlocked_source)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    result = salvage.preview(runtime)

    assert result["candidates"] == []
    assert result["kept"] == {str(tree): [f"{LOCKED_REASON_PREFIX}{reason}"]}
    assert assessed == [repo]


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

    saved = tmp_path / "saved"
    saved.mkdir()
    assessment = salvage.BatchAssessment(
        executable=[{"path": str(tree), "directory": str(saved), "meta_sha256": "unused"}],
        skipped=[],
        new_candidates=[],
        executable_bytes=1,
        skipped_bytes=0,
        skipped_unknown_sizes=0,
        new_candidate_bytes=0,
    )

    def saved_assessment(
        _runtime: msa_delete.Runtime,
        _root: Path,
        *,
        scope_to_manifest: bool = False,
    ) -> salvage.BatchAssessment:
        return assessment

    monkeypatch.setattr(salvage, "main_is_current", current)
    monkeypatch.setattr(salvage, "assess_batch", saved_assessment)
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


def test_verify_batch_skips_only_candidate_with_changed_snapshot(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, first_tree = repos
    second_tree = tmp_path / ".codex" / "worktrees" / "second"
    second_tree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-b", "task-2", str(second_tree), "main")
    (first_tree / "tracked.txt").write_bytes(b"first")
    (second_tree / "tracked.txt").write_bytes(b"saved second")
    first_item, first_record = save_candidate(first_tree, tmp_path / "batch")
    _, second_record = save_candidate(second_tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [first_record, second_record])
    (second_tree / "tracked.txt").write_bytes(b"changed after save")
    changed_second = {
        "path": str(second_tree),
        "snapshot": salvage.snapshot(second_tree),
        "size": 10,
        "ignored_count": 0,
    }

    def changed_preview(_runtime: msa_delete.Runtime) -> dict[str, object]:
        return {"candidates": [first_item, changed_second]}

    monkeypatch.setattr(salvage, "preview", changed_preview)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )
    assessment = salvage.assess_batch(runtime, manifest)
    assert assessment.executable == [first_record]
    assert assessment.skipped == [
        {
            "path": str(second_tree),
            "reason": "狀態已改變: worktree snapshot 不符",
            "estimated_bytes": 10,
        }
    ]
    assert first_tree.is_dir()
    assert second_tree.is_dir()


def test_new_candidate_is_reported_without_invalidating_prepared_row(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos
    (tree / "tracked.txt").write_bytes(b"prepared change")
    item, record = save_candidate(tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])
    new: dict[str, object] = {
        "path": str(tmp_path / "new-worktree"),
        "snapshot": {},
        "size": 25,
        "ignored_count": 0,
    }

    def preview_with_new(_runtime: msa_delete.Runtime) -> dict[str, Any]:
        return {"candidates": [item, new]}

    monkeypatch.setattr(salvage, "preview", preview_with_new)
    runtime = msa_delete.Runtime(
        repo=tree,
        protected_file=tree / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=tree,
    )

    assessment = salvage.assess_batch(runtime, manifest)
    assert assessment.executable == [record]
    assert assessment.skipped == []
    assert assessment.new_candidates == [new]
    assert assessment.new_candidate_bytes == 25


def test_missing_saved_artifact_is_skipped_as_lost_product(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos
    (tree / "tracked.txt").write_bytes(b"prepared change")
    item, record = save_candidate(tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])
    (Path(str(record["directory"])) / "tracked.patch").unlink()

    def candidate_preview(
        _runtime: msa_delete.Runtime, *, only_paths: Collection[str | Path] | None = None
    ) -> dict[str, Any]:
        return {"candidates": [item]}

    monkeypatch.setattr(salvage, "preview", candidate_preview)
    runtime = msa_delete.Runtime(
        repo=tree,
        protected_file=tree / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=tree,
    )

    assessment = salvage.assess_batch(runtime, manifest)
    assert assessment.executable == []
    assert assessment.skipped == [{"path": str(tree), "reason": "成品遺失", "estimated_bytes": 10}]


def test_changed_saved_artifact_is_skipped_as_tampered_product(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos
    (tree / "tracked.txt").write_bytes(b"prepared change")
    item, record = save_candidate(tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])
    saved_patch = Path(str(record["directory"])) / "tracked.patch"
    saved_patch.write_bytes(saved_patch.read_bytes() + b"tampered\n")

    def candidate_preview(
        _runtime: msa_delete.Runtime, *, only_paths: Collection[str | Path] | None = None
    ) -> dict[str, Any]:
        return {"candidates": [item]}

    monkeypatch.setattr(salvage, "preview", candidate_preview)
    runtime = msa_delete.Runtime(
        repo=tree,
        protected_file=tree / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=tree,
    )

    assessment = salvage.assess_batch(runtime, manifest)

    assert assessment.executable == []
    assert assessment.skipped == [
        {
            "path": str(tree),
            "reason": "狀態已改變: 成品雜湊不符",
            "estimated_bytes": 10,
        }
    ]
    assert tree.is_dir()


def test_execute_returns_nonzero_without_removing_when_every_row_is_invalid(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, tree = repos
    (tree / "tracked.txt").write_bytes(b"prepared change")
    item, record = save_candidate(tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])
    (Path(str(record["directory"])) / "tracked.patch").unlink()

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    def candidate_preview(
        _runtime: msa_delete.Runtime, *, only_paths: Collection[str | Path] | None = None
    ) -> dict[str, Any]:
        return {"candidates": [item]}

    def no_main_check(_source: Path) -> None:
        return None

    monkeypatch.setattr(salvage, "preview", candidate_preview)
    monkeypatch.setattr(salvage, "main_is_current", no_main_check)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    runtime = msa_delete.Runtime(
        repo=tree,
        protected_file=tree / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=tree,
    )

    assert salvage.execute(runtime, manifest) == 1
    assert tree.is_dir()
    assert not (tmp_path / "logs" / "salvage.jsonl").exists()


def test_execute_removes_only_intersection_after_confirmation(
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, first_tree = repos
    second_tree = tmp_path / ".codex" / "worktrees" / "second"
    second_tree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-b", "task-2", str(second_tree), "main")
    (first_tree / "tracked.txt").write_bytes(b"first saved change")
    (second_tree / "tracked.txt").write_bytes(b"second saved change")
    first_item, first_record = save_candidate(first_tree, tmp_path / "batch")
    second_item, second_record = save_candidate(second_tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [first_record, second_record])
    new_item: dict[str, object] = {
        "path": str(tmp_path / "new-worktree"),
        "snapshot": {},
        "size": 30,
        "ignored_count": 0,
    }
    candidate_sets: list[list[dict[str, object]]] = [
        [first_item, second_item],
        [first_item, new_item],
        [first_item, new_item],
    ]
    calls = 0
    assessed_trees: list[Path] = []

    def changing_preview(
        _runtime: msa_delete.Runtime, *, only_paths: Collection[str | Path] | None = None
    ) -> dict[str, Any]:
        nonlocal calls
        result = candidate_sets[min(calls, len(candidate_sets) - 1)]
        calls += 1
        if only_paths is not None:
            requested = {str(path) for path in only_paths}
            result = [row for row in result if row.get("path") in requested]
        return {"candidates": result}

    original_assess_worktree = salvage.assess_worktree

    def record_single_tree_check(
        _runtime: msa_delete.Runtime, checked_tree: Path, **kwargs: Any
    ) -> tuple[dict[str, Any] | None, list[str] | None]:
        assessed_trees.append(checked_tree)
        return original_assess_worktree(_runtime, checked_tree, **kwargs)

    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def allowed_review(
        _manager: salvage.ReviewManager,
        target: str,
        *,
        files_only_preview: bool = False,
    ) -> msa_delete.Decision:
        return msa_delete.Decision(True, target, Path(target), "none", None, "synthetic")

    def not_recent(_manager: msa_delete.DeleteManager, _target: str, **_kwargs: object) -> None:
        return None

    def no_recent_file(_target: Path) -> bool:
        return False

    def no_open_file(_target: Path) -> bool:
        return False

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    monkeypatch.setattr(salvage, "assess_worktree", record_single_tree_check)
    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage.ReviewManager, "evaluate", allowed_review)
    monkeypatch.setattr(msa_delete, "_recent_use_block", not_recent)
    monkeypatch.setattr(salvage, "recent_file", no_recent_file)
    monkeypatch.setattr(salvage, "is_open", no_open_file)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    def no_main_check(_source: Path) -> None:
        return None

    monkeypatch.setattr(salvage, "preview", changing_preview)
    monkeypatch.setattr(salvage, "main_is_current", no_main_check)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    assert salvage.execute(runtime, manifest) == 0
    assert not first_tree.exists()
    assert second_tree.exists()
    assert calls == 2
    assert assessed_trees == [first_tree]
    output = capsys.readouterr().out
    assert "確認前核對: 可執行 2 個" in output
    assert "確認後核對: 可執行 1 個" in output
    assert "不再是候選" in output
    assert "新候選未掃描 manifest 以外的 worktree" in output
    assert "兩次核對皆可執行 1 個" in output


def test_execute_scopes_both_confirmation_scans_to_manifest_worktrees(
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, target = repos
    unrelated: list[Path] = []
    for index in range(3):
        tree = tmp_path / ".codex" / "worktrees" / f"unrelated-{index}"
        git(repo, "worktree", "add", "-b", f"unrelated-{index}", str(tree), "main")
        changed = tree / "tracked.txt"
        changed.write_text(f"unrelated change {index}\n", encoding="utf-8")
        os.utime(changed, (OLD_SYNTHETIC_MTIME, OLD_SYNTHETIC_MTIME))
        unrelated.append(tree)

    target_file = target / "tracked.txt"
    target_file.write_text("manifest change\n", encoding="utf-8")
    os.utime(target_file, (OLD_SYNTHETIC_MTIME, OLD_SYNTHETIC_MTIME))
    _item, record = save_candidate(target, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])
    checked: list[Path] = []
    original_assess = salvage.assess_worktree

    def count_assessment(
        runtime: msa_delete.Runtime,
        tree: Path,
        **kwargs: Any,
    ) -> tuple[dict[str, Any] | None, list[str] | None]:
        checked.append(tree)
        return original_assess(runtime, tree, **kwargs)

    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def allowed_review(
        _manager: salvage.ReviewManager,
        path: str,
        *,
        files_only_preview: bool = False,
    ) -> msa_delete.Decision:
        return msa_delete.Decision(True, path, Path(path), "none", None, "synthetic")

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    def no_recent_use(_manager: msa_delete.DeleteManager, _target: str, **_kwargs: object) -> None:
        return None

    def not_recent(_tree: Path) -> bool:
        return False

    def not_open(_tree: Path) -> bool:
        return False

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    def no_main_check(_source: Path) -> None:
        return None

    monkeypatch.setattr(salvage, "assess_worktree", count_assessment)
    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage.ReviewManager, "evaluate", allowed_review)
    monkeypatch.setattr(msa_delete, "_recent_use_block", no_recent_use)
    monkeypatch.setattr(salvage, "recent_file", not_recent)
    monkeypatch.setattr(salvage, "is_open", not_open)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    monkeypatch.setattr(salvage, "main_is_current", no_main_check)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    assert salvage.execute(runtime, manifest) == 0
    assert checked == [target, target, target]
    assert not target.exists()
    assert all(tree.is_dir() for tree in unrelated)
    assert "新候選未掃描 manifest 以外的 worktree" in capsys.readouterr().out


def test_scoped_assessment_skips_manifest_worktree_removed_from_registration(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    unrelated = tmp_path / ".codex" / "worktrees" / "unrelated"
    git(repo, "worktree", "add", "-b", "unrelated", str(unrelated), "main")
    (tree / "tracked.txt").write_text("saved change\n", encoding="utf-8")
    _item, record = save_candidate(tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])
    git(repo, "worktree", "remove", "--force", str(tree))
    checked: list[Path] = []

    def count_assessment(
        _runtime: msa_delete.Runtime, checked_tree: Path, **_kwargs: Any
    ) -> tuple[dict[str, Any] | None, list[str] | None]:
        checked.append(checked_tree)
        return None, ["unexpected assessment"]

    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    monkeypatch.setattr(salvage, "assess_worktree", count_assessment)
    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    assessment = salvage.assess_batch(runtime, manifest, scope_to_manifest=True)

    assert assessment.executable == []
    assert assessment.skipped == [
        {"path": str(tree), "reason": "先前已移除", "estimated_bytes": 10}
    ]
    assert checked == []


def test_execute_skips_locked_worktree_and_continues_with_other_candidate(
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, locked_tree = repos
    remaining_tree = tmp_path / ".codex" / "worktrees" / "remaining"
    remaining_tree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-b", "task-remaining", str(remaining_tree), "main")
    (locked_tree / "tracked.txt").write_bytes(b"locked saved change")
    (remaining_tree / "tracked.txt").write_bytes(b"remaining saved change")
    locked_item, locked_record = save_candidate(locked_tree, tmp_path / "batch")
    remaining_item, remaining_record = save_candidate(remaining_tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [locked_record, remaining_record])
    reason = "B649_K20_CCZ_TWO_TIED_PROFILES_R1"
    fake_worktree_list(
        monkeypatch,
        porcelain_listing([repo, locked_tree, remaining_tree], {locked_tree: reason}),
    )

    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def allowed_review(
        _manager: salvage.ReviewManager,
        target: str,
        *,
        files_only_preview: bool = False,
    ) -> msa_delete.Decision:
        return msa_delete.Decision(True, target, Path(target), "none", None, "synthetic")

    def no_recent_file(_target: Path) -> bool:
        return False

    def no_open_file(_target: Path) -> bool:
        return False

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    def candidate_preview(
        _runtime: msa_delete.Runtime, *, only_paths: Collection[str | Path] | None = None
    ) -> dict[str, Any]:
        return {"candidates": [locked_item, remaining_item]}

    def no_main_check(_source: Path) -> None:
        return None

    def no_recent_use(*_args: object, **_kwargs: object) -> None:
        return None

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(salvage, "preview", candidate_preview)
    monkeypatch.setattr(salvage, "main_is_current", no_main_check)
    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage.ReviewManager, "evaluate", allowed_review)
    monkeypatch.setattr(msa_delete, "_recent_use_block", no_recent_use)
    monkeypatch.setattr(salvage, "recent_file", no_recent_file)
    monkeypatch.setattr(salvage, "is_open", no_open_file)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    assert salvage.execute(runtime, manifest) == 0

    assert locked_tree.is_dir()
    assert not remaining_tree.exists()
    records = [
        json.loads(line)
        for line in (tmp_path / "logs" / "salvage.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    locked_record_log = next(record for record in records if record.get("path") == str(locked_tree))
    assert locked_record_log["result"] == "skipped_locked"
    assert locked_record_log["reason"] == f"{LOCKED_REASON_PREFIX}{reason}"
    assert any(
        record.get("path") == str(remaining_tree) and record.get("result") == "removed"
        for record in records
    )
    assert not any(record.get("event") == "EXECUTE_FAILED" for record in records)
    assert (
        f"重新核對 1/2 結果: 保留 Git 鎖定工作樹 {locked_tree}; {reason}"
        in capsys.readouterr().out
    )


def test_execute_logs_failure_after_partial_removal(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, first_tree = repos
    failing_tree = tmp_path / ".codex" / "worktrees" / "failing"
    failing_tree.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "-b", "task-failing", str(failing_tree), "main")
    (first_tree / "tracked.txt").write_bytes(b"first saved change")
    (failing_tree / "tracked.txt").write_bytes(b"failing saved change")
    first_item, first_record = save_candidate(first_tree, tmp_path / "batch")
    failing_item, failing_record = save_candidate(failing_tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [first_record, failing_record])
    fake_worktree_list(monkeypatch, porcelain_listing([repo, first_tree, failing_tree]))
    working_git = salvage.git

    def fail_second_removal(source: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
        if args[:2] == ("worktree", "remove") and args[-1] == str(failing_tree):
            raise RuntimeError("synthetic worktree remove failure")
        return working_git(source, *args, env=env)

    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def allowed_review(
        _manager: salvage.ReviewManager,
        target: str,
        *,
        files_only_preview: bool = False,
    ) -> msa_delete.Decision:
        return msa_delete.Decision(True, target, Path(target), "none", None, "synthetic")

    def candidate_preview(
        _runtime: msa_delete.Runtime, *, only_paths: Collection[str | Path] | None = None
    ) -> dict[str, Any]:
        return {"candidates": [first_item, failing_item]}

    def no_main_check(_source: Path) -> None:
        return None

    def no_recent_use(*_args: object, **_kwargs: object) -> None:
        return None

    def no_recent_file(_target: Path) -> bool:
        return False

    def no_open_file(_target: Path) -> bool:
        return False

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(salvage, "git", fail_second_removal)
    monkeypatch.setattr(salvage, "preview", candidate_preview)
    monkeypatch.setattr(salvage, "main_is_current", no_main_check)
    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage.ReviewManager, "evaluate", allowed_review)
    monkeypatch.setattr(msa_delete, "_recent_use_block", no_recent_use)
    monkeypatch.setattr(salvage, "recent_file", no_recent_file)
    monkeypatch.setattr(salvage, "is_open", no_open_file)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    with pytest.raises(RuntimeError, match="synthetic worktree remove failure"):
        salvage.execute(runtime, manifest)

    assert not first_tree.exists()
    assert failing_tree.is_dir()
    records = [
        json.loads(line)
        for line in (tmp_path / "logs" / "salvage.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    failure = next(record for record in records if record.get("event") == "EXECUTE_FAILED")
    assert failure["removed_count"] == 1
    assert failure["failed_path"] == str(failing_tree)
    assert failure["error"] == "RuntimeError: synthetic worktree remove failure"


@pytest.mark.parametrize(
    "change",
    [
        "protected",
        "recent",
        "open_pr",
        "overlap",
        "lsof_open",
        "lsof_sentinel",
        "lsof_truncated",
        "lsof_timeout",
    ],
)
def test_execute_rechecks_only_one_tree_and_fails_closed_before_removal(
    change: str,
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, tree = repos
    (tree / "tracked.txt").write_text("synthetic dirty worktree", encoding="utf-8")
    _, record = save_candidate(tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])
    directory = Path(cast(str, record["directory"]))
    row: dict[str, Any] = {
        "path": str(tree),
        "directory": str(directory),
        "meta_sha256": salvage.sha(directory / "meta.json"),
    }
    assessment = salvage.BatchAssessment(
        executable=[row],
        skipped=[],
        new_candidates=[],
        executable_bytes=1,
        skipped_bytes=0,
        skipped_unknown_sizes=0,
        new_candidate_bytes=0,
    )
    checked_trees: list[Path] = []
    removals: list[list[str]] = []

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    def confirmed_batch(
        _runtime: msa_delete.Runtime,
        _manifest: Path,
        *,
        scope_to_manifest: bool = False,
    ) -> salvage.BatchAssessment:
        return assessment

    def refreshed_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        if change == "protected":
            return msa_delete.ProtectionSnapshot(
                paths=[msa_delete.ProtectedPath(tree, "new protection")]
            )
        if change == "open_pr":
            return msa_delete.ProtectionSnapshot(open_pr_branches={"task"})
        return msa_delete.ProtectionSnapshot()

    original_assess_worktree = salvage.assess_worktree
    original_is_open = salvage.is_open

    def record_single_tree_check(
        _runtime: msa_delete.Runtime, checked_tree: Path, **kwargs: Any
    ) -> tuple[dict[str, Any] | None, list[str] | None]:
        checked_trees.append(checked_tree)
        return original_assess_worktree(_runtime, checked_tree, **kwargs)

    original_git = salvage.git

    def record_git(source: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
        if args[:2] == ("worktree", "remove"):
            removals.append(list(args))
            return b""
        return original_git(source, *args, env=env)

    def no_main_check(_source: Path) -> None:
        return None

    def fail_if_full_preview(
        _runtime: msa_delete.Runtime, *, only_paths: Collection[str | Path] | None = None
    ) -> dict[str, Any]:
        pytest.fail("full preview called")

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    def changed_recent_file(_target: Path) -> bool:
        return change == "recent"

    def fail_closed_open_check(_target: Path) -> bool:
        if change.startswith("lsof_"):
            monkeypatch.setattr(salvage.os, "getuid", lambda: 501)
            if change == "lsof_open":
                runner = _lsof_runner(tmp_path, names=[(os.getpid() + 1, tree / "tracked.txt")])
            elif change == "lsof_sentinel":
                runner = _lsof_runner(tmp_path, names=[], omit_sentinel=True)
            elif change == "lsof_truncated":
                runner = _lsof_runner(tmp_path, names=[], terminate=False)
            else:

                def timeout(
                    _argv: list[str], **_kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    raise subprocess.TimeoutExpired("lsof", 15)

                runner = timeout
            return original_is_open(_target, runner=runner, sentinel_directory=tmp_path)
        return False

    def no_recent_use(*_args: object, **_kwargs: object) -> None:
        return None

    def overlapping_worktrees(_source: Path) -> list[Path]:
        return [repo, tree, tree / "nested"]

    monkeypatch.setattr(salvage, "assess_batch", confirmed_batch)
    monkeypatch.setattr(salvage, "main_is_current", no_main_check)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    monkeypatch.setattr(salvage, "preview", fail_if_full_preview)
    monkeypatch.setattr(salvage, "assess_worktree", record_single_tree_check)
    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", refreshed_protections)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    monkeypatch.setattr(salvage, "recent_file", changed_recent_file)
    monkeypatch.setattr(salvage, "is_open", fail_closed_open_check)
    monkeypatch.setattr(msa_delete, "_recent_use_block", no_recent_use)
    monkeypatch.setattr(salvage, "git", record_git)
    if change == "overlap":
        monkeypatch.setattr(salvage, "worktrees", overlapping_worktrees)

    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )
    with pytest.raises(RuntimeError, match="worktree protection changed before removal"):
        salvage.execute(runtime, manifest)

    assert checked_trees == [tree]
    assert removals == []
    assert tree.is_dir()


@pytest.mark.parametrize(
    "change",
    [
        "new_untracked",
        "head_changed",
        "open_file",
        "recent_conversation",
        "saved_hash",
        "scan_failure",
    ],
)
def test_confirmation_round_blocks_new_changes_and_scan_failures(
    change: str,
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, tree = repos
    changed = tree / "tracked.txt"
    changed.write_text("synthetic dirty worktree\n", encoding="utf-8")
    os.utime(changed, (OLD_SYNTHETIC_MTIME, OLD_SYNTHETIC_MTIME))
    _, record = save_candidate(tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])
    confirmed = False
    main_checks = 0
    scan_calls = 0
    original_conversation_scan = msa_delete._recent_conversation_path_matches  # pyright: ignore[reportPrivateUsage]

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    def main_is_current(_source: Path) -> None:
        nonlocal confirmed, main_checks
        main_checks += 1
        if main_checks != 2:
            return
        confirmed = True
        if change == "new_untracked":
            (tree / "new-after-confirmation.txt").write_text("new\n", encoding="utf-8")
        elif change == "head_changed":
            (tree / "head-change.txt").write_text("new commit\n", encoding="utf-8")
            git(tree, "add", "head-change.txt")
            git(tree, "commit", "-m", "change head after confirmation")
        elif change == "recent_conversation":
            session = tmp_path / ".codex" / "sessions" / "rollout-recent.jsonl"
            session.parent.mkdir(parents=True, exist_ok=True)
            session.write_text(
                json.dumps({"payload": {"cwd": str(tree)}}) + "\n",
                encoding="utf-8",
            )
        elif change == "saved_hash":
            Path(cast(str, record["directory"]), "tracked.patch").write_bytes(
                b"changed saved artifact"
            )

    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def conversation_scan(
        manager: msa_delete.DeleteManager, targets: set[str], *, now_ns: int
    ) -> tuple[set[str], str | None]:
        nonlocal scan_calls
        scan_calls += 1
        if change == "scan_failure" and confirmed:
            return set(), "synthetic conversation scan failure"
        return original_conversation_scan(manager, targets, now_ns=now_ns)

    def recent_use_block(
        manager: msa_delete.DeleteManager,
        target: str,
        **_kwargs: object,
    ) -> str | None:
        if change == "recent_conversation" and target in manager.recent_conversation_paths:
            return "synthetic recent conversation"
        return None

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    def no_recent_file(_target: Path) -> bool:
        return False

    def changed_open_file(_target: Path) -> bool:
        return change == "open_file" and confirmed

    monkeypatch.setattr(salvage, "main_is_current", main_is_current)
    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    monkeypatch.setattr(salvage, "recent_file", no_recent_file)
    monkeypatch.setattr(
        salvage,
        "is_open",
        changed_open_file,
    )
    monkeypatch.setattr(msa_delete, "_recent_conversation_path_matches", conversation_scan)
    monkeypatch.setattr(msa_delete, "_recent_use_block", recent_use_block)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")
    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    runtime = msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )

    if change == "scan_failure":
        with pytest.raises(RuntimeError, match="synthetic conversation scan failure"):
            salvage.execute(runtime, manifest)
    else:
        assert salvage.execute(runtime, manifest) == 1

    assert main_checks == 2
    assert tree.is_dir()
    assert scan_calls == 2


def test_execute_resumes_same_manifest_after_sigkill_at_tenth_removal(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    repo, first_tree = repos
    trees = [first_tree]
    batch_root = tmp_path / "batch"
    batch_root.mkdir()
    records: list[dict[str, object]] = []
    snapshot_value: dict[str, object] = {
        "head": "synthetic-head",
        "branch": None,
        "files": {},
        "index_sha256": "0" * 64,
        "untracked": [],
    }
    artifact_names = ("tracked.patch", "index.patch", "unstaged.patch", "untracked.tar.gz")
    for index in range(30):
        if index == 0:
            tree = first_tree
        else:
            tree = tmp_path / ".codex" / "worktrees" / f"candidate-{index:02d}"
            git(repo, "worktree", "add", "-b", f"task-{index:02d}", str(tree), "main")
            trees.append(tree)
        saved = batch_root / f"saved-{index:02d}"
        saved.mkdir()
        artifacts: dict[str, str] = {}
        for name in artifact_names:
            artifact = saved / name
            artifact.write_bytes(b"")
            artifacts[name] = salvage.sha(artifact)
        meta: dict[str, object] = {
            "format": 1,
            "path": str(tree),
            "snapshot": snapshot_value,
            "du_bytes": 10,
            "ignored_count": 0,
            "ignored_files": [],
            "created_at": "synthetic",
            "artifacts": artifacts,
        }
        meta_path = saved / "meta.json"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        records.append(
            {
                "path": str(tree),
                "directory": str(saved),
                "meta_sha256": salvage.sha(meta_path),
            }
        )
    manifest = write_manifest(batch_root, records)
    logs = tmp_path / "logs"
    runner_script = tmp_path / "runner.py"
    runner_script.write_text(
        """
import io
import os
import signal
import sys
from pathlib import Path
from tools import msa_delete
from tools import msa_worktree_salvage as salvage

class Terminal(io.StringIO):
    def isatty(self):
        return True

repo, home, manifest, log_root, mode = map(Path, sys.argv[1:6])
runtime = msa_delete.Runtime(
    repo=repo,
    protected_file=repo / "protected",
    home=home,
    trash=home / "trash",
    log_root=log_root,
    main_checkout=repo,
)
snapshot_value = {
    "head": "synthetic-head",
    "branch": None,
    "files": {},
    "index_sha256": "0000000000000000000000000000000000000000000000000000000000000000",
    "untracked": [],
}
salvage.main_is_current = lambda _source: None
salvage.ProtectionDiscovery._collect_protections = (
    lambda _manager, _target=None: msa_delete.ProtectionSnapshot()
)
salvage.ReviewManager.evaluate = lambda _manager, target, files_only_preview=False: (
    msa_delete.Decision(True, target, Path(target), "none", None, "synthetic")
)
salvage.busy_branches = lambda _root: set()
salvage.recent_file = lambda _target: False
salvage.is_open = lambda _target: False
salvage.du_size = lambda _target: 10
salvage.snapshot = lambda _tree: snapshot_value
salvage.assess_worktree = lambda _runtime, tree, **_kwargs: (
    {
        "path": str(tree),
        "snapshot": snapshot_value,
        "size": 10,
        "ignored_count": 0,
    },
    None,
)
salvage.LOG_ROOT = log_root
salvage.sys.stdin = Terminal("y\\n")

if mode.name == "kill":
    original_append = salvage.append_salvage_record
    removed = [0]
    def append_and_kill(record):
        original_append(record)
        if record.get("result") == "removed":
            removed[0] += 1
            if removed[0] == 10:
                os.kill(os.getpid(), signal.SIGKILL)
    salvage.append_salvage_record = append_and_kill

salvage.execute(runtime, manifest)
""",
        encoding="utf-8",
    )
    worktree_root = Path(salvage.__file__).resolve().parents[1]
    child_env = os.environ.copy()
    prior_pythonpath = child_env.get("PYTHONPATH", "")
    child_env["PYTHONPATH"] = str(worktree_root) + os.pathsep + prior_pythonpath

    killed = subprocess.run(
        [
            sys.executable,
            str(runner_script),
            str(repo),
            str(tmp_path),
            str(manifest),
            str(logs),
            "kill",
        ],
        cwd=worktree_root,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert killed.returncode == -signal.SIGKILL
    assert sum(not tree.exists() for tree in trees) == 10
    assert sum(tree.exists() for tree in trees) == 20

    resumed = subprocess.run(
        [
            sys.executable,
            str(runner_script),
            str(repo),
            str(tmp_path),
            str(manifest),
            str(logs),
            "resume",
        ],
        cwd=worktree_root,
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    assert all(not tree.exists() for tree in trees)
    removal_records = [
        json.loads(line)
        for line in (logs / "salvage.jsonl").read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("result") == "removed"
    ]
    removal_paths = [record["path"] for record in removal_records]
    assert len(removal_records) == 30
    assert len(set(removal_paths)) == 30
    assert "先前已移除" in resumed.stdout
    listed = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert listed.count("worktree ") == 1


def test_unsupported_index_flags_are_retained(repos: tuple[Path, Path]) -> None:
    _, tree = repos
    git(tree, "update-index", "--assume-unchanged", "tracked.txt")
    with pytest.raises(ValueError, match="unsupported index flags"):
        salvage.snapshot(tree)


def test_intent_to_add_is_not_silently_lost(repos: tuple[Path, Path]) -> None:
    _, tree = repos
    (tree / "intent.txt").write_bytes(b"content")
    git(tree, "add", "--intent-to-add", "intent.txt")
    with pytest.raises(ValueError, match="intent-to-add index entries are unsupported"):
        salvage.snapshot(tree)
    assert tree.is_dir()


def _make_runtime(repo: Path, tmp_path: Path) -> msa_delete.Runtime:
    return msa_delete.Runtime(
        repo=repo,
        protected_file=repo / "protected",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )


def _stub_clean_preview_env(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_protections(
        _manager: salvage.ProtectionDiscovery, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot()

    def allowed_review(
        _manager: salvage.ReviewManager,
        target: str,
        *,
        files_only_preview: bool = False,
    ) -> msa_delete.Decision:
        return msa_delete.Decision(True, target, Path(target), "none", None, "synthetic")

    def no_busy_branches(_root: Path) -> set[str]:
        return set()

    def no_recent_file(_target: Path) -> bool:
        return False

    def no_open_file(_target: Path) -> bool:
        return False

    def fixed_size(_target: Path) -> int:
        return 123

    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(salvage.ReviewManager, "evaluate", allowed_review)
    monkeypatch.setattr(salvage, "busy_branches", no_busy_branches)
    monkeypatch.setattr(salvage, "recent_file", no_recent_file)
    monkeypatch.setattr(salvage, "is_open", no_open_file)
    monkeypatch.setattr(salvage, "du_size", fixed_size)


def test_preview_keeps_intent_to_add_worktree_and_continues_batch(
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, first = repos
    middle = tmp_path / ".codex" / "worktrees" / "middle"
    last = tmp_path / ".codex" / "worktrees" / "last"
    git(repo, "worktree", "add", "-b", "task-middle", str(middle), "main")
    git(repo, "worktree", "add", "-b", "task-last", str(last), "main")
    for tree in (first, middle, last):
        (tree / "tracked.txt").write_text(f"changed in {tree.name}\n", encoding="utf-8")
    (middle / "intent.txt").write_text("intent content\n", encoding="utf-8")
    git(middle, "add", "-N", "intent.txt")

    _stub_clean_preview_env(monkeypatch)
    runtime = _make_runtime(repo, tmp_path)

    result = salvage.preview(runtime)
    stderr = capsys.readouterr().err

    candidate_paths = {item["path"] for item in result["candidates"]}
    assert candidate_paths == {str(first), str(last)}
    assert result["kept"] == {
        str(middle): [f"{UNSUPPORTED_REASON_PREFIX}intent-to-add index entries are unsupported"]
    }
    assert "保留 1 個, 可保存 2 個, 不支援 1 個" in stderr
    assert middle.is_dir()


@pytest.mark.parametrize(
    ("kind", "expected_reason"),
    [
        ("assume_unchanged", "unsupported index flags"),
        ("submodule", "submodules are not supported"),
        ("symlink_outside", "untracked symlink leaves worktree"),
    ],
)
def test_preview_keeps_other_unsupported_content_types(
    kind: str,
    expected_reason: str,
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, bad_tree = repos
    good_tree = tmp_path / ".codex" / "worktrees" / "good"
    git(repo, "worktree", "add", "-b", "task-good", str(good_tree), "main")
    (bad_tree / "tracked.txt").write_text("changed bad\n", encoding="utf-8")
    (good_tree / "tracked.txt").write_text("changed good\n", encoding="utf-8")
    if kind == "assume_unchanged":
        git(bad_tree, "update-index", "--assume-unchanged", "tracked.txt")
        (bad_tree / "other.txt").write_text("dirty\n", encoding="utf-8")
    elif kind == "submodule":
        head_sha = git(bad_tree, "rev-parse", "HEAD")
        git(bad_tree, "update-index", "--add", "--cacheinfo", f"160000,{head_sha},submod")
    else:
        outside = tmp_path / "outside.txt"
        outside.write_text("outside\n", encoding="utf-8")
        (bad_tree / "escape-link").symlink_to(outside)

    _stub_clean_preview_env(monkeypatch)
    runtime = _make_runtime(repo, tmp_path)

    result = salvage.preview(runtime)
    stderr = capsys.readouterr().err

    assert [item["path"] for item in result["candidates"]] == [str(good_tree)]
    reasons = result["kept"][str(bad_tree)]
    assert len(reasons) == 1
    assert reasons[0].startswith(UNSUPPORTED_REASON_PREFIX)
    assert expected_reason in reasons[0]
    assert "保留 1 個, 可保存 1 個, 不支援 1 個" in stderr


@pytest.mark.parametrize(
    "failure_kind",
    [
        "main_repo_unreadable",
        "protection_error",
        "lsof_error",
        "state_error",
        "snapshot_git_error",
        "snapshot_os_error",
    ],
)
def test_preview_aborts_on_system_errors(
    failure_kind: str,
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, first = repos
    second = tmp_path / ".codex" / "worktrees" / "second"
    git(repo, "worktree", "add", "-b", "task-second", str(second), "main")
    for tree in (first, second):
        (tree / "tracked.txt").write_text(f"changed in {tree.name}\n", encoding="utf-8")

    _stub_clean_preview_env(monkeypatch)
    original_git = salvage.git

    if failure_kind == "main_repo_unreadable":

        def fail_worktree_list(
            git_repo: Path, *args: str, env: dict[str, str] | None = None
        ) -> bytes:
            if args == ("worktree", "list", "--porcelain", "-z"):
                raise RuntimeError("cannot read main repository")
            return original_git(git_repo, *args, env=env)

        monkeypatch.setattr(salvage, "git", fail_worktree_list)
    elif failure_kind == "protection_error":

        def failed_protections(
            _manager: salvage.ProtectionDiscovery, _target: Path | None = None
        ) -> msa_delete.ProtectionSnapshot:
            return msa_delete.ProtectionSnapshot(errors=["protected list unreadable"])

        monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", failed_protections)
    elif failure_kind == "lsof_error":

        def fail_lsof(target: Path) -> bool:
            if target == first:
                raise RuntimeError("cannot verify open files: lsof failed")
            return False

        monkeypatch.setattr(salvage, "is_open", fail_lsof)
    elif failure_kind == "state_error":

        def failed_state(
            _manager: msa_delete.DeleteManager, target: Path
        ) -> list[msa_delete.Worktree]:
            return [
                msa_delete.Worktree(
                    target,
                    "deadbeef",
                    "task",
                    dirty=True,
                    unpushed=False,
                    state_error="git status failed",
                )
            ]

        monkeypatch.setattr(msa_delete.DeleteManager, "_worktree_states", failed_state)
    elif failure_kind == "snapshot_git_error":

        def fail_status_v2(
            git_repo: Path, *args: str, env: dict[str, str] | None = None
        ) -> bytes:
            if git_repo == first and args[:2] == ("status", "--porcelain=v2"):
                raise RuntimeError("git status failed")
            return original_git(git_repo, *args, env=env)

        monkeypatch.setattr(salvage, "git", fail_status_v2)
    else:

        def fail_sha(_path: Path) -> str:
            raise OSError("permission denied")

        monkeypatch.setattr(salvage, "sha", fail_sha)

    runtime = _make_runtime(repo, tmp_path)
    with pytest.raises(RuntimeError):
        salvage.preview(runtime)


def test_execute_skips_unsupported_worktree_without_deleting(
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, unsupported_tree = repos
    valid_tree = tmp_path / ".codex" / "worktrees" / "valid"
    git(repo, "worktree", "add", "-b", "task-valid", str(valid_tree), "main")
    (unsupported_tree / "tracked.txt").write_bytes(b"unsupported saved change")
    (valid_tree / "tracked.txt").write_bytes(b"valid saved change")
    _, unsupported_record = save_candidate(unsupported_tree, tmp_path / "batch")
    _, valid_record = save_candidate(valid_tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [unsupported_record, valid_record])

    (unsupported_tree / "intent.txt").write_text("intent after prepare\n", encoding="utf-8")
    git(unsupported_tree, "add", "-N", "intent.txt")

    _stub_clean_preview_env(monkeypatch)
    def no_recent_use(*_args: object, **_kwargs: object) -> None:
        return None

    def no_main_check(_source: Path) -> None:
        return None

    monkeypatch.setattr(msa_delete, "_recent_use_block", no_recent_use)
    monkeypatch.setattr(salvage, "main_is_current", no_main_check)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    runtime = _make_runtime(repo, tmp_path)

    assert salvage.execute(runtime, manifest) == 0
    assert unsupported_tree.is_dir()
    assert not valid_tree.exists()
    output = capsys.readouterr().out
    assert UNSUPPORTED_REASON_PREFIX in output
    assert "intent-to-add index entries are unsupported" in output


def test_execute_single_unsupported_manifest_returns_nonzero_without_deleting(
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, unsupported_tree = repos
    (unsupported_tree / "tracked.txt").write_bytes(b"unsupported saved change")
    _, record = save_candidate(unsupported_tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])

    (unsupported_tree / "intent.txt").write_text("intent after prepare\n", encoding="utf-8")
    git(unsupported_tree, "add", "-N", "intent.txt")

    _stub_clean_preview_env(monkeypatch)
    def no_main_check(_source: Path) -> None:
        return None

    monkeypatch.setattr(salvage, "main_is_current", no_main_check)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    runtime = _make_runtime(repo, tmp_path)

    assert salvage.execute(runtime, manifest) == 1
    assert unsupported_tree.is_dir()


@pytest.mark.parametrize("stage", ["snapshot_raises", "assess_returns_unsupported"])
def test_execute_blocks_when_worktree_becomes_unsupported_before_removal(
    stage: str,
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, tree = repos
    (tree / "tracked.txt").write_text("synthetic dirty worktree\n", encoding="utf-8")
    _, record = save_candidate(tree, tmp_path / "batch")
    manifest = write_manifest(tmp_path / "batch", [record])
    directory = Path(cast(str, record["directory"]))
    saved_snapshot = salvage.read_meta(directory)["snapshot"]
    row: dict[str, Any] = {
        "path": str(tree),
        "directory": str(directory),
        "meta_sha256": salvage.sha(directory / "meta.json"),
    }
    assessment = salvage.BatchAssessment(
        executable=[row],
        skipped=[],
        new_candidates=[],
        executable_bytes=1,
        skipped_bytes=0,
        skipped_unknown_sizes=0,
        new_candidate_bytes=0,
    )
    removals: list[list[str]] = []
    original_git = salvage.git

    def record_git(source: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
        if args[:2] == ("worktree", "remove"):
            removals.append(list(args))
            return b""
        return original_git(source, *args, env=env)

    (tree / "intent.txt").write_text("intent before final recheck\n", encoding="utf-8")
    git(tree, "add", "-N", "intent.txt")

    _stub_clean_preview_env(monkeypatch)
    def confirmed_batch(*_args: object, **_kwargs: object) -> salvage.BatchAssessment:
        return assessment

    def no_main_check(_source: Path) -> None:
        return None

    def return_saved_snapshot(_target: Path) -> Any:
        return saved_snapshot

    def return_unsupported(
        *_args: object, **_kwargs: object
    ) -> tuple[dict[str, Any] | None, list[str] | None]:
        return None, [f"{UNSUPPORTED_REASON_PREFIX}intent-to-add index entries are unsupported"]

    monkeypatch.setattr(salvage, "assess_batch", confirmed_batch)
    monkeypatch.setattr(salvage, "main_is_current", no_main_check)
    monkeypatch.setattr(salvage, "git", record_git)
    monkeypatch.setattr(salvage, "LOG_ROOT", tmp_path / "logs")
    if stage == "assess_returns_unsupported":
        monkeypatch.setattr(salvage, "snapshot", return_saved_snapshot)
        monkeypatch.setattr(salvage, "assess_worktree", return_unsupported)

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(salvage.sys, "stdin", Terminal("y\n"))
    runtime = _make_runtime(repo, tmp_path)

    if stage == "snapshot_raises":
        with pytest.raises(
            salvage.UnsupportedWorktreeContentError,
            match="intent-to-add index entries are unsupported",
        ):
            salvage.execute(runtime, manifest)
    else:
        with pytest.raises(RuntimeError, match="worktree protection changed before removal"):
            salvage.execute(runtime, manifest)
    assert removals == []
    assert tree.is_dir()


@pytest.mark.parametrize("case", ["nested_only", "root_gitdir", "mixed_error"])
def test_preview_keeps_nested_invalid_gitfile_and_aborts_on_root_or_mixed_scan_error(
    case: str,
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, bad_tree = repos
    good_tree = tmp_path / ".codex" / "worktrees" / "good"
    git(repo, "worktree", "add", "-b", "task-good", str(good_tree), "main")
    (bad_tree / "tracked.txt").write_text("changed bad\n", encoding="utf-8")
    (good_tree / "tracked.txt").write_text("changed good\n", encoding="utf-8")
    nested_dir = bad_tree / ".uv-cache" / "sdists-v9"
    nested_dir.mkdir(parents=True)
    (nested_dir / ".git").write_bytes(b"")

    _stub_clean_preview_env(monkeypatch)
    fw_colon = "\N{FULLWIDTH COLON}"
    fw_semi = "\N{FULLWIDTH SEMICOLON}"
    if case == "nested_only":
        bad_reason = (
            f"無法完整確認 worktree 近期使用狀態{fw_colon}無法解析 {nested_dir} 的 gitdir{fw_colon}"
            f"fatal: invalid gitfile format: {nested_dir / '.git'}{fw_semi}跳過。"
        )
    elif case == "root_gitdir":
        bad_reason = (
            f"無法完整確認 worktree 近期使用狀態{fw_colon}無法解析 {bad_tree} 的 gitdir{fw_colon}"
            f"fatal: invalid gitfile format: {bad_tree / '.git'}{fw_semi}跳過。"
        )
    else:
        bad_reason = (
            f"無法完整確認 worktree 近期使用狀態{fw_colon}無法解析 {nested_dir} 的 gitdir{fw_colon}"
            f"fatal: invalid gitfile format: {nested_dir / '.git'}"
            f"{fw_semi}無法完整檢查工作目錄檔案時間{fw_colon}EACCES{fw_semi}跳過。"
        )

    def evaluate_with_nested_error(
        _manager: salvage.ReviewManager,
        target: str,
        *,
        files_only_preview: bool = False,
    ) -> msa_delete.Decision:
        if Path(target) == bad_tree:
            return msa_delete.Decision(False, target, Path(target), "recent_use", None, bad_reason)
        return msa_delete.Decision(True, target, Path(target), "none", None, "synthetic")

    monkeypatch.setattr(salvage.ReviewManager, "evaluate", evaluate_with_nested_error)
    runtime = _make_runtime(repo, tmp_path)

    if case == "nested_only":
        result = salvage.preview(runtime)
        stderr = capsys.readouterr().err
        assert [item["path"] for item in result["candidates"]] == [str(good_tree)]
        assert result["kept"] == {
            str(bad_tree): [
                f"{UNSUPPORTED_REASON_PREFIX}nested invalid gitfile: .uv-cache/sdists-v9/.git"
            ]
        }
        assert "保留 1 個, 可保存 1 個, 不支援 1 個" in stderr
    else:
        with pytest.raises(RuntimeError, match="worktree safety scan failed"):
            salvage.preview(runtime)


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
    scoped = salvage.preview(runtime, only_paths=[tree])
    assert scoped["kept"][str(tree)] == ["msa_delete: protected: protected"]
    assert scoped["candidates"] == []


def test_preview_ignores_worktrees_outside_candidate_roots(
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

    def no_recent(_manager: msa_delete.DeleteManager, _target: str, **_kwargs: object) -> None:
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
    scoped = salvage.preview(runtime, only_paths=[outside])
    assert scoped["candidates"] == []
    assert scoped["kept"][str(outside)] == ["worktree unavailable"]
    assert tree.is_dir()


ADDITIONAL_ROOTS = (
    ".claude/worktrees",
    ".fable/worktrees",
    "build",
    ".task-data",
    "workspace-task-data",
)


def _additional_root(repo: Path, root_name: str) -> Path:
    if root_name == "workspace-task-data":
        return repo.parent / ".task-data"
    return repo / root_name


def _allow_synthetic_review(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_protections(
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

    monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", no_protections)
    monkeypatch.setattr(msa_delete, "_recent_use_block", no_recent)
    monkeypatch.setattr(salvage, "recent_file", not_recent)
    monkeypatch.setattr(salvage, "is_open", not_open)


def _synthetic_runtime(repo: Path, tmp_path: Path) -> msa_delete.Runtime:
    return msa_delete.Runtime(
        repo=repo,
        protected_file=tmp_path / "protected-paths.txt",
        home=tmp_path,
        trash=tmp_path / "trash",
        log_root=tmp_path / "logs",
        main_checkout=repo,
    )


@pytest.mark.parametrize("root_name", ADDITIONAL_ROOTS)
def test_additional_registered_root_preview_prepare_restore_is_scoped_to_worktree(
    root_name: str,
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _existing_tree = repos
    root = _additional_root(repo, root_name)
    root.mkdir(parents=True, exist_ok=True)
    sibling = root / "keep-parent-file.txt"
    sibling.write_bytes(b"parent data must stay in place\n")
    tree = root / "registered-tree"
    git(repo, "worktree", "add", "-b", f"root-{root_name.replace('/', '-')}", str(tree), "main")
    (tree / "tracked.txt").write_bytes(f"dirty in {root_name}\n".encode())
    (tree / "new.txt").write_bytes(f"untracked in {root_name}\n".encode())
    original = salvage.snapshot(tree)
    _allow_synthetic_review(monkeypatch)
    runtime = _synthetic_runtime(repo, tmp_path)

    preview = salvage.preview(runtime)
    assert [Path(row["path"]) for row in preview["candidates"]] == [tree]
    matching_summary = next(
        row for row in preview["root_summary"] if Path(row["root"]) == root
    )
    assert matching_summary["registered"] == 1
    assert matching_summary["candidates"] == 1

    prepared = salvage.prepare(runtime, tmp_path / f"saved-{root_name.replace('/', '-')}")
    assert [row["path"] for row in prepared["candidates"]] == [str(tree)]
    saved = Path(prepared["candidates"][0]["directory"])
    restored = tmp_path / f"restored-{root_name.replace('/', '-')}"
    salvage.restore(repo, saved, restored)
    restored_snapshot = salvage.snapshot(restored)
    assert restored_snapshot["files"] == original["files"]
    assert restored_snapshot["index_sha256"] == original["index_sha256"]
    assert restored_snapshot["head"] == original["head"]
    assert root.is_dir()
    assert sibling.read_bytes() == b"parent data must stay in place\n"


def test_candidate_roots_keep_the_original_five_and_add_only_requested_locations(
    repos: tuple[Path, Path], tmp_path: Path
) -> None:
    repo, _existing_tree = repos
    runtime = _synthetic_runtime(repo, tmp_path)
    assert salvage.candidate_roots(runtime) == (
        tmp_path / ".codex/worktrees",
        repo.parent / ".task-worktrees",
        repo / ".task-worktrees",
        repo / ".worktrees",
        repo.parent / ".worktrees",
        repo / ".claude/worktrees",
        repo / ".fable/worktrees",
        repo / "build",
        repo / ".task-data",
        repo.parent / ".task-data",
    )


def test_new_roots_do_not_authorize_unregistered_or_arbitrary_paths(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _existing_tree = repos
    root = repo / "build"
    root.mkdir()
    unregistered = root / "unregistered"
    unregistered.mkdir()
    (unregistered / "tracked.txt").write_text("not a worktree\n", encoding="utf-8")
    arbitrary = tmp_path / "arbitrary-path"
    arbitrary.mkdir()
    _allow_synthetic_review(monkeypatch)
    runtime = _synthetic_runtime(repo, tmp_path)

    result = salvage.preview(runtime)
    assert str(unregistered) not in result["kept"]
    assert str(arbitrary) not in result["kept"]
    scoped = salvage.preview(runtime, only_paths=[unregistered, arbitrary])
    assert scoped["candidates"] == []
    assert scoped["kept"] == {
        str(unregistered): ["worktree unavailable"],
        str(arbitrary): ["worktree unavailable"],
    }


@pytest.mark.parametrize("protection_kind", ["protected path", "MERGE_PENDING marker"])
def test_worktree_under_protected_path_or_marker_is_kept(
    protection_kind: str,
    repos: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _existing_tree = repos
    if protection_kind == "MERGE_PENDING marker":
        root = repo / ".task-data" / "_scratch" / "holding"
    else:
        root = repo / ".task-data"
    root.mkdir(parents=True)
    tree = root / "registered-tree"
    git(
        repo,
        "worktree",
        "add",
        "-b",
        f"protected-{protection_kind.replace(' ', '-')}",
        str(tree),
        "main",
    )
    (tree / "tracked.txt").write_text("dirty but protected\n", encoding="utf-8")
    marker = root / "MERGE_PENDING.json"
    if protection_kind == "MERGE_PENDING marker":
        marker.write_text("invalid synthetic marker\n", encoding="utf-8")

    def protections(
        _manager: msa_delete.DeleteManager, _target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        return msa_delete.ProtectionSnapshot(
            paths=[
                msa_delete.ProtectedPath(
                    root,
                    protection_kind,
                )
            ]
        )

    _allow_synthetic_review(monkeypatch)
    if protection_kind != "MERGE_PENDING marker":
        monkeypatch.setattr(salvage.ProtectionDiscovery, "_collect_protections", protections)
    runtime = _synthetic_runtime(repo, tmp_path)

    result = salvage.preview(runtime)
    assert result["candidates"] == []
    reason = result["kept"][str(tree)][0]
    assert "msa_delete:" in reason
    if protection_kind == "MERGE_PENDING marker":
        assert "含待合併暫存庫" in reason
    else:
        assert reason == f"msa_delete: protected: {protection_kind}"


def test_nested_registered_worktrees_are_kept_without_touching_parent_data(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _existing_tree = repos
    root = repo / "build"
    parent_data = root / "parent-data.txt"
    root.mkdir()
    parent_data.write_bytes(b"data outside either worktree\n")
    outer = root / "outer"
    inner = outer / "inner"
    git(repo, "worktree", "add", "-b", "nested-outer", str(outer), "main")
    git(repo, "worktree", "add", "-b", "nested-inner", str(inner), "main")
    (outer / "tracked.txt").write_text("outer change\n", encoding="utf-8")
    (inner / "tracked.txt").write_text("inner change\n", encoding="utf-8")
    _allow_synthetic_review(monkeypatch)
    runtime = _synthetic_runtime(repo, tmp_path)

    result = salvage.preview(runtime)
    assert result["candidates"] == []
    assert result["kept"][str(outer)] == ["overlaps another registered worktree"]
    assert result["kept"][str(inner)] == ["overlaps another registered worktree"]
    assert parent_data.read_bytes() == b"data outside either worktree\n"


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
    assert first["candidates"][0]["directory"] == second["candidates"][0]["directory"]
    assert salvage.verify_batch(runtime, Path(first["manifest"]))[0] == first["candidates"]


def test_prepare_reuses_saved_main_that_is_ancestor_of_current_main(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    (tree / "tracked.txt").write_text("saved change\n", encoding="utf-8")
    item = {"path": str(tree), "snapshot": salvage.snapshot(tree), "size": 10, "ignored_count": 0}

    def assessed(_runtime: msa_delete.Runtime) -> dict[str, Any]:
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
    root = tmp_path / "batches"
    first = salvage.prepare(runtime, root)

    (repo / "main-advance.txt").write_text("advance main\n", encoding="utf-8")
    git(repo, "add", "main-advance.txt")
    git(repo, "commit", "-m", "advance main")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    second = salvage.prepare(runtime, root)

    assert first["candidates"][0]["directory"] == second["candidates"][0]["directory"]


def test_prepare_resaves_when_saved_main_is_not_ancestor_of_current_main(
    repos: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, tree = repos
    (tree / "tracked.txt").write_text("saved change\n", encoding="utf-8")
    item = {"path": str(tree), "snapshot": salvage.snapshot(tree), "size": 10, "ignored_count": 0}

    def assessed(_runtime: msa_delete.Runtime) -> dict[str, Any]:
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
    root = tmp_path / "batches"
    shared_base = git(repo, "rev-parse", "HEAD")
    treeish = git(repo, "rev-parse", "HEAD^{tree}")
    saved_main = git(repo, "commit-tree", treeish, "-p", shared_base, "-m", "saved main")
    git(repo, "update-ref", "refs/remotes/origin/main", saved_main)
    first = salvage.prepare(runtime, root)

    divergent_main = git(
        repo, "commit-tree", treeish, "-p", shared_base, "-m", "divergent main"
    )
    git(repo, "update-ref", "refs/remotes/origin/main", divergent_main)
    second = salvage.prepare(runtime, root)

    assert first["candidates"][0]["directory"] != second["candidates"][0]["directory"]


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
