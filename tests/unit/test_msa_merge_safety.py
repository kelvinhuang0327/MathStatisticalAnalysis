# pyright: reportPrivateUsage=false
from __future__ import annotations

import hashlib
import multiprocessing
import os
import shutil
import signal
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from tools import msa_merge_safety


@pytest.mark.skipif(sys.platform != "darwin", reason="F_FULLFSYNC requires macOS")
def test_sync_file_requires_regular_file_and_rejects_symlink(tmp_path: Path) -> None:
    database = tmp_path / "database.sqlite3"
    create_database(database)
    msa_merge_safety.sync_file_for_replacement(database)
    link = tmp_path / "link.sqlite3"
    link.symlink_to(database)
    with pytest.raises(OSError):
        msa_merge_safety.sync_file_for_replacement(link)
    with pytest.raises(ValueError):
        msa_merge_safety.sync_file_for_replacement(tmp_path)


@pytest.mark.skipif(sys.platform != "darwin", reason="F_FULLFSYNC requires macOS")
@pytest.mark.parametrize("record_fails", [False, True])
def test_promote_keeps_old_reader_and_rolls_back_record_failure(
    tmp_path: Path, record_fails: bool
) -> None:
    target = tmp_path / "target.sqlite3"
    preview = tmp_path / "preview.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    marker = tmp_path / "recovery.json"
    create_database(target)
    create_database(preview)
    with sqlite3.connect(preview) as connection:
        connection.execute("INSERT INTO sample VALUES ('after')")
    before = hashlib.sha256(target.read_bytes()).hexdigest()
    after = hashlib.sha256(preview.read_bytes()).hexdigest()

    def record() -> None:
        if record_fails:
            raise RuntimeError("record failed")

    with sqlite3.connect(target) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT value FROM sample").fetchall() == [("before",)]
        if record_fails:
            with pytest.raises(RuntimeError, match="record failed"):
                msa_merge_safety.promote_preview_with_backup(
                    target, preview, backup, marker, original_sha256=before,
                    preview_sha256=after, record=record,
                )
        else:
            msa_merge_safety.promote_preview_with_backup(
                target, preview, backup, marker, original_sha256=before,
                preview_sha256=after, record=record,
            )
        assert reader.execute("SELECT value FROM sample").fetchall() == [("before",)]
    assert hashlib.sha256(target.read_bytes()).hexdigest() == (before if record_fails else after)
    assert marker.exists() is record_fails
    if not record_fails:
        assert hashlib.sha256(backup.read_bytes()).hexdigest() == before
        with sqlite3.connect(target) as fresh:
            assert fresh.execute("SELECT COUNT(*) FROM sample").fetchone() == (2,)


@pytest.mark.parametrize("point", ["before-swap", "after-swap", "before-record", "after-record"])
def test_promotion_sigkill_leaves_identifiable_old_or_new_database(
    tmp_path: Path, point: str
) -> None:
    target = tmp_path / "target.sqlite3"
    preview = tmp_path / "preview.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    marker = tmp_path / "recovery.json"
    log = tmp_path / "record.txt"
    create_database(target)
    create_database(preview)
    with sqlite3.connect(preview) as connection:
        connection.execute("INSERT INTO sample VALUES ('after')")
    before = hashlib.sha256(target.read_bytes()).hexdigest()
    after = hashlib.sha256(preview.read_bytes()).hexdigest()

    def worker() -> None:
        real_exchange = msa_merge_safety._exchange_files

        def exchange(first: Path, second: Path) -> None:
            if point == "before-swap":
                os.kill(os.getpid(), signal.SIGKILL)
            if sys.platform == "darwin":
                real_exchange(first, second)
            else:
                temporary = tmp_path / "exchange-temporary"
                first.replace(temporary)
                second.replace(first)
                temporary.replace(second)
            if point == "after-swap":
                os.kill(os.getpid(), signal.SIGKILL)

        def no_sync(_path: Path) -> None:
            pass

        def record() -> None:
            if point == "before-record":
                os.kill(os.getpid(), signal.SIGKILL)
            log.write_text("recorded", encoding="utf-8")
            if point == "after-record":
                os.kill(os.getpid(), signal.SIGKILL)

        msa_merge_safety._exchange_files = exchange
        msa_merge_safety.sync_file_for_replacement = no_sync
        msa_merge_safety.sync_directory = no_sync
        msa_merge_safety.promote_preview_with_backup(
            target, preview, backup, marker, original_sha256=before,
            preview_sha256=after, record=record,
        )

    process = multiprocessing.get_context("fork").Process(target=worker)
    process.start()
    process.join(15)
    assert process.exitcode == -signal.SIGKILL
    assert marker.is_file()
    expected = before if point == "before-swap" else after
    assert hashlib.sha256(target.read_bytes()).hexdigest() == expected
    with sqlite3.connect(target) as connection:
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]
    assert log.exists() is (point == "after-record")


@dataclass(frozen=True)
class DiskSpace:
    total: int
    used: int
    free: int


def create_database(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        connection.execute("INSERT INTO sample VALUES ('before')")


def disk_space(
    free_bytes: int,
) -> msa_merge_safety.DiskUsageFunction:
    def usage(_path: str | os.PathLike[str]) -> DiskSpace:
        return DiskSpace(total=free_bytes, used=0, free=free_bytes)

    return usage


def test_backup_uses_clone_path_and_verifies_sha_and_quick_check(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    backup = tmp_path / "backups" / "snapshot.sqlite3"
    create_database(target)
    before_hash = hashlib.sha256(target.read_bytes()).hexdigest()
    clone_calls: list[tuple[Path, Path]] = []

    def clone(source: Path, destination: Path) -> None:
        clone_calls.append((source, destination))
        shutil.copyfile(source, destination)

    result = msa_merge_safety.create_backup(
        target,
        backup,
        workload_bytes=4096,
        disk_usage=disk_space(4 * msa_merge_safety.GIB),
        clonefile=clone,
    )

    assert result.kind == "apfs_clone"
    assert result.original_sha256 == before_hash
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == before_hash
    assert clone_calls == [(target, backup)]
    assert list(backup.parent.iterdir()) == [backup]
    assert not Path(f"{backup}.raw").exists()
    with sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)


@pytest.mark.parametrize("evidence_mode", ["valid", "damaged", "mismatch"])
def test_backup_reuses_only_valid_hash_bound_integrity_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence_mode: str
) -> None:
    target = tmp_path / "target.sqlite3"
    backup = tmp_path / "backups" / "snapshot.sqlite3"
    create_database(target)
    evidence = msa_merge_safety.verify_database_integrity(target)
    if evidence_mode == "damaged":
        evidence = msa_merge_safety.IntegrityEvidence(
            evidence.database_sha256, evidence.check, evidence.result, "bad"
        )
    elif evidence_mode == "mismatch":
        evidence = msa_merge_safety.IntegrityEvidence(
            "0" * 64, evidence.check, evidence.result, evidence.evidence_sha256
        )
    quick_checks: list[bool] = []

    def quick_check(_path: Path) -> None:
        quick_checks.append(True)

    monkeypatch.setattr(msa_merge_safety, "_quick_check", quick_check)
    result = msa_merge_safety.create_backup(
        target,
        backup,
        workload_bytes=4096,
        disk_usage=disk_space(4 * msa_merge_safety.GIB),
        clonefile=lambda source, destination: shutil.copyfile(source, destination) and None,
        integrity_evidence=evidence,
    )

    assert result.original_sha256 == hashlib.sha256(target.read_bytes()).hexdigest()
    assert quick_checks == ([] if evidence_mode == "valid" else [True])


def test_backup_rejects_one_byte_change_after_clone(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    backup = tmp_path / "backups" / "snapshot.sqlite3"
    create_database(target)

    def changed_clone(source: Path, destination: Path) -> None:
        shutil.copyfile(source, destination)
        content = bytearray(destination.read_bytes())
        content[-1] ^= 1
        destination.write_bytes(content)

    with pytest.raises(ValueError, match="byte-identical"):
        msa_merge_safety.create_backup(
            target,
            backup,
            workload_bytes=4096,
            disk_usage=disk_space(4 * msa_merge_safety.GIB),
            clonefile=changed_clone,
        )
    assert not backup.exists()


def test_same_size_same_mtime_target_change_invalidates_integrity_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "target.sqlite3"
    backup = tmp_path / "backups" / "snapshot.sqlite3"
    create_database(target)
    evidence = msa_merge_safety.verify_database_integrity(target)
    before = target.stat()
    with sqlite3.connect(target) as connection:
        connection.execute("UPDATE sample SET value='after'")
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert target.stat().st_size == before.st_size
    assert target.stat().st_mtime_ns == before.st_mtime_ns
    quick_checks: list[Path] = []
    original_quick_check = msa_merge_safety._quick_check

    def record_quick_check(path: Path) -> None:
        quick_checks.append(path)
        original_quick_check(path)

    monkeypatch.setattr(msa_merge_safety, "_quick_check", record_quick_check)
    result = msa_merge_safety.create_backup(
        target,
        backup,
        workload_bytes=4096,
        disk_usage=disk_space(4 * msa_merge_safety.GIB),
        clonefile=lambda source, destination: shutil.copyfile(source, destination) and None,
        integrity_evidence=evidence,
    )

    assert result.original_sha256 != evidence.database_sha256
    assert quick_checks == [backup]


def test_integrity_check_rejects_corrupted_database_page(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    with sqlite3.connect(target) as connection:
        connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        connection.executemany(
            "INSERT INTO sample VALUES (?)", ((f"row-{index}",) for index in range(1000))
        )
        assert connection.execute("PRAGMA page_count").fetchone()[0] > 1
    with target.open("r+b") as stream:
        stream.seek(4096)
        stream.write(bytes(4096))

    with pytest.raises(sqlite3.DatabaseError):
        msa_merge_safety.verify_database_integrity(target, check="integrity_check")
    with pytest.raises(sqlite3.DatabaseError):
        msa_merge_safety.verify_database_integrity(target)


def test_backup_falls_back_to_one_full_copy_when_clonefile_is_unavailable(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.sqlite3"
    backup = tmp_path / "backups" / "snapshot.sqlite3"
    create_database(target)

    def unavailable(_source: Path, _destination: Path) -> None:
        raise OSError("clonefile unsupported")

    result = msa_merge_safety.create_backup(
        target,
        backup,
        workload_bytes=4096,
        disk_usage=disk_space(512 * 1024**2),
        clonefile=unavailable,
    )

    assert result.kind == "full_copy"
    assert msa_merge_safety.clone_space_requirement(4096) > 512 * 1024**2
    assert result.required_space_bytes == 2 * target.stat().st_size
    assert backup.read_bytes() == target.read_bytes()
    assert list(backup.parent.iterdir()) == [backup]
    assert not Path(f"{backup}.raw").exists()


def test_required_clone_rejects_full_copy_fallback(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    backup = tmp_path / "backups" / "snapshot.sqlite3"
    create_database(target)

    def unavailable(_source: Path, _destination: Path) -> None:
        raise OSError("clonefile unsupported")

    with pytest.raises(OSError, match="APFS clonefile is required"):
        msa_merge_safety.create_backup(
            target,
            backup,
            workload_bytes=4096,
            disk_usage=disk_space(4 * msa_merge_safety.GIB),
            clonefile=unavailable,
            require_clone=True,
        )

    assert not backup.exists()
    assert list(backup.parent.iterdir()) == []


def test_backup_rejects_insufficient_clone_space_without_leaving_backup(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.sqlite3"
    backup = tmp_path / "backups" / "snapshot.sqlite3"
    create_database(target)
    clone_calls: list[bool] = []

    def clone(source: Path, destination: Path) -> None:
        clone_calls.append(True)
        shutil.copyfile(source, destination)

    with pytest.raises(msa_merge_safety.InsufficientBackupSpaceError, match="APFS clone estimate"):
        msa_merge_safety.create_backup(
            target,
            backup,
            workload_bytes=0,
            disk_usage=disk_space(msa_merge_safety.GIB),
            clonefile=clone,
        )

    assert clone_calls == [True]
    assert not backup.exists()


def test_backup_rejects_copy_fallback_when_legacy_space_gate_fails(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    backup = tmp_path / "backups" / "snapshot.sqlite3"
    create_database(target)

    def disk_usage_after_clone_attempt(_path: str | os.PathLike[str]) -> DiskSpace:
        return DiskSpace(total=0, used=0, free=0)

    def unavailable(_source: Path, _destination: Path) -> None:
        raise OSError("clonefile unsupported")

    with pytest.raises(
        msa_merge_safety.InsufficientBackupSpaceError,
        match="full-copy fallback",
    ):
        msa_merge_safety.create_backup(
            target,
            backup,
            workload_bytes=0,
            disk_usage=disk_usage_after_clone_attempt,
            clonefile=unavailable,
        )

    assert not backup.exists()


def test_clone_mode_retains_partial_backup_on_failure(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    backup = tmp_path / "partial.sqlite3"
    create_database(target)

    def partial(_source: Path, destination: Path) -> None:
        destination.write_bytes(b"partial")
        raise OSError("synthetic failure")

    with pytest.raises(OSError, match="partial backup retained"):
        msa_merge_safety.create_backup(
            target, backup, workload_bytes=0, clonefile=partial, preserve_failed=True
        )
    assert backup.read_bytes() == b"partial"


def test_clone_mode_retains_backup_when_space_check_fails(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    backup = tmp_path / "snapshot.sqlite3"
    create_database(target)

    def clone(source: Path, destination: Path) -> None:
        shutil.copyfile(source, destination)

    with pytest.raises(msa_merge_safety.InsufficientBackupSpaceError):
        msa_merge_safety.create_backup(
            target,
            backup,
            workload_bytes=0,
            disk_usage=disk_space(0),
            clonefile=clone,
            preserve_failed=True,
        )
    assert backup.read_bytes() == target.read_bytes()


def test_integrity_check_rejects_a_database_that_reports_problems(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    with sqlite3.connect(target) as connection:
        connection.execute("CREATE TABLE sample (value INTEGER)")
        connection.execute("INSERT INTO sample VALUES (NULL)")
        connection.execute("PRAGMA writable_schema=ON")
        connection.execute(
            "UPDATE sqlite_master SET sql='CREATE TABLE sample (value INTEGER NOT NULL)' "
            "WHERE name='sample'"
        )

    with pytest.raises(ValueError, match="quick_check failed"):
        msa_merge_safety.verify_database_integrity(target)
