"""Space-gated, automatically cleaned SQLite clones for scratch work."""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

if __package__:
    from . import msa_run_guard, msa_task_owner
    from .msa_stale_clones import lsof_status
else:
    import msa_run_guard  # type: ignore[no-redef]
    import msa_task_owner  # type: ignore[no-redef]
    from msa_stale_clones import lsof_status

DEFAULT_MIN_RESERVE_BYTES = 10 * 1024**3
DEFAULT_APFS_MIN_RESERVE_BYTES = 3 * 1024**3
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
CloneFile = Callable[[Path, Path], None]
PidChecker = Callable[[int], bool | None]
LsofChecker = Callable[[Path], tuple[bool, str | None]]
LsofStatusChecker = Callable[[Sequence[Path], Path], dict[Path, tuple[bool | None, str | None]]]
LivenessEvidence = dict[str, str | int]
FileSnapshot = tuple[int, int, int, int, int, int]
_HOLDER_SUFFIX = ".holder.json"
_TAIPEI = ZoneInfo("Asia/Taipei")
_ORPHAN_MIN_AGE = timedelta(hours=24)
_SOURCE_VERIFY_WAIT_SECONDS = 30 * 60
_SOURCE_VERIFY_POLL_SECONDS = 0.1
# A writer lock is made a few system calls after its holder record's created_at.
_LOCK_CREATION_WINDOW_SECONDS = 60

try:
    from msa_space_snapshot import read_file_physical_extents
except ImportError:  # imported as tools.msa_scratch_clone_guard by pytest
    from tools.msa_space_snapshot import read_file_physical_extents


@dataclass(frozen=True, slots=True)
class HolderLiveness:
    holder: str | None
    status: str
    evidence: tuple[LivenessEvidence, ...] = ()
    errors: tuple[str, ...] = ()
    owner_code: str | None = None
    owner_match: str = "none"


@dataclass(slots=True)
class _HolderObservationCandidate:
    item: dict[str, Any]
    clone_path: Path
    holder_path: Path
    record: dict[str, Any]
    lifecycle_status: str
    clone_snapshot: FileSnapshot
    holder_snapshot: FileSnapshot
    source_version: tuple[int, int, int] | None
    clone_version: tuple[int, int, int] | None


@dataclass(frozen=True)
class CloneHeadroom:
    source_bytes: int
    free_bytes: int
    required_bytes: int

    @property
    def shortfall_bytes(self) -> int:
        return max(0, self.required_bytes - self.free_bytes)


class InsufficientScratchSpaceError(RuntimeError):
    """The destination filesystem cannot safely hold a scratch clone."""

    def __init__(self, report: CloneHeadroom) -> None:
        self.source_bytes = report.source_bytes
        self.free_bytes = report.free_bytes
        self.required_bytes = report.required_bytes
        self.shortfall_bytes = report.shortfall_bytes
        super().__init__(
            "insufficient scratch space: "
            f"free_bytes={self.free_bytes}, required_bytes={self.required_bytes}, "
            f"shortfall_bytes={self.shortfall_bytes}, source_bytes={self.source_bytes}"
        )


class ApfsCloneUnavailableError(RuntimeError):
    """The source and destination cannot use an APFS clonefile operation."""


class ActiveSQLiteWalError(RuntimeError):
    """The source database has a non-empty WAL sidecar."""


class ActiveSQLiteJournalError(RuntimeError):
    """The source database has an unsafe or unverifiable rollback journal."""


class ActiveMergeWriteError(RuntimeError):
    """A formal merge lease or writer lock blocks a consistent source snapshot."""


def _measure_clone_headroom(
    source_path: str | os.PathLike[str],
    dest_dir: str | os.PathLike[str],
    *,
    multiplier: int,
    min_reserve_bytes: int,
) -> CloneHeadroom:
    if multiplier < 1:
        raise ValueError("multiplier must be at least 1")
    if min_reserve_bytes < 0:
        raise ValueError("min_reserve_bytes must not be negative")

    source = Path(source_path)
    source_metadata = source.lstat()
    if stat.S_ISLNK(source_metadata.st_mode) or not stat.S_ISREG(source_metadata.st_mode):
        raise ValueError("source_path must be a regular, non-symlink file")
    source_bytes = source_metadata.st_size
    required_bytes = source_bytes * multiplier + min_reserve_bytes
    free_bytes = shutil.disk_usage(dest_dir).free
    return CloneHeadroom(
        source_bytes=source_bytes,
        free_bytes=free_bytes,
        required_bytes=required_bytes,
    )


def assert_clone_headroom(
    source_path: str | os.PathLike[str],
    dest_dir: str | os.PathLike[str],
    *,
    multiplier: int = 2,
    min_reserve_bytes: int = DEFAULT_MIN_RESERVE_BYTES,
) -> CloneHeadroom:
    """Raise before any clone file is created when disk headroom is insufficient."""
    report = _measure_clone_headroom(
        source_path,
        dest_dir,
        multiplier=multiplier,
        min_reserve_bytes=min_reserve_bytes,
    )
    if report.free_bytes < report.required_bytes:
        raise InsufficientScratchSpaceError(report)
    return report


def _measure_apfs_clone_headroom(
    source_path: str | os.PathLike[str],
    dest_dir: str | os.PathLike[str],
    *,
    min_reserve_bytes: int,
) -> CloneHeadroom:
    if min_reserve_bytes < 0:
        raise ValueError("min_reserve_bytes must not be negative")

    source = Path(source_path)
    source_metadata = source.lstat()
    if stat.S_ISLNK(source_metadata.st_mode) or not stat.S_ISREG(source_metadata.st_mode):
        raise ValueError("source_path must be a regular, non-symlink file")
    free_bytes = shutil.disk_usage(dest_dir).free
    return CloneHeadroom(
        source_bytes=source_metadata.st_size,
        free_bytes=free_bytes,
        required_bytes=min_reserve_bytes,
    )


def assert_apfs_clone_headroom(
    source_path: str | os.PathLike[str],
    dest_dir: str | os.PathLike[str],
    *,
    min_reserve_bytes: int = DEFAULT_APFS_MIN_RESERVE_BYTES,
) -> CloneHeadroom:
    """Check only the configured reserve; APFS clones do not copy file blocks."""
    report = _measure_apfs_clone_headroom(
        source_path,
        dest_dir,
        min_reserve_bytes=min_reserve_bytes,
    )
    if report.free_bytes < report.required_bytes:
        raise InsufficientScratchSpaceError(report)
    return report


def _canonical_project_root() -> Path:
    checkout = Path(__file__).resolve().parent.parent
    git_metadata = checkout / ".git"
    if git_metadata.is_symlink():
        raise ValueError("project .git metadata must not be a symlink")
    if git_metadata.is_dir():
        return checkout
    if not git_metadata.is_file():
        raise ValueError("project Git metadata cannot be identified")

    reference = git_metadata.read_text(encoding="utf-8").strip()
    if not reference.startswith("gitdir: "):
        raise ValueError("invalid project worktree metadata")
    git_directory = Path(reference.removeprefix("gitdir: "))
    if not git_directory.is_absolute():
        git_directory = checkout / git_directory
    git_directory = git_directory.resolve(strict=True)

    common_reference_path = git_directory / "commondir"
    if common_reference_path.is_file():
        common_reference = common_reference_path.read_text(encoding="utf-8").strip()
        if not common_reference:
            raise ValueError("missing common Git directory")
        common_directory = Path(common_reference)
        if not common_directory.is_absolute():
            common_directory = git_directory / common_directory
        common_directory = common_directory.resolve(strict=True)
    else:
        common_directory = git_directory

    if common_directory.name != ".git" or not common_directory.is_dir():
        raise ValueError("canonical project Git directory cannot be identified")
    return common_directory.parent


def _validate_scratch_dir(dest_dir: str | os.PathLike[str]) -> Path:
    destination = Path(dest_dir)
    if not destination.is_absolute() or ".." in destination.parts:
        raise ValueError("scratch_dir must be an absolute path without parent traversal")

    project_root = _canonical_project_root()
    scratch_root = project_root / ".task-data" / "_scratch"
    if destination == scratch_root or not destination.is_relative_to(scratch_root):
        raise ValueError("scratch_dir must be below the canonical .task-data/_scratch root")
    if "b649" in str(destination).casefold() or any(
        part.casefold() == "lotterynew" for part in destination.parts
    ):
        raise ValueError("scratch_dir contains a protected path component")

    current = Path(destination.anchor)
    for component in destination.parts[1:]:
        current /= component
        try:
            metadata = current.lstat()
        except OSError as exc:
            raise ValueError(f"scratch_dir path is unavailable: {current}") from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise ValueError("scratch_dir must not contain symlinks")
        if current != destination and not stat.S_ISDIR(metadata.st_mode):
            raise ValueError("scratch_dir ancestors must be directories")
    if not stat.S_ISDIR(destination.lstat().st_mode):
        raise ValueError("scratch_dir must be an existing directory")
    return destination


def _sqlite_readonly_uri(path: Path) -> str:
    return f"{path.as_uri()}?mode=ro"


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(metadata.st_mode):
        return None
    return metadata.st_dev, metadata.st_ino


def _directory_identity(path: Path) -> tuple[int, int] | None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(metadata.st_mode):
        return None
    return metadata.st_dev, metadata.st_ino


def _birth_time(metadata: os.stat_result) -> float | None:
    """Creation time in seconds, or None where the platform does not report one."""
    value = getattr(metadata, "st_birthtime", None)
    return value if isinstance(value, float) else None


def _active_wal_issue(source: Path) -> str | None:
    wal_path = Path(f"{source}-wal")
    try:
        metadata = wal_path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"SQLite WAL sidecar could not be checked: {wal_path}: {exc}"
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        return f"SQLite WAL sidecar is not a regular file: {wal_path}"
    if metadata.st_size > 0:
        return (
            f"SQLite WAL sidecar contains data: {wal_path}; wait until all writers have "
            "finished and the WAL is checkpointed before creating an APFS read-only clone"
        )
    return None


def _active_journal_issue(source: Path) -> str | None:
    journal_path = Path(f"{source}-journal")
    try:
        metadata = journal_path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"SQLite rollback journal could not be checked: {journal_path}: {exc}"
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        return f"SQLite rollback journal is not a regular file: {journal_path}"
    if metadata.st_size > 0:
        return (
            f"SQLite rollback journal contains data: {journal_path}; wait until all writers "
            "have finished before creating an APFS read-only clone"
        )
    return None


def _active_merge_write_issue(source: Path) -> str | None:
    """Fail closed while the source database has a formal merge lease or writer lock."""
    lock_directory = source.parent / "locks"
    try:
        directory_metadata = lock_directory.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"formal merge lock directory could not be checked: {lock_directory}: {exc}"
    if stat.S_ISLNK(directory_metadata.st_mode):
        return f"formal merge lock directory is a symlink: {lock_directory}"
    if not stat.S_ISDIR(directory_metadata.st_mode):
        return f"formal merge lock directory is not a directory: {lock_directory}"

    lease_path = lock_directory / f"{source.name}.lease.json"
    try:
        lease_metadata = lease_path.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        return f"formal merge lease could not be checked: {lease_path}: {exc}"
    else:
        if stat.S_ISLNK(lease_metadata.st_mode):
            return f"formal merge lease is a symlink: {lease_path}"
        if not stat.S_ISREG(lease_metadata.st_mode):
            return f"formal merge lease is not a regular file: {lease_path}"
        return f"formal merge lease exists: {lease_path}; wait until the merge has finished"

    writer_lock_path = lock_directory / f"{source.name}.writer.lock"
    try:
        writer_metadata = writer_lock_path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"formal merge writer lock could not be checked: {writer_lock_path}: {exc}"
    if stat.S_ISLNK(writer_metadata.st_mode):
        return f"formal merge writer lock is a symlink: {writer_lock_path}"
    if not stat.S_ISREG(writer_metadata.st_mode):
        return f"formal merge writer lock is not a regular file: {writer_lock_path}"

    try:
        with writer_lock_path.open("rb") as stream:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return f"formal merge writer lock is held: {writer_lock_path}"
            except OSError as exc:
                return f"formal merge writer lock could not be checked: {writer_lock_path}: {exc}"
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            except OSError as exc:
                return (
                    "formal merge writer lock could not be released after checking: "
                    f"{writer_lock_path}: {exc}"
                )
    except OSError as exc:
        return f"formal merge writer lock could not be read: {writer_lock_path}: {exc}"
    return None


def _sqlite_file_snapshot(path: Path) -> tuple[int, int, int, int, int, int] | None:
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        return None
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
        metadata.st_mode,
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _source_verification_paths(
    source: Path, *, create: bool = True, verification_dir: Path | None = None
) -> tuple[Path, Path]:
    if verification_dir is None:
        directory = (
            _canonical_project_root() / ".task-data" / "_scratch" / "clone-source-verified"
        )
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        if any(part.is_symlink() for part in (directory, *directory.parents)):
            raise ValueError("source verification directory must not contain symlinks")
    else:
        directory = _validate_scratch_dir(verification_dir)
    key = hashlib.sha256(os.fsencode(str(source.resolve(strict=True)))).hexdigest()
    return directory / f"{key}.json", directory / f"{key}.lock"


def _source_verification_identity(source: Path) -> dict[str, int | str]:
    metadata = source.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise ValueError("SQLite source must be a regular, non-symlink file")
    change_counter, page_count, size_bytes = _sqlite_header_version(source)
    return {
        "source_path": str(source.resolve(strict=True)),
        "device": metadata.st_dev,
        "inode": metadata.st_ino,
        "size_bytes": size_bytes,
        "mtime_ns": metadata.st_mtime_ns,
        "ctime_ns": metadata.st_ctime_ns,
        "change_counter": change_counter,
        "page_count": page_count,
    }


def _extent_table(descriptor: int, file_size: int) -> list[tuple[int, int, int]]:
    """Return logical offset, physical offset and length for every allocated extent."""
    physical_extents = read_file_physical_extents(descriptor, file_size)
    table: list[tuple[int, int, int]] = []
    logical_offset = 0
    for physical_offset, length in physical_extents:
        table.append((logical_offset, physical_offset, length))
        logical_offset += length
    if logical_offset != file_size:
        raise OSError("physical extent map contains holes or does not cover the whole file")
    return table


def _same_physical_blocks(source: Path, clone: Path, size_bytes: int) -> bool:
    source_before = _sqlite_file_snapshot(source)
    clone_before = _sqlite_file_snapshot(clone)
    if source_before is None or clone_before is None or source_before[2] != size_bytes:
        return False
    if clone_before[2] != size_bytes:
        return False
    try:
        source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        clone_fd = os.open(clone, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            source_table = _extent_table(source_fd, size_bytes)
            clone_table = _extent_table(clone_fd, size_bytes)
        finally:
            os.close(source_fd)
            os.close(clone_fd)
    except OSError:
        return False
    return (
        source_table == clone_table
        and _sqlite_file_snapshot(source) == source_before
        and _sqlite_file_snapshot(clone) == clone_before
    )


def _read_clone_structure(clone: Path) -> bool:
    try:
        with closing(sqlite3.connect(_sqlite_readonly_uri(clone), uri=True)) as connection:
            connection.execute("PRAGMA query_only=ON")
            connection.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY name"
            ).fetchall()
    except sqlite3.DatabaseError:
        return False
    return True


def _read_source_verification(record_path: Path) -> dict[str, Any] | None:
    try:
        metadata = record_path.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            return None
        value: Any = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def _source_verification_digest(value: dict[str, Any]) -> str:
    unsigned = {key: item for key, item in value.items() if key != "record_sha256"}
    normalized: Any = json.loads(json.dumps(unsigned, ensure_ascii=False))
    encoded = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _write_source_verification(record_path: Path, value: dict[str, Any]) -> tuple[int, int]:
    try:
        metadata = record_path.lstat()
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise ValueError("source verification record must be a regular, non-symlink file")
    return _atomic_write_json(record_path, value, replace=True)


_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_IMPORT_INTEGRITY_OPERATIONS = frozenset(
    {
        "merge_and_activate_single_version_cohorts",
        "import_queue_batch_integrity_check",
    }
)


@dataclass(frozen=True, slots=True)
class _ImportChangelogCandidate:
    changelog_path: Path
    changelog_snapshot: FileSnapshot
    entry_index: int
    operation: str
    after_sha256: str
    time_utc: str
    task_id: str | None
    batch_run_id: str | None
    integrity_basis: str


def _json_object_no_duplicates(raw: bytes) -> dict[str, Any] | None:
    def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key: {key}")
            result[key] = value
        return result

    try:
        parsed: Any = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_duplicates)
    except (UnicodeError, ValueError, json.JSONDecodeError):
        return None
    return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else None


def _pending_batch_integrity_marker_exists(source: Path) -> bool:
    try:
        marker_dir = (
            _canonical_project_root() / ".task-data" / "_scratch" / "msa-merge-batch-integrity"
        )
        if os.path.lexists(marker_dir) and (marker_dir.is_symlink() or not marker_dir.is_dir()):
            return True
        candidates = (
            marker_dir / f".{source.name}.pending-batch-check.json",
            source.parent / f".{source.name}.pending-batch-check.json",
        )
        return any(os.path.lexists(candidate) for candidate in candidates)
    except (OSError, ValueError):
        return True


def _changelog_record_proves_whole_db_integrity(
    record: dict[str, Any], resolved_source: Path
) -> tuple[str, str, str, str | None, str | None, str] | None:
    if record.get("target") != str(resolved_source):
        return None
    after_sha256 = record.get("after_sha256")
    if not isinstance(after_sha256, str) or _SHA256_HEX_RE.fullmatch(after_sha256) is None:
        return None
    time_utc = record.get("time_utc")
    if not isinstance(time_utc, str) or _aware_datetime(time_utc) is None:
        return None
    if "restored_from_backup" in record:
        return None
    operation = record.get("operation")
    if not isinstance(operation, str):
        return None

    integrity_basis: str
    if operation == "merge_and_activate_single_version_cohorts":
        stage_sha256 = record.get("stage_sha256")
        if not isinstance(stage_sha256, str) or _SHA256_HEX_RE.fullmatch(stage_sha256) is None:
            return None
        if "integrity_check" in record and record.get("integrity_check") != "ok":
            return None
        if "batch_integrity_check" in record and record.get("batch_integrity_check") != "ok":
            return None
        if "foreign_key_check" in record and record.get("foreign_key_check") != "ok":
            return None
        integrity_basis = (
            "ok" if record.get("integrity_check") == "ok" else "post_write_integrity_check"
        )
    elif operation == "import_queue_batch_integrity_check":
        if record.get("integrity_check") != "ok":
            return None
        if record.get("foreign_key_check") != "ok":
            return None
        if record.get("before_sha256") != after_sha256:
            return None
        integrity_basis = "ok"
    else:
        return None

    raw_task_id = record.get("task_id")
    if raw_task_id is not None and not isinstance(raw_task_id, str):
        return None
    raw_batch_run_id = record.get("batch_run_id")
    if raw_batch_run_id is not None and not isinstance(raw_batch_run_id, str):
        return None
    return (operation, after_sha256, time_utc, raw_task_id, raw_batch_run_id, integrity_basis)


def _import_changelog_candidate(source: Path) -> _ImportChangelogCandidate | None:
    try:
        source_meta = source.lstat()
        if stat.S_ISLNK(source_meta.st_mode) or not stat.S_ISREG(source_meta.st_mode):
            return None
        if source.parent.is_symlink():
            return None
        formal_dir = (_canonical_project_root() / "data" / "databases").resolve(strict=True)
        resolved_source = source.resolve(strict=True)
        if resolved_source.parent != formal_dir:
            return None
        if _pending_batch_integrity_marker_exists(resolved_source):
            return None
        changelog_path = formal_dir / "MERGE_CHANGELOG.jsonl"
        changelog_snapshot = _regular_snapshot(changelog_path)
        raw = changelog_path.read_bytes()
        if not raw or not raw.endswith(b"\n"):
            return None
        lines = raw.split(b"\n")[:-1]
        if not lines or not lines[-1]:
            return None
        record = _json_object_no_duplicates(lines[-1])
        if record is None:
            return None
        if _regular_snapshot(changelog_path) != changelog_snapshot:
            return None
    except (OSError, ValueError, UnicodeError):
        return None

    proof = _changelog_record_proves_whole_db_integrity(record, resolved_source)
    if proof is None:
        return None
    operation, after_sha256, time_utc, task_id, batch_run_id, integrity_basis = proof
    return _ImportChangelogCandidate(
        changelog_path=changelog_path,
        changelog_snapshot=changelog_snapshot,
        entry_index=len(lines),
        operation=operation,
        after_sha256=after_sha256,
        time_utc=time_utc,
        task_id=task_id,
        batch_run_id=batch_run_id,
        integrity_basis=integrity_basis,
    )


def _import_changelog_summary(candidate: _ImportChangelogCandidate) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "changelog_path": str(candidate.changelog_path),
        "entry_index": candidate.entry_index,
        "operation": candidate.operation,
        "time_utc": candidate.time_utc,
        "after_sha256": candidate.after_sha256,
        "integrity_check": candidate.integrity_basis,
    }
    if candidate.task_id is not None:
        summary["task_id"] = candidate.task_id
    if candidate.batch_run_id is not None:
        summary["batch_run_id"] = candidate.batch_run_id
    return summary


def _valid_cached_import_changelog_summary(summary: object, expected_sha256: str) -> bool:
    if not isinstance(summary, dict):
        return False
    data = cast(dict[str, object], summary)
    entry_index = data.get("entry_index")
    time_utc = data.get("time_utc")
    return (
        isinstance(data.get("changelog_path"), str)
        and bool(data.get("changelog_path"))
        and isinstance(entry_index, int)
        and not isinstance(entry_index, bool)
        and entry_index >= 1
        and data.get("operation") in _IMPORT_INTEGRITY_OPERATIONS
        and data.get("after_sha256") == expected_sha256
        and isinstance(time_utc, str)
        and _aware_datetime(time_utc) is not None
        and data.get("integrity_check") in {"ok", "post_write_integrity_check"}
    )


def _matches_verification(record: dict[str, Any], identity: dict[str, int | str]) -> bool:
    # A reboot renumbers st_dev. The inode, timestamps and shared physical blocks
    # still identify the source, so the device is not compared.
    if any(record.get(key) != value for key, value in identity.items() if key != "device"):
        return False
    sha256 = record.get("sha256")
    if not (
        isinstance(sha256, str)
        and isinstance(record.get("verified_at"), str)
        and record.get("record_sha256") == _source_verification_digest(record)
    ):
        return False
    if record.get("quick_check") == "ok":
        return True
    return (
        record.get("quick_check") == "skipped"
        and record.get("integrity_check") == "ok"
        and _valid_cached_import_changelog_summary(record.get("import_changelog_record"), sha256)
    )


def _verify_clone_by_reuse(
    source: Path, clone: Path, record: dict[str, Any], identity: dict[str, int | str]
) -> bool:
    if not _matches_verification(record, identity):
        return False
    if not _same_physical_blocks(source, clone, int(identity["size_bytes"])):
        return False
    return _read_clone_structure(clone)


def _clonefile(source: Path, destination: Path) -> None:
    if sys.platform != "darwin":
        raise ApfsCloneUnavailableError(
            "APFS read-only clone mode requires macOS clonefile; use backup mode instead"
        )

    clonefile = getattr(ctypes.CDLL(None, use_errno=True), "clonefile", None)
    if clonefile is None:
        raise ApfsCloneUnavailableError("macOS clonefile is unavailable; use backup mode instead")
    clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
    clonefile.restype = ctypes.c_int
    result = clonefile(os.fsencode(source), os.fsencode(destination), 0)
    if result == 0:
        return

    error_number = ctypes.get_errno() or errno.EIO
    error_name = errno.errorcode.get(error_number, f"errno {error_number}")
    if error_number == errno.EXDEV:
        detail = "source and destination are not on the same APFS volume"
    elif error_number in {
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        getattr(errno, "ENOSYS", errno.ENOTSUP),
    }:
        detail = "clonefile is unsupported on this filesystem"
    else:
        detail = "clonefile failed"
    raise ApfsCloneUnavailableError(f"{detail} ({error_name}); use backup mode instead")


def _sqlite_header_version(path: Path) -> tuple[int, int, int]:
    """Return the SQLite change counter, database page count, and file size."""
    metadata = path.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"SQLite path is not a regular, non-symlink file: {path}")
    with path.open("rb") as stream:
        header = stream.read(100)
    if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
        raise ValueError(f"invalid SQLite file header: {path}")
    change_counter = int.from_bytes(header[24:28], "big")
    page_count = int.from_bytes(header[28:32], "big")
    if page_count < 1:
        raise ValueError(f"invalid SQLite page count in header: {path}")
    return change_counter, page_count, metadata.st_size


def _holder_name(holder: str | None) -> str:
    value = holder if holder is not None else os.environ.get("MSA_TASK_CODE")
    normalized = value.strip() if value is not None else ""
    return normalized or "UNKNOWN"


def _holder_record(
    source_db: Path,
    holder: str,
    purpose: str | None,
    *,
    owner_pid: int | None = None,
) -> dict[str, Any]:
    change_counter, page_count, source_size = _sqlite_header_version(source_db)
    record: dict[str, Any] = {
        "holder": holder,
        "pid": os.getpid(),
        "created_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source_path": str(source_db.resolve(strict=True)),
        "source_change_counter": change_counter,
        "source_page_count": page_count,
        "source_size_bytes": source_size,
    }
    if owner_pid is not None:
        if owner_pid < 1:
            raise ValueError("owner_pid must be a positive integer")
        record["owner_pid"] = owner_pid
    if purpose is not None:
        record["purpose"] = purpose
    return record


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _atomic_write_json(
    path: Path, value: dict[str, Any], *, replace: bool = False
) -> tuple[int, int]:
    """Publish a complete JSON sidecar atomically without clobbering on create."""
    safe_value = json.loads(json.dumps(value, ensure_ascii=False))
    encoded = (json.dumps(safe_value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode(
        "utf-8"
    )
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    published_identity: tuple[int, int] | None = None
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        temporary_identity = _identity(temporary)
        if temporary_identity is None:
            raise RuntimeError("temporary holder record disappeared before publication")
        if replace:
            os.replace(temporary, path)
            published_identity = _identity(path)
        else:
            os.link(temporary, path)
            published_identity = _identity(path)
            temporary.unlink()
        if published_identity is None:
            raise RuntimeError("published holder record is not a regular file")
        _fsync_directory(path.parent)
        return published_identity
    except BaseException:
        if not replace and published_identity is not None and _identity(path) == published_identity:
            path.unlink()
        raise
    finally:
        with suppress(FileNotFoundError):
            temporary.unlink()


def _holder_sidecar(clone_path: Path) -> Path:
    return Path(f"{clone_path}{_HOLDER_SUFFIX}")


def _remove_owned_sidecar(path: Path | None, identity: tuple[int, int] | None) -> None:
    if path is not None and identity is not None and _identity(path) == identity:
        path.unlink()


def _pid_alive(pid: int) -> bool | None:
    if pid < 1:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if exc.errno == errno.ESRCH:
            return False
        if exc.errno == errno.EPERM:
            return True
        return None
    return True


def _lsof_clear(path: Path) -> tuple[bool, str | None]:
    options = ["-nP", "+D", str(path)] if path.is_dir() else ["-nPw", "--", str(path)]
    return _lsof_clear_args(options)


def _lsof_clear_args(options: list[str]) -> tuple[bool, str | None]:
    executable = shutil.which("lsof")
    if executable is None:
        return False, "lsof is unavailable"
    args = [executable, *options]
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"lsof could not complete: {exc}"
    if result.returncode not in {0, 1} or result.stdout != "" or result.stderr != "":
        detail = result.stderr.strip() or result.stdout.strip() or f"exit code {result.returncode}"
        return False, f"lsof could not confirm the path is closed: {detail}"
    return True, None


def pre_import_hint(script: str, arguments: Sequence[str]) -> None:
    command = [
        sys.executable, "-B", str(Path(script).resolve()), *arguments, "--allow-pre-import-backup"
    ]
    print("唯讀工作可改用匯入前的狀態", file=sys.stderr)
    print(shlex.join(command), file=sys.stderr)


def _require_closed_for_writes(backup: Path) -> None:
    # An open read handle is a positive control for lsof visibility. Other
    # readers (including the import's integrity check) need not block us.
    with backup.open("rb") as probe:
        try:
            result = subprocess.run(
                ["lsof", "-nP", "-Fpa", "--", str(backup)],
                capture_output=True, text=True, timeout=30, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("backup writer check timed out") from exc
        lines = result.stdout.splitlines()
        if (
            result.returncode or result.stderr or f"p{os.getpid()}" not in lines
            or f"f{probe.fileno()}" not in lines
            or lines.count("ar") != sum(line.startswith("f") for line in lines)
        ):
            raise ValueError("backup is open for writing or cannot be checked")


def _regular_snapshot(path: Path) -> FileSnapshot:
    snapshot = _sqlite_file_snapshot(path)
    if snapshot is None or path.lstat().st_nlink != 1:
        raise ValueError(f"expected a regular file without hardlinks or symlinks: {path}")
    return snapshot


@dataclass(frozen=True, slots=True)
class PreImportBackup:
    path: Path
    sha256: str
    snapshots: dict[Path, FileSnapshot]

    @property
    def notice(self) -> str:
        return f"內容是匯入前的狀態 | {self.path.name} | SHA-256 {self.sha256}"

    def require_digest(self, digest: str) -> None:
        if digest != self.sha256:
            raise ValueError("pre-import backup SHA-256 differs from last after_sha256")

    def validate(self) -> None:
        for item in self.snapshots:
            if item.resolve(strict=True) != item:
                raise ValueError(f"symlink in pre-import path: {item}")
        _require_closed_for_writes(self.path)
        for suffix in _SIDECAR_SUFFIXES:
            if _lexists(Path(f"{self.path}{suffix}")):
                raise ValueError(f"pre-import backup has a SQLite sidecar: {suffix}")
        if any(_regular_snapshot(item) != before for item, before in self.snapshots.items()):
            raise ValueError("pre-import backup, lease or changelog changed")


def _json_record(raw: bytes) -> dict[str, object]:
    value: object = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], value)


def pre_import_backup(source: Path) -> PreImportBackup | None:
    """Only a merge lease permits substitution. A busy writer alone does not."""
    directory = source.parent
    lease = directory / "locks" / f"{source.name}.lease.json"
    if not _lexists(lease):
        return None
    if directory != _canonical_project_root() / "data" / "databases":
        raise ValueError("pre-import backup requires a formal database")
    log = directory / "MERGE_CHANGELOG.jsonl"
    backups = directory / "backups"
    for item in (source, lease, log, backups):
        if item.resolve(strict=True) != item:
            raise ValueError(f"symlink in pre-import path: {item}")
    _regular_snapshot(source)
    snapshots = {item: _regular_snapshot(item) for item in (lease, log)}
    lease_data = _json_record(lease.read_bytes())
    if lease_data.get("mode") != "WRITE":
        raise ValueError("invalid formal merge lease")
    pid = lease_data.get("creator_pid")
    if type(pid) is not int or not 0 < pid < 2**31 or not _pid_alive(pid):
        raise ValueError("formal merge lease has no live writer")
    started = _aware_datetime(lease_data.get("started_at"))
    if started and snapshots[log][3] >= started.timestamp() * 1_000_000_000:
        raise ValueError("changelog already advanced during this lease")
    last = b""
    with log.open("rb") as stream:
        for line in stream:
            last = line
    if not last.endswith(b"\n"):
        raise ValueError("missing or incomplete last MERGE_CHANGELOG record")
    entry = _json_record(last)
    if entry.get("target", str(source)) != str(source):
        raise ValueError("last MERGE_CHANGELOG record does not match the source")
    digest = entry.get("after_sha256")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid last MERGE_CHANGELOG after_sha256")
    # Use the newest timestamped candidate only. Never search older backups
    # for a matching hash when the newest is partial or unsafe.
    pattern = re.compile(re.escape(source.name) + r"\.\d{8}T\d{6}Z\.[\w-]+\.sqlite3")
    backup = max((p for p in backups.iterdir() if pattern.fullmatch(p.name)), default=None)
    if backup is None:
        raise ValueError("no pre-import backup available")
    snapshots[backup] = _regular_snapshot(backup)
    result = PreImportBackup(backup, digest, snapshots)
    result.validate()
    return result


class TemporaryScratchDbClone:
    """Create a verified read-only SQLite clone and remove only its own files."""

    def __init__(
        self,
        source_db: str | os.PathLike[str],
        scratch_dir: str | os.PathLike[str],
        *,
        multiplier: int = 2,
        min_reserve_bytes: int = DEFAULT_MIN_RESERVE_BYTES,
        use_sqlite_backup: bool = True,
        holder: str | None = None,
        purpose: str | None = None,
    ) -> None:
        if not use_sqlite_backup:
            raise ValueError("only SQLite Online Backup API clones are supported")
        self.source_db = Path(source_db)
        self.scratch_dir = Path(scratch_dir)
        self.multiplier = multiplier
        self.min_reserve_bytes = min_reserve_bytes
        self.holder = _holder_name(holder)
        self.purpose = purpose
        self.clone_path: Path | None = None
        self._clone_identity: tuple[int, int] | None = None
        self._holder_path: Path | None = None
        self._holder_identity: tuple[int, int] | None = None
        self._active = False

    @property
    def path(self) -> Path:
        if self.clone_path is None:
            raise RuntimeError("scratch clone has not been created")
        return self.clone_path

    def __enter__(self) -> Path:
        if self._active:
            raise RuntimeError("scratch clone context is already active")

        assert_clone_headroom(
            self.source_db,
            self.scratch_dir,
            multiplier=self.multiplier,
            min_reserve_bytes=self.min_reserve_bytes,
        )
        _validate_scratch_dir(self.scratch_dir)

        descriptor, filename = tempfile.mkstemp(
            prefix=".msa-scratch-clone-",
            suffix=".sqlite3",
            dir=self.scratch_dir,
        )
        self.clone_path = Path(filename)
        metadata = os.fstat(descriptor)
        self._clone_identity = (metadata.st_dev, metadata.st_ino)
        self._active = True
        try:
            os.close(descriptor)
            self._backup_and_verify()
            current_identity = _identity(self.path)
            if current_identity != self._clone_identity:
                raise RuntimeError("scratch clone file identity changed during creation")
            self._write_holder_record()
            os.chmod(self.path, 0o444)
            return self.path
        except BaseException as exc:
            try:
                self._cleanup_owned_files()
            except OSError as cleanup_error:
                raise cleanup_error from exc
            finally:
                self._active = False
            raise

    def _write_holder_record(self) -> None:
        self._holder_path = _holder_sidecar(self.path)
        self._holder_identity = _atomic_write_json(
            self._holder_path,
            _holder_record(self.source_db, self.holder, self.purpose),
        )

    def _backup_and_verify(self) -> None:
        with closing(sqlite3.connect(_sqlite_readonly_uri(self.source_db), uri=True)) as source:
            source.execute("PRAGMA query_only=ON")
            with closing(sqlite3.connect(self.path)) as destination:
                source.backup(destination)
                destination.commit()

        with closing(sqlite3.connect(_sqlite_readonly_uri(self.path), uri=True)) as check:
            check.execute("PRAGMA query_only=ON")
            result = check.execute("PRAGMA quick_check").fetchall()
        if result != [("ok",)]:
            raise ValueError("scratch clone PRAGMA quick_check failed")

    def _cleanup_owned_files(self) -> None:
        if self.clone_path is None:
            return
        _remove_owned_sidecar(self._holder_path, self._holder_identity)
        sidecars = (Path(f"{self.clone_path}{suffix}") for suffix in _SIDECAR_SUFFIXES)
        paths = (self.clone_path, *sidecars)
        for path in paths:
            identity = _identity(path)
            if identity is None:
                continue
            if path == self.clone_path and identity != self._clone_identity:
                continue
            path.unlink()

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: object,
    ) -> Literal[False]:
        try:
            self._cleanup_owned_files()
        except OSError as cleanup_error:
            if exception is not None:
                raise cleanup_error from exception
            raise
        finally:
            self._active = False
        return False


class TemporaryApfsReadonlyScratchDbClone:
    """Create a byte-verified, read-only APFS clone and remove only its own file.

    Open the database with ``sqlite3.connect(clone.uri, uri=True)``. The URI
    includes ``mode=ro&immutable=1`` so SQLite will not create sidecars.
    """

    def __init__(
        self,
        source_db: str | os.PathLike[str],
        scratch_dir: str | os.PathLike[str],
        *,
        min_reserve_bytes: int = DEFAULT_APFS_MIN_RESERVE_BYTES,
        clone_file: CloneFile | None = None,
        holder: str | None = None,
        purpose: str | None = None,
        owner_pid: int | None = None,
        full_verify: bool = False,
        allow_pre_import_backup: bool = False,
        verification_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        self.requested_source = Path(source_db)
        self.allow_pre_import_backup = allow_pre_import_backup
        self.verification_dir = Path(verification_dir) if verification_dir is not None else None
        self.backup: PreImportBackup | None = None
        self._new_verification: tuple[Path, tuple[int, int]] | None = None
        self.source_db = Path(source_db)
        self.scratch_dir = Path(scratch_dir)
        self.min_reserve_bytes = min_reserve_bytes
        self.clone_file = clone_file or _clonefile
        self.holder = _holder_name(holder)
        self.purpose = purpose
        self.owner_pid = owner_pid
        self.full_verify = full_verify
        self.verification_mode: Literal["FULL", "REUSED", "REUSED_IMPORT_CHECK"] | None = None
        self.verification_record_time: str | None = None
        self.verification_skipped_checks: tuple[str, ...] = ()
        self.verification_clone_proof: str | None = None
        self.verification_changelog_record: dict[str, Any] | None = None
        self.clone_path: Path | None = None
        self._clone_identity: tuple[int, int] | None = None
        self._source_snapshot: tuple[int, int, int, int, int, int] | None = None
        self._clone_directory: Path | None = None
        self._clone_directory_identity: tuple[int, int] | None = None
        self._holder_path: Path | None = None
        self._holder_identity: tuple[int, int] | None = None
        self._active = False

    @property
    def path(self) -> Path:
        if self.clone_path is None:
            raise RuntimeError("APFS scratch clone has not been created")
        return self.clone_path

    @property
    def uri(self) -> str:
        return f"{self.path.as_uri()}?mode=ro&immutable=1"

    def __enter__(self) -> Path:
        if self._active:
            raise RuntimeError("APFS scratch clone context is already active")

        self._new_verification = None
        self.backup = (
            pre_import_backup(self.requested_source) if self.allow_pre_import_backup else None
        )
        self.source_db = self.backup.path if self.backup else self.requested_source
        assert_apfs_clone_headroom(
            self.source_db,
            self.scratch_dir,
            min_reserve_bytes=self.min_reserve_bytes,
        )
        _validate_scratch_dir(self.scratch_dir)
        source_metadata = self.source_db.lstat()
        if not stat.S_ISREG(source_metadata.st_mode):
            raise ValueError("SQLite source must be a regular file")
        destination_metadata = self.scratch_dir.stat()
        if source_metadata.st_dev != destination_metadata.st_dev:
            raise ApfsCloneUnavailableError(
                "source and destination are on different volumes; APFS clone mode requires "
                "the same APFS volume; use backup mode instead"
            )
        wal_issue = _active_wal_issue(self.source_db)
        if wal_issue is not None:
            raise ActiveSQLiteWalError(wal_issue)
        journal_issue = _active_journal_issue(self.source_db)
        if journal_issue is not None:
            raise ActiveSQLiteJournalError(journal_issue)
        merge_issue = _active_merge_write_issue(self.source_db)
        if merge_issue is not None:
            raise ActiveMergeWriteError(merge_issue)

        self._source_snapshot = _sqlite_file_snapshot(self.source_db)
        if self._source_snapshot is None:
            raise ValueError("SQLite source changed or is not a regular file")

        directory = Path(tempfile.mkdtemp(prefix=".msa-apfs-clone-", dir=self.scratch_dir))
        self._clone_directory = directory
        self._clone_directory_identity = _directory_identity(directory)
        self.clone_path = directory / "snapshot.sqlite3"
        self._active = True
        try:
            if _sqlite_file_snapshot(self.source_db) != self._source_snapshot:
                raise ValueError("SQLite source changed before APFS clone")
            self.clone_file(self.source_db, self.path)
            self._clone_identity = _identity(self.path)
            if self._clone_identity is None:
                raise RuntimeError("APFS clonefile did not create a regular file")
            if _sqlite_file_snapshot(self.source_db) != self._source_snapshot:
                raise ValueError("SQLite source changed during APFS clone")
            os.chmod(self.path, 0o444)
            self._verify_clone()
            wal_issue = _active_wal_issue(self.source_db)
            if wal_issue is not None:
                raise ActiveSQLiteWalError(wal_issue)
            journal_issue = _active_journal_issue(self.source_db)
            if journal_issue is not None:
                raise ActiveSQLiteJournalError(journal_issue)
            merge_issue = _active_merge_write_issue(self.source_db)
            if merge_issue is not None:
                raise ActiveMergeWriteError(merge_issue)
            self._write_holder_record()
            if self.backup:
                self.backup.validate()
            return self.path
        except BaseException as exc:
            try:
                self._cleanup_owned_files(rejected=True)
            except OSError as cleanup_error:
                raise cleanup_error from exc
            finally:
                self._active = False
            raise

    def matches_pre_import_copy(
        self, database: Path, registered: Path, holder: dict[str, Any]
    ) -> bool:
        """Bind a report to the live context even after backup retention runs."""
        return (
            self._active
            and self.backup is not None
            and self.requested_source.samefile(registered)
            and database == self.path
            and self._clone_identity is not None
            and _identity(database) == self._clone_identity
            and _identity(_holder_sidecar(database)) == self._holder_identity
            and holder.get("source_path") == str(self.backup.path)
            and holder.get("source_sha256") == self.backup.sha256
            and holder.get("pre_import_backup") == self.backup.notice
            and holder.get("source_size_bytes") == database.stat().st_size
        )

    def _write_holder_record(self) -> None:
        self._holder_path = _holder_sidecar(self.path)
        record = _holder_record(
            self.source_db,
            self.holder,
            self.purpose,
            owner_pid=self.owner_pid,
        )
        if self.backup:
            record["pre_import_backup"] = self.backup.notice
            record["source_sha256"] = self.backup.sha256
        record["verification_mode"] = self.verification_mode
        record["verification_record_time"] = self.verification_record_time
        record["verification_skipped_checks"] = list(self.verification_skipped_checks)
        if self.verification_clone_proof is not None:
            record["verification_clone_proof"] = self.verification_clone_proof
        if self.verification_changelog_record is not None:
            record["verification_changelog_record"] = self.verification_changelog_record
        self._holder_identity = _atomic_write_json(
            self._holder_path, record
        )

    def _verify_clone_with_import_changelog(
        self, candidate: _ImportChangelogCandidate
    ) -> tuple[str, str, tuple[str, ...]] | None:
        source_before = _sqlite_file_snapshot(self.source_db)
        clone_before = _sqlite_file_snapshot(self.path)
        if source_before is None or source_before != self._source_snapshot:
            raise ValueError("SQLite source changed during APFS clone verification")
        if clone_before is None:
            raise ValueError("APFS clone is not a regular SQLite file")
        source_size = source_before[2]
        clone_size = clone_before[2]
        if clone_size != source_size:
            raise ValueError(
                f"APFS clone size mismatch: source_bytes={source_size}, clone_bytes={clone_size}"
            )
        source_digest = _sha256_file(self.source_db)
        if _sqlite_file_snapshot(self.source_db) != source_before:
            raise ValueError("SQLite source changed during APFS clone verification")
        if _sqlite_file_snapshot(self.path) != clone_before:
            raise ValueError("APFS clone changed during verification")
        if source_digest != candidate.after_sha256:
            return None
        try:
            changelog_unchanged = (
                _regular_snapshot(candidate.changelog_path) == candidate.changelog_snapshot
            )
        except (OSError, ValueError):
            return None
        if (
            not changelog_unchanged
            or _pending_batch_integrity_marker_exists(self.source_db)
            or _active_merge_write_issue(self.source_db) is not None
        ):
            return None
        if _same_physical_blocks(self.source_db, self.path, source_size):
            clone_proof = "same_physical_blocks"
            skipped: tuple[str, ...] = ("clone_sha256", "quick_check")
        else:
            clone_digest = _sha256_file(self.path)
            if clone_digest != source_digest:
                raise ValueError("APFS clone SHA-256 mismatch")
            clone_proof = "clone_sha256"
            skipped = ("quick_check",)
        if not _read_clone_structure(self.path):
            return None
        if _sqlite_file_snapshot(self.source_db) != source_before:
            raise ValueError("SQLite source changed during APFS clone verification")
        if _sqlite_file_snapshot(self.path) != clone_before:
            raise ValueError("APFS clone changed during verification")
        return source_digest, clone_proof, skipped

    def _verify_clone(self) -> None:
        record_path, lock_path = _source_verification_paths(
            self.source_db, verification_dir=self.verification_dir
        )
        # Serialize backup verification without leaving a new lock file on rejection.
        lock_fd = os.open(record_path.parent, os.O_RDONLY) if self.backup else os.open(
            lock_path,
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        lock_started = time.monotonic()
        locked = False
        try:
            while True:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    if time.monotonic() - lock_started >= _SOURCE_VERIFY_WAIT_SECONDS:
                        break
                    time.sleep(_SOURCE_VERIFY_POLL_SECONDS)
            try:
                identity = _source_verification_identity(self.source_db)
            except ValueError:
                if self.backup:
                    raise
                self._full_verify_clone()
                self.verification_mode = "FULL"
                self.verification_skipped_checks = ()
                self.verification_clone_proof = "clone_sha256"
                self.verification_changelog_record = None
                self.verification_record_time = datetime.now(UTC).isoformat(
                    timespec="seconds"
                ).replace("+00:00", "Z")
                return
            record = _read_source_verification(record_path)
            if (
                not self.full_verify
                and record is not None
                and _verify_clone_by_reuse(self.source_db, self.path, record, identity)
            ):
                if self.backup:
                    self.backup.require_digest(record["sha256"])
                self.verification_mode = "REUSED"
                self.verification_record_time = str(record["verified_at"])
                self.verification_skipped_checks = (
                    "source_sha256",
                    "clone_sha256",
                    "quick_check",
                )
                self.verification_clone_proof = "same_physical_blocks"
                raw_summary = record.get("import_changelog_record")
                self.verification_changelog_record = (
                    dict(cast(dict[str, Any], raw_summary))
                    if isinstance(raw_summary, dict)
                    else None
                )
                return

            if not self.full_verify and self.backup is None:
                candidate = _import_changelog_candidate(self.source_db)
                if candidate is not None:
                    reused_import = self._verify_clone_with_import_changelog(candidate)
                    if reused_import is not None:
                        source_digest, clone_proof, skipped = reused_import
                        summary = _import_changelog_summary(candidate)
                        self.verification_mode = "REUSED_IMPORT_CHECK"
                        self.verification_record_time = datetime.now(UTC).isoformat(
                            timespec="seconds"
                        ).replace("+00:00", "Z")
                        self.verification_skipped_checks = skipped
                        self.verification_clone_proof = clone_proof
                        self.verification_changelog_record = summary
                        current_identity = _source_verification_identity(self.source_db)
                        if current_identity != identity:
                            raise ValueError(
                                "SQLite source changed before verification record publication"
                            )
                        verification = {
                            **identity,
                            "sha256": source_digest,
                            "quick_check": "skipped",
                            "integrity_check": "ok",
                            "skipped_checks": list(skipped),
                            "clone_proof": clone_proof,
                            "import_changelog_record": summary,
                            "verified_at": self.verification_record_time,
                        }
                        verification["record_sha256"] = _source_verification_digest(verification)
                        if locked:
                            _write_source_verification(record_path, verification)
                        return

            source_digest = self._full_verify_clone()
            if self.backup:
                self.backup.validate()
            self.verification_mode = "FULL"
            self.verification_skipped_checks = ()
            self.verification_clone_proof = "clone_sha256"
            self.verification_changelog_record = None
            self.verification_record_time = datetime.now(UTC).isoformat(
                timespec="seconds"
            ).replace("+00:00", "Z")
            current_identity = _source_verification_identity(self.source_db)
            if current_identity != identity:
                raise ValueError("SQLite source changed before verification record publication")
            verification = {
                **identity,
                "sha256": source_digest,
                "quick_check": "ok",
                "verified_at": self.verification_record_time,
            }
            verification["record_sha256"] = _source_verification_digest(verification)
            if locked:
                published = _write_source_verification(record_path, verification)
                if self.backup:
                    self._new_verification = record_path, published
        finally:
            if locked:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def _full_verify_clone(self) -> str:
        source_before = _sqlite_file_snapshot(self.source_db)
        clone_before = _sqlite_file_snapshot(self.path)
        if source_before is None or source_before != self._source_snapshot:
            raise ValueError("SQLite source changed during APFS clone verification")
        if clone_before is None:
            raise ValueError("APFS clone is not a regular SQLite file")
        source_size = source_before[2]
        clone_size = clone_before[2]
        if clone_size != source_size:
            raise ValueError(
                f"APFS clone size mismatch: source_bytes={source_size}, clone_bytes={clone_size}"
            )
        source_digest = _sha256_file(self.source_db)
        if self.backup:
            self.backup.require_digest(source_digest)
        clone_digest = _sha256_file(self.path)
        if clone_digest != source_digest:
            raise ValueError("APFS clone SHA-256 mismatch")

        try:
            with closing(sqlite3.connect(self.uri, uri=True)) as check:
                check.execute("PRAGMA query_only=ON")
                result = check.execute("PRAGMA quick_check").fetchall()
        except sqlite3.DatabaseError as exc:
            raise ValueError("APFS clone SQLite PRAGMA quick_check failed") from exc
        if result != [("ok",)]:
            raise ValueError("APFS clone SQLite PRAGMA quick_check failed")

        if _sqlite_file_snapshot(self.source_db) != source_before:
            raise ValueError("SQLite source changed during APFS clone verification")
        if _sqlite_file_snapshot(self.path) != clone_before:
            raise ValueError("APFS clone changed during verification")
        return source_digest

    def _cleanup_owned_files(self, *, rejected: bool = False) -> None:
        if rejected and self._new_verification:
            _remove_owned_sidecar(*self._new_verification)
        _remove_owned_sidecar(self._holder_path, self._holder_identity)
        if (
            self.clone_path is not None
            and self._clone_identity is not None
            and _identity(self.clone_path) == self._clone_identity
        ):
            self.clone_path.unlink()
        if (
            self._clone_directory is not None
            and self._clone_directory_identity is not None
            and _directory_identity(self._clone_directory) == self._clone_directory_identity
        ):
            self._clone_directory.rmdir()

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: object,
    ) -> Literal[False]:
        try:
            self._cleanup_owned_files(rejected=exception is not None)
        except OSError as cleanup_error:
            if exception is not None:
                raise cleanup_error from exception
            raise
        finally:
            self._active = False
        return False


def _lexists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _persistent_apfs_clone(
    source_db: Path,
    destination: Path,
    *,
    holder: str,
    purpose: str | None,
    owner_pid: int | None = None,
    clone_file: CloneFile | None = None,
    full_verify: bool = False,
    allow_pre_import_backup: bool = False,
    verification_dir: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    if not destination.is_absolute() or ".." in destination.parts:
        raise ValueError("dest must be an absolute path without parent traversal")
    _validate_scratch_dir(destination.parent)
    sidecar = _holder_sidecar(destination)
    writer_lock = Path(f"{destination}.writer.lock")
    if _lexists(destination) or _lexists(sidecar) or _lexists(writer_lock):
        raise FileExistsError(
            f"clone destination, holder record, or writer lock already exists: {destination}"
        )

    context = TemporaryApfsReadonlyScratchDbClone(
        source_db,
        destination.parent,
        clone_file=clone_file,
        holder=holder,
        purpose=purpose,
        owner_pid=owner_pid,
        full_verify=full_verify,
        allow_pre_import_backup=allow_pre_import_backup,
        verification_dir=verification_dir,
    )
    clone_identity: tuple[int, int] | None = None
    holder_identity: tuple[int, int] | None = None
    writer_lock_identity: tuple[int, int] | None = None
    writer_lock_birthtime: float | None = None
    published = False
    try:
        with context as temporary_clone:
            temporary_holder = _holder_sidecar(temporary_clone)
            clone_identity = _identity(temporary_clone)
            holder_identity = _identity(temporary_holder)
            if clone_identity is None or holder_identity is None:
                raise RuntimeError("verified clone or holder record disappeared before publication")
            try:
                os.link(temporary_clone, destination)
                if _identity(destination) != clone_identity:
                    raise RuntimeError("published clone identity changed")
                lock_fd = os.open(writer_lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    os.fsync(lock_fd)
                    lock_stat = os.fstat(lock_fd)
                    writer_lock_identity = (lock_stat.st_dev, lock_stat.st_ino)
                    writer_lock_birthtime = _birth_time(lock_stat)
                finally:
                    os.close(lock_fd)
                if _identity(writer_lock) != writer_lock_identity:
                    raise RuntimeError("published writer lock identity changed")
                holder_record = json.loads(temporary_holder.read_text(encoding="utf-8"))
                holder_record["writer_lock_identity"] = {
                    "device": writer_lock_identity[0],
                    "inode": writer_lock_identity[1],
                }
                if writer_lock_birthtime is not None:
                    # Outside writer_lock_identity, which older checkouts compare whole.
                    holder_record["writer_lock_birthtime"] = writer_lock_birthtime
                with temporary_holder.open("w", encoding="utf-8") as stream:
                    json.dump(holder_record, stream, ensure_ascii=False, sort_keys=True)
                    stream.flush()
                    os.fsync(stream.fileno())
                if _identity(temporary_holder) != holder_identity:
                    raise RuntimeError(
                        "temporary holder identity changed while binding writer lock"
                    )
                os.link(temporary_holder, sidecar)
                if _identity(sidecar) != holder_identity:
                    raise RuntimeError("published holder record identity changed")
                _fsync_directory(destination.parent)
                if context.backup:
                    context.backup.validate()
                published = True
            except BaseException:
                _remove_owned_sidecar(writer_lock, writer_lock_identity)
                _remove_owned_sidecar(sidecar, holder_identity)
                _remove_owned_sidecar(destination, clone_identity)
                raise
    except BaseException:
        if published:
            _remove_owned_sidecar(writer_lock, writer_lock_identity)
            _remove_owned_sidecar(sidecar, holder_identity)
            _remove_owned_sidecar(destination, clone_identity)
        raise

    record = json.loads(sidecar.read_text(encoding="utf-8"))
    result: dict[str, object] = {
        "path": str(destination),
        "holder_path": str(sidecar),
        "writer_lock_path": str(writer_lock),
        "verification_mode": context.verification_mode,
        "verification_record_time": context.verification_record_time,
        "verification_skipped_checks": list(context.verification_skipped_checks),
        "holder": record,
    }
    if context.verification_clone_proof is not None:
        result["verification_clone_proof"] = context.verification_clone_proof
    if context.verification_changelog_record is not None:
        result["verification_changelog_record"] = context.verification_changelog_record
    return result


def _record_from_sidecar(sidecar: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        metadata = sidecar.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            return None, "holder record is not a regular, non-symlink file"
        raw_value: Any = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, f"holder record cannot be read: {exc}"
    if not isinstance(raw_value, dict):
        return None, "holder record is not a JSON object"
    value = cast(dict[str, Any], raw_value)
    required_strings = ("holder", "created_at", "source_path")
    if any(not isinstance(value.get(key), str) or not value[key] for key in required_strings):
        return None, "holder record is missing required text fields"
    pid = value.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid < 1:
        return None, "holder record has an invalid pid"
    owner_pid = value.get("owner_pid")
    if owner_pid is not None and (
        not isinstance(owner_pid, int) or isinstance(owner_pid, bool) or owner_pid < 1
    ):
        return None, "holder record has an invalid owner_pid"
    if not Path(value["source_path"]).is_absolute():
        return None, "holder record source_path is not absolute"
    for key in ("source_change_counter", "source_page_count", "source_size_bytes"):
        number = value.get(key)
        if not isinstance(number, int) or isinstance(number, bool) or number < 0:
            return None, f"holder record has an invalid {key}"
    if value["source_page_count"] < 1:
        return None, "holder record has an invalid source_page_count"
    released_at = value.get("released_at")
    if "released_at" in value and (not isinstance(released_at, str) or not released_at):
        return None, "holder record has an invalid released_at"
    normalized: Any = json.loads(json.dumps(value, ensure_ascii=False))
    return cast(dict[str, Any], normalized), None


def _record_version(record: dict[str, Any]) -> dict[str, Any]:
    version: dict[str, Any] = {
        "source_path": record["source_path"],
        "change_counter": record["source_change_counter"],
        "page_count": record["source_page_count"],
        "size_bytes": record["source_size_bytes"],
    }
    normalized: Any = json.loads(json.dumps(version, ensure_ascii=False))
    return cast(dict[str, Any], normalized)


def _clone_size(path: Path) -> int:
    try:
        metadata = path.lstat()
    except OSError:
        return 0
    if stat.S_ISREG(metadata.st_mode):
        return metadata.st_size
    if not stat.S_ISDIR(metadata.st_mode):
        return 0
    total = 0
    for current, directories, files in os.walk(path, followlinks=False):
        current_path = Path(current)
        directories[:] = [name for name in directories if not (current_path / name).is_symlink()]
        for name in files:
            candidate = current_path / name
            try:
                candidate_metadata = candidate.lstat()
            except OSError:
                continue
            if stat.S_ISREG(candidate_metadata.st_mode):
                total += candidate_metadata.st_size
    return total


def _observed_directory_versions(path: Path) -> list[dict[str, Any]]:
    versions: list[dict[str, Any]] = []
    for current, directories, files in os.walk(path, followlinks=False):
        current_path = Path(current)
        directories[:] = [name for name in directories if not (current_path / name).is_symlink()]
        for name in files:
            candidate = current_path / name
            try:
                counter, page_count, size_bytes = _sqlite_header_version(candidate)
            except (OSError, ValueError):
                continue
            version = {
                "source_path": None,
                "change_counter": counter,
                "page_count": page_count,
                "size_bytes": size_bytes,
            }
            if version not in versions:
                versions.append(version)
    return versions


def _safe_asset(path: Path) -> bool:
    try:
        metadata = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(metadata.st_mode) or stat.S_ISDIR(metadata.st_mode)


def _regular_file_snapshot(path: Path) -> tuple[FileSnapshot | None, str | None]:
    try:
        metadata = path.lstat()
    except OSError as exc:
        return None, f"無法檢查檔案狀態 {path}: {exc}"
    if stat.S_ISLNK(metadata.st_mode):
        return None, f"檔案是連結; 整組保留: {path}"
    if not stat.S_ISREG(metadata.st_mode):
        return None, f"檔案類型不支援; 整組保留: {path}"
    return (
        (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_mode,
            metadata.st_size,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
        ),
        None,
    )


def _extra_sqlite_sidecar_error(clone_path: Path) -> str | None:
    for suffix in (*_SIDECAR_SUFFIXES, "-journal"):
        sidecar = Path(f"{clone_path}{suffix}")
        try:
            sidecar.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            return f"無法檢查 SQLite sidecar; 整組保留: {sidecar}: {exc}"
        return f"額外 SQLite sidecar 存在; 整組保留: {sidecar}"
    return None


def _aware_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def _holder_created_more_than_24_hours_ago(created_at: str, now: datetime) -> bool:
    created = _aware_datetime(created_at)
    return created is not None and now - created.astimezone(UTC) > _ORPHAN_MIN_AGE


def _single_holder_component(holder: str) -> bool:
    return (
        bool(holder)
        and holder not in {".", ".."}
        and "\0" not in holder
        and (os.sep not in holder and (os.altsep is None or os.altsep not in holder))
    )


def _run_guard_liveness_evidence(
    holder: str,
    created_at: str,
    root: Path,
    now: datetime,
    clone_path: Path,
    registrations: msa_task_owner.RegistrationSnapshot,
) -> tuple[list[LivenessEvidence], str | None]:
    created = _aware_datetime(created_at)
    if created is None:
        return [], "holder created_at is not a timezone-aware timestamp"
    if not _single_holder_component(holder):
        return [], "holder is not a safe run-guard path component"
    try:
        metadata = root.lstat()
    except FileNotFoundError:
        return [], None
    except OSError as exc:
        return [], f"run-guard root cannot be checked: {exc}"
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        return [], "run-guard root is not a real directory"

    if created.astimezone(_TAIPEI).date() > now.astimezone(_TAIPEI).date():
        return [], None
    match = msa_task_owner.resolve_owner(registrations, holder, [clone_path])
    if match.method == "unreadable":
        return [], match.reason or "run-guard registrations cannot be read"
    if match.method == "ambiguous":
        return [], match.reason or "run-guard owner is ambiguous"
    if match.task is None:
        return [], None
    if registrations.continued_codes is None:
        return [], "run-guard continuation state cannot be read"
    if match.task.code in registrations.continued_codes:
        return [], None

    for owner_path in match.task.owner_paths:
        try:
            released = msa_run_guard._entry_is_released(  # pyright: ignore[reportPrivateUsage]
                owner_path, list(registrations.roots)
            )
            done = msa_run_guard._entry_is_done(  # pyright: ignore[reportPrivateUsage]
                owner_path, list(registrations.roots)
            )
        except (OSError, RuntimeError, ValueError, OverflowError) as exc:
            return [], f"run-guard owner state cannot be read: {exc}"
        if released or done:
            continue
        return [
            {
                "source": "run_guard",
                "path": str(owner_path / "owner.json"),
                "holder_code": match.task.code,
                "match_method": match.method,
            }
        ], None
    return [], None


def _space_lease_liveness_evidence(
    holder: str,
    root: Path,
    now: datetime,
    pid_checker: PidChecker,
) -> tuple[list[LivenessEvidence], str | None]:
    if not _single_holder_component(holder):
        return [], "holder is not a safe space-lease path component"
    try:
        root_metadata = root.lstat()
    except FileNotFoundError:
        return [], None
    except OSError as exc:
        return [], f"space-lease directory cannot be checked: {exc}"
    if stat.S_ISLNK(root_metadata.st_mode) or not stat.S_ISDIR(root_metadata.st_mode):
        return [], "space-lease path is not a real directory"

    lease_path = root / f"{holder}.json"
    try:
        lease_metadata = lease_path.lstat()
    except FileNotFoundError:
        return [], None
    except OSError as exc:
        return [], f"space lease cannot be checked: {exc}"
    if stat.S_ISLNK(lease_metadata.st_mode) or not stat.S_ISREG(lease_metadata.st_mode):
        return [], "space lease is not a regular, non-symlink file"
    try:
        raw_value: object = json.loads(lease_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return [], f"space lease cannot be read: {exc}"
    if not isinstance(raw_value, dict):
        return [], "space lease is not a JSON object"
    lease = cast(dict[str, Any], raw_value)
    need_gib = lease.get("need_gib")
    created_at = _aware_datetime(lease.get("created_at"))
    expires_at = _aware_datetime(lease.get("expires_at"))
    lease_pid = lease.get("pid")
    paths_value: object = lease.get("paths", [])
    paths_are_strings = isinstance(paths_value, list) and all(
        isinstance(path_value, str) for path_value in cast(list[object], paths_value)
    )
    if (
        lease.get("code") != holder
        or not isinstance(need_gib, (int, float))
        or isinstance(need_gib, bool)
        or not math.isfinite(need_gib)
        or need_gib <= 0
        or created_at is None
        or expires_at is None
        or (
            lease_pid is not None
            and (not isinstance(lease_pid, int) or isinstance(lease_pid, bool) or lease_pid < 1)
        )
        or not paths_are_strings
    ):
        return [], "space lease has invalid fields"
    if expires_at.astimezone(UTC) <= now:
        return [], None
    if lease_pid is not None:
        pid_status = pid_checker(lease_pid)
        if pid_status is False:
            return [], None
        if pid_status is not True:
            return [], "space-lease PID liveness could not be determined"
    return [
        {
            "source": "space_lease",
            "path": str(lease_path),
            "holder": holder,
        }
    ], None


def _holder_lifecycle_status(
    record: dict[str, Any],
    pid_checker: PidChecker,
    *,
    run_guard_root: Path,
    space_lease_root: Path,
    now: datetime,
    clone_path: Path,
    registrations: msa_task_owner.RegistrationSnapshot,
) -> tuple[str, list[LivenessEvidence], list[str]]:
    if isinstance(record.get("released_at"), str):
        return "RELEASED", [], []

    evidence: list[LivenessEvidence] = []
    errors: list[str] = []
    pid_unknown = False
    for label in ("owner_pid", "pid"):
        pid = record.get(label)
        if not isinstance(pid, int) or isinstance(pid, bool):
            continue
        alive = pid_checker(pid)
        if alive is True:
            evidence.append({"source": label, "pid": pid})
        elif alive is None:
            pid_unknown = True
            errors.append(f"{label} liveness could not be determined")

    run_guard_evidence, run_guard_error = _run_guard_liveness_evidence(
        str(record["holder"]),
        str(record["created_at"]),
        run_guard_root,
        now,
        clone_path,
        registrations,
    )
    evidence.extend(run_guard_evidence)
    if run_guard_error is not None:
        errors.append(run_guard_error)
    lease_evidence, lease_error = _space_lease_liveness_evidence(
        str(record["holder"]), space_lease_root, now, pid_checker
    )
    evidence.extend(lease_evidence)
    if lease_error is not None:
        errors.append(lease_error)

    if evidence:
        return "ACTIVE", evidence, errors
    if pid_unknown or errors:
        return "UNKNOWN", [], errors
    return "ORPHAN", [], []


def holder_liveness(
    holder_json_path: str | os.PathLike[str],
    *,
    pid_checker: PidChecker | None = None,
    run_guard_root: str | os.PathLike[str] | None = None,
    space_lease_root: str | os.PathLike[str] | None = None,
    now: datetime | None = None,
    owner_snapshot: msa_task_owner.RegistrationSnapshot | None = None,
) -> HolderLiveness:
    """Read one holder sidecar and return its shared lifecycle and liveness evidence."""
    sidecar = Path(holder_json_path)
    record, record_error = _record_from_sidecar(sidecar)
    if record_error is not None or record is None:
        detail = record_error or "holder record is unavailable"
        return HolderLiveness(None, "UNKNOWN", errors=(detail,))

    try:
        project_root = _canonical_project_root()
    except (OSError, UnicodeError, ValueError) as exc:
        return HolderLiveness(
            str(record["holder"]), "UNKNOWN", errors=(f"project root cannot be identified: {exc}",)
        )
    guard_root = (
        Path(run_guard_root)
        if run_guard_root is not None
        else project_root / ".task-data" / "_scratch"
    )
    lease_root = (
        Path(space_lease_root)
        if space_lease_root is not None
        else project_root / ".task-data" / "_scratch" / "space-leases"
    )
    observed_now = now or datetime.now(UTC)
    if observed_now.utcoffset() is None:
        return HolderLiveness(
            str(record["holder"]), "UNKNOWN", errors=("now must be a timezone-aware datetime",)
        )
    registrations = owner_snapshot or msa_task_owner.load_registration_snapshot(
        msa_task_owner.registration_roots(guard_root, observed_now, days=None)
    )
    match = msa_task_owner.resolve_owner(
        registrations,
        str(record["holder"]),
        [Path(str(sidecar)[: -len(_HOLDER_SUFFIX)])],
    )
    try:
        status, evidence, errors = _holder_lifecycle_status(
            record,
            pid_checker or _pid_alive,
            run_guard_root=guard_root,
            space_lease_root=lease_root,
            now=observed_now.astimezone(UTC),
            clone_path=Path(str(sidecar)[: -len(_HOLDER_SUFFIX)]),
            registrations=registrations,
        )
    except Exception as exc:
        return HolderLiveness(
            str(record["holder"]), "UNKNOWN", errors=(f"holder liveness check failed: {exc}",)
        )
    return HolderLiveness(
        str(record["holder"]),
        status,
        tuple(evidence),
        tuple(errors),
        match.task.code if match.task is not None else None,
        match.method,
    )


def _header_version_or_none(path: Path) -> tuple[int, int, int] | None:
    try:
        return _sqlite_header_version(path)
    except (OSError, ValueError):
        return None


def _atomic_write_text(path: Path, text: str) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        with suppress(FileNotFoundError):
            temporary.unlink()


def _validate_delete_list_path(root: Path, list_path: Path | None) -> Path:
    target = list_path or root / ".msa-holder-delete-list.txt"
    if not target.is_absolute() or ".." in target.parts:
        raise ValueError("delete list path must be absolute and cannot contain parent traversal")
    parent = (
        _validate_holders_root(target.parent)
        if target.parent == root
        else _validate_scratch_dir(target.parent)
    )
    root_real = root.resolve(strict=True)
    parent_real = parent.resolve(strict=True)
    if not parent_real.is_relative_to(root_real):
        raise ValueError("delete list path must be below the holders scan root")
    if _lexists(target):
        metadata = target.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise ValueError("delete list path must not be a symlink or non-file")
    return target


def _validate_holders_root(root_path: str | os.PathLike[str]) -> Path:
    target = Path(root_path)
    project_root = _canonical_project_root()
    scratch_root = project_root / ".task-data" / "_scratch"
    if target == scratch_root:
        for directory in (project_root / ".task-data", target):
            try:
                metadata = directory.lstat()
            except OSError as exc:
                raise ValueError(f"holders scan root is unavailable: {directory}") from exc
            if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
                raise ValueError("holders scan root must be a real directory")
        return target
    return _validate_scratch_dir(target)


def _scan_holders_report_only(
    root: Path,
    *,
    pid_checker: PidChecker,
    run_guard_root: Path,
    space_lease_root: Path,
    now: datetime,
    owner_snapshot: msa_task_owner.RegistrationSnapshot,
) -> dict[str, Any]:
    """Read holder records and lifecycle metadata without inspecting clone assets."""
    sidecars: list[Path] = []
    clone_directories: list[Path] = []
    scan_errors: list[str] = []
    for current, directories, files in os.walk(
        root,
        followlinks=False,
        onerror=lambda exc: scan_errors.append(str(exc)),
    ):
        current_path = Path(current)
        directories[:] = [name for name in directories if not (current_path / name).is_symlink()]
        for name in files:
            if name.endswith(_HOLDER_SUFFIX):
                sidecars.append(current_path / name)
        for name in directories:
            if name.casefold().startswith(".msa-") and "clone" in name.casefold():
                clone_directories.append(current_path / name)

    items: list[dict[str, Any]] = []
    record_directories = {sidecar.parent for sidecar in sidecars}
    for sidecar in sorted(sidecars):
        clone_path = Path(str(sidecar)[: -len(_HOLDER_SUFFIX)])
        record, record_error = _record_from_sidecar(sidecar)
        lifecycle_status = "UNKNOWN"
        liveness_evidence: list[LivenessEvidence] = []
        errors = [record_error] if record_error is not None else []
        holder_value: str | None = None
        pid_value: int | None = None
        owner_pid_value: int | None = None
        created_at: str | None = None
        released_at: str | None = None
        source_version: dict[str, Any] | None = None
        owner_code: str | None = None
        owner_match = "none"

        if record is not None:
            holder_value = str(record["holder"])
            pid_value = int(record["pid"])
            owner_pid_raw = record.get("owner_pid")
            owner_pid_value = int(owner_pid_raw) if isinstance(owner_pid_raw, int) else None
            created_at = str(record["created_at"])
            released_value = record.get("released_at")
            released_at = str(released_value) if isinstance(released_value, str) else None
            source_version = _record_version(record)
            try:
                liveness = holder_liveness(
                    sidecar,
                    pid_checker=pid_checker,
                    run_guard_root=run_guard_root,
                    space_lease_root=space_lease_root,
                    now=now,
                    owner_snapshot=owner_snapshot,
                )
                lifecycle_status = liveness.status
                liveness_evidence = list(liveness.evidence)
                errors.extend(liveness.errors)
                owner_code = liveness.owner_code
                owner_match = liveness.owner_match
            except Exception as exc:
                errors.append(f"holder liveness check failed: {exc}")

        items.append(
            {
                "path": str(clone_path),
                "holder_path": str(sidecar),
                "holder": holder_value,
                "pid": pid_value,
                "owner_pid": owner_pid_value,
                "created_at": created_at,
                "released_at": released_at,
                "owner_code": owner_code,
                "owner_match": owner_match,
                "status": lifecycle_status,
                "lifecycle_status": lifecycle_status,
                "liveness_evidence": liveness_evidence,
                "version_status": "UNKNOWN",
                "source_version": source_version,
                "clone_size_bytes": None,
                "clone_exists": None,
                "open_state": "NOT_CHECKED",
                "process_clear": "NOT_CHECKED",
                "delete_candidate": False,
                "delete_assets": [],
                "errors": errors,
            }
        )

    for directory in sorted(set(clone_directories)):
        if directory in record_directories:
            continue
        items.append(
            {
                "path": str(directory),
                "holder_path": None,
                "holder": None,
                "pid": None,
                "owner_pid": None,
                "created_at": None,
                "released_at": None,
                "owner_code": None,
                "owner_match": "none",
                "status": "UNKNOWN",
                "lifecycle_status": "UNKNOWN",
                "liveness_evidence": [],
                "version_status": "UNKNOWN",
                "source_version": None,
                "clone_size_bytes": None,
                "clone_exists": True,
                "open_state": "NOT_CHECKED",
                "process_clear": "NOT_CHECKED",
                "delete_candidate": False,
                "delete_assets": [],
                "errors": ["legacy clone directory has no holder record"],
            }
        )

    items.sort(key=lambda item: (str(item["status"]), str(item["path"])))
    status_counts = {status: 0 for status in ("ACTIVE", "ORPHAN", "RELEASED", "UNKNOWN")}
    for item in items:
        lifecycle_status = str(item["lifecycle_status"])
        status_counts[lifecycle_status] += 1
    version_counts = {"CURRENT_VERSION": 0, "OLD_VERSION": 0, "UNKNOWN": len(items)}
    return {
        "scan_root": str(root),
        "report_only": True,
        "scan_complete": not scan_errors,
        "scan_errors": scan_errors,
        "item_count": len(items),
        "status_counts": status_counts,
        "version_counts": version_counts,
        "groups": [],
        "items": items,
        "output_list_path": None,
        "delete_list_path": None,
        "delete_list": [],
        "delete_candidate_count": 0,
        "process_clear": "NOT_CHECKED",
    }


def scan_holders(
    root_path: str | os.PathLike[str],
    *,
    pid_checker: PidChecker | None = None,
    lsof_checker: LsofChecker | None = None,
    lsof_status_checker: LsofStatusChecker | None = None,
    delete_list_path: str | os.PathLike[str] | None = None,
    run_guard_root: str | os.PathLike[str] | None = None,
    space_lease_root: str | os.PathLike[str] | None = None,
    now: datetime | None = None,
    report_only: bool = False,
) -> dict[str, Any]:
    """Inventory holder sidecars and legacy clone directories without deleting them."""
    if report_only and delete_list_path is not None:
        raise ValueError("report-only mode cannot be combined with a delete list")
    root = _validate_holders_root(root_path)
    check_pid = pid_checker or _pid_alive
    check_lsof_status = lsof_status_checker or lsof_status
    project_root = _canonical_project_root()
    guard_root = (
        Path(run_guard_root)
        if run_guard_root is not None
        else project_root / ".task-data" / "_scratch"
    )
    lease_root = (
        Path(space_lease_root)
        if space_lease_root is not None
        else project_root / ".task-data" / "_scratch" / "space-leases"
    )
    observed_now = now or datetime.now(UTC)
    if observed_now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    observed_now = observed_now.astimezone(UTC)
    owner_snapshot = msa_task_owner.load_registration_snapshot(
        msa_task_owner.registration_roots(guard_root, observed_now, days=None)
    )
    if report_only:
        return _scan_holders_report_only(
            root,
            pid_checker=check_pid,
            run_guard_root=guard_root,
            space_lease_root=lease_root,
            now=observed_now,
            owner_snapshot=owner_snapshot,
        )
    # The shared lsof helper creates its open sentinel under this validated scratch root.
    root_device = root.lstat().st_dev
    requested_list = Path(delete_list_path) if delete_list_path is not None else None
    list_path = _validate_delete_list_path(root, requested_list)

    sidecars: list[Path] = []
    clone_directories: list[Path] = []
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        directories[:] = [name for name in directories if not (current_path / name).is_symlink()]
        for name in files:
            if name.endswith(_HOLDER_SUFFIX):
                sidecars.append(current_path / name)
        for name in directories:
            if name.casefold().startswith(".msa-") and "clone" in name.casefold():
                clone_directories.append(current_path / name)

    items: list[dict[str, Any]] = []
    observation_candidates: list[_HolderObservationCandidate] = []
    record_directories = {sidecar.parent for sidecar in sidecars}
    for sidecar in sorted(sidecars):
        clone_path = Path(str(sidecar)[: -len(_HOLDER_SUFFIX)])
        record, record_error = _record_from_sidecar(sidecar)
        clone_exists = _safe_asset(clone_path)
        lifecycle_status = "UNKNOWN"
        version_status = "UNKNOWN"
        version: dict[str, Any] | None = _record_version(record) if record is not None else None
        holder_value: str | None = None
        pid_value: int | None = None
        owner_pid_value: int | None = None
        created_at: str | None = None
        released_at: str | None = None
        owner_code: str | None = None
        owner_match = "none"
        liveness_evidence: list[LivenessEvidence] = []
        size_bytes = _clone_size(clone_path) if clone_exists else 0
        errors: list[str] = [record_error] if record_error is not None else []

        if record is not None:
            holder_value = str(record["holder"])
            pid_value = int(record["pid"])
            owner_pid_raw = record.get("owner_pid")
            owner_pid_value = int(owner_pid_raw) if isinstance(owner_pid_raw, int) else None
            created_at = str(record["created_at"])
            released_value = record.get("released_at")
            released_at = str(released_value) if isinstance(released_value, str) else None
            liveness = holder_liveness(
                sidecar,
                pid_checker=check_pid,
                run_guard_root=guard_root,
                space_lease_root=lease_root,
                now=observed_now,
                owner_snapshot=owner_snapshot,
            )
            lifecycle_status = liveness.status
            liveness_evidence = list(liveness.evidence)
            errors.extend(liveness.errors)
            owner_code = liveness.owner_code
            owner_match = liveness.owner_match
            if clone_exists:
                try:
                    source_path = Path(str(record["source_path"]))
                    current_source_version = _sqlite_header_version(source_path)
                    clone_version = _sqlite_header_version(clone_path)
                    recorded_version = (
                        int(record["source_change_counter"]),
                        int(record["source_page_count"]),
                        int(record["source_size_bytes"]),
                    )
                    version_status = (
                        "CURRENT_VERSION"
                        if current_source_version == recorded_version == clone_version
                        else "OLD_VERSION"
                    )
                except (OSError, ValueError) as exc:
                    version_status = "UNKNOWN"
                    errors.append(f"version could not be checked: {exc}")
            else:
                errors.append("clone path is missing or not a regular file/directory")

        status = lifecycle_status
        delete_assets: list[Path] = []
        open_reasons: list[str] = []
        clone_snapshot: FileSnapshot | None = None
        holder_snapshot: FileSnapshot | None = None
        orphan_old_enough = (
            lifecycle_status == "ORPHAN"
            and created_at is not None
            and (_holder_created_more_than_24_hours_ago(created_at, observed_now))
        )
        if lifecycle_status == "ORPHAN" and not orphan_old_enough:
            errors.append("ORPHAN holder is not older than 24 hours; not eligible for deletion")
        eligible = (
            (lifecycle_status == "RELEASED" or orphan_old_enough)
            and clone_exists
            and record is not None
        )
        if eligible:
            assets = [clone_path, sidecar]
            if all(_safe_asset(asset) for asset in assets):
                clone_snapshot, clone_error = _regular_file_snapshot(clone_path)
                holder_snapshot, holder_error = _regular_file_snapshot(sidecar)
                if clone_error is not None:
                    open_reasons.append(clone_error)
                if holder_error is not None:
                    open_reasons.append(holder_error)
                if clone_snapshot is not None and holder_snapshot is not None:
                    if clone_snapshot[0] != holder_snapshot[0]:
                        open_reasons.append("clone and holder record are on different volumes")
                    if clone_snapshot[0] != root_device:
                        open_reasons.append(
                            "clone and holder record are not on the writable observation volume"
                        )
                sidecar_error = _extra_sqlite_sidecar_error(clone_path)
                if sidecar_error is not None:
                    open_reasons.append(sidecar_error)
                if not open_reasons and lsof_checker is not None:
                    for asset in assets:
                        is_closed, reason = lsof_checker(asset)
                        if is_closed and reason is None:
                            delete_assets.append(asset)
                        else:
                            open_reasons.append(reason or f"lsof did not verify {asset}")
            else:
                open_reasons.append("clone and holder record are not both safe existing files")
        ready_for_observation = (
            eligible and not open_reasons and (lsof_checker is None or len(delete_assets) == 2)
        )
        item: dict[str, Any] = {
            "path": str(clone_path),
            "holder_path": str(sidecar),
            "holder": holder_value,
            "pid": pid_value,
            "owner_pid": owner_pid_value,
            "created_at": created_at,
            "released_at": released_at,
            "owner_code": owner_code,
            "owner_match": owner_match,
            "status": status,
            "lifecycle_status": lifecycle_status,
            "liveness_evidence": liveness_evidence,
            "version_status": version_status,
            "source_version": version,
            "clone_size_bytes": size_bytes,
            "clone_exists": clone_exists,
            "open_state": "NOT_CONFIRMED",
            "delete_candidate": False,
            "delete_assets": [],
            "errors": errors + open_reasons,
        }
        items.append(item)
        if (
            ready_for_observation
            and record is not None
            and clone_snapshot is not None
            and holder_snapshot is not None
        ):
            observation_candidates.append(
                _HolderObservationCandidate(
                    item=item,
                    clone_path=clone_path,
                    holder_path=sidecar,
                    record=record,
                    lifecycle_status=lifecycle_status,
                    clone_snapshot=clone_snapshot,
                    holder_snapshot=holder_snapshot,
                    source_version=_header_version_or_none(Path(str(record["source_path"]))),
                    clone_version=_header_version_or_none(clone_path),
                )
            )

    if lsof_checker is None and observation_candidates:
        # Each member has already passed the regular-file, device and sidecar
        # checks. Query disjunctive file names together, never reuse results
        # between scans. An ambiguous or busy batch is retained in full.
        verified: list[_HolderObservationCandidate] = []
        for start in range(0, len(observation_candidates), 32):
            batch = observation_candidates[start : start + 32]
            names = [
                str(asset)
                for candidate in batch
                for asset in (candidate.clone_path, candidate.holder_path)
            ]
            if len(batch) == 1:
                clear, detail = _lsof_clear(batch[0].clone_path)
                if clear and detail is None:
                    clear, detail = _lsof_clear(batch[0].holder_path)
            else:
                clear, detail = _lsof_clear_args(["-nPw", "--", *names])
            if clear and detail is None:
                verified.extend(batch)
            else:
                for candidate in batch:
                    candidate.item["errors"].append(detail or "lsof batch not verified")
        observation_candidates = verified

    if observation_candidates:
        observation_paths = [
            path
            for candidate in observation_candidates
            for path in (candidate.clone_path, candidate.holder_path)
        ]
        observation_error: str | None = None
        try:
            raw_observations: object = cast(object, check_lsof_status(observation_paths, root))
            if not isinstance(raw_observations, dict):
                observations: dict[Path, tuple[bool | None, str | None]] = {}
                observation_error = "正向哨兵觀察結果不是路徑對照表"
            else:
                observations = cast(dict[Path, tuple[bool | None, str | None]], raw_observations)
            if observation_error is None and set(observations) != set(observation_paths):
                observation_error = "正向哨兵觀察結果缺漏或含有額外路徑"
        except Exception as exc:
            observations = {}
            observation_error = f"正向哨兵觀察失敗: {exc}"

        for candidate in observation_candidates:
            reasons: list[str] = []
            if observation_error is not None:
                reasons.append(observation_error)
            else:
                for asset in (candidate.clone_path, candidate.holder_path):
                    raw_observation_value: object = cast(object, observations[asset])
                    raw_observation_tuple = cast(tuple[object, ...], raw_observation_value)
                    if (
                        not isinstance(raw_observation_value, tuple)
                        or len(raw_observation_tuple) != 2
                    ):
                        reasons.append(f"正向哨兵檔案結果格式無效: {asset}")
                        continue
                    raw_observation = raw_observation_tuple
                    opened, detail_value = raw_observation
                    detail = detail_value if isinstance(detail_value, str) else None
                    if opened is True:
                        reasons.append(
                            f"正向哨兵觀察到檔案仍開啟: {asset}"
                            + (f" (PID {detail})" if detail else "")
                        )
                    elif opened is not False or detail_value is not None:
                        reasons.append(detail or f"正向哨兵無法確認檔案已關閉: {asset}")

            clone_after, clone_after_error = _regular_file_snapshot(candidate.clone_path)
            holder_after, holder_after_error = _regular_file_snapshot(candidate.holder_path)
            if clone_after_error is not None:
                reasons.append(clone_after_error)
            elif clone_after != candidate.clone_snapshot:
                reasons.append(f"clone 在觀察前後狀態不同; 整組保留: {candidate.clone_path}")
            if holder_after_error is not None:
                reasons.append(holder_after_error)
            elif holder_after != candidate.holder_snapshot:
                reasons.append(
                    f"holder record 在觀察前後狀態不同; 整組保留: {candidate.holder_path}"
                )
            sidecar_error = _extra_sqlite_sidecar_error(candidate.clone_path)
            if sidecar_error is not None:
                reasons.append(sidecar_error)

            current_record, current_record_error = _record_from_sidecar(candidate.holder_path)
            if current_record_error is not None or current_record != candidate.record:
                reasons.append(
                    current_record_error
                    or f"holder record 在觀察前後內容不同; 整組保留: {candidate.holder_path}"
                )
            elif current_record is not None:
                current_lifecycle, _current_evidence, _current_errors = _holder_lifecycle_status(
                    current_record,
                    check_pid,
                    run_guard_root=guard_root,
                    space_lease_root=lease_root,
                    now=observed_now,
                    clone_path=candidate.clone_path,
                    registrations=owner_snapshot,
                )
                if current_lifecycle != candidate.lifecycle_status:
                    reasons.append(
                        "holder 狀態在觀察前後不同; 整組保留: "
                        f"{candidate.lifecycle_status} -> {current_lifecycle}"
                    )
                current_source_version = _header_version_or_none(
                    Path(str(current_record["source_path"]))
                )
                current_clone_version = _header_version_or_none(candidate.clone_path)
                if (
                    current_source_version != candidate.source_version
                    or current_clone_version != candidate.clone_version
                ):
                    reasons.append("SQLite 版本在觀察前後不同; 整組保留")

            if reasons:
                candidate.item["errors"].extend(reasons)
                continue
            candidate.item["open_state"] = "CLOSED"
            candidate.item["delete_candidate"] = True
            candidate.item["delete_assets"] = [
                str(candidate.clone_path),
                str(candidate.holder_path),
            ]

    for directory in sorted(set(clone_directories)):
        if directory in record_directories:
            continue
        observed_versions = _observed_directory_versions(directory)
        observed_version = observed_versions[0] if len(observed_versions) == 1 else None
        items.append(
            {
                "path": str(directory),
                "holder_path": None,
                "holder": None,
                "pid": None,
                "created_at": None,
                "released_at": None,
                "status": "UNKNOWN",
                "lifecycle_status": "UNKNOWN",
                "version_status": "UNKNOWN",
                "source_version": observed_version,
                "observed_clone_versions": observed_versions,
                "clone_size_bytes": _clone_size(directory),
                "clone_exists": True,
                "open_state": "NOT_CHECKED",
                "delete_candidate": False,
                "delete_assets": [],
                "errors": ["legacy clone directory has no holder record"],
            }
        )

    items.sort(key=lambda item: (str(item["status"]), str(item["path"])))
    delete_assets = sorted({asset for item in items for asset in item["delete_assets"]})
    _atomic_write_text(list_path, "".join(f"{asset}\n" for asset in delete_assets))

    grouped: dict[str, dict[str, Any]] = {}
    for item in items:
        version_value: Any = json.loads(json.dumps(item["source_version"], ensure_ascii=False))
        key = json.dumps(version_value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        group = grouped.setdefault(
            key,
            {
                "source_version": version_value,
                "clone_count": 0,
                "clone_size_bytes": 0,
                "status_counts": {},
                "version_counts": {},
                "paths": [],
            },
        )
        group["clone_count"] = int(group["clone_count"]) + 1
        group["clone_size_bytes"] = int(group["clone_size_bytes"]) + int(item["clone_size_bytes"])
        group_status_counts = cast(dict[str, int], group["status_counts"])
        status = str(item["status"])
        group_status_counts[status] = group_status_counts.get(status, 0) + 1
        version_status = str(item["version_status"])
        group_version_counts = cast(dict[str, int], group["version_counts"])
        group_version_counts[version_status] = group_version_counts.get(version_status, 0) + 1
        group_paths = cast(list[str], group["paths"])
        group_paths.append(str(item["path"]))

    statuses = ("ACTIVE", "ORPHAN", "RELEASED", "UNKNOWN")
    status_counts: dict[str, int] = {status: 0 for status in statuses}
    version_counts: dict[str, int] = {
        status: 0 for status in ("CURRENT_VERSION", "OLD_VERSION", "UNKNOWN")
    }
    for item in items:
        lifecycle_status = str(item["lifecycle_status"])
        if lifecycle_status in status_counts:
            status_counts[lifecycle_status] += 1
        version_status = str(item["version_status"])
        if version_status in version_counts:
            version_counts[version_status] += 1
    return {
        "scan_root": str(root),
        "item_count": len(items),
        "status_counts": status_counts,
        "version_counts": version_counts,
        "groups": [grouped[key] for key in sorted(grouped)],
        "items": items,
        "delete_list_path": str(list_path),
        "delete_list": delete_assets,
    }


def _holders_table(report: dict[str, Any]) -> str:
    rows = [
        "STATUS      VERSION        HOLDER                         PID       SIZE_BYTES  PATH",
        "----------  -------------  -----------------------------  --------  ----------  ----",
    ]
    items = cast(list[dict[str, Any]], report["items"])
    for item_value in items:
        holder_value = cast(str | None, item_value["holder"])
        pid_value = cast(int | None, item_value["pid"])
        status_value = cast(str, item_value["status"])
        version_value = item_value["source_version"]
        if isinstance(version_value, dict):
            version_dict = cast(dict[str, Any], version_value)
            version = (
                f"cc={version_dict.get('change_counter', '?')} "
                f"p={version_dict.get('page_count', '?')}"
            )
        else:
            version = cast(str, item_value["version_status"])
        size_value = item_value["clone_size_bytes"]
        size_bytes = str(size_value) if isinstance(size_value, int) else "UNKNOWN"
        path = cast(str, item_value["path"])
        holder = (holder_value or "-")[:29]
        pid = str(pid_value or "-")
        rows.append(
            f"{status_value:10}  {version:13}  {holder:29}  {pid:8}  {size_bytes:10}  {path}"
        )
    if report.get("report_only") is True:
        rows.append("OUTPUT_LIST none (report-only; no file created)")
        rows.append("DELETE_CANDIDATES 0")
        rows.append("PROCESS_CLEAR NOT_CHECKED")
    else:
        delete_list_path = cast(str, report["delete_list_path"])
        delete_list = cast(list[str], report["delete_list"])
        rows.append(f"DELETE_LIST {delete_list_path} ({len(delete_list)} paths)")
    return "\n".join(rows)


def _positive_pid(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive PID") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive PID")
    return parsed


def _clone_cli(
    source: Path,
    destination: Path,
    holder: str,
    purpose: str | None,
    owner_pid: int | None = None,
    full_verify: bool = False,
    now: datetime | None = None,
    *,
    allow_pre_import_backup: bool = False,
    verification_dir: Path | None = None,
    retry: Sequence[str] = (),
) -> int:
    try:
        project_root = _canonical_project_root()
        guard_root = project_root / ".task-data" / "_scratch"
        owner_snapshot = msa_task_owner.load_registration_snapshot(
            msa_task_owner.registration_roots(guard_root, now or datetime.now(UTC), days=7)
        )
        owner_match = msa_task_owner.resolve_owner(owner_snapshot, holder, [destination])
        warning = msa_task_owner.mismatch_warning(owner_match, holder, "--holder")
        if warning is not None:
            print(warning, file=sys.stderr)
    except (OSError, RuntimeError, ValueError) as exc:
        print(
            f"WARNING --holder {holder} registration lookup failed ({exc}); "
            "use the full identifier printed by msa_start",
            file=sys.stderr,
        )
    try:
        options: dict[str, Any] = {}
        if full_verify:
            options["full_verify"] = True
        if allow_pre_import_backup:
            options["allow_pre_import_backup"] = True
        if verification_dir is not None:
            options["verification_dir"] = verification_dir
        result = _persistent_apfs_clone(
            source, destination, holder=holder, purpose=purpose, owner_pid=owner_pid, **options
        )
    except (OSError, RuntimeError, ValueError) as exc:
        if not allow_pre_import_backup and (
            isinstance(exc, ActiveMergeWriteError)
            or (
                isinstance(exc, (ActiveSQLiteWalError, ActiveSQLiteJournalError))
                and _active_merge_write_issue(source)
            )
        ):
            pre_import_hint(__file__, retry)
        print(json.dumps({"created": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({"created": True, **result}, ensure_ascii=False, sort_keys=True))
    return 0


def _removal_snapshot(path: Path) -> tuple[int, int, int, int]:
    """Return device, inode, size and mtime; anything but a regular file raises."""
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"not a regular file: {path.name}")
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns


def _clone_shape_issue(clone_path: Path) -> str | None:
    if clone_path.lstat().st_nlink != 1:
        return "clone has more than one hard link"
    for suffix in _SIDECAR_SUFFIXES:
        if _lexists(Path(f"{clone_path}{suffix}")):
            return f"clone has a SQLite {suffix} file"
    return None


def _writer_lock_issue(record: dict[str, Any], lock: os.stat_result) -> str | None:
    """Why the writer lock cannot be shown to be the one made with the clone.

    st_dev is renumbered by a reboot, so a changed device alone is not a replaced
    lock. The inode must still match. When device and inode both match, compare
    creation times if both sides expose one. A changed device needs creation-time
    proof; older records use their created_at window for that proof.
    """
    recorded = record.get("writer_lock_identity")
    if recorded is None:
        return "holder record has no writer_lock_identity"
    replaced = "writer lock was replaced"
    if not isinstance(recorded, dict):
        return replaced
    identity = cast(dict[str, object], recorded)
    if set(identity) != {"device", "inode"} or identity["inode"] != lock.st_ino:
        return replaced
    birth_time = _birth_time(lock)
    if identity["device"] == lock.st_dev and "writer_lock_birthtime" in record:
        recorded_birth_time = record["writer_lock_birthtime"]
        if (
            birth_time is not None
            and isinstance(recorded_birth_time, float)
            and birth_time != recorded_birth_time
        ):
            return replaced
        return None
    if identity["device"] == lock.st_dev and birth_time is None:
        return None
    if "writer_lock_birthtime" in record:
        recorded_birth_time = record["writer_lock_birthtime"]
        if birth_time is None or not isinstance(recorded_birth_time, float):
            return replaced
        return None if birth_time == recorded_birth_time else replaced
    created_at = _aware_datetime(record["created_at"])
    if (
        birth_time is None
        or created_at is None
        # created_at is truncated to whole seconds.
        or not 0 <= birth_time - created_at.timestamp() < _LOCK_CREATION_WINDOW_SECONDS
    ):
        return f"{replaced}: its creation time does not match the record"
    return None


def _remove_unmodified_clone(
    clone_path: Path,
    record: dict[str, Any],
    check_lsof_status: LsofStatusChecker,
) -> str | None:
    """Delete one released clone, its writer lock and then its holder record.

    Return None once all three are gone, otherwise why something was kept. Only
    a clone that is provably unchanged and unused is removed; every doubt,
    including a failed check, keeps the files.
    """

    def remove(paths: tuple[Path, ...]) -> str | None:
        removed: list[str] = []
        for path in paths:
            try:
                path.unlink()
            except OSError as exc:
                done = ", ".join(removed) or "nothing"
                return f"could not remove {path.name} ({exc}); already removed: {done}"
            removed.append(path.name)
        return None

    return _unmodified_clone_issue(
        clone_path, record, check_lsof_status, clone_path.parent, then=remove
    )


def released_clone_issue(
    clone_path: Path,
    *,
    source_db: Path,
    run_guard_root: Path,
    space_lease_root: Path,
    lsof_output_dir: Path,
) -> str | None:
    """Why this is not an unmodified, unused and released clone of source_db.

    Read-only: nothing is removed. None means every check passed.
    """
    sidecar = _holder_sidecar(clone_path)
    record, error = _record_from_sidecar(sidecar)
    if record is None:
        return error or "holder record is invalid"
    if os.path.realpath(record["source_path"]) != os.path.realpath(source_db):
        return "clone source is not the formal replay database"
    liveness = holder_liveness(
        sidecar, run_guard_root=run_guard_root, space_lease_root=space_lease_root
    )
    if liveness.status != "RELEASED" and (liveness.status != "ORPHAN" or liveness.errors):
        return f"holder is not released or orphaned: {liveness.status}"
    return _unmodified_clone_issue(clone_path, record, lsof_status, lsof_output_dir)


def _unmodified_clone_issue(
    clone_path: Path,
    record: dict[str, Any],
    check_lsof_status: LsofStatusChecker,
    lsof_output_dir: Path,
    *,
    then: Callable[[tuple[Path, ...]], str | None] | None = None,
) -> str | None:
    """Prove one clone unchanged and unused; run then() while its lock is held."""
    writer_lock = Path(f"{clone_path}.writer.lock")
    paths = (clone_path, writer_lock, _holder_sidecar(clone_path))  # removal order
    try:
        before = {path: _removal_snapshot(path) for path in paths}
        issue = _clone_shape_issue(clone_path)
        if issue is not None:
            return issue
        source_version = (
            record["source_change_counter"],
            record["source_page_count"],
            record["source_size_bytes"],
        )
        if _sqlite_header_version(clone_path) != source_version:
            return "clone header or size differs from the recorded source version"
        # WAL writes and same-size rewrites can leave the header unchanged. A clone
        # keeps its source's mtime, so a later mtime means it was written here.
        created_at = _aware_datetime(record["created_at"])
        if created_at is None:
            return "holder record created_at is not a timestamp"
        # created_at is truncated to whole seconds.
        if before[clone_path][3] >= (created_at.timestamp() + 1) * 1_000_000_000:
            return "clone was modified after it was created"

        issue = _writer_lock_issue(record, writer_lock.lstat())
        if issue is not None:
            return issue
        lock_device, lock_inode = before[writer_lock][:2]

        # Probe before opening the lock, so this process is not one of the openers.
        observations = check_lsof_status(paths, lsof_output_dir)
        for path in paths:
            opened, detail = observations.get(path, (None, "no result"))
            if opened is None:
                return f"could not check open files: {detail}"
            if opened:
                return f"{path.name} is open in process {detail}"

        descriptor = os.open(writer_lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "writer lock is held"
            locked = os.fstat(descriptor)
            if (
                (locked.st_dev, locked.st_ino) != (lock_device, lock_inode)
                or any(_removal_snapshot(path) != before[path] for path in paths)
                or _clone_shape_issue(clone_path) is not None
            ):
                return "files changed while being checked"
            if then is not None:
                return then(paths)
        finally:
            os.close(descriptor)
    except (OSError, ValueError) as exc:
        return f"could not verify the clone: {exc}"
    return None


def _release_cli(
    clone_path: Path,
    holder: str,
    *,
    keep: bool = False,
    lsof_status_checker: LsofStatusChecker | None = None,
) -> int:
    try:
        if not clone_path.is_absolute() or ".." in clone_path.parts:
            raise ValueError("clone must be an absolute path without parent traversal")
        _validate_scratch_dir(clone_path.parent)
        try:
            metadata = clone_path.lstat()
        except FileNotFoundError:
            raise ValueError(
                f"clone does not exist (an earlier release may have removed it): {clone_path}"
            ) from None
        # A link is released and reported as kept; it is never followed or removed.
        kept_link = stat.S_ISLNK(metadata.st_mode) and not keep
        if not stat.S_ISREG(metadata.st_mode) and not kept_link:
            raise ValueError("clone must be an existing regular, non-symlink file")
        sidecar = _holder_sidecar(clone_path)
        record, error = _record_from_sidecar(sidecar)
        if record is None:
            raise ValueError(error or "holder record is invalid")
        if str(record["holder"]) != holder:
            raise ValueError(
                f"holder mismatch: recorded={record['holder']!r}, requested={holder!r}"
            )
        previously_released = "released_at" in record
        record["released_at"] = (
            datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        _atomic_write_json(sidecar, record, replace=True)
    except (OSError, ValueError) as exc:
        print(f"RELEASE REFUSED: {exc}", file=sys.stderr)
        return 2

    kept_reason: str | None = None
    if not keep:
        if previously_released:
            kept_reason = "already released earlier; earlier releases are never removed"
        else:
            kept_reason = _remove_unmodified_clone(
                clone_path, record, lsof_status_checker or lsof_status
            )
        if kept_reason is None:
            print("RELEASED; removed the unmodified clone.")
            for path in (clone_path, Path(f"{clone_path}.writer.lock"), sidecar):
                print(f"REMOVED {path}")
            return 0

    project_root = _canonical_project_root()
    python = project_root / ".venv" / "bin" / "python"
    delete_tool = project_root / "tools" / "msa_delete.py"
    if os.path.lexists(clone_path):
        print("RELEASED; files were not deleted.")
    else:
        print("RELEASED; removal stopped part-way.")
    print("Owner preview commands:")
    print(
        f"{shlex.quote(str(python))} {shlex.quote(str(delete_tool))} {shlex.quote(str(clone_path))}"
    )
    print(
        f"{shlex.quote(str(python))} {shlex.quote(str(delete_tool))} "
        f"{shlex.quote(str(_holder_sidecar(clone_path)))}"
    )
    print(
        f"{shlex.quote(str(python))} {shlex.quote(str(delete_tool))} "
        f"{shlex.quote(str(Path(f'{clone_path}.writer.lock')))}"
    )
    if kept_reason is not None:
        print(f"KEPT: {kept_reason}")
    return 0


def _check_cli(source_path: Path, dest_dir: Path, *, allow_pre_import_backup: bool = False) -> int:
    try:
        backup = pre_import_backup(source_path) if allow_pre_import_backup else None
        if backup:
            source_path = backup.path
            record_path, _ = _source_verification_paths(source_path, create=False)
            record = _read_source_verification(record_path)
            if record and _matches_verification(record, _source_verification_identity(source_path)):
                backup.require_digest(record["sha256"])
            else:
                backup.require_digest(_sha256_file(source_path))
            backup.validate()
        report = _measure_clone_headroom(
            source_path,
            dest_dir,
            multiplier=2,
            min_reserve_bytes=DEFAULT_MIN_RESERVE_BYTES,
        )
    except (OSError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "allowed": False,
                    "suggested_mode": "apfs_readonly",
                    "error": str(exc),
                    "modes": {},
                },
                separators=(",", ":"),
            )
        )
        return 2

    try:
        _validate_scratch_dir(dest_dir)
        path_allowed = True
    except (OSError, ValueError):
        path_allowed = False

    backup_allowed = backup is None and path_allowed and report.free_bytes >= report.required_bytes
    apfs_report = _measure_apfs_clone_headroom(
        source_path,
        dest_dir,
        min_reserve_bytes=DEFAULT_APFS_MIN_RESERVE_BYTES,
    )
    wal_issue = _active_wal_issue(source_path)
    journal_issue = _active_journal_issue(source_path)
    merge_issue = _active_merge_write_issue(source_path)
    if merge_issue and not allow_pre_import_backup:
        pre_import_hint(__file__, ["check", "--source", str(source_path), "--dest", str(dest_dir)])
    source_lock_issue = wal_issue or journal_issue or merge_issue
    apfs_allowed = (
        path_allowed
        and apfs_report.free_bytes >= apfs_report.required_bytes
        and source_lock_issue is None
    )
    payload = {
        **({"pre_import_backup": backup.notice, "source_sha256": backup.sha256} if backup else {}),
        # Keep the original top-level fields, now reflecting the recommended mode.
        "allowed": apfs_allowed,
        "suggested_mode": "apfs_readonly",
        "free_bytes": report.free_bytes,
        "source_bytes": report.source_bytes,
        "required_bytes": apfs_report.required_bytes,
        "shortfall_bytes": apfs_report.shortfall_bytes,
        "modes": {
            "backup": {
                "allowed": backup_allowed,
                "required_bytes": report.required_bytes,
                "shortfall_bytes": report.shortfall_bytes,
            },
            "apfs_readonly": {
                "allowed": apfs_allowed,
                "required_bytes": apfs_report.required_bytes,
                "shortfall_bytes": apfs_report.shortfall_bytes,
                **({"error": source_lock_issue} if source_lock_issue is not None else {}),
            },
        },
    }
    print(json.dumps(payload, separators=(",", ":"), ensure_ascii=backup is None))
    return 0 if apfs_allowed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    subparsers = parser.add_subparsers(dest="command", required=True)
    check_parser = subparsers.add_parser(
        "check", help="compare backup and APFS read-only clone headroom"
    )
    check_parser.add_argument("--source", type=Path, required=True)
    check_parser.add_argument("--dest", type=Path, required=True)
    clone_parser = subparsers.add_parser("clone", help="create a persistent APFS read-only clone")
    clone_parser.add_argument("--source", type=Path, required=True)
    clone_parser.add_argument("--dest", type=Path, required=True)
    clone_parser.add_argument("--holder", required=True)
    clone_parser.add_argument("--purpose")
    clone_parser.add_argument("--owner-pid", type=_positive_pid)
    clone_parser.add_argument("--full-verify", action="store_true")
    clone_parser.add_argument(
        "--verification-dir",
        type=Path,
        default=None,
        help="override clone-source-verified directory below .task-data/_scratch",
    )
    for command in (check_parser, clone_parser):
        command.add_argument(
            "--allow-pre-import-backup", action="store_true",
            help="during a merge lease, use a verified pre-import backup for read-only work",
        )
    holders_parser = subparsers.add_parser(
        "holders", help="inventory holder records and old clones"
    )
    holders_parser.add_argument(
        "--root", type=Path, default=_canonical_project_root() / ".task-data" / "_scratch"
    )
    holders_parser.add_argument("--delete-list", type=Path)
    holders_parser.add_argument(
        "--report-only",
        action="store_true",
        help="read holder/lifecycle metadata without probing clone files or writing a list",
    )
    release_parser = subparsers.add_parser(
        "release", help="mark a clone holder as released and remove the unmodified clone"
    )
    release_parser.add_argument("--clone", type=Path, required=True)
    release_parser.add_argument("--holder", required=True)
    release_parser.add_argument(
        "--keep", action="store_true", help="only mark the holder as released; delete nothing"
    )
    args = parser.parse_args(argv)
    if args.command == "check":
        return _check_cli(
            args.source, args.dest, allow_pre_import_backup=args.allow_pre_import_backup
        )
    if args.command == "clone":
        return _clone_cli(
            args.source,
            args.dest,
            args.holder,
            args.purpose,
            args.owner_pid,
            args.full_verify,
            retry=sys.argv[1:] if argv is None else argv,
            allow_pre_import_backup=args.allow_pre_import_backup,
            verification_dir=args.verification_dir,
        )
    if args.command == "holders":
        if args.report_only and args.delete_list is not None:
            print(
                "HOLDERS ERROR: --report-only cannot be combined with --delete-list",
                file=sys.stderr,
            )
            return 2
        try:
            report = scan_holders(
                args.root,
                delete_list_path=args.delete_list,
                report_only=args.report_only,
            )
        except (OSError, ValueError) as exc:
            print(f"HOLDERS ERROR: {exc}", file=sys.stderr)
            return 2
        safe_report = json.loads(json.dumps(report, ensure_ascii=False))
        print("JSON")
        print(json.dumps(safe_report, ensure_ascii=False, sort_keys=True, indent=2))
        print("TABLE")
        print(_holders_table(safe_report))
        return 0
    if args.command == "release":
        return _release_cli(args.clone, args.holder, keep=args.keep)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
