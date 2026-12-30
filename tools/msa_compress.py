"""Preview or gzip text artifacts, verify them, then move originals to Trash.

Examples::

    python tools/msa_compress.py --from-list /absolute/path/to/files.txt
    python tools/msa_compress.py --from-packet /absolute/path/to/packet.md
    python tools/msa_compress.py --execute --from-packet /absolute/path/to/packet.md

Execution always prints the complete preview first and requires an interactive,
exact lowercase ``y`` confirmation. Compression is staged beside each source;
the original is only moved after a complete gzip readback and SHA-256 check.
"""

# The tool is executable as a file as well as importable from the tests.
# ruff: noqa: I001

from __future__ import annotations

import argparse
import errno
import gzip
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from contextlib import suppress
from typing import BinaryIO, TextIO

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import msa_delete  # noqa: E402


MINIMUM_SIZE_BYTES = 1024 * 1024
ALLOWED_EXTENSIONS = frozenset({".json", ".jsonl", ".csv", ".log", ".txt"})
BLOCKED_FILENAMES = frozenset({"MERGE_PENDING.json", "packet.md", "result.json", "final_reply.md"})
PACKET_SECTION_RE = re.compile(r"(?ms)^## 2\. Fixed source manifest\s*\n(.*?)(?=^## 3\.)")
PACKET_ORDINAL_RE = re.compile(r"^\d{3}$")
LOG_PATH = msa_delete.CANONICAL_REPO / ".task-data/_scratch/msa_compress_log/msa_compress.jsonl"
DF_PATH = "/System/Volumes/Data"
CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class InputPath:
    path: Path
    ordinal: str


@dataclass(frozen=True)
class Candidate:
    source: InputPath
    eligible: bool
    size_bytes: int | None
    reason_code: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class ProtectionSnapshot:
    worktrees: tuple[Path, ...]
    protected_paths: tuple[msa_delete.ProtectedPath, ...]


def _absolute_path(raw: str, *, source: str, line_number: int) -> Path:
    if not raw or "\x00" in raw:
        raise ValueError(f"{source}:{line_number}: empty or invalid path")
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError(f"{source}:{line_number}: path must be absolute: {raw}")
    return Path(os.path.abspath(os.path.normpath(str(path))))


def read_list_file(path: Path) -> list[InputPath]:
    entries: list[InputPath] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read list file {path}: {exc}") from exc
    for line_number, raw in enumerate(lines, start=1):
        value = raw.strip()
        if not value or value.startswith("#"):
            continue
        entries.append(
            InputPath(
                _absolute_path(value, source=str(path), line_number=line_number),
                f"{len(entries) + 1:03d}",
            )
        )
    if not entries:
        raise ValueError(f"list file contains no paths: {path}")
    return entries


def read_packet(path: Path) -> list[InputPath]:
    try:
        contents = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read packet {path}: {exc}") from exc
    match = PACKET_SECTION_RE.search(contents)
    if match is None:
        raise ValueError("packet does not contain section 2, Fixed source manifest")

    entries: list[InputPath] = []
    in_code_block = False
    for line_number, line in enumerate(match.group(1).splitlines(), start=1):
        if line.strip().startswith("```"):
            in_code_block = not in_code_block
            continue
        if not in_code_block:
            continue
        columns = line.split("\t")
        if len(columns) < 5 or not PACKET_ORDINAL_RE.fullmatch(columns[0]):
            continue
        if not columns[1].startswith("/"):
            raise ValueError(f"packet section 2 line {line_number}: expected absolute path")
        entries.append(
            InputPath(
                _absolute_path(columns[1], source=str(path), line_number=line_number),
                columns[0],
            )
        )
    if not entries:
        raise ValueError("packet section 2 contains no manifest paths")
    return entries


def _load_protection_snapshot() -> ProtectionSnapshot:
    # Symlinks may have moved since the last snapshot, so resolve protections again.
    _protection_index.cache_clear()
    manager = msa_delete.DeleteManager(msa_delete.default_runtime())
    result = manager.run_command(
        ["git", "-C", str(msa_delete.CANONICAL_REPO), "worktree", "list", "--porcelain"],
        cwd=msa_delete.CANONICAL_REPO,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "git worktree list --porcelain failed: "
            + (result.stderr.strip() or f"exit {result.returncode}")
        )
    worktrees: list[Path] = []
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            worktree = Path(line.removeprefix("worktree ")).resolve(strict=False)
            # Keep the primary checkout available for untracked scratch copies;
            # tracked files are independently excluded below. Linked worktrees
            # remain protected exactly as listed by Git.
            if worktree != msa_delete.CANONICAL_REPO.resolve(strict=False):
                worktrees.append(worktree)

    protections = manager._collect_protections()  # pyright: ignore[reportPrivateUsage]
    if protections.errors:
        raise RuntimeError("; ".join(protections.errors))
    return ProtectionSnapshot(tuple(worktrees), tuple(protections.paths))


def _path_aliases(path: Path) -> set[Path]:
    return msa_delete._path_aliases(path)  # pyright: ignore[reportPrivateUsage]


def _within(candidate: Path, root: Path) -> bool:
    return candidate == root or root in candidate.parents


def _is_within_any(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(
        _within(candidate, root)
        for candidate in _path_aliases(path)
        for root in roots
        for root in _path_aliases(root)
    )


@dataclass(frozen=True)
class _ProtectionIndex:
    """Lowest protection position per path, so a lookup does not rescan every protection."""

    overlapping: dict[Path, int]
    containing: dict[Path, int]


@lru_cache(maxsize=1)
def _protection_index(
    protected_paths: tuple[msa_delete.ProtectedPath, ...],
) -> _ProtectionIndex:
    overlapping: dict[Path, int] = {}
    containing: dict[Path, int] = {}
    for position, protected in enumerate(protected_paths):
        for alias in _path_aliases(protected.path):
            if not protected.container:
                overlapping.setdefault(alias, position)
            for ancestor in (alias, *alias.parents):
                containing.setdefault(ancestor, position)
    return _ProtectionIndex(overlapping, containing)


def _overlaps_protection(
    path: Path, protected_paths: tuple[msa_delete.ProtectedPath, ...]
) -> msa_delete.ProtectedPath | None:
    """Return the first protection at, above or below ``path``.

    A container protection covers only itself and its ancestors, not its contents.
    """
    index = _protection_index(protected_paths)
    positions: list[int] = []
    for alias in _path_aliases(path):
        if alias in index.containing:
            positions.append(index.containing[alias])
        positions.extend(
            index.overlapping[item] for item in (alias, *alias.parents) if item in index.overlapping
        )
    return protected_paths[min(positions)] if positions else None


def _configured_trash_root() -> Path:
    configured = os.environ.get("MSA_COMPRESS_TRASH")
    raw_path = Path(configured).expanduser() if configured else Path.home() / ".Trash"
    return Path(os.path.abspath(os.path.normpath(str(raw_path))))


def _pending_merge_marker(path: Path) -> Path | None:
    parent = path.parent
    while True:
        marker = parent / "MERGE_PENDING.json"
        if os.path.lexists(marker):
            return marker
        if parent.name == ".task-data" or parent.parent == parent:
            return None
        parent = parent.parent


def _git_repository_roots(path: Path) -> tuple[Path, ...]:
    roots: list[Path] = []
    for parent in (path.parent, *path.parent.parents):
        git_marker = parent / ".git"
        if os.path.lexists(git_marker):
            roots.append(parent)
    return tuple(roots)


def _is_tracked_by_git(path: Path) -> tuple[bool, str | None]:
    resolved_path = path.resolve(strict=False)
    for root in _git_repository_roots(path):
        resolved_root = root.resolve(strict=False)
        try:
            relative_path = resolved_path.relative_to(resolved_root)
        except ValueError:
            continue
        try:
            result = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    str(root),
                    "ls-files",
                    "--error-unmatch",
                    "--full-name",
                    "--",
                    str(relative_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except OSError as exc:
            return False, str(exc)
        if result.returncode == 0:
            return True, None
        if result.returncode != 1:
            return False, result.stderr.strip() or f"exit {result.returncode}"
    return False, None


def classify_path(
    source: InputPath,
    snapshot: ProtectionSnapshot,
    *,
    main_checkout: Path = msa_delete.CANONICAL_REPO,
    data_root: Path | None = None,
    trash_root: Path | None = None,
    log_root: Path | None = None,
) -> Candidate:
    path = source.path
    if not os.path.lexists(path):
        return Candidate(source, False, None, "NOT_FOUND", "file does not exist")
    try:
        details = path.lstat()
    except OSError as exc:
        return Candidate(source, False, None, "STAT_FAILED", str(exc))
    if stat.S_ISLNK(details.st_mode):
        return Candidate(source, False, None, "SYMLINK", "symbolic links are not compressed")
    if not stat.S_ISREG(details.st_mode):
        return Candidate(source, False, None, "NOT_REGULAR_FILE", "not a regular file")
    if path.name in BLOCKED_FILENAMES:
        return Candidate(source, False, details.st_size, "PROTECTED_FILENAME", "protected filename")
    if path.suffix.lower() not in ALLOWED_EXTENSIONS:
        return Candidate(
            source, False, details.st_size, "UNSUPPORTED_EXTENSION", "extension is not allowed"
        )
    if details.st_size < MINIMUM_SIZE_BYTES:
        return Candidate(
            source,
            False,
            details.st_size,
            "BELOW_MINIMUM_SIZE",
            f"smaller than {MINIMUM_SIZE_BYTES} bytes",
        )
    if os.path.lexists(Path(f"{path}.gz")):
        return Candidate(
            source,
            False,
            details.st_size,
            "GZIP_EXISTS",
            "sibling .gz already exists",
        )
    marker = _pending_merge_marker(path)
    if marker is not None:
        return Candidate(
            source,
            False,
            details.st_size,
            "MERGE_PENDING_ANCESTOR",
            f"pending merge marker exists: {marker}",
        )
    if _is_within_any(path, snapshot.worktrees):
        return Candidate(
            source,
            False,
            details.st_size,
            "REGISTERED_WORKTREE",
            "file is inside a registered Git worktree",
        )
    tracked, tracking_error = _is_tracked_by_git(path)
    if tracking_error is not None:
        return Candidate(source, False, details.st_size, "TRACKING_SCAN_FAILED", tracking_error)
    if tracked:
        return Candidate(
            source, False, details.st_size, "TRACKED_BY_GIT", "file is tracked by a Git repository"
        )
    actual_data_root = data_root or main_checkout / "data"
    if _is_within_any(path, (actual_data_root,)):
        return Candidate(source, False, details.st_size, "FORMAL_DATA", "file is inside data/")
    protected = _overlaps_protection(path, snapshot.protected_paths)
    if protected is not None:
        return Candidate(
            source,
            False,
            details.st_size,
            "MSA_DELETE_PROTECTED_PATH",
            f"overlaps protected path: {protected.path} ({protected.source})",
        )
    for guarded_root, code, description in (
        (trash_root or Path.home() / ".Trash", "TRASH_PATH", "inside or overlaps Trash"),
        (log_root or LOG_PATH.parent, "COMPRESSION_LOG_PATH", "inside or overlaps compression log"),
    ):
        if any(
            msa_delete._paths_overlap(candidate_path, guarded)  # pyright: ignore[reportPrivateUsage]
            for candidate_path in _path_aliases(path)
            for guarded in _path_aliases(guarded_root)
        ):
            return Candidate(source, False, details.st_size, code, description)
    if ".git" in path.parts:
        return Candidate(
            source,
            False,
            details.st_size,
            "GIT_METADATA",
            "Git metadata is protected",
        )
    return Candidate(source, True, details.st_size)


def _print_preview(candidates: list[Candidate], output: TextIO) -> None:
    skip_counts: Counter[str] = Counter()
    eligible_bytes = 0
    eligible_count = 0
    for candidate in candidates:
        ordinal = candidate.source.ordinal
        prefix = f"{ordinal} " if ordinal else ""
        if candidate.eligible:
            eligible_count += 1
            eligible_bytes += candidate.size_bytes or 0
            output.write(
                f"{prefix}{candidate.source.path}\tELIGIBLE\t{candidate.size_bytes} bytes\n"
            )
        else:
            reason_code = candidate.reason_code or "UNKNOWN"
            skip_counts[reason_code] += 1
            output.write(
                f"{prefix}{candidate.source.path}\tSKIP\t{reason_code}: {candidate.reason}\n"
            )
    output.write(
        f"SUMMARY input_count={len(candidates)} eligible_count={eligible_count} "
        f"eligible_bytes={eligible_bytes} eligible_gib={eligible_bytes / (1024**3):.6f}\n"
    )
    for reason_code, count in sorted(skip_counts.items()):
        output.write(f"SKIP_COUNT {reason_code}={count}\n")


def _hash_stream(stream: BinaryIO | gzip.GzipFile) -> tuple[int, str]:
    digest = hashlib.sha256()
    size_bytes = 0
    while True:
        chunk = stream.read(CHUNK_SIZE)
        if not chunk:
            break
        digest.update(chunk)
        size_bytes += len(chunk)
    return size_bytes, digest.hexdigest()


def _hash_file(path: Path) -> tuple[int, str]:
    with path.open("rb") as stream:
        return _hash_stream(stream)


def _open_source(path: Path):
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, os.O_RDONLY | no_follow)
    stream = os.fdopen(descriptor, "rb")
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        stream.close()
        raise OSError("source is no longer a regular file")
    return stream


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _same_file_version(left: os.stat_result, right: os.stat_result) -> bool:
    return (
        left.st_dev == right.st_dev
        and left.st_ino == right.st_ino
        and left.st_size == right.st_size
        and left.st_mtime_ns == right.st_mtime_ns
    )


def _same_file_object(left: os.stat_result, right: os.stat_result) -> bool:
    return left.st_dev == right.st_dev and left.st_ino == right.st_ino


class TrashPreflightError(OSError):
    def __init__(
        self,
        stage: str,
        cause: OSError,
        *,
        cleanup_error: OSError | None = None,
    ) -> None:
        self.stage = stage
        self.cleanup_error = cleanup_error
        message = f"{cause.strerror or cause}"
        if cleanup_error is not None:
            message += f"; probe cleanup failed: {cleanup_error}"
        super().__init__(cause.errno, message, cause.filename)


def _probe_trash_writable(trash_root: Path, sources: tuple[Path, ...]) -> tuple[int, int]:
    """Probe the configured Trash with an exclusive, identity-checked hard link."""
    stage = "trash-lstat"
    directory_fd: int | None = None
    probe_fd: int | None = None
    probe_name: str | None = None
    linked_name: str | None = None
    probe_identity: os.stat_result | None = None
    cleanup_error: OSError | None = None
    failure: tuple[str, OSError] | None = None
    identity: tuple[int, int] | None = None
    try:
        root_stat = trash_root.lstat()
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            raise OSError(
                errno.ENOTDIR, "Trash must be an existing real directory", str(trash_root)
            )
        stage = "trash-open"
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        directory_fd = os.open(trash_root, flags)
        opened_root = os.fstat(directory_fd)
        if not stat.S_ISDIR(opened_root.st_mode) or not _same_file_object(root_stat, opened_root):
            raise OSError(errno.ESTALE, "Trash directory changed while opening", str(trash_root))
        identity = (opened_root.st_dev, opened_root.st_ino)

        for source in sources:
            stage = "source-volume-check"
            source_stat = source.lstat()
            if stat.S_ISLNK(source_stat.st_mode) or not stat.S_ISREG(source_stat.st_mode):
                raise OSError(errno.EINVAL, "source is not a regular non-symlink file", str(source))
            if source_stat.st_dev != opened_root.st_dev:
                raise OSError(
                    errno.EXDEV, "source and Trash are on different filesystems", str(source)
                )

        stage = "probe-create"
        probe_name = f".msa-compress-probe-{uuid.uuid4().hex}"
        try:
            probe_fd = os.open(
                probe_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=directory_fd,
            )
        except OSError:
            probe_name = None
            raise
        probe_identity = os.fstat(probe_fd)
        if not stat.S_ISREG(probe_identity.st_mode):
            raise OSError(errno.EINVAL, "probe is not a regular file", probe_name)
        current_probe = os.stat(probe_name, dir_fd=directory_fd, follow_symlinks=False)
        if not _same_file_object(probe_identity, current_probe):
            raise OSError(errno.ESTALE, "probe path was replaced", probe_name)

        stage = "probe-write"
        payload = memoryview(b"msa compress Trash preflight\n")
        while payload:
            written = os.write(probe_fd, payload)
            if written <= 0:
                raise OSError(errno.EIO, "short write while probing Trash", probe_name)
            payload = payload[written:]
        os.fsync(probe_fd)

        stage = "probe-link"
        linked_name = f".msa-compress-probe-link-{uuid.uuid4().hex}"
        try:
            os.link(
                probe_name,
                linked_name,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except OSError:
            linked_name = None
            raise
        linked_stat = os.stat(linked_name, dir_fd=directory_fd, follow_symlinks=False)
        if not _same_file_object(probe_identity, linked_stat):
            raise OSError(errno.ESTALE, "linked probe identity changed", linked_name)

        stage = "probe-cleanup"
        os.unlink(probe_name, dir_fd=directory_fd)
        probe_name = None
        os.unlink(linked_name, dir_fd=directory_fd)
        linked_name = None
        os.fsync(directory_fd)

        stage = "trash-identity-recheck"
        final_root = trash_root.lstat()
        if not stat.S_ISDIR(final_root.st_mode) or stat.S_ISLNK(final_root.st_mode):
            raise OSError(errno.ESTALE, "Trash directory was replaced", str(trash_root))
        if not _same_file_object(opened_root, final_root):
            raise OSError(errno.ESTALE, "Trash directory identity changed", str(trash_root))
    except OSError as exc:
        failure = (stage, exc)
    finally:
        if probe_fd is not None:
            try:
                os.close(probe_fd)
            except OSError as exc:
                cleanup_error = exc
        if directory_fd is not None:
            for name in (probe_name, linked_name):
                if name is None:
                    continue
                try:
                    item = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if probe_identity is None or not _same_file_object(item, probe_identity):
                        raise OSError(
                            errno.ESTALE,
                            f"probe path was replaced; left untouched: {trash_root / name}",
                            str(trash_root / name),
                        )
                    os.unlink(name, dir_fd=directory_fd)
                except FileNotFoundError:
                    cleanup_error = OSError(
                        errno.ESTALE,
                        f"probe identity unavailable during cleanup: {trash_root / name}",
                        str(trash_root / name),
                    )
                except OSError as exc:
                    cleanup_error = exc
            try:
                os.fsync(directory_fd)
            except OSError as exc:
                cleanup_error = cleanup_error or exc
            try:
                os.close(directory_fd)
            except OSError as exc:
                cleanup_error = cleanup_error or exc
    if cleanup_error is not None:
        stage, cause = failure or ("probe-cleanup", cleanup_error)
        raise TrashPreflightError(stage, cause, cleanup_error=cleanup_error) from cause
    if failure is not None:
        stage, cause = failure
        raise TrashPreflightError(stage, cause) from cause
    if identity is None:
        raise TrashPreflightError(
            "trash-identity",
            OSError(errno.EIO, "Trash identity was not recorded", str(trash_root)),
        )
    return identity


def _verify_gzip(path: Path) -> tuple[int, str]:
    with gzip.open(path, "rb") as stream:
        return _hash_stream(stream)


def _move_to_trash(
    source: Path,
    trash_root: Path,
    expected: os.stat_result,
    expected_trash_identity: tuple[int, int],
) -> Path:
    root_stat = trash_root.lstat()
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise OSError(errno.ESTALE, "Trash is not an existing real directory", str(trash_root))
    if (root_stat.st_dev, root_stat.st_ino) != expected_trash_identity:
        raise OSError(errno.ESTALE, "Trash directory identity changed", str(trash_root))
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    directory_fd = os.open(trash_root, flags)
    linked_name: str | None = None
    target: Path | None = None
    try:
        opened_root = os.fstat(directory_fd)
        if (opened_root.st_dev, opened_root.st_ino) != expected_trash_identity:
            raise OSError(errno.ESTALE, "Trash directory changed while opening", str(trash_root))
        if expected.st_dev != opened_root.st_dev:
            raise OSError(errno.EXDEV, "source and Trash are on different filesystems", str(source))

        for _ in range(10):
            linked_name = f"{source.name}.msa-compress-{uuid.uuid4().hex}"
            target = trash_root / linked_name
            try:
                os.link(
                    source,
                    linked_name,
                    dst_dir_fd=directory_fd,
                    follow_symlinks=False,
                )
                break
            except FileExistsError:
                linked_name = None
                target = None
        else:
            raise FileExistsError("could not choose a unique Trash destination")

        source_stat = source.lstat()
        if not _same_file_version(source_stat, expected):
            raise OSError("source changed immediately before Trash move")
        target_stat = os.stat(linked_name, dir_fd=directory_fd, follow_symlinks=False)
        if not _same_file_object(source_stat, target_stat):
            raise OSError(
                errno.ESTALE, "Trash destination identity differs from source", str(target)
            )

        current_root = trash_root.lstat()
        if (
            stat.S_ISLNK(current_root.st_mode)
            or (
                current_root.st_dev,
                current_root.st_ino,
            )
            != expected_trash_identity
        ):
            raise OSError(
                errno.ESTALE, "Trash directory was replaced before source move", str(trash_root)
            )

        file_descriptor = os.open(
            linked_name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_fd,
        )
        try:
            opened_target = os.fstat(file_descriptor)
            if not _same_file_object(opened_target, expected):
                raise OSError(errno.ESTALE, "Trash destination changed before fsync", str(target))
            os.fsync(file_descriptor)
        finally:
            os.close(file_descriptor)

        os.fsync(directory_fd)
        current_root = trash_root.lstat()
        if (
            stat.S_ISLNK(current_root.st_mode)
            or (
                current_root.st_dev,
                current_root.st_ino,
            )
            != expected_trash_identity
        ):
            raise OSError(
                errno.ESTALE, "Trash directory was replaced before source move", str(trash_root)
            )
        source_stat = source.lstat()
        if not _same_file_version(source_stat, expected):
            raise OSError("source changed immediately before Trash move")
        source.unlink()
        if os.path.lexists(source):
            raise OSError("Trash move did not pass source readback")
        target_stat = os.stat(linked_name, dir_fd=directory_fd, follow_symlinks=False)
        if not _same_file_object(target_stat, expected):
            raise OSError("Trash destination identity changed after source move")
    except Exception:
        if linked_name is not None and os.path.lexists(source):
            try:
                linked_stat = os.stat(linked_name, dir_fd=directory_fd, follow_symlinks=False)
                if _same_file_object(linked_stat, expected):
                    os.unlink(linked_name, dir_fd=directory_fd)
                    os.fsync(directory_fd)
            except FileNotFoundError:
                pass
        raise
    finally:
        os.close(directory_fd)

    if os.path.lexists(source):
        raise OSError("Trash move did not pass source/destination readback")
    with suppress(OSError):
        _fsync_directory(source.parent)
    return target


def _append_log(record: dict[str, object], log_path: Path = LOG_PATH) -> None:
    missing_directories: list[Path] = []
    current = log_path.parent
    while not os.path.lexists(current):
        missing_directories.append(current)
        if current.parent == current:
            raise OSError(f"cannot find an existing parent for compression log: {log_path}")
        current = current.parent
    while True:
        current_stat = current.lstat()
        if stat.S_ISLNK(current_stat.st_mode) or not stat.S_ISDIR(current_stat.st_mode):
            raise OSError(f"compression log parent is not a normal directory: {current}")
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing_directories):
        with suppress(FileExistsError):
            os.mkdir(directory, 0o700)
        directory_stat = directory.lstat()
        if stat.S_ISLNK(directory_stat.st_mode) or not stat.S_ISDIR(directory_stat.st_mode):
            raise OSError(f"compression log parent is not a normal directory: {directory}")
    if os.path.lexists(log_path) and stat.S_ISLNK(log_path.lstat().st_mode):
        raise OSError(f"compression log file is a symbolic link: {log_path}")
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(
        log_path,
        os.O_CREAT | os.O_APPEND | os.O_WRONLY | no_follow,
        0o600,
    )
    try:
        safe_record = json.loads(json.dumps(record, ensure_ascii=False, sort_keys=True))
        payload = (json.dumps(safe_record, ensure_ascii=False, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        view = memoryview(payload)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short write while appending compression log")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _log_preflight_failure(
    candidate: Candidate,
    exc: Exception,
    *,
    phase: str,
    remaining_count: int,
    output: TextIO,
    result: str = "FAILED_TRASH_PREFLIGHT",
    stage_override: str | None = None,
) -> None:
    stage = stage_override or (exc.stage if isinstance(exc, TrashPreflightError) else phase)
    record: dict[str, object] = {
        "path": str(candidate.source.path),
        "original_size_bytes": candidate.size_bytes,
        "original_sha256": None,
        "gz_size_bytes": None,
        "gz_sha256": None,
        "result": result,
        "timestamp": datetime.now(UTC).isoformat(),
        "failure_stage": stage,
        "failure_errno": exc.errno if isinstance(exc, OSError) else None,
        "failure_detail": str(exc),
        "preflight_phase": phase,
        "source_bytes_read": False,
        "source_path_mutated": False,
        "remaining_unprocessed_count": remaining_count,
    }
    try:
        _append_log(record, LOG_PATH)
    except OSError as log_error:
        output.write(f"LOG_FAILED path={candidate.source.path} error={log_error}\n")
    output.write(
        f"{candidate.source.path}\t{result} "
        f"stage={stage} errno="
        f"{exc.errno if isinstance(exc, OSError) and exc.errno is not None else 'UNKNOWN'} "
        f"source_bytes_read=false source_path_mutated=false "
        f"remaining_unprocessed={remaining_count} detail={exc}\n"
    )


def _record_df(output: TextIO) -> None:
    try:
        result = subprocess.run(
            ["df", "-k", DF_PATH],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        output.write(f"DF_BEGIN command=df -k {DF_PATH} exit=127 error={exc}\n")
        return
    output.write(f"DF_BEGIN command=df -k {DF_PATH} exit={result.returncode}\n")
    output.write(result.stdout)
    if result.stderr:
        output.write(result.stderr)
    if result.stdout and not result.stdout.endswith("\n"):
        output.write("\n")


def _compress_one(
    path: Path,
    *,
    trash_root: Path,
    trash_identity: tuple[int, int],
    log_path: Path,
) -> tuple[bool, str]:
    original_size: int | None = None
    original_sha256: str | None = None
    gz_size: int | None = None
    gz_sha256: str | None = None
    result = "FAILED"
    detail = "unknown failure"
    temporary_path: Path | None = None
    gzip_path = Path(f"{path}.gz")
    created_gzip = False
    original_version: os.stat_result | None = None
    trash_path: Path | None = None
    stage = "source-stat"
    source_bytes_read = False
    source_path_mutated: bool | None = False
    failure_errno: int | None = None

    try:
        original_version = path.lstat()
        if stat.S_ISLNK(original_version.st_mode) or not stat.S_ISREG(original_version.st_mode):
            raise OSError("source is no longer a non-symlink regular file")
        stage = "temporary-create"
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".msa-compress.tmp", dir=path.parent
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as compressed_file:
            digest = hashlib.sha256()
            original_size = 0
            with _open_source(path) as original_file:
                opened_version = os.fstat(original_file.fileno())
                if not _same_file_version(opened_version, original_version):
                    raise OSError("source changed before compression began")
                stage = "source-read-and-gzip"
                with gzip.GzipFile(
                    filename="",
                    mode="wb",
                    compresslevel=6,
                    fileobj=compressed_file,
                    mtime=0,
                ) as gzip_file:
                    source_bytes_read = True
                    while True:
                        chunk = original_file.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        digest.update(chunk)
                        original_size += len(chunk)
                        gzip_file.write(chunk)
            original_sha256 = digest.hexdigest()
            compressed_file.flush()
            os.fsync(compressed_file.fileno())

        after_compression = path.lstat()
        if not _same_file_version(after_compression, original_version):
            raise OSError("source changed during compression")

        gz_size, gz_sha256 = _hash_file(temporary_path)
        stage = "gzip-readback-verify"
        decoded_size, decoded_sha256 = _verify_gzip(temporary_path)
        if decoded_size != original_size or decoded_sha256 != original_sha256:
            detail = "gzip readback size/SHA-256 differs from source"
            raise ValueError(detail)

        stage = "source-readback-verify"
        current_size, current_sha256 = _hash_file(path)
        current_version = path.lstat()
        if (
            current_size != original_size
            or current_sha256 != original_sha256
            or not _same_file_version(current_version, original_version)
        ):
            detail = "source changed after gzip verification"
            raise ValueError(detail)

        stage = "gzip-destination-link"
        os.link(temporary_path, gzip_path, follow_symlinks=False)
        created_gzip = True
        temporary_path.unlink()
        temporary_path = None
        _fsync_directory(path.parent)

        stage = "trash-move"
        trash_path = _move_to_trash(path, trash_root, original_version, trash_identity)
        result = "SUCCEEDED"
        source_path_mutated = True
        detail = (
            f"verified gzip created; original moved to Trash: {trash_path}; "
            "source_bytes_read=true source_path_mutated=true"
        )
    except Exception as exc:
        failure_errno = exc.errno if isinstance(exc, OSError) else None
        try:
            current_source = path.lstat()
            source_path_mutated = original_version is not None and not _same_file_version(
                current_source, original_version
            )
        except FileNotFoundError:
            source_path_mutated = True
        except OSError:
            source_path_mutated = None
        errno_text = f"errno={failure_errno}" if failure_errno is not None else "errno=UNKNOWN"
        mutated_text = (
            "UNKNOWN" if source_path_mutated is None else str(source_path_mutated).lower()
        )
        cause_detail = detail if detail != "unknown failure" else f"{type(exc).__name__}: {exc}"
        detail = (
            f"stage={stage} {errno_text} source_bytes_read={str(source_bytes_read).lower()} "
            f"source_path_mutated={mutated_text} {cause_detail}"
        )
        if created_gzip and os.path.lexists(path) and os.path.lexists(gzip_path):
            try:
                gzip_path.unlink()
                _fsync_directory(path.parent)
                created_gzip = False
            except OSError as cleanup_error:
                detail += f"; could not remove generated gzip: {cleanup_error}"
    finally:
        if temporary_path is not None and os.path.lexists(temporary_path):
            try:
                temporary_path.unlink()
            except OSError as cleanup_error:
                detail += f"; could not remove temporary file: {cleanup_error}"
        record: dict[str, object] = {
            "path": str(path),
            "original_size_bytes": original_size,
            "original_sha256": original_sha256,
            "gz_size_bytes": gz_size,
            "gz_sha256": gz_sha256,
            "result": result,
            "timestamp": datetime.now(UTC).isoformat(),
            "failure_stage": None if result == "SUCCEEDED" else stage,
            "failure_errno": failure_errno,
            "failure_detail": None if result == "SUCCEEDED" else detail,
            "source_bytes_read": source_bytes_read,
            "source_path_mutated": source_path_mutated,
        }
    log_written = False
    try:
        _append_log(record, log_path)
        log_written = True
    except OSError as log_error:
        detail += f"; log write failed: {log_error}"
    return result == "SUCCEEDED" and log_written, detail


def _confirmation(input_stream: TextIO, output: TextIO) -> bool:
    if not input_stream.isatty():
        output.write("取消: --execute 需要互動終端輸入小寫 y。\n")
        return False
    output.write("請輸入小寫 y 確認執行:")
    output.flush()
    return input_stream.readline().rstrip("\r\n") == "y"


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="預覽或執行: gzip 壓縮、逐位元組驗證, 再把原檔移到 Trash"
    )
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--from-list", type=Path, help="one absolute path per line")
    inputs.add_argument("--from-packet", type=Path, help="parse section 2 manifest paths")
    parser.add_argument("--execute", action="store_true", help="execute after exact y confirmation")
    args = parser.parse_args(argv)
    output = stdout or sys.stdout
    input_stream = stdin or sys.stdin

    try:
        paths = read_list_file(args.from_list) if args.from_list else read_packet(args.from_packet)
        snapshot = _load_protection_snapshot()
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=output)
        return 2

    seen: set[Path] = set()
    candidates: list[Candidate] = []
    trash_root = _configured_trash_root()
    for item in paths:
        if item.path in seen:
            candidates.append(
                Candidate(item, False, None, "DUPLICATE_INPUT_PATH", "duplicate input path")
            )
            continue
        seen.add(item.path)
        candidates.append(classify_path(item, snapshot, trash_root=trash_root))
    _print_preview(candidates, output)

    if not args.execute:
        return 0
    eligible = [candidate for candidate in candidates if candidate.eligible]
    if not eligible:
        output.write("沒有可執行的 ELIGIBLE 檔案。\n")
        return 0
    try:
        initial_trash_identity = _probe_trash_writable(
            trash_root,
            tuple(candidate.source.path for candidate in eligible),
        )
    except OSError as exc:
        for candidate in eligible:
            _log_preflight_failure(
                candidate,
                exc,
                phase="before-confirmation",
                remaining_count=len(eligible),
                output=output,
            )
        output.write(
            f"STOPPED before confirmation; source_bytes_read=false "
            f"source_path_mutated=false remaining_unprocessed={len(eligible)}\n"
        )
        return 2
    if not _confirmation(input_stream, output):
        output.write("已取消, 沒有變更任何檔案。\n")
        return 1

    _record_df(output)
    try:
        snapshot = _load_protection_snapshot()
    except (OSError, RuntimeError, ValueError) as exc:
        output.write(f"執行前保護檢查失敗, 未處理任何檔案: {exc}\n")
        for candidate in eligible:
            _log_preflight_failure(
                candidate,
                exc,
                phase="protection-snapshot-recheck",
                remaining_count=len(eligible),
                output=output,
                result="FAILED_PRECHECK_CHANGED",
                stage_override="protection-snapshot-recheck",
            )
        _record_df(output)
        output.write("清空垃圾桶後空間才會回來。\n")
        return 2
    succeeded = 0
    failed = 0
    for index, candidate in enumerate(eligible):
        current = classify_path(
            candidate.source,
            snapshot,
            trash_root=trash_root,
        )
        if not current.eligible:
            failed += 1
            remaining = len(eligible) - index - 1
            record: dict[str, object] = {
                "path": str(candidate.source.path),
                "original_size_bytes": current.size_bytes,
                "original_sha256": None,
                "gz_size_bytes": None,
                "gz_sha256": None,
                "result": "FAILED_PRECHECK_CHANGED",
                "timestamp": datetime.now(UTC).isoformat(),
                "failure_stage": "source-protection-recheck",
                "failure_errno": None,
                "failure_detail": f"{current.reason_code}: {current.reason}",
                "source_bytes_read": False,
                "source_path_mutated": False,
                "remaining_unprocessed_count": remaining,
            }
            try:
                _append_log(record, LOG_PATH)
            except OSError as exc:
                output.write(f"{candidate.source.path}\tLOG_FAILED\t{exc}\n")
            output.write(
                f"{candidate.source.path}\tFAILED\tprecheck changed: {current.reason_code} "
                f"{current.reason}; source_bytes_read=false source_path_mutated=false "
                f"remaining_unprocessed={remaining}\n"
            )
            break
        try:
            current_trash_identity = _probe_trash_writable(
                trash_root,
                (candidate.source.path,),
            )
            if current_trash_identity != initial_trash_identity:
                raise TrashPreflightError(
                    "trash-identity",
                    OSError(
                        errno.ESTALE,
                        "Trash identity differs from initial preflight",
                        str(trash_root),
                    ),
                )
        except OSError as exc:
            failed += 1
            remaining = len(eligible) - index
            _log_preflight_failure(
                candidate,
                exc,
                phase="before-compression",
                remaining_count=remaining,
                output=output,
            )
            break
        ok, detail = _compress_one(
            candidate.source.path,
            trash_root=trash_root,
            trash_identity=initial_trash_identity,
            log_path=LOG_PATH,
        )
        if ok:
            succeeded += 1
            output.write(f"{candidate.source.path}\tSUCCEEDED\t{detail}\n")
        else:
            failed += 1
            output.write(f"{candidate.source.path}\tFAILED\t{detail}\n")
            remaining = len(eligible) - index - 1
            output.write(
                f"STOPPED at first compression failure; remaining_unprocessed={remaining}; "
                f"earlier_successes_preserved={succeeded}\n"
            )
            break
    _record_df(output)
    remaining_unprocessed = max(0, len(eligible) - succeeded - failed)
    output.write(
        f"EXECUTION_SUMMARY succeeded={succeeded} failed={failed} "
        f"remaining_unprocessed={remaining_unprocessed}\n"
    )
    output.write("清空垃圾桶後空間才會回來。\n")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
