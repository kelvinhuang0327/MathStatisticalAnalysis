from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

WORKTREE_ROOT = Path(__file__).resolve().parents[2]
FIXED_NOW_SECONDS = 1_700_000_000.0
FIXED_NOW_NS = int(FIXED_NOW_SECONDS * 1_000_000_000)
sys.path.insert(0, str(WORKTREE_ROOT / "src"))
sys.path.insert(0, str(WORKTREE_ROOT))
import tools  # noqa: E402

tools.__path__.insert(0, str(WORKTREE_ROOT / "tools"))
from tools import msa_stage_compress as compress  # noqa: E402


def _stage_db(path: Path, *, age_hours: int = 48) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS records (value TEXT NOT NULL)")
        connection.execute("INSERT INTO records(value) VALUES (?)", ("stage-data" * 100,))
    path.chmod(0o600)
    old_time = FIXED_NOW_SECONDS - age_hours * 3600
    os.utime(path, (old_time, old_time))
    return path


def _clear_lsof() -> compress.LsofSnapshot:
    return compress.LsofSnapshot(frozenset(), frozenset(), None)


def _metadata_candidate(
    path: Path,
    scratch: Path,
    *,
    lsof: compress.LsofSnapshot | None = None,
    lock_probe: Callable[[Path], None] | None = None,
) -> compress.Candidate:
    def private_size(item: Path) -> int:
        return item.stat().st_size

    return compress.candidate(
        path,
        scratch,
        now_ns=FIXED_NOW_NS,
        lsof=lsof or _clear_lsof(),
        private_size=private_size,
        compressed_probe=lambda _item: False,
        lock_probe=lock_probe,
    )


def _copy_ditto(source: Path, destination: Path) -> subprocess.CompletedProcess[str]:
    shutil.copyfile(source, destination)
    return subprocess.CompletedProcess(args=["ditto"], returncode=0, stdout="", stderr="")


def _ditto_available(name: str) -> str | None:
    return "/usr/bin/ditto" if name == "ditto" else None


def _require_apfs_or_skip(path: Path) -> None:
    if sys.platform != "darwin":
        pytest.skip("real transparent compression requires macOS APFS")
    df_command = shutil.which("df")
    mount_command = shutil.which("mount")
    if df_command is None or mount_command is None:
        pytest.skip("cannot verify the temporary filesystem type; df or mount is unavailable")
    disk = subprocess.run(
        [df_command, "-kP", str(path)], capture_output=True, text=True, check=False
    )
    if disk.returncode != 0 or len(disk.stdout.splitlines()) < 2:
        pytest.skip(f"cannot locate the temporary filesystem mount: {disk.stderr.strip()}")
    disk_columns = disk.stdout.splitlines()[-1].split()
    if len(disk_columns) < 6:
        pytest.skip("cannot parse the temporary filesystem mount")
    device = disk_columns[0]
    mounts = subprocess.run([mount_command], capture_output=True, text=True, check=False)
    if mounts.returncode != 0:
        pytest.skip(f"cannot inspect mounted filesystems: {mounts.stderr.strip()}")
    prefix = f"{device} on "
    mount_line = next(
        (line for line in mounts.stdout.splitlines() if line.startswith(prefix)), None
    )
    if mount_line is None or " (" not in mount_line:
        pytest.skip(f"cannot identify filesystem type for {device}")
    filesystem = mount_line.split(" (", 1)[1].split(",", 1)[0].casefold()
    if filesystem != "apfs":
        pytest.skip(f"temporary filesystem is {filesystem or 'unknown'}, not APFS")


def _run_compression(
    source: Path,
    scratch: Path,
    logs: Path,
    *,
    compressed: set[Path],
    ditto: Callable[[Path, Path], subprocess.CompletedProcess[str]] = _copy_ditto,
    free: int = 4 * compress.GIB,
    replace: Callable[[Path, Path], None] = os.replace,
) -> compress.CompressionResult:
    def private_size(path: Path) -> int:
        logical = path.stat().st_size
        return logical // 2 if path in compressed else logical

    def compressed_probe(path: Path) -> bool:
        return path in compressed

    def copy(source_path: Path, destination: Path) -> subprocess.CompletedProcess[str]:
        result = ditto(source_path, destination)
        if (
            result.returncode == 0
            and result.stderr == ""
            and destination.exists()
            and getattr(copy, "mark_compressed", False)
        ):
            compressed.add(destination)
        return result

    copy.mark_compressed = True  # type: ignore[attr-defined]

    return compress.compress_one(
        source,
        scratch,
        logs,
        private_size=private_size,
        allocated_size=private_size,
        compressed_probe=compressed_probe,
        lsof_probe=lambda _paths, _log_dir: _clear_lsof(),
        free_bytes=lambda _path: free,
        ditto_copy=copy,
        replace=replace,
    )


class _TTYInput:
    def __init__(self, value: str) -> None:
        self._value = value

    def isatty(self) -> bool:
        return True

    def readline(self) -> str:
        return self._value


class _TTYOutput:
    def __init__(self) -> None:
        self.value = ""

    def isatty(self) -> bool:
        return True

    def write(self, value: str) -> int:
        self.value += value
        return len(value)

    def flush(self) -> None:
        return None


def test_candidate_checks_file_scope_and_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(
        compress.shutil,
        "which",
        _ditto_available,
    )
    good = _stage_db(scratch / "good.sqlite3")
    assert _metadata_candidate(good, scratch).eligible

    fresh = _stage_db(scratch / "fresh.db", age_hours=1)
    assert "24 小時" in _metadata_candidate(fresh, scratch).reason

    wide_mode = _stage_db(scratch / "wide.db")
    wide_mode.chmod(0o640)
    assert "權限" in _metadata_candidate(wide_mode, scratch).reason

    linked = scratch / "linked.db"
    os.link(good, linked)
    assert "硬連結" in _metadata_candidate(linked, scratch).reason

    symlink = scratch / "sym.db"
    symlink.symlink_to(good)
    assert "符號連結" in _metadata_candidate(symlink, scratch).reason

    wal_db = _stage_db(scratch / "wal.sqlite3")
    Path(f"{wal_db}-wal").write_bytes(b"pending")
    assert "-wal" in _metadata_candidate(wal_db, scratch).reason

    journal_db = _stage_db(scratch / "journal.sqlite3")
    Path(f"{journal_db}-journal").write_bytes(b"pending")
    assert "-journal" in _metadata_candidate(journal_db, scratch).reason

    holder_db = _stage_db(scratch / "holder.sqlite3")
    Path(f"{holder_db}.holder.json").write_text("{}", encoding="utf-8")
    assert "holder.json" in _metadata_candidate(holder_db, scratch).reason

    lock_db = _stage_db(scratch / "locked.sqlite3")
    Path(f"{lock_db}.writer.lock").write_bytes(b"locked")
    assert "寫入鎖" in _metadata_candidate(lock_db, scratch).reason

    outside = _stage_db(tmp_path / "outside.sqlite3")
    assert "不在專案" in _metadata_candidate(outside, scratch).reason

    project = tmp_path / "project"
    project_scratch = project / ".task-data" / "_scratch"
    project_scratch.mkdir(parents=True)
    formal = _stage_db(project / "data" / "formal.sqlite3")
    assert "正式 data/" in _metadata_candidate(formal, project_scratch).reason

    writer = _stage_db(scratch / "writer.sqlite3")
    blocked = _metadata_candidate(
        writer,
        scratch,
        lsof=compress.LsofSnapshot(frozenset({writer.resolve()}), frozenset(), None),
    )
    assert not blocked.eligible and "lsof" in blocked.reason


def test_begin_exclusive_rejects_sqlite_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    database = _stage_db(scratch / "writer.sqlite3")
    monkeypatch.setattr(
        compress.shutil,
        "which",
        _ditto_available,
    )
    writer = sqlite3.connect(database, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        candidate = _metadata_candidate(database, scratch, lock_probe=None)
        assert not candidate.eligible
        assert "BEGIN EXCLUSIVE" in candidate.reason
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_successful_replacement_preserves_bytes_permissions_and_mtime(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    logs = scratch / "msa_stage_compress_log"
    source = _stage_db(scratch / "copy.sqlite3")
    before_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    before_stat = source.stat()
    compressed: set[Path] = set()

    result = _run_compression(source, scratch, logs, compressed=compressed)

    after_stat = source.stat()
    assert result.status == "COMPRESSED"
    assert result.before_sha256 == before_hash == hashlib.sha256(source.read_bytes()).hexdigest()
    assert stat.S_IMODE(after_stat.st_mode) == stat.S_IMODE(before_stat.st_mode)
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns
    with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
    assert not list(scratch.glob(".*.msa-stage-compress-*.tmp"))


def test_zero_exit_without_compressed_flag_keeps_source(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    source = _stage_db(scratch / "copy.sqlite3")
    before = source.read_bytes()
    result = compress.compress_one(
        source,
        scratch,
        scratch / "msa_stage_compress_log",
        private_size=lambda path: path.stat().st_size,
        compressed_probe=lambda _path: False,
        lsof_probe=lambda _paths, _logs: _clear_lsof(),
        free_bytes=lambda _path: 4 * compress.GIB,
        ditto_copy=_copy_ditto,
    )
    assert result.status == "SKIP"
    assert "UF_COMPRESSED" in result.reason
    assert source.read_bytes() == before
    assert not list(scratch.glob(".*.msa-stage-compress-*.tmp"))


def test_less_than_thirty_percent_private_reduction_keeps_source(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    source = _stage_db(scratch / "copy.sqlite3")
    before = source.read_bytes()
    compressed: set[Path] = set()

    def private_size(path: Path) -> int:
        logical = path.stat().st_size
        return logical * 9 // 10 if path in compressed else logical

    def fake_ditto(source_path: Path, destination: Path) -> subprocess.CompletedProcess[str]:
        result = _copy_ditto(source_path, destination)
        compressed.add(destination)
        return result

    result = compress.compress_one(
        source,
        scratch,
        scratch / "log",
        private_size=private_size,
        allocated_size=private_size,
        compressed_probe=lambda path: path in compressed,
        lsof_probe=lambda _paths, _log: _clear_lsof(),
        free_bytes=lambda _path: 4 * compress.GIB,
        ditto_copy=fake_ditto,
    )
    assert result.status == "SKIP"
    assert "減少不到三成" in result.reason
    assert source.read_bytes() == before


def test_different_content_keeps_source(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    source = _stage_db(scratch / "copy.sqlite3")
    before = source.read_bytes()
    compressed: set[Path] = set()

    def wrong_copy(source_path: Path, destination: Path) -> subprocess.CompletedProcess[str]:
        shutil.copyfile(source_path, destination)
        data = bytearray(destination.read_bytes())
        data[-1] ^= 1
        destination.write_bytes(data)
        compressed.add(destination)
        return subprocess.CompletedProcess(args=["ditto"], returncode=0, stdout="", stderr="")

    result = _run_compression(
        source, scratch, scratch / "log", compressed=compressed, ditto=wrong_copy
    )
    assert result.status == "SKIP"
    assert "SHA-256" in result.reason
    assert source.read_bytes() == before


def test_source_changed_during_copy_is_not_replaced(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    source = _stage_db(scratch / "copy.sqlite3")
    compressed: set[Path] = set()

    def changed_copy(source_path: Path, destination: Path) -> subprocess.CompletedProcess[str]:
        shutil.copyfile(source_path, destination)
        source_path.write_bytes(b"externally changed original")
        compressed.add(destination)
        return subprocess.CompletedProcess(args=["ditto"], returncode=0, stdout="", stderr="")

    result = _run_compression(
        source, scratch, scratch / "log", compressed=compressed, ditto=changed_copy
    )
    assert result.status == "SKIP"
    assert "來源" in result.reason or "SHA-256" in result.reason
    assert source.read_bytes() == b"externally changed original"


def test_replace_failure_keeps_source_and_cleans_temp(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    source = _stage_db(scratch / "copy.sqlite3")
    before = source.read_bytes()
    compressed: set[Path] = set()

    def fail_replace(_source: Path, _destination: Path) -> None:
        raise OSError("simulated interruption before replace")

    result = _run_compression(
        source,
        scratch,
        scratch / "log",
        compressed=compressed,
        replace=fail_replace,
    )
    assert result.status == "FAILED"
    assert "simulated interruption" in result.reason
    assert source.read_bytes() == before
    assert not list(scratch.glob(".*.msa-stage-compress-*.tmp"))


def test_insufficient_space_stops_before_temp_creation(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    source = _stage_db(scratch / "copy.sqlite3")
    before = source.read_bytes()
    result = compress.compress_one(
        source,
        scratch,
        scratch / "log",
        private_size=lambda path: path.stat().st_size,
        compressed_probe=lambda _path: False,
        lsof_probe=lambda _paths, _logs: _clear_lsof(),
        free_bytes=lambda path: path.stat().st_size + compress.GIB,
        ditto_copy=_copy_ditto,
    )
    assert result.status == "FAILED"
    assert "空間不足" in result.reason
    assert source.read_bytes() == before
    assert not list(scratch.glob(".*.msa-stage-compress-*.tmp"))


def test_execute_requires_interactive_y(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    logs = scratch / "msa_stage_compress_log"
    database = _stage_db(scratch / "copy.sqlite3")
    candidate = compress.Candidate(
        database,
        True,
        database.stat().st_size,
        database.stat().st_size,
        "可壓縮",
    )
    def fake_report(*_args: object, **_kwargs: object) -> list[compress.Candidate]:
        return [candidate]

    def fake_df(_root: Path) -> tuple[int, str]:
        return 10, "df test"

    monkeypatch.setattr(compress, "report_candidates", fake_report)
    monkeypatch.setattr(compress, "df_snapshot", fake_df)
    output = _TTYOutput()

    result = compress.main(
        ["--execute"],
        stdin=_TTYInput("n\n"),  # type: ignore[arg-type]
        stdout=output,  # type: ignore[arg-type]
        scratch_root=scratch,
        log_dir=logs,
    )

    assert result == 2
    assert "沒有替換檔案" in output.value
    assert database.exists()


def test_lsof_parser_distinguishes_readers_and_writers(tmp_path: Path) -> None:
    target = tmp_path / "db.sqlite3"
    reader = f"p100\0f3\0ar\0tREG\0n{target}\0"
    writer = f"p101\0f4\0au\0tREG\0n{target}\0"
    assert compress.parse_lsof_fields(reader) == [(100, str(target), "r")]
    assert compress.parse_lsof_fields(writer) == [(101, str(target), "u")]
    assert compress.parse_lsof_fields("p100\0f3\0") is None


def test_current_users_open_write_handle_is_reported(tmp_path: Path) -> None:
    if sys.platform != "darwin" or shutil.which("lsof") is None:
        pytest.skip("current-user lsof integration needs macOS and lsof")
    scratch = tmp_path / "scratch"
    database = _stage_db(scratch / "open-write.sqlite3")
    logs = scratch / "msa_stage_compress_log"
    with database.open("r+b"):
        snapshot = compress.inspect_user_open_files([database], logs)
    assert snapshot.error is None
    assert database.resolve() in snapshot.writers
    candidate = _metadata_candidate(database, scratch, lsof=snapshot)
    assert not candidate.eligible


def test_read_only_process_keeps_reading_old_inode_after_compression(tmp_path: Path) -> None:
    _require_apfs_or_skip(tmp_path)
    if shutil.which("ditto") is None or shutil.which("lsof") is None:
        pytest.skip("real transparent compression needs ditto and lsof")

    scratch = tmp_path / "scratch"
    logs = scratch / "msa_stage_compress_log"
    scratch.mkdir()
    database = scratch / "readonly.sqlite3"
    connection = sqlite3.connect(database)
    try:
        connection.execute("CREATE TABLE payload (value BLOB NOT NULL)")
        connection.execute("INSERT INTO payload VALUES (?)", (b"compressible" * (5 * 1024 * 1024),))
        connection.commit()
    finally:
        connection.close()
    database.chmod(0o600)
    old_time = FIXED_NOW_SECONDS - 48 * 3600
    os.utime(database, (old_time, old_time))
    try:
        before_private = compress.private_size_for_path(database)
    except OSError as exc:
        pytest.skip(f"APFS private-size query unavailable: {exc}")
    if before_private * 10 < database.stat().st_size * 9:
        pytest.skip("test database does not occupy enough private APFS space")

    before_hash = hashlib.sha256(database.read_bytes()).hexdigest()
    child_code = (
        "import hashlib,sys; f=open(sys.argv[1],'rb'); print('READY',flush=True); "
        "sys.stdin.readline(); print(hashlib.sha256(f.read()).hexdigest(),flush=True)"
    )
    reader = subprocess.Popen(
        [sys.executable, "-c", child_code, str(database)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert reader.stdout is not None
    assert reader.stdout.readline().strip() == "READY"
    try:
        result = compress.compress_one(database, scratch, logs)
        assert result.status == "COMPRESSED", result.reason
        assert reader.stdin is not None
        reader.stdin.write("read\n")
        reader.stdin.flush()
        assert reader.stdout.readline().strip() == before_hash
    finally:
        if reader.stdin is not None:
            reader.stdin.close()
        reader.wait(timeout=30)



def test_compression_holds_an_unheld_writer_lock_until_replaced(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    source = _stage_db(scratch / "written.sqlite3")
    lock = Path(f"{source}.writer.lock")
    lock.touch()
    before_lock = lock.lstat()
    refused: list[str] = []

    def assert_locked(stage: str) -> None:
        with lock.open("rb") as stream, pytest.raises(BlockingIOError):
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        refused.append(stage)

    def ditto(source_path: Path, destination: Path) -> subprocess.CompletedProcess[str]:
        assert_locked("copy")
        return _copy_ditto(source_path, destination)

    def replace(temporary: Path, destination: Path) -> None:
        assert_locked("replace")
        os.replace(temporary, destination)

    result = _run_compression(
        source,
        scratch,
        scratch / "msa_stage_compress_log",
        compressed=set(),
        ditto=ditto,
        replace=replace,
    )

    assert result.status == "COMPRESSED", result.reason
    assert refused == ["copy", "replace"]
    assert lock.lstat() == before_lock
    with lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_held_writer_lock_blocks_compression(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    source = _stage_db(scratch / "busy.sqlite3")
    lock = Path(f"{source}.writer.lock")
    lock.touch()

    with lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        preview = _metadata_candidate(source, scratch)
        result = _run_compression(
            source, scratch, scratch / "msa_stage_compress_log", compressed=set()
        )

    assert not preview.eligible and "持有(有人在寫)" in preview.reason
    assert result.status == "SKIP" and "持有(有人在寫)" in result.reason


def test_writer_lock_replaced_during_compression_keeps_source(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    source = _stage_db(scratch / "swapped.sqlite3")
    lock = Path(f"{source}.writer.lock")
    lock.touch()
    before = source.stat()

    def ditto(source_path: Path, destination: Path) -> subprocess.CompletedProcess[str]:
        replacement = scratch / "replacement"
        replacement.touch()
        os.replace(replacement, lock)
        return _copy_ditto(source_path, destination)

    result = _run_compression(
        source, scratch, scratch / "msa_stage_compress_log", compressed=set(), ditto=ditto
    )

    assert result.status == "SKIP" and "在處理期間" in result.reason
    assert source.stat().st_ino == before.st_ino
