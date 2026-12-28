"""Snapshot and disk-space safeguards for the replay database merge command."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import stat
import sys
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from tools.msa_merge_runtime import ProgressReporter, sha256_file

GIB = 1024**3
CLONE_HEADROOM_BYTES = 2 * GIB


@dataclass(frozen=True)
class BackupArtifact:
    path: Path
    original_sha256: str
    kind: Literal["apfs_clone", "full_copy"]
    required_space_bytes: int


@dataclass(frozen=True)
class IntegrityEvidence:
    """A database integrity result bound to the exact bytes that were checked."""

    database_sha256: str
    check: Literal["quick_check", "integrity_check"]
    result: str
    evidence_sha256: str


def _integrity_evidence_digest(
    database_sha256: str, check: Literal["quick_check", "integrity_check"], result: str
) -> str:
    value = f"{database_sha256}\0{check}\0{result}".encode("ascii")
    return hashlib.sha256(value).hexdigest()


def verify_database_integrity(
    target: Path, *, check: Literal["quick_check", "integrity_check"] = "quick_check"
) -> IntegrityEvidence:
    """Check one stable database snapshot and return tamper evident hash evidence."""
    before = _sha256(target)
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        rows = connection.execute(f"PRAGMA {check}").fetchall()
    result = "ok" if rows == [("ok",)] else "failed"
    after = _sha256(target)
    if result != "ok":
        raise ValueError(f"target {check} failed")
    if before != after:
        raise ValueError("target changed during integrity check")
    return IntegrityEvidence(
        database_sha256=before,
        check=check,
        result=result,
        evidence_sha256=_integrity_evidence_digest(before, check, result),
    )


def _valid_integrity_evidence(
    evidence: IntegrityEvidence | None, database_sha256: str
) -> bool:
    if evidence is None or evidence.database_sha256 != database_sha256 or evidence.result != "ok":
        return False
    return evidence.evidence_sha256 == _integrity_evidence_digest(
        evidence.database_sha256, evidence.check, evidence.result
    )


class InsufficientBackupSpaceError(ValueError):
    """The selected snapshot path cannot safely proceed with available space."""


class DiskUsage(Protocol):
    @property
    def free(self) -> int: ...


class DiskUsageFunction(Protocol):
    def __call__(self, path: str | os.PathLike[str], /) -> DiskUsage: ...


def clone_space_requirement(workload_bytes: int) -> int:
    """Reserve twice the stage size plus two GiB for clone-backed work."""
    if workload_bytes < 0:
        raise ValueError("workload size must not be negative")
    return workload_bytes * 2 + CLONE_HEADROOM_BYTES


def full_copy_space_requirement(target_bytes: int) -> int:
    """Keep the legacy two-target-size gate when clonefile is unavailable."""
    if target_bytes < 0:
        raise ValueError("target size must not be negative")
    return target_bytes * 2


def _clonefile(source: Path, destination: Path) -> None:
    """Create an APFS clone using macOS clonefile(2)."""
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "APFS clonefile is only available on macOS")
    try:
        library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        clonefile = library.clonefile
    except (OSError, AttributeError) as exc:
        raise OSError(errno.ENOTSUP, "clonefile is unavailable") from exc
    clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
    clonefile.restype = ctypes.c_int
    result = clonefile(os.fsencode(source), os.fsencode(destination), 0)
    if result != 0:
        error_number = ctypes.get_errno() or errno.EIO
        raise OSError(error_number, os.strerror(error_number), str(destination))


def _sha256(path: Path) -> str:
    return sha256_file(path)


def _quick_check(path: Path) -> None:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        reporter = ProgressReporter("quick_check", 1)
        reporter.attach(connection)
        try:
            result = connection.execute("PRAGMA quick_check").fetchone()
            reporter.finish(1)
        finally:
            reporter.close()
    if result != ("ok",):
        raise ValueError("backup quick_check failed")


def sync_file_for_replacement(path: Path) -> None:
    """Flush a regular file to stable storage before exposing it under another name."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"not a regular replacement file: {path}")
        if sys.platform != "darwin" or not hasattr(fcntl, "F_FULLFSYNC"):
            raise OSError(errno.ENOTSUP, "F_FULLFSYNC is required for promotion")
        fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)
    finally:
        os.close(descriptor)


def sync_directory(path: Path) -> None:
    """Persist directory-entry changes for a replacement or its backup."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if sys.platform != "darwin" or not hasattr(fcntl, "F_FULLFSYNC"):
            raise OSError(errno.ENOTSUP, "F_FULLFSYNC is required for promotion")
        fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _renamex(source: Path, destination: Path, flags: int) -> None:
    """Use Darwin's atomic rename variants, refusing unsupported filesystems."""
    if sys.platform != "darwin":
        raise OSError(errno.ENOTSUP, "atomic preview exchange requires macOS")
    library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    renamex = library.renamex_np
    renamex.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    renamex.restype = ctypes.c_int
    if renamex(os.fsencode(source), os.fsencode(destination), flags | 0x10) != 0:
        error_number = ctypes.get_errno() or errno.EIO
        raise OSError(error_number, os.strerror(error_number), str(source), str(destination))


def _exchange_files(first: Path, second: Path) -> None:
    _renamex(first, second, 0x02)  # RENAME_SWAP


def _rename_exclusive(source: Path, destination: Path) -> None:
    _renamex(source, destination, 0x04)  # RENAME_EXCL


def promote_preview_with_backup(
    target: Path,
    preview: Path,
    backup: Path,
    marker: Path,
    *,
    original_sha256: str,
    preview_sha256: str,
    record: Callable[[], None],
) -> None:
    """Replace a verified preview, retaining durable evidence if interrupted.

    The caller must hold the writer lock, validate both databases, and handle
    evidence files. A marker left by SIGKILL must be inspected before retrying.
    """
    for candidate in (target, preview):
        if candidate.is_symlink() or not candidate.is_file():
            raise ValueError(f"replacement input is not a regular file: {candidate}")
    if original_sha256 == preview_sha256:
        raise ValueError("preview has no distinguishable changes to promote")
    for candidate in (backup, marker):
        if candidate.exists() or candidate.is_symlink():
            raise FileExistsError(candidate)
        if candidate.parent.is_symlink() or not candidate.parent.is_dir():
            raise ValueError(f"replacement directory is invalid: {candidate.parent}")
    if target.parent.stat().st_dev != backup.parent.stat().st_dev:
        raise ValueError("backup must be on the target filesystem")
    if target.parent.stat().st_dev != preview.parent.stat().st_dev:
        raise ValueError("preview must be on the target filesystem")
    if _sha256(target) != original_sha256 or _sha256(preview) != preview_sha256:
        raise ValueError("replacement input changed")
    sync_file_for_replacement(preview)
    sync_file_for_replacement(target)
    sync_directory(preview.parent)
    sync_directory(target.parent)
    sync_directory(backup.parent)
    payload = json.dumps(
        {"target": str(target), "backup": str(backup), "preview": str(preview),
         "before_sha256": original_sha256, "after_sha256": preview_sha256},
        sort_keys=True,
    ).encode("utf-8")
    temporary = marker.with_name(f".{marker.name}.{uuid.uuid4().hex}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        sync_file_for_replacement(temporary)
        os.link(temporary, marker, follow_symlinks=False)
        sync_directory(marker.parent)
    finally:
        if temporary.exists():
            temporary.unlink()
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
    try:
        replacement_started = False
        logged = False
        try:
            if _sha256(target) != original_sha256:
                raise ValueError("target changed before replacement")
            if _sha256(preview) != preview_sha256:
                raise ValueError("preview changed before replacement")
            replacement_started = True
            _exchange_files(preview, target)
            sync_directory(target.parent)
            if _sha256(target) != preview_sha256 or _sha256(preview) != original_sha256:
                raise ValueError("replacement hash mismatch")
            record()
            logged = True
            _rename_exclusive(preview, backup)
            sync_directory(backup.parent)
            sync_directory(preview.parent)
        except BaseException as exc:
            if replacement_started and not logged:
                current = _sha256(target)
                if current == preview_sha256:
                    if _sha256(preview) != original_sha256:
                        raise RuntimeError("rollback preview does not match old database") from exc
                    _exchange_files(preview, target)
                    sync_directory(target.parent)
                    if _sha256(target) != original_sha256:
                        raise RuntimeError("automatic replacement rollback hash mismatch") from exc
                elif current != original_sha256:
                    raise RuntimeError("replacement target has an unknown hash") from exc
            raise
        marker.unlink()
        sync_directory(marker.parent)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _full_copy(source: Path, destination: Path) -> None:
    descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with source.open("rb") as original, os.fdopen(descriptor, "wb") as backup:
        shutil.copyfileobj(original, backup)
        backup.flush()
        os.fsync(backup.fileno())


def create_backup(
    target: Path,
    backup: Path,
    *,
    workload_bytes: int,
    disk_usage: DiskUsageFunction | None = None,
    clonefile: Callable[[Path, Path], None] | None = None,
    preserve_failed: bool = False,
    require_clone: bool = False,
    integrity_evidence: IntegrityEvidence | None = None,
) -> BackupArtifact:
    """Create a verified APFS clone, optionally falling back to one exact full copy."""
    if backup.parent.is_symlink():
        raise ValueError("backup directory is a symlink")
    if backup.exists() or backup.is_symlink():
        raise FileExistsError(f"backup already exists: {backup}")
    backup.parent.mkdir(parents=True, exist_ok=True)

    usage = disk_usage or shutil.disk_usage
    clone = clonefile or _clonefile
    original_sha256 = _sha256(target)
    clone_required = clone_space_requirement(workload_bytes)

    kind: Literal["apfs_clone", "full_copy"]
    try:
        clone(target, backup)
        kind = "apfs_clone"
        required_space = clone_required
    except OSError as clone_error:
        if backup.is_file() and not backup.is_symlink():
            if preserve_failed:
                raise OSError(f"clone failed; partial backup retained: {backup}") from clone_error
            backup.unlink()
        if require_clone:
            raise OSError("APFS clonefile is required for this operation") from clone_error
        fallback_required = full_copy_space_requirement(target.stat().st_size)
        fallback_available = usage(target.parent).free
        if fallback_available < fallback_required:
            raise InsufficientBackupSpaceError(
                "clonefile unavailable and insufficient space for full-copy fallback: "
                f"{fallback_available} < {fallback_required} bytes"
            ) from clone_error
        try:
            _full_copy(target, backup)
        except BaseException:
            if not preserve_failed and backup.is_file() and not backup.is_symlink():
                backup.unlink()
            raise
        kind = "full_copy"
        required_space = fallback_required
    else:
        clone_available = usage(target.parent).free
        if clone_available < clone_required:
            if not preserve_failed and backup.is_file() and not backup.is_symlink():
                backup.unlink()
            raise InsufficientBackupSpaceError(
                "insufficient space for APFS clone estimate: "
                f"{clone_available} < {clone_required} bytes"
            )
        try:
            os.chmod(backup, 0o600)
        except BaseException:
            if not preserve_failed and backup.is_file() and not backup.is_symlink():
                backup.unlink()
            raise

    try:
        if _sha256(target) != original_sha256 or _sha256(backup) != original_sha256:
            raise ValueError("backup is not byte-identical to the original target")
        if not _valid_integrity_evidence(integrity_evidence, original_sha256):
            _quick_check(backup)
    except BaseException:
        if not preserve_failed and backup.is_file() and not backup.is_symlink():
            backup.unlink()
        raise

    return BackupArtifact(
        path=backup,
        original_sha256=original_sha256,
        kind=kind,
        required_space_bytes=required_space,
    )


def restore_backup(backup: Path, target: Path, original_sha256: str) -> None:
    """Restore a clone or exact-copy snapshot and verify the original bytes."""
    with backup.open("rb") as source, target.open("r+b") as destination:
        destination.seek(0)
        shutil.copyfileobj(source, destination)
        destination.truncate()
        destination.flush()
        os.fsync(destination.fileno())
    if _sha256(target) != original_sha256:
        raise RuntimeError("restore failed byte-for-byte verification")
