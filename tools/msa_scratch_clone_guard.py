"""Space-gated, automatically cleaned SQLite clones for scratch work."""

from __future__ import annotations

import argparse
import ctypes
import errno
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

DEFAULT_MIN_RESERVE_BYTES = 10 * 1024**3
DEFAULT_APFS_MIN_RESERVE_BYTES = 3 * 1024**3
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
CloneFile = Callable[[Path, Path], None]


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
    ) -> None:
        if not use_sqlite_backup:
            raise ValueError("only SQLite Online Backup API clones are supported")
        self.source_db = Path(source_db)
        self.scratch_dir = Path(scratch_dir)
        self.multiplier = multiplier
        self.min_reserve_bytes = min_reserve_bytes
        self.clone_path: Path | None = None
        self._clone_identity: tuple[int, int] | None = None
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
    ) -> None:
        self.source_db = Path(source_db)
        self.scratch_dir = Path(scratch_dir)
        self.min_reserve_bytes = min_reserve_bytes
        self.clone_file = clone_file or _clonefile
        self.clone_path: Path | None = None
        self._clone_identity: tuple[int, int] | None = None
        self._source_snapshot: tuple[int, int, int, int, int, int] | None = None
        self._clone_directory: Path | None = None
        self._clone_directory_identity: tuple[int, int] | None = None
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
            return self.path
        except BaseException as exc:
            try:
                self._cleanup_owned_files()
            except OSError as cleanup_error:
                raise cleanup_error from exc
            finally:
                self._active = False
            raise

    def _verify_clone(self) -> None:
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

    def _cleanup_owned_files(self) -> None:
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
            self._cleanup_owned_files()
        except OSError as cleanup_error:
            if exception is not None:
                raise cleanup_error from exception
            raise
        finally:
            self._active = False
        return False


def _check_cli(source_path: Path, dest_dir: Path) -> int:
    try:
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

    backup_allowed = path_allowed and report.free_bytes >= report.required_bytes
    apfs_report = _measure_apfs_clone_headroom(
        source_path,
        dest_dir,
        min_reserve_bytes=DEFAULT_APFS_MIN_RESERVE_BYTES,
    )
    wal_issue = _active_wal_issue(source_path)
    journal_issue = _active_journal_issue(source_path)
    sidecar_issue = wal_issue or journal_issue
    apfs_allowed = (
        path_allowed
        and apfs_report.free_bytes >= apfs_report.required_bytes
        and sidecar_issue is None
    )
    payload = {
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
                **({"error": sidecar_issue} if sidecar_issue is not None else {}),
            },
        },
    }
    print(json.dumps(payload, separators=(",", ":")))
    return 0 if apfs_allowed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    check_parser = subparsers.add_parser(
        "check", help="compare backup and APFS read-only clone headroom"
    )
    check_parser.add_argument("--source", type=Path, required=True)
    check_parser.add_argument("--dest", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "check":
        return _check_cli(args.source, args.dest)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
