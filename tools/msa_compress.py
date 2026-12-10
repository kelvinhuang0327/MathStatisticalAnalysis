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
from pathlib import Path
from contextlib import suppress
from typing import BinaryIO, TextIO

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import msa_delete  # noqa: E402


MINIMUM_SIZE_BYTES = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = frozenset({".json", ".jsonl", ".csv", ".log", ".txt"})
BLOCKED_FILENAMES = frozenset(
    {"MERGE_PENDING.json", "packet.md", "result.json", "final_reply.md"}
)
PACKET_SECTION_RE = re.compile(
    r"(?ms)^## 2\. Fixed source manifest\s*\n(.*?)(?=^## 3\.)"
)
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


def _overlaps_protection(
    path: Path, protected_paths: tuple[msa_delete.ProtectedPath, ...]
) -> msa_delete.ProtectedPath | None:
    aliases = _path_aliases(path)
    for protected in protected_paths:
        protected_aliases = _path_aliases(protected.path)
        if protected.container:
            overlaps = any(
                _within(item, candidate)
                for candidate in aliases
                for item in protected_aliases
            )
        else:
            overlaps = any(
                msa_delete._paths_overlap(candidate, item)  # pyright: ignore[reportPrivateUsage]
                for candidate in aliases
                for item in protected_aliases
            )
        if overlaps:
            return protected
    return None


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
        return Candidate(
            source, False, details.st_size, "TRACKING_SCAN_FAILED", tracking_error
        )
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


def _verify_gzip(path: Path) -> tuple[int, str]:
    with gzip.open(path, "rb") as stream:
        return _hash_stream(stream)


def _unique_trash_path(trash_root: Path, source: Path) -> Path:
    for _ in range(10):
        target = trash_root / f"{source.name}.msa-compress-{uuid.uuid4().hex}"
        if not os.path.lexists(target):
            return target
    raise FileExistsError("could not choose a unique Trash destination")


def _move_to_trash(source: Path, trash_root: Path, expected: os.stat_result) -> Path:
    trash_root.mkdir(parents=True, exist_ok=True)
    trash_stat = trash_root.lstat()
    if not stat.S_ISDIR(trash_stat.st_mode) or stat.S_ISLNK(trash_stat.st_mode):
        raise OSError(f"Trash is not a normal directory: {trash_root}")
    target = _unique_trash_path(trash_root, source)
    os.link(source, target, follow_symlinks=False)
    try:
        source_stat = source.lstat()
        if not _same_file_version(source_stat, expected):
            raise OSError("source changed immediately before Trash move")
        file_descriptor = os.open(target, os.O_RDONLY)
        try:
            os.fsync(file_descriptor)
        finally:
            os.close(file_descriptor)
        _fsync_directory(trash_root)
        source.unlink()
    except Exception:
        if os.path.lexists(target):
            target.unlink()
        raise
    with suppress(OSError):
        _fsync_directory(source.parent)
    if os.path.lexists(source) or not os.path.lexists(target):
        raise OSError("Trash move did not pass source/destination readback")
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

    try:
        original_version = path.lstat()
        if stat.S_ISLNK(original_version.st_mode) or not stat.S_ISREG(original_version.st_mode):
            raise OSError("source is no longer a non-symlink regular file")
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
                with gzip.GzipFile(
                    filename="",
                    mode="wb",
                    compresslevel=6,
                    fileobj=compressed_file,
                    mtime=0,
                ) as gzip_file:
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
        decoded_size, decoded_sha256 = _verify_gzip(temporary_path)
        if decoded_size != original_size or decoded_sha256 != original_sha256:
            detail = "gzip readback size/SHA-256 differs from source"
            raise ValueError(detail)

        current_size, current_sha256 = _hash_file(path)
        current_version = path.lstat()
        if (
            current_size != original_size
            or current_sha256 != original_sha256
            or not _same_file_version(current_version, original_version)
        ):
            detail = "source changed after gzip verification"
            raise ValueError(detail)

        os.link(temporary_path, gzip_path, follow_symlinks=False)
        created_gzip = True
        temporary_path.unlink()
        temporary_path = None
        _fsync_directory(path.parent)

        trash_path = _move_to_trash(path, trash_root, original_version)
        result = "SUCCEEDED"
        detail = f"verified gzip created; original moved to Trash: {trash_path}"
    except Exception as exc:
        if detail == "unknown failure":
            detail = f"{type(exc).__name__}: {exc}"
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
    if not _confirmation(input_stream, output):
        output.write("已取消, 沒有變更任何檔案。\n")
        return 1

    _record_df(output)
    try:
        snapshot = _load_protection_snapshot()
    except (OSError, RuntimeError, ValueError) as exc:
        output.write(f"執行前保護檢查失敗, 未處理任何檔案: {exc}\n")
        _record_df(output)
        output.write("清空垃圾桶後空間才會回來。\n")
        return 2
    succeeded = 0
    failed = 0
    for candidate in eligible:
        current = classify_path(
            candidate.source,
            snapshot,
            trash_root=trash_root,
        )
        if not current.eligible:
            failed += 1
            try:
                _append_log(
                    {
                        "path": str(candidate.source.path),
                        "original_size_bytes": current.size_bytes,
                        "original_sha256": None,
                        "gz_size_bytes": None,
                        "gz_sha256": None,
                        "result": "FAILED_PRECHECK_CHANGED",
                        "timestamp": datetime.now(UTC).isoformat(),
                    },
                    LOG_PATH,
                )
            except OSError as exc:
                output.write(f"{candidate.source.path}\tLOG_FAILED\t{exc}\n")
            output.write(
                f"{candidate.source.path}\tFAILED\tprecheck changed: {current.reason_code} "
                f"{current.reason}\n"
            )
            continue
        ok, detail = _compress_one(
            candidate.source.path,
            trash_root=trash_root,
            log_path=LOG_PATH,
        )
        if ok:
            succeeded += 1
            output.write(f"{candidate.source.path}\tSUCCEEDED\t{detail}\n")
        else:
            failed += 1
            output.write(f"{candidate.source.path}\tFAILED\t{detail}\n")
    _record_df(output)
    output.write(f"EXECUTION_SUMMARY succeeded={succeeded} failed={failed}\n")
    output.write("清空垃圾桶後空間才會回來。\n")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
