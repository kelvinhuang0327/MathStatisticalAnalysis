# pyright: reportPrivateUsage=false
from __future__ import annotations

import io
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

import pytest
from tools import msa_stage_archive as archive
from tools import msa_stage_compress
from tools.msa_stage_compress import LsofSnapshot

from lottolab.infrastructure.persistence import replay_backfill_store

OLD_MTIME_NS = 1_700_000_000_000_000_000
TEST_NOW_NS = 1_800_000_000_000_000_000


def _database(path: Path, *, mode: int = 0o640) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        connection.executemany(
            "INSERT INTO sample(value) VALUES (?)",
            [(f"row-{index:06d}-{'x' * 120}",) for index in range(2500)],
        )
        connection.commit()
    connection.close()  # real lsof would otherwise see this process holding the file
    os.chmod(path, mode)
    os.utime(path, ns=(OLD_MTIME_NS, OLD_MTIME_NS))
    return path


@pytest.fixture
def scratch_root(tmp_path: Path) -> Path:
    root = tmp_path / "project" / ".task-data" / "_scratch"
    root.mkdir(parents=True)
    return root


@pytest.fixture
def zstd() -> str:
    executable = shutil.which("zstd")
    if executable is None:
        pytest.skip("zstd is not installed; archive/restore CLI must report that explicitly")
    return executable


def _empty_lsof(_paths: Iterable[Path], _log_dir: Path) -> LsofSnapshot:
    return LsofSnapshot(frozenset(), frozenset(), None)


def _candidate(
    path: Path,
    scratch_root: Path,
    *,
    lsof_probe: Callable[[Iterable[Path], Path], LsofSnapshot] = _empty_lsof,
    private_size: Callable[[Path], int] = lambda _path: 400 * 1024 * 1024,
) -> archive.ArchiveCandidate:
    result = archive._classify_paths(
        [path],
        scratch_root,
        scratch_root / archive.LOG_DIRECTORY_NAME,
        now_ns=TEST_NOW_NS,
        min_size=0,
        patterns=(),
        private_size=private_size,
        lsof_probe=lsof_probe,
        estimate=lambda _path, _executable: 100 * 1024,
        zstd="zstd",
    )
    return result[0]


def _archive_one(
    path: Path,
    scratch_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    zstd: str,
    free_bytes: int = 8 * archive.GIB,
    lsof_probe: Callable[[Iterable[Path], Path], LsofSnapshot] = _empty_lsof,
) -> archive.ArchiveResult:
    trash = path.parent / "task-trash"
    trash.mkdir(exist_ok=True)

    def move_to_trash(source: Path, _expected: os.stat_result) -> Path:
        destination = trash / source.name
        source.rename(destination)
        return destination

    monkeypatch.setattr(archive, "_trash_file", move_to_trash)

    def no_open_check(_path: Path, _log_dir: Path) -> None:
        return None

    monkeypatch.setattr(archive, "_fresh_open_check", no_open_check)
    return archive._archive_one(
        path,
        scratch_root,
        scratch_root / archive.LOG_DIRECTORY_NAME,
        estimated_archive_bytes=1024,
        private_bytes=20 * 1024 * 1024,
        executable=zstd,
        min_size=0,
        free_bytes=lambda _path: free_bytes,
        lsof_probe=lsof_probe,
    )


def test_preview_candidate_requires_idle_database_and_net_savings(
    scratch_root: Path,
) -> None:
    path = _database(scratch_root / "idle" / "stage.sqlite3")

    candidate = _candidate(path, scratch_root)

    assert candidate.eligible
    assert candidate.private_bytes == 400 * 1024 * 1024
    assert candidate.estimated_net_bytes == 400 * 1024 * 1024 - 100 * 1024


def test_discovery_prunes_excluded_directories(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = _database(scratch_root / "allowed" / "stage.sqlite3")
    _database(scratch_root / "active-task" / "stage.sqlite3")
    monkeypatch.setattr(archive, "DEFAULT_MIN_SIZE", 0)

    found, errors = archive._discover_paths(scratch_root, [str(scratch_root / "active-task")])

    assert errors == []
    assert found == [allowed]


def test_recent_database_is_not_archivable(scratch_root: Path) -> None:
    path = _database(scratch_root / "recent" / "stage.sqlite3")
    os.utime(path, ns=(TEST_NOW_NS, TEST_NOW_NS))

    candidate = _candidate(path, scratch_root)

    assert not candidate.eligible
    assert "24 小時" in candidate.reason


def test_private_blocks_below_minimum_net_savings_are_not_archivable(
    scratch_root: Path,
) -> None:
    path = _database(scratch_root / "shared" / "stage.sqlite3")

    candidate = _candidate(
        path,
        scratch_root,
        private_size=lambda _path: archive.MIN_NET_SAVING + 10,
    )

    assert not candidate.eligible
    assert "封存省不到空間" in candidate.reason


def test_open_file_is_not_archivable(scratch_root: Path) -> None:
    path = _database(scratch_root / "open" / "stage.sqlite3")
    opened = LsofSnapshot(frozenset(), frozenset({path.resolve()}), None)

    def opened_probe(_paths: Iterable[Path], _log_dir: Path) -> LsofSnapshot:
        return opened

    candidate = _candidate(path, scratch_root, lsof_probe=opened_probe)

    assert not candidate.eligible
    assert "程序開啟" in candidate.reason


def test_wal_sidecar_is_not_archivable(scratch_root: Path) -> None:
    path = _database(scratch_root / "wal" / "stage.sqlite3")
    Path(f"{path}-wal").write_bytes(b"wal")

    candidate = _candidate(path, scratch_root)

    assert not candidate.eligible
    assert "-wal" in candidate.reason


@pytest.mark.parametrize(
    "sidecar_name", ["holder.json", "stage.sqlite3.writer.lock", "stage.sqlite3-journal"]
)
def test_holder_journal_and_writer_lock_are_not_archivable(
    scratch_root: Path, sidecar_name: str
) -> None:
    path = _database(scratch_root / "locked" / "stage.sqlite3")
    if sidecar_name == "holder.json":
        sidecar = path.parent / sidecar_name
    else:
        sidecar = path.parent / sidecar_name
    sidecar.write_text("active", encoding="utf-8")

    candidate = _candidate(path, scratch_root)

    assert not candidate.eligible
    assert "sidecar" in candidate.reason


def test_hard_link_is_not_archivable(scratch_root: Path) -> None:
    path = _database(scratch_root / "hard-link" / "stage.sqlite3")
    os.link(path, path.with_name("second-link.sqlite3"))

    candidate = _candidate(path, scratch_root)

    assert not candidate.eligible
    assert "硬連結數" in candidate.reason


def test_sqlite_exclusive_lock_is_required(scratch_root: Path) -> None:
    path = _database(scratch_root / "sqlite-lock" / "stage.sqlite3")
    connection = sqlite3.connect(path, timeout=0, isolation_level=None)
    connection.execute("BEGIN")
    connection.execute("SELECT count(*) FROM sample").fetchone()
    try:
        candidate = _candidate(path, scratch_root)
    finally:
        connection.execute("ROLLBACK")
        connection.close()

    assert not candidate.eligible
    assert "exclusive lock" in candidate.reason


def test_data_path_is_rejected(scratch_root: Path) -> None:
    data = scratch_root.parent.parent / "data" / "db.sqlite3"
    data.parent.mkdir(parents=True)
    _database(data)

    candidate = _candidate(data, scratch_root)

    assert not candidate.eligible
    assert "data/" in candidate.reason


def test_symlink_is_rejected(scratch_root: Path) -> None:
    source = _database(scratch_root / "real" / "stage.sqlite3")
    linked = scratch_root / "linked.sqlite3"
    linked.symlink_to(source)

    candidate = _candidate(linked, scratch_root)

    assert not candidate.eligible
    assert "符號連結" in candidate.reason


def test_archive_restore_preserves_bytes_mode_time_and_sqlite_integrity(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    source = _database(scratch_root / "roundtrip" / "stage.sqlite3", mode=0o640)
    before_bytes = source.read_bytes()
    before_stat = source.stat()
    before_mode = stat.S_IMODE(before_stat.st_mode)
    before_mtime = before_stat.st_mtime_ns
    result = _archive_one(source, scratch_root, monkeypatch, zstd=zstd)

    assert result.status == "ARCHIVED"
    assert not source.exists()
    compressed = Path(f"{source}.zst")
    metadata = Path(f"{source}.archived.json")
    assert compressed.is_file() and metadata.is_file()
    restored = archive._restore_one(compressed, scratch_root, executable=zstd, min_size=0)

    assert restored.status == "RESTORED"
    assert source.read_bytes() == before_bytes
    assert stat.S_IMODE(source.stat().st_mode) == before_mode
    assert source.stat().st_mtime_ns == before_mtime
    with sqlite3.connect(f"file:{source}?mode=ro&immutable=1", uri=True) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert connection.execute("SELECT count(*) FROM sample").fetchone() == (2500,)
    assert compressed.is_file()


def test_corrupt_archive_keeps_original(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    source = _database(scratch_root / "corrupt" / "stage.sqlite3")
    original = source.read_bytes()
    real_test = archive._zstd_test

    def corrupt_after_test(path: Path, executable: str) -> None:
        real_test(path, executable)
        with path.open("r+b") as output:
            output.seek(max(0, path.stat().st_size // 2))
            output.write(b"broken")

    monkeypatch.setattr(archive, "_zstd_test", corrupt_after_test)
    result = _archive_one(source, scratch_root, monkeypatch, zstd=zstd)

    assert result.status == "FAILED"
    assert source.read_bytes() == original
    assert not Path(f"{source}.zst").exists()


def test_decompressed_sha_mismatch_keeps_original(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    source = _database(scratch_root / "wrong-hash" / "stage.sqlite3")
    original = source.read_bytes()

    def wrong_hash(_path: Path, _executable: str) -> tuple[int, str]:
        return len(original), "f" * 64

    monkeypatch.setattr(archive, "_stream_zstd_hash", wrong_hash)

    result = _archive_one(source, scratch_root, monkeypatch, zstd=zstd)

    assert result.status == "FAILED"
    assert source.read_bytes() == original


def test_source_change_during_archive_keeps_original_path(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    source = _database(scratch_root / "changed" / "stage.sqlite3")
    original = source.read_bytes()
    real_test = archive._zstd_test

    def change_after_compress(path: Path, executable: str) -> None:
        real_test(path, executable)
        with source.open("ab") as output:
            output.write(b"changed")

    monkeypatch.setattr(archive, "_zstd_test", change_after_compress)
    result = _archive_one(source, scratch_root, monkeypatch, zstd=zstd)

    assert result.status == "FAILED"
    assert source.read_bytes().startswith(original)
    assert source.read_bytes() != original
    assert not Path(f"{source}.zst").exists()


def test_low_space_keeps_original(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    source = _database(scratch_root / "low-space" / "stage.sqlite3")
    original = source.read_bytes()

    def no_open_check(_path: Path, _log_dir: Path) -> None:
        return None

    monkeypatch.setattr(archive, "_fresh_open_check", no_open_check)
    result = archive._archive_one(
        source,
        scratch_root,
        scratch_root / archive.LOG_DIRECTORY_NAME,
        estimated_archive_bytes=archive.GIB,
        private_bytes=20 * archive.GIB,
        executable=zstd,
        min_size=0,
        free_bytes=lambda _path: archive.GIB,
    )

    assert result.status == "FAILED"
    assert source.read_bytes() == original
    assert not Path(f"{source}.zst").exists()


def test_no_confirmation_keeps_original(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    source = _database(scratch_root / "no-confirm" / "stage.sqlite3")
    list_path = scratch_root / "from-list.txt"
    list_path.write_text(f"{source}\n", encoding="utf-8")

    class TtyNo(io.StringIO):
        def isatty(self) -> bool:
            return True

    output = io.StringIO()
    result = archive._main(
        ["archive", "--from-list", str(list_path), "--min-size-mib", "0"],
        stdin=TtyNo("n\n"),
        stdout=output,
        scratch_root=scratch_root,
        private_size=lambda _path: 400 * archive.MIB,
        lsof_probe=_empty_lsof,
        estimate=lambda _path, _executable: 100 * 1024,
        zstd=zstd,
    )

    assert result == 1
    assert source.exists()
    assert "已取消" in output.getvalue()


def test_interrupted_after_archive_can_resume_without_recompressing(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    source = _database(scratch_root / "resume" / "stage.sqlite3")

    def no_open_check(_path: Path, _log_dir: Path) -> None:
        return None

    def interrupted_trash(_source: Path, _expected: os.stat_result) -> Path:
        raise OSError("simulated interruption")

    monkeypatch.setattr(archive, "_fresh_open_check", no_open_check)
    monkeypatch.setattr(
        archive,
        "_trash_file",
        interrupted_trash,
    )
    first = archive._archive_one(
        source,
        scratch_root,
        scratch_root / archive.LOG_DIRECTORY_NAME,
        estimated_archive_bytes=1024,
        private_bytes=20 * archive.MIB,
        executable=zstd,
        min_size=0,
        free_bytes=lambda _path: 8 * archive.GIB,
    )
    compressed = Path(f"{source}.zst")
    first_archive = compressed.read_bytes()
    assert first.status == "FAILED"
    assert source.exists() and compressed.exists() and Path(f"{source}.archived.json").exists()

    trash = source.parent / "task-trash"
    trash.mkdir(exist_ok=True)

    def move_to_trash(path: Path, _expected: os.stat_result) -> Path:
        destination = trash / path.name
        path.rename(destination)
        return destination

    monkeypatch.setattr(archive, "_trash_file", move_to_trash)
    resumed = archive._archive_one(
        source,
        scratch_root,
        scratch_root / archive.LOG_DIRECTORY_NAME,
        estimated_archive_bytes=1024,
        private_bytes=20 * archive.MIB,
        executable=zstd,
        min_size=0,
        free_bytes=lambda _path: 8 * archive.GIB,
    )

    assert resumed.status == "ARCHIVED"
    assert not source.exists()
    assert compressed.read_bytes() == first_archive


def test_restore_refuses_existing_destination(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    source = _database(scratch_root / "existing" / "stage.sqlite3")
    _archive_one(source, scratch_root, monkeypatch, zstd=zstd)
    compressed = Path(f"{source}.zst")
    (source.parent / "task-trash").joinpath(source.name).rename(source)
    source.write_bytes(b"keep existing file")

    result = archive._restore_one(compressed, scratch_root, executable=zstd, min_size=0)

    assert result.status == "FAILED"
    assert source.read_bytes() == b"keep existing file"


def test_restore_refuses_destination_created_at_atomic_publish(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    source = _database(scratch_root / "restore-publish-race" / "stage.sqlite3")
    _archive_one(source, scratch_root, monkeypatch, zstd=zstd)
    compressed = Path(f"{source}.zst")
    (source.parent / "task-trash").joinpath(source.name).rename(source)
    source.unlink()
    real_publish = archive._publish_no_replace

    def publish_with_competing_destination(temporary: Path, destination: Path) -> None:
        destination.write_bytes(b"created by another process")
        real_publish(temporary, destination)

    monkeypatch.setattr(archive, "_publish_no_replace", publish_with_competing_destination)

    result = archive._restore_one(compressed, scratch_root, executable=zstd, min_size=0)

    assert result.status == "FAILED"
    assert source.read_bytes() == b"created by another process"


def test_corrupt_restore_archive_keeps_destination_absent(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    source = _database(scratch_root / "restore-corrupt" / "stage.sqlite3")
    _archive_one(source, scratch_root, monkeypatch, zstd=zstd)
    compressed = Path(f"{source}.zst")
    (source.parent / "task-trash").joinpath(source.name).rename(source)
    source.unlink()
    with compressed.open("ab") as output:
        output.write(b"corrupt")

    result = archive._restore_one(compressed, scratch_root, executable=zstd, min_size=0)

    assert result.status == "FAILED"
    assert not source.exists()


def test_no_zstd_is_reported_for_archive_and_restore(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(archive, "_zstd_executable", lambda: None)
    output = io.StringIO()

    result = archive._main(["archive"], stdout=output, scratch_root=scratch_root)

    assert result == 2
    assert "找不到 zstd" in output.getvalue()

    output = io.StringIO()
    result = archive._main(["restore"], stdout=output, scratch_root=scratch_root)
    assert result == 2
    assert "找不到 zstd" in output.getvalue()


def _locked_database(scratch_root: Path) -> tuple[Path, Path]:
    path = _database(scratch_root / "written" / "stage.sqlite3")
    with replay_backfill_store._acquire_writer_lock(path):
        pass  # the real writer leaves its 0-byte lock file behind
    lock = Path(f"{path}.writer.lock")
    assert lock.is_file() and lock.stat().st_size == 0
    return path, lock


def _assert_writer_refused(path: Path) -> None:
    with (
        pytest.raises(PermissionError, match="writer lock is held"),
        replay_backfill_store._acquire_writer_lock(path),
    ):
        pass


def test_unheld_writer_lock_is_archivable_and_left_untouched(scratch_root: Path) -> None:
    path, lock = _locked_database(scratch_root)
    before = lock.lstat()

    candidate = _candidate(path, scratch_root)

    assert candidate.eligible, candidate.reason
    assert "無人持有" in candidate.reason
    assert lock.lstat() == before
    with replay_backfill_store._acquire_writer_lock(path):
        pass


def test_writer_lock_held_by_another_process_blocks(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    path, lock = _locked_database(scratch_root)
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl,sys; f=open(sys.argv[1],'rb'); fcntl.flock(f, fcntl.LOCK_EX); "
            "print('READY', flush=True); sys.stdin.readline()",
            str(lock),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "READY"
        candidate = _candidate(path, scratch_root)
        result = _archive_one(path, scratch_root, monkeypatch, zstd=zstd)
    finally:
        holder.communicate("\n", timeout=30)

    assert not candidate.eligible and "持有(有人在寫)" in candidate.reason
    assert result.status == "FAILED" and "持有(有人在寫)" in result.reason
    assert path.exists() and not Path(f"{path}.zst").exists()


@pytest.mark.parametrize("access", ["readers", "writers"])
def test_open_but_unheld_writer_lock_blocks(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str, access: str
) -> None:
    path, lock = _locked_database(scratch_root)

    def lock_is_open(_paths: Iterable[Path], _log_dir: Path) -> LsofSnapshot:
        opened = frozenset({lock.resolve()})
        empty: frozenset[Path] = frozenset()
        if access == "readers":
            return LsofSnapshot(empty, opened, None)
        return LsofSnapshot(opened, empty, None)

    candidate = _candidate(path, scratch_root, lsof_probe=lock_is_open)
    result = _archive_one(path, scratch_root, monkeypatch, zstd=zstd, lsof_probe=lock_is_open)

    assert not candidate.eligible and "鎖檔被程序開啟" in candidate.reason
    assert result.status == "FAILED" and "鎖檔被程序開啟" in result.reason
    assert path.exists()


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("nonzero", "不是 0 位元組"), ("symlink", "符號連結"), ("hardlink", "硬連結數為 2")],
)
def test_unconfirmable_writer_lock_blocks(
    scratch_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    zstd: str,
    kind: str,
    expected: str,
) -> None:
    path, lock = _locked_database(scratch_root)
    if kind == "nonzero":
        lock.write_bytes(b"x")
    elif kind == "symlink":
        target = lock.with_name("elsewhere")
        lock.rename(target)
        lock.symlink_to(target)
    else:
        os.link(lock, lock.with_name("second-link"))

    candidate = _candidate(path, scratch_root)
    result = _archive_one(path, scratch_root, monkeypatch, zstd=zstd)

    assert not candidate.eligible and expected in candidate.reason
    assert result.status == "FAILED" and expected in result.reason
    assert path.exists()


def test_writer_lock_of_another_owner_blocks() -> None:
    info = os.stat_result((stat.S_IFREG | 0o644, 1, 1, 1, os.getuid() + 1, 0, 0, 0, 0, 0))

    reason = msa_stage_compress._writer_lock_file_reason(info)

    assert reason is not None and "擁有者" in reason


@pytest.mark.parametrize("starts_with_lock", [True, False])
def test_writer_lock_replaced_or_created_during_comparison_blocks(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str, starts_with_lock: bool
) -> None:
    if starts_with_lock:
        path, lock = _locked_database(scratch_root)
    else:
        path = _database(scratch_root / "never-written" / "stage.sqlite3")
        lock = Path(f"{path}.writer.lock")
    real_test = archive._zstd_test

    def swap_lock(temporary: Path, executable: str) -> None:
        real_test(temporary, executable)
        replacement = lock.with_name("replacement")
        replacement.touch()
        os.replace(replacement, lock)

    monkeypatch.setattr(archive, "_zstd_test", swap_lock)

    result = _archive_one(path, scratch_root, monkeypatch, zstd=zstd)

    assert result.status == "FAILED" and "在處理期間" in result.reason
    assert path.exists()
    assert not Path(f"{path}.zst").exists()
    assert not Path(f"{path}.archived.json").exists()


def test_writer_is_refused_until_archive_has_finished(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    path, lock = _locked_database(scratch_root)
    real_test = archive._zstd_test
    checked: list[str] = []

    def test_while_writing_is_attempted(temporary: Path, executable: str) -> None:
        _assert_writer_refused(path)
        checked.append("compressing")
        real_test(temporary, executable)

    monkeypatch.setattr(archive, "_zstd_test", test_while_writing_is_attempted)
    trash = path.parent / "trash"
    trash.mkdir()

    def move_to_trash(source: Path, _expected: os.stat_result) -> Path:
        _assert_writer_refused(path)
        checked.append("moving")
        destination = trash / source.name
        source.rename(destination)
        return destination

    def no_open_check(_path: Path, _log_dir: Path) -> None:
        return None

    monkeypatch.setattr(archive, "_trash_file", move_to_trash)
    monkeypatch.setattr(archive, "_fresh_open_check", no_open_check)

    result = archive._archive_one(
        path,
        scratch_root,
        scratch_root / archive.LOG_DIRECTORY_NAME,
        estimated_archive_bytes=1024,
        private_bytes=20 * 1024 * 1024,
        executable=zstd,
        min_size=0,
        free_bytes=lambda _path: 8 * archive.GIB,
        lsof_probe=_empty_lsof,
    )

    assert result.status == "ARCHIVED", result.reason
    assert checked == ["compressing", "moving"]
    assert lock.is_file() and lock.stat().st_size == 0
    with replay_backfill_store._acquire_writer_lock(path):
        pass


def test_archive_and_restore_cli_round_trip_with_real_lsof(
    scratch_root: Path, monkeypatch: pytest.MonkeyPatch, zstd: str
) -> None:
    if sys.platform != "darwin" or shutil.which("lsof") is None:
        pytest.skip("current-user lsof integration needs macOS and lsof")
    path, lock = _locked_database(scratch_root)
    before_bytes = path.read_bytes()
    before = path.stat()
    trash = scratch_root.parent / "trash"
    trash.mkdir()

    def move_to_trash(source: Path, _expected: os.stat_result) -> Path:
        destination = trash / source.name
        source.rename(destination)
        return destination

    monkeypatch.setattr(archive, "_trash_file", move_to_trash)

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    def run(*argv: str) -> tuple[int, str]:
        output = io.StringIO()
        code = archive._main(
            list(argv),
            stdin=Terminal("y\n"),
            stdout=output,
            scratch_root=scratch_root,
            private_size=lambda _path: 400 * 1024 * 1024,
            estimate=lambda _path, _executable: 1024,
            zstd=zstd,
        )
        return code, output.getvalue()

    listing = scratch_root / "archive-list.txt"
    listing.write_text(f"{path}\n", encoding="utf-8")
    code, output = run("archive", "--from-list", str(listing), "--min-size-mib", "0")
    assert code == 0, output
    assert not path.exists(), output

    listing.write_text(f"{path}.zst\n", encoding="utf-8")
    code, output = run("restore", "--from-list", str(listing), "--min-size-mib", "0")
    assert code == 0, output
    assert path.read_bytes() == before_bytes
    assert stat.S_IMODE(path.stat().st_mode) == stat.S_IMODE(before.st_mode)
    assert path.stat().st_mtime_ns == before.st_mtime_ns
    assert lock.is_file() and lock.stat().st_size == 0
