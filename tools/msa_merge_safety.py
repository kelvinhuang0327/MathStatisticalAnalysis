"""Snapshot and disk-space safeguards for the replay database merge command."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import shutil
import sqlite3
import sys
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
