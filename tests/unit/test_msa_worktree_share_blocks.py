from __future__ import annotations

import os
import shutil
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from tools import msa_delete, msa_worktree_salvage
from tools import msa_worktree_share_blocks as share


def _git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(key, None)
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _make_repo(tmp_path: Path, files: dict[str, bytes] | None = None) -> tuple[Path, Path]:
    repo = tmp_path / "source"
    repo.mkdir()
    _git(tmp_path, "init", "-b", "main", str(repo))
    _git(repo, "config", "user.name", "Synthetic Owner")
    _git(repo, "config", "user.email", "owner@example.invalid")
    contents = files or {"large.bin": b"a" * (512 * 1024)}
    for name, data in contents.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    _git(repo, "add", "--all")
    _git(repo, "commit", "-m", "synthetic base")
    worktree = tmp_path / "worktree"
    _git(repo, "worktree", "add", "-b", "synthetic/worktree", str(worktree), "HEAD")
    return repo, worktree


def _clone_shared(source: Path, destination: Path) -> None:
    subprocess.run(
        ["git", "clone", "--shared", str(source), str(destination)],
        check=True,
        capture_output=True,
    )


def _copy_clone(source: Path, destination: Path) -> None:
    shutil.copyfile(source, destination)


def _portable_exchange(left: Path, right: Path) -> None:
    intermediate = left.with_name(f"{left.name}.test-exchange")
    if intermediate.exists():
        raise FileExistsError(intermediate)
    os.replace(left, intermediate)
    os.replace(right, left)
    os.replace(intermediate, right)


def _enable_portable_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(share.msa_worktree_new, "_clonefile", _copy_clone)
    monkeypatch.setattr(share, "_rename_swap", _portable_exchange)


def _plan(
    repo: Path,
    worktrees: list[Path],
    *,
    private_size: Callable[[Path], int] | None = None,
) -> share.Plan:
    return share.build_plan(
        repo,
        explicit_trees=worktrees,
        private_size=private_size or (lambda path: path.stat().st_size),
    )


def _require_apfs(path: Path) -> None:
    if sys_platform() != "darwin":
        pytest.skip("APFS clone and private-size acceptance requires macOS")
    try:
        value = msa_delete.private_size_for_path(path)
    except OSError as exc:
        pytest.skip(f"tmp_path does not expose APFS private size: {exc}")
    assert value >= 0


def sys_platform() -> str:
    import sys

    return sys.platform


def test_three_git_clones_share_blocks_and_preserve_content_metadata_status(tmp_path: Path) -> None:
    _require_apfs(tmp_path)
    source, _unused = _make_repo(tmp_path, {"large.bin": os.urandom(16 * 1024 * 1024)})
    clones = [tmp_path / f"clone-{index}" for index in range(3)]
    for clone in clones:
        _clone_shared(source, clone)
    tracked = [clone / "large.bin" for clone in clones]
    before_meta = {
        path: (
            path.stat().st_mode & 0o7777,
            path.stat().st_mtime_ns,
            path.parent.stat().st_mtime_ns,
        )
        for path in tracked
    }
    before_private = sum(msa_delete.private_size_for_path(path) for path in tracked)
    before_df = share.df_available()
    plan = _plan(
        clones[0],
        clones[1:],
        private_size=msa_delete.private_size_for_path,
    )
    assert len(plan.candidates) == 2
    outcome = share.execute_plan(
        plan,
        log=tmp_path / "share.jsonl",
        object_format=share.object_format(clones[0]),
        private_size=msa_delete.private_size_for_path,
    )
    after_df = share.df_available()
    after_private = sum(msa_delete.private_size_for_path(path) for path in tracked)
    assert outcome.replaced == 2
    assert before_private > 0
    assert before_private - after_private >= before_private * 0.95
    assert outcome.changed_status == ()
    for path in tracked:
        assert path.read_bytes() == (source / "large.bin").read_bytes()
        assert _git(path.parent, "status", "--porcelain") == ""
        assert (
            path.stat().st_mode & 0o7777,
            path.stat().st_mtime_ns,
            path.parent.stat().st_mtime_ns,
        ) == before_meta[path]
    print(f"A1 df available bytes before={before_df} after={after_df}")
    print(f"A1 private bytes before={before_private} after={after_private}")


def test_hash_rejects_same_size_same_mtime_content_change(tmp_path: Path) -> None:
    repo, worktree = _make_repo(tmp_path)
    target = worktree / "large.bin"
    old_mtime = target.stat().st_mtime_ns
    target.write_bytes(b"b" * target.stat().st_size)
    os.utime(target, ns=(target.stat().st_atime_ns, old_mtime))
    plan = _plan(repo, [worktree])
    assert plan.candidates == []
    assert plan.skip_reasons["實際 Git 雜湊不符索引"] == 1
    assert target.read_bytes() == b"b" * target.stat().st_size


def test_uncommitted_file_is_never_candidate(tmp_path: Path) -> None:
    repo, worktree = _make_repo(tmp_path)
    target = worktree / "large.bin"
    target.write_bytes(b"c" * target.stat().st_size)
    _git(worktree, "add", "large.bin")
    plan = _plan(repo, [worktree])
    assert plan.candidates == []
    assert plan.skip_reasons["Git 顯示有未提交改動"] == 1
    assert target.read_bytes() == b"c" * target.stat().st_size


def test_symlink_and_hardlink_are_skipped(tmp_path: Path) -> None:
    repo, worktree = _make_repo(
        tmp_path, {"large.bin": b"d" * (512 * 1024), "other.bin": b"e" * (512 * 1024)}
    )
    target = worktree / "large.bin"
    target.unlink()
    target.symlink_to("other.bin")
    plan = _plan(repo, [worktree])
    assert all(candidate.path != target for candidate in plan.candidates)
    assert target.is_symlink()
    target.unlink()
    os.link(worktree / "other.bin", target)
    plan = _plan(repo, [worktree])
    assert all(candidate.path != target for candidate in plan.candidates)
    assert target.stat().st_nlink == 2


def test_source_change_after_hash_keeps_target_unchanged(tmp_path: Path) -> None:
    repo, worktree = _make_repo(tmp_path)
    plan = _plan(repo, [worktree])
    candidate = plan.candidates[0]
    target_before = candidate.path.read_bytes()

    def change_source(source: Path, destination: Path) -> None:
        source.write_bytes(b"z" * source.stat().st_size)
        shutil.copyfile(source, destination)

    ok, reason = share.replace_one(
        candidate,
        repo / "large.bin",
        tmp_path / "recovery.jsonl",
        share.object_format(repo),
        clone_file=change_source,
    )
    assert not ok
    assert "clone content does not match" in reason
    assert candidate.path.read_bytes() == target_before
    assert not list(candidate.path.parent.glob(f"{share.TEMP_PREFIX}*.tmp"))


def test_target_change_before_exchange_is_preserved_and_temp_is_removed(tmp_path: Path) -> None:
    repo, worktree = _make_repo(tmp_path)
    plan = _plan(repo, [worktree])
    candidate = plan.candidates[0]
    changed = b"q" * candidate.size

    def mutate(phase: str, path: Path) -> None:
        if phase == "before_exchange":
            path.write_bytes(changed)
            os.utime(path, ns=(path.stat().st_atime_ns, candidate.before.mtime_ns))

    ok, _reason = share.replace_one(
        candidate,
        repo / "large.bin",
        tmp_path / "recovery.jsonl",
        share.object_format(repo),
        clone_file=_copy_clone,
        phase_hook=mutate,
    )
    assert not ok
    assert candidate.path.read_bytes() == changed
    assert not list(candidate.path.parent.glob(f"{share.TEMP_PREFIX}*.tmp"))


def test_read_only_directory_is_skipped(tmp_path: Path) -> None:
    repo, worktree = _make_repo(tmp_path, {"folder/large.bin": b"f" * (512 * 1024)})
    folder = worktree / "folder"
    folder.chmod(0o555)
    try:
        plan = _plan(repo, [worktree])
        assert plan.candidates == []
        assert plan.skip_reasons["唯讀資料夾"] == 1
        assert (folder / "large.bin").read_bytes() == b"f" * (512 * 1024)
    finally:
        folder.chmod(0o755)


def test_protected_and_process_cwd_worktrees_are_skipped(tmp_path: Path) -> None:
    repo, worktree = _make_repo(tmp_path)
    protection = msa_delete.ProtectionSnapshot(
        paths=[msa_delete.ProtectedPath(worktree, "synthetic protected path")]
    )
    usable, reasons, _samples = share.prepare_trees(
        repo,
        selected=None,
        protection=protection,
        process_cwds=set(),
        process_error=None,
        main_repo=repo,
        guard_root=tmp_path / "scratch",
        now_ns=0,
    )
    assert usable == []
    assert reasons["受保護工作樹"] == 1
    unprotected = msa_delete.ProtectionSnapshot()
    usable, reasons, _samples = share.prepare_trees(
        repo,
        selected=None,
        protection=unprotected,
        process_cwds={worktree.resolve()},
        process_error=None,
        main_repo=repo,
        guard_root=tmp_path / "scratch",
        now_ns=0,
    )
    assert usable == []
    assert reasons["有程序工作目錄位於工作樹"] == 1


def test_salvage_snapshot_is_unchanged_after_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_portable_replacement(monkeypatch)
    repo, worktree = _make_repo(tmp_path)
    before = msa_worktree_salvage.snapshot(worktree)
    plan = _plan(repo, [worktree])
    outcome = share.execute_plan(
        plan,
        log=tmp_path / "share.jsonl",
        object_format=share.object_format(repo),
        private_size=lambda path: path.stat().st_size,
    )
    after = msa_worktree_salvage.snapshot(worktree)
    assert outcome.replaced == 1
    assert after == before


def _kill_worker(
    plan: share.Plan,
    log: Path,
    object_format: str,
    target_name: str,
    kill_phase: str,
) -> None:
    def stop(phase: str, path: Path) -> None:
        if path.name == target_name and phase == kill_phase:
            os.kill(os.getpid(), signal.SIGKILL)

    share.execute_plan(
        plan,
        log=log,
        object_format=object_format,
        private_size=lambda path: path.stat().st_size,
        phase_hook=stop,
    )


@pytest.mark.parametrize("target_index", [0, 1, 2], ids=["first", "middle", "last"])
@pytest.mark.parametrize("phase", ["before_exchange", "after_exchange"])
def test_sigkill_recovery_at_each_exchange_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_index: int,
    phase: str,
) -> None:
    _enable_portable_replacement(monkeypatch)
    repo, _unused = _make_repo(
        tmp_path,
        {f"file-{index}.bin": bytes([65 + index]) * (512 * 1024) for index in range(3)},
    )
    clone = tmp_path / "target-clone"
    _clone_shared(repo, clone)
    plan = _plan(repo, [clone])
    assert len(plan.candidates) == 3
    target_name = f"file-{target_index}.bin"
    log = tmp_path / "recovery.jsonl"
    process = (
        __import__("multiprocessing")
        .get_context("fork")
        .Process(
            target=_kill_worker,
            args=(plan, log, share.object_format(repo), target_name, phase),
        )
    )
    process.start()
    process.join(30)
    assert process.exitcode == -signal.SIGKILL
    recovered, errors = share.recover_pending(log, {clone}, share.object_format(repo))
    assert recovered == 1
    assert errors == []
    assert not list(clone.glob(f"{share.TEMP_PREFIX}*.tmp"))
    rerun = _plan(repo, [clone])
    share.execute_plan(
        rerun,
        log=log,
        object_format=share.object_format(repo),
        private_size=lambda path: path.stat().st_size,
    )
    assert _git(clone, "status", "--porcelain") == ""
    for index in range(3):
        name = f"file-{index}.bin"
        assert (clone / name).read_bytes() == (repo / name).read_bytes()
