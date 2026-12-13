"""Space-gated, automatically cleaned SQLite clones for scratch work."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

DEFAULT_MIN_RESERVE_BYTES = 10 * 1024**3
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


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


def _check_cli(source_path: Path, dest_dir: Path) -> int:
    try:
        report = _measure_clone_headroom(
            source_path,
            dest_dir,
            multiplier=2,
            min_reserve_bytes=DEFAULT_MIN_RESERVE_BYTES,
        )
    except (OSError, ValueError) as exc:
        print(json.dumps({"allowed": False, "error": str(exc)}, separators=(",", ":")))
        return 2

    try:
        _validate_scratch_dir(dest_dir)
        path_allowed = True
    except (OSError, ValueError):
        path_allowed = False

    allowed = path_allowed and report.free_bytes >= report.required_bytes
    payload = {
        "allowed": allowed,
        "free_bytes": report.free_bytes,
        "source_bytes": report.source_bytes,
        "required_bytes": report.required_bytes,
        "shortfall_bytes": report.shortfall_bytes,
    }
    print(json.dumps(payload, separators=(",", ":")))
    return 0 if allowed else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    check_parser = subparsers.add_parser("check", help="read-only clone headroom preflight")
    check_parser.add_argument("--source", type=Path, required=True)
    check_parser.add_argument("--dest", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "check":
        return _check_cli(args.source, args.dest)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
