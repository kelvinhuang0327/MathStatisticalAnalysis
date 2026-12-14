#!/usr/bin/env python3
"""Verify one indexed, uncompressed tar archive and optionally restore it safely.

The archive filename is an index key only.  ``original_path`` is never used as
an output path.  Restoration writes only regular files and directories into a
new directory selected under the project's ``.task-data/_scratch`` tree.

The reader supports uncompressed POSIX tar streams, including POSIX PAX path
metadata handled by :mod:`tarfile`.  It rejects links, sparse files, devices,
FIFOs, compressed streams, and all other member types.  Verification and
extraction use bounded memory and hash every input byte, including the tar
trailer and any bytes after it. Metadata is limited to 1 MiB per record and
16 MiB total; the duplicate-path index is limited to 100,000 members and 16
MiB of path names.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, BinaryIO, Protocol, TextIO

CHUNK_SIZE = 1024 * 1024
MAX_METADATA_BYTES = 1024 * 1024
MAX_TOTAL_METADATA_BYTES = 16 * 1024 * 1024
MAX_TAR_MEMBERS = 100_000
MAX_TRACKED_PATH_BYTES = 16 * 1024 * 1024
INCOMPLETE_MARKER = ".MSA_RESTORE_INCOMPLETE.json"
CATALOG_FIELDS = {
    "original_path",
    "category",
    "archive_filename",
    "sha256",
    "file_count",
    "tar_member_count",
    "verify_status",
}
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRATCH_ROOT = PROJECT_ROOT / ".task-data" / "_scratch"
_HEX_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_ARCHIVE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


class ArchiveRestoreError(ValueError):
    """An input archive or index failed a safety or integrity check."""


@dataclass(frozen=True)
class CatalogRecord:
    original_path: str
    category: str
    archive_filename: str
    sha256: str
    file_count: int
    tar_member_count: int
    verify_status: str


class _HashingReader(io.RawIOBase):
    """Pass bytes through while hashing exactly what the tar parser reads."""

    def __init__(self, source: BinaryIO) -> None:
        super().__init__()
        self._source = source
        self.digest = hashlib.sha256()
        self.byte_count = 0

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            size = CHUNK_SIZE
        data = self._source.read(size)
        if data:
            self.digest.update(data)
            self.byte_count += len(data)
        return data

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def writable(self) -> bool:
        return False


class _BinaryWriter(Protocol):
    def write(self, data: bytes, /) -> int: ...


class _LimitedTarInfo(tarfile.TarInfo):
    """Bound metadata parsing and reject sparse extensions before expansion."""

    @staticmethod
    def _charge_metadata(tarfile_obj: tarfile.TarFile, size: int) -> None:
        state_name = "_msa_metadata_bytes"
        used_bytes: int = getattr(tarfile_obj, state_name, 0)
        if used_bytes + size > MAX_TOTAL_METADATA_BYTES:
            raise ArchiveRestoreError("total tar metadata exceeds the 16 MiB limit")
        setattr(tarfile_obj, state_name, used_bytes + size)

    def _proc_gnulong(self, tarfile_obj: tarfile.TarFile) -> tarfile.TarInfo:
        if self.size > MAX_METADATA_BYTES:
            raise ArchiveRestoreError("GNU long-name metadata exceeds the 1 MiB limit")
        self._charge_metadata(tarfile_obj, self.size)
        base_tarinfo: Any = tarfile.TarInfo
        method_name = "_proc_gnulong"
        base_method: Callable[[tarfile.TarInfo, tarfile.TarFile], tarfile.TarInfo] = (
            getattr(base_tarinfo, method_name)
        )
        return base_method(self, tarfile_obj)

    def _proc_sparse(self, tarfile_obj: tarfile.TarFile) -> tarfile.TarInfo:
        raise ArchiveRestoreError("GNU sparse tar members are unsupported")

    def _proc_pax(self, tarfile_obj: tarfile.TarFile) -> tarfile.TarInfo:
        if self.size > MAX_METADATA_BYTES:
            raise ArchiveRestoreError("PAX metadata exceeds the 1 MiB limit")
        self._charge_metadata(tarfile_obj, self.size)
        base_tarinfo: Any = tarfile.TarInfo
        method_name = "_proc_pax"
        base_method: Callable[[tarfile.TarInfo, tarfile.TarFile], tarfile.TarInfo] = (
            getattr(base_tarinfo, method_name)
        )
        return base_method(self, tarfile_obj)

    def _proc_gnusparse_01(self, *args: Any, **kwargs: Any) -> None:
        raise ArchiveRestoreError("GNU sparse tar members are unsupported")

    def _proc_gnusparse_00(self, *args: Any, **kwargs: Any) -> None:
        raise ArchiveRestoreError("GNU sparse tar members are unsupported")

    def _proc_gnusparse_10(self, *args: Any, **kwargs: Any) -> None:
        raise ArchiveRestoreError("GNU sparse tar members are unsupported")


def _read_count(value: str, field: str, line_number: int) -> int:
    if not value.isascii() or not value.isdecimal():
        raise ArchiveRestoreError(
            f"catalog line {line_number}: {field} must be a non-negative integer"
        )
    return int(value)


def _catalog_field(row: dict[str, str | None], field: str) -> str:
    value = row.get(field)
    if value is None:
        raise ArchiveRestoreError(f"catalog field {field!r} is missing")
    return value


def read_catalog(path: Path, archive_filename: str) -> CatalogRecord:
    if not _SAFE_ARCHIVE_NAME.fullmatch(archive_filename):
        raise ArchiveRestoreError("archive filename must be a plain basename")
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, strict=True)
            if reader.fieldnames is None or not CATALOG_FIELDS.issubset(
                set(reader.fieldnames)
            ):
                raise ArchiveRestoreError("catalog is missing required columns")
            if len(reader.fieldnames) != len(set(reader.fieldnames)):
                raise ArchiveRestoreError("catalog contains duplicate column names")
            row: dict[str, str | None] | None = None
            match_count = 0
            for candidate in reader:
                if candidate.get("archive_filename") == archive_filename:
                    match_count += 1
                    if row is None:
                        row = candidate
    except (OSError, UnicodeError, csv.Error) as exc:
        raise ArchiveRestoreError(f"cannot read catalog: {exc}") from exc
    if match_count != 1 or row is None:
        raise ArchiveRestoreError(
            f"catalog must contain exactly one row for {archive_filename!r}"
        )
    identity = _catalog_field(row, "original_path")
    if not identity:
        raise ArchiveRestoreError("catalog original_path identity is empty")
    # The original path is identity metadata only. It is never normalized into
    # a filesystem destination or used to choose an output directory.

    category = _catalog_field(row, "category")
    if category not in {"UNIQUE", "REGENERABLE"}:
        raise ArchiveRestoreError("only UNIQUE or REGENERABLE rows may be restored")
    if _catalog_field(row, "verify_status") != "PASS":
        raise ArchiveRestoreError("catalog verify_status must be PASS")
    digest = _catalog_field(row, "sha256")
    if not _HEX_SHA256.fullmatch(digest):
        raise ArchiveRestoreError("catalog sha256 is malformed")
    return CatalogRecord(
        original_path=identity,
        category=category,
        archive_filename=archive_filename,
        sha256=digest.lower(),
        file_count=_read_count(_catalog_field(row, "file_count"), "file_count", 2),
        tar_member_count=_read_count(
            _catalog_field(row, "tar_member_count"), "tar_member_count", 2
        ),
        verify_status="PASS",
    )


def read_sha256sums(path: Path, archive_filename: str) -> str:
    matched_digest: str | None = None
    match_count = 0
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            for line_number, line in enumerate(handle, start=1):
                line = line.rstrip("\r\n")
                if not line:
                    continue
                match = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line)
                if match is None:
                    raise ArchiveRestoreError(
                        f"SHA256SUMS line {line_number} is malformed"
                    )
                digest, filename = match.groups()
                if filename == archive_filename:
                    match_count += 1
                    matched_digest = digest.lower()
    except (OSError, UnicodeError) as exc:
        raise ArchiveRestoreError(f"cannot read SHA256SUMS: {exc}") from exc
    if match_count != 1 or matched_digest is None:
        raise ArchiveRestoreError(
            f"SHA256SUMS must contain exactly one entry for {archive_filename!r}"
        )
    return matched_digest


def validate_destination(destination: Path, scratch_root: Path) -> tuple[Path, tuple[str, ...]]:
    raw = os.fspath(destination)
    if not destination.is_absolute():
        raise ArchiveRestoreError("restore destination must be an absolute path")
    raw_parts = raw.split(os.sep)
    if any(part in {".", ".."} for part in raw_parts):
        raise ArchiveRestoreError("restore destination may not contain dot components")
    parts = destination.parts
    if any("b649" in part.casefold() or part.casefold() == "lotterynew" for part in parts):
        raise ArchiveRestoreError("restore destination contains a protected path component")
    try:
        root = scratch_root.absolute()
        resolved_root = scratch_root.resolve(strict=True)
        absolute_destination = destination.absolute()
        relative = absolute_destination.relative_to(root)
    except (OSError, ValueError) as exc:
        raise ArchiveRestoreError(
            "restore destination must be below the existing project scratch root"
        ) from exc
    if resolved_root != root or not relative.parts:
        raise ArchiveRestoreError("scratch root is not canonical or destination is scratch root")
    if any(part in {"", ".", ".."} for part in relative.parts):
        raise ArchiveRestoreError("restore destination contains an unsafe component")

    # Resolve existing parent components one at a time with O_NOFOLLOW. This
    # rejects symlinked ancestors and avoids path traversal races at creation.
    current = root
    for part in relative.parts[:-1]:
        current = current / part
        try:
            info = current.lstat()
        except OSError as exc:
            raise ArchiveRestoreError("restore destination parent must already exist") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ArchiveRestoreError("restore destination parent is not a real directory")
        if current.resolve(strict=True) != current:
            raise ArchiveRestoreError("restore destination parent resolves through a link")
    target = root.joinpath(*relative.parts)
    if os.path.lexists(target):
        raise ArchiveRestoreError("restore destination must be new and must not exist")
    return target, relative.parts


def _open_child_directory(parent_fd: int, name: str, create: bool) -> int:
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, mode=0o700, dir_fd=parent_fd)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    child_fd = os.open(name, flags, dir_fd=parent_fd)
    if not stat.S_ISDIR(os.fstat(child_fd).st_mode):
        os.close(child_fd)
        raise ArchiveRestoreError(f"tar parent {name!r} is not a directory")
    return child_fd


def _open_parent_directory(
    root_fd: int, components: tuple[str, ...], *, create: bool = True
) -> int:
    fd = os.dup(root_fd)
    try:
        for component in components:
            next_fd = _open_child_directory(fd, component, create=create)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _member_components(member: tarfile.TarInfo) -> tuple[str, ...]:
    name = member.name
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        raise ArchiveRestoreError(f"unsafe tar member name {name!r}")
    if re.match(r"^[A-Za-z]:", name):
        raise ArchiveRestoreError(f"drive-qualified tar member name {name!r}")
    if member.isdir():
        if name.endswith("/"):
            name = name.rstrip("/")
    elif name.endswith("/"):
        raise ArchiveRestoreError(f"regular file has a directory-style name {name!r}")
    components = tuple(name.split("/"))
    if not components or any(component in {"", ".", ".."} for component in components):
        raise ArchiveRestoreError(f"unsafe tar member path {member.name!r}")
    if components == (INCOMPLETE_MARKER,):
        raise ArchiveRestoreError("tar member collides with the incomplete-restore marker")
    return components


def _copy_exact(source: IO[bytes], destination: _BinaryWriter, size: int) -> None:
    remaining = size
    while remaining:
        data = source.read(min(CHUNK_SIZE, remaining))
        if not data:
            raise ArchiveRestoreError("tar member ended before its declared size")
        destination.write(data)
        remaining -= len(data)


def _write_member(
    root_fd: int,
    member: tarfile.TarInfo,
    components: tuple[str, ...],
    content: IO[bytes] | None,
) -> None:
    parent_fd = _open_parent_directory(root_fd, components[:-1])
    try:
        leaf = components[-1]
        if member.isdir():
            child_fd = _open_child_directory(parent_fd, leaf, create=True)
            os.close(child_fd)
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(leaf, flags, 0o600, dir_fd=parent_fd)
        try:
            output = os.fdopen(fd, "wb", closefd=True)
        except BaseException:
            os.close(fd)
            raise
        with output:
            if content is None:
                raise ArchiveRestoreError("regular tar member has no readable content")
            _copy_exact(content, output, member.size)
    finally:
        os.close(parent_fd)


def _write_incomplete_marker(root_fd: int, destination: Path, error: BaseException) -> None:
    payload = json.dumps(
        {
            "status": "INCOMPLETE",
            "destination": str(destination),
            "error_type": type(error).__name__,
            "error": str(error),
        },
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(INCOMPLETE_MARKER, flags, 0o600, dir_fd=root_fd)
    with os.fdopen(fd, "wb", closefd=True) as marker:
        marker.write(payload)
        marker.write(b"\n")


def verify_archive(
    source: BinaryIO,
    record: CatalogRecord,
    checksums_digest: str,
    restore_destination: Path | None = None,
    scratch_root: Path | None = None,
) -> dict[str, object]:
    """Verify the complete archive stream, optionally restoring into new scratch."""
    if checksums_digest != record.sha256:
        raise ArchiveRestoreError("CATALOG.csv and SHA256SUMS digests disagree")
    destination: Path | None = None
    destination_parts: tuple[str, ...] = ()
    root_fd: int | None = None
    if restore_destination is not None:
        destination, destination_parts = validate_destination(
            restore_destination, SCRATCH_ROOT if scratch_root is None else scratch_root
        )
        root_path = (SCRATCH_ROOT if scratch_root is None else scratch_root).absolute()
        root_fd = os.open(
            root_path,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            parent_fd = _open_parent_directory(
                root_fd, destination_parts[:-1], create=False
            )
            try:
                os.mkdir(destination_parts[-1], mode=0o700, dir_fd=parent_fd)
                created_fd = _open_child_directory(
                    parent_fd, destination_parts[-1], create=False
                )
            finally:
                os.close(parent_fd)
        except BaseException:
            os.close(root_fd)
            raise
        os.close(root_fd)
        root_fd = created_fd

    reader = _HashingReader(source)
    seen: set[tuple[str, ...]] = set()
    file_count = 0
    member_count = 0
    tracked_path_bytes = 0
    try:
        try:
            with tarfile.open(fileobj=reader, mode="r|", tarinfo=_LimitedTarInfo) as archive:
                for member in archive:
                    member_count += 1
                    if member_count > MAX_TAR_MEMBERS:
                        raise ArchiveRestoreError(
                            f"tar member count exceeds the {MAX_TAR_MEMBERS} limit"
                        )
                    if member.sparse is not None:
                        raise ArchiveRestoreError(
                            f"sparse tar member {member.name!r} is unsupported"
                        )
                    if member.isdir() and member.size != 0:
                        raise ArchiveRestoreError(
                            f"directory tar member {member.name!r} declares content"
                        )
                    if not member.isdir() and not member.isreg():
                        raise ArchiveRestoreError(
                            f"unsupported tar member type for {member.name!r}: {member.type!r}"
                        )
                    components = _member_components(member)
                    tracked_path_bytes += len(
                        "/".join(components).encode("utf-8", errors="surrogateescape")
                    )
                    if tracked_path_bytes > MAX_TRACKED_PATH_BYTES:
                        raise ArchiveRestoreError(
                            "tar path index exceeds the 16 MiB limit"
                        )
                    if components in seen:
                        raise ArchiveRestoreError(
                            f"duplicate tar member path {member.name!r}"
                        )
                    seen.add(components)
                    content: IO[bytes] | None = None
                    if member.isreg():
                        file_count += 1
                        content = archive.extractfile(member)
                        if content is None:
                            raise ArchiveRestoreError(
                                f"tar member {member.name!r} has no readable content"
                            )
                    if root_fd is not None:
                        _write_member(root_fd, member, components, content)
                    elif content is not None:
                        _copy_exact(content, _NullWriter(), member.size)
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise ArchiveRestoreError(
                f"input is not a readable uncompressed tar: {exc}"
            ) from exc
        # TarFile's streaming parser can stop after the end-of-archive record;
        # consume and hash every remaining byte as part of the indexed object.
        while reader.read(CHUNK_SIZE):
            pass
        actual_digest = reader.digest.hexdigest()
        if actual_digest != record.sha256:
            raise ArchiveRestoreError("archive SHA-256 does not match both indexes")
        if file_count != record.file_count:
            raise ArchiveRestoreError(
                f"file_count mismatch: catalog={record.file_count}, actual={file_count}"
            )
        if member_count != record.tar_member_count:
            raise ArchiveRestoreError(
                "tar_member_count mismatch: "
                f"catalog={record.tar_member_count}, actual={member_count}"
            )
        return {
            "status": "PASS",
            "category": record.category,
            "archive_filename": record.archive_filename,
            "sha256": actual_digest,
            "file_count": file_count,
            "tar_member_count": member_count,
            "stream_bytes": reader.byte_count,
            "restore_destination": str(destination) if destination is not None else None,
        }
    except BaseException as exc:
        if root_fd is not None and destination is not None:
            try:
                _write_incomplete_marker(root_fd, destination, exc)
            except OSError as marker_error:
                raise ArchiveRestoreError(
                    f"{exc}; failed to write incomplete marker: {marker_error}"
                ) from exc
        raise
    finally:
        if root_fd is not None:
            os.close(root_fd)


class _NullWriter:
    def write(self, data: bytes) -> int:
        return len(data)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True, type=Path, help="local CATALOG.csv")
    parser.add_argument("--checksums", required=True, type=Path, help="local SHA256SUMS")
    parser.add_argument("--archive-filename", required=True, help="indexed archive basename")
    parser.add_argument(
        "--restore-to",
        type=Path,
        help="new absolute destination under project .task-data/_scratch; default verifies only",
    )
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    args = _parse_args(argv)
    output = stdout or sys.stdout
    try:
        record = read_catalog(args.catalog, args.archive_filename)
        checksum_digest = read_sha256sums(args.checksums, args.archive_filename)
        result = verify_archive(
            stdin or sys.stdin.buffer,
            record,
            checksum_digest,
            restore_destination=args.restore_to,
        )
    except (ArchiveRestoreError, OSError, tarfile.TarError, EOFError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    json.dump(result, output, ensure_ascii=False, sort_keys=True)
    output.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
