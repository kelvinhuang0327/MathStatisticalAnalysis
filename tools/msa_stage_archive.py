#!/usr/bin/env python3
# pyright: reportPrivateUsage=false
"""Preview, archive, and restore large idle SQLite stage files under scratch."""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import errno
import fnmatch
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol, TextIO, cast

_WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if os.fspath(_WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, os.fspath(_WORKTREE_ROOT))

from tools import msa_compress, msa_stage_compress  # noqa: E402
from tools.msa_space_snapshot import private_size_for_path  # noqa: E402

MIB = 1024**2
GIB = 1024**3
DEFAULT_MIN_SIZE = 500 * MIB
MIN_NET_SAVING = 200 * MIB
FREE_SPACE_HEADROOM = GIB
MIN_IDLE = timedelta(hours=24)
SAMPLE_BYTES = 2 * MIB
CHUNK_SIZE = 1024 * 1024
ALLOWED_SUFFIXES = frozenset({".db", ".sqlite3"})
ARCHIVE_SUFFIX = ".zst"
METADATA_SUFFIX = ".archived.json"
LOG_DIRECTORY_NAME = "msa_stage_archive_log"


class _BytesReader(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


@dataclass(frozen=True, slots=True)
class ArchiveCandidate:
    path: Path
    eligible: bool
    logical_bytes: int | None
    private_bytes: int | None
    estimated_archive_bytes: int | None
    estimated_net_bytes: int | None
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "eligible": self.eligible,
            "logical_bytes": self.logical_bytes,
            "private_bytes": self.private_bytes,
            "estimated_archive_bytes": self.estimated_archive_bytes,
            "estimated_net_bytes": self.estimated_net_bytes,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ArchiveResult:
    path: Path
    status: str
    reason: str
    private_bytes: int | None = None
    archive_bytes: int | None = None
    net_bytes: int | None = None
    elapsed_seconds: float = 0.0

    def as_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "status": self.status,
            "reason": self.reason,
            "private_bytes": self.private_bytes,
            "archive_bytes": self.archive_bytes,
            "net_bytes": self.net_bytes,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
        }


def _default_roots() -> tuple[Path, Path]:
    scratch, _ = msa_stage_compress._default_roots()
    return scratch, scratch / LOG_DIRECTORY_NAME


def _human_bytes(value: int | None) -> str:
    if value is None:
        return "未知"
    return f"{value:,} B ({value / GIB:.3f} GiB)"


def _sha256_stream(stream: _BytesReader) -> tuple[int, str]:
    digest = hashlib.sha256()
    total = 0
    while chunk := stream.read(CHUNK_SIZE):
        digest.update(chunk)
        total += len(chunk)
    return total, digest.hexdigest()


def _sha256_file(path: Path) -> str:
    return msa_stage_compress._sha256(path)


def _zstd_executable() -> str | None:
    return shutil.which("zstd")


def _zstd_version(executable: str) -> str:
    result = subprocess.run(
        [executable, "--version"], capture_output=True, text=True, timeout=10, check=False
    )
    if result.returncode != 0:
        raise OSError(f"zstd --version failed: {result.stderr.strip() or result.returncode}")
    return result.stdout.strip().replace("\n", " ")


def _sample_bytes(path: Path, size: int) -> bytes:
    info = path.stat()
    if info.st_size <= SAMPLE_BYTES:
        with path.open("rb") as stream:
            return stream.read(SAMPLE_BYTES)
    count = min(SAMPLE_BYTES // 4, 2 * MIB)
    offsets = (
        0,
        max(0, (info.st_size - count) // 3),
        max(0, (info.st_size - count) * 2 // 3),
        info.st_size - count,
    )
    parts: list[bytes] = []
    with path.open("rb") as stream:
        for offset in offsets:
            stream.seek(offset)
            parts.append(stream.read(count))
    return b"".join(parts)[:size]


def _estimate_archive_bytes(path: Path, executable: str) -> int:
    sample = _sample_bytes(path, SAMPLE_BYTES)
    if not sample:
        raise ValueError("無法取得壓縮估算樣本")
    result = subprocess.run(
        [executable, "-3", "--check", "-c", "-"],
        input=sample,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        details = result.stderr.decode("utf-8", errors="replace").strip()
        raise OSError(f"zstd 樣本壓縮失敗: {details or result.returncode}")
    # Inflate the sampled ratio by 20 percent so eligibility errs toward underclaiming savings.
    estimate = int(path.stat().st_size * len(result.stdout) / len(sample) * 1.2) + 64 * 1024
    return max(1, estimate)


def _read_lines(path: Path, scratch_root: Path) -> list[str]:
    safe_path, error = msa_stage_compress._path_safety(path, scratch_root)
    if error is not None or safe_path is None:
        raise ValueError(error or "控制清單路徑安全性不明")
    info = safe_path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ValueError("控制清單必須是目前使用者擁有的單一硬連結一般檔案")
    return [
        line.strip() for line in safe_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _read_excludes(paths: Sequence[Path], scratch_root: Path) -> list[str]:
    patterns: list[str] = []
    for path in paths:
        patterns.extend(
            line for line in _read_lines(path, scratch_root) if not line.startswith("#")
        )
    return patterns


@dataclass(frozen=True, slots=True)
class _ExclusionMatcher:
    absolute_prefixes: frozenset[str]
    relative_prefixes: frozenset[str]
    globs: tuple[str, ...]

    @classmethod
    def build(cls, patterns: Sequence[str]) -> _ExclusionMatcher:
        absolute_prefixes: set[str] = set()
        relative_prefixes: set[str] = set()
        globs: list[str] = []
        for raw_pattern in patterns:
            pattern = raw_pattern.rstrip(os.sep)
            if any(character in pattern for character in "*?["):
                globs.append(pattern)
            elif Path(pattern).is_absolute():
                absolute_prefixes.add(os.path.abspath(pattern))
            else:
                relative_prefixes.add(Path(pattern).as_posix().strip("/"))
        return cls(frozenset(absolute_prefixes), frozenset(relative_prefixes), tuple(globs))

    def reason(self, path: Path, scratch_root: Path) -> str | None:
        absolute = Path(os.path.abspath(os.fspath(path)))
        for ancestor in (absolute, *absolute.parents):
            ancestor_text = os.fspath(ancestor)
            if ancestor_text in self.absolute_prefixes:
                return f"由 --exclude 排除 ({ancestor_text})"
        try:
            relative = absolute.relative_to(scratch_root).as_posix()
        except ValueError:
            relative = absolute.name
        parts = Path(relative).parts
        for count in range(1, len(parts) + 1):
            prefix = Path(*parts[:count]).as_posix()
            if prefix in self.relative_prefixes:
                return f"由 --exclude 排除 ({prefix})"
        for pattern in self.globs:
            if fnmatch.fnmatchcase(os.fspath(absolute), pattern) or fnmatch.fnmatchcase(
                relative, pattern
            ):
                return f"由 --exclude 排除 ({pattern})"
        return None


def _discover_paths(scratch_root: Path, patterns: Sequence[str]) -> tuple[list[Path], list[str]]:
    root = msa_stage_compress._normal_absolute(scratch_root)
    matcher = _ExclusionMatcher.build(patterns)
    if root.is_symlink() or not root.is_dir():
        return [], [f"SCAN_ERROR scratch root is missing or unsafe: {root}"]
    executable = shutil.which("find")
    if executable is None:
        return [], ["SCAN_ERROR find is unavailable; refusing an incomplete preview"]
    prune_by_start: dict[str, set[str]] = {}
    for prefix in (
        *matcher.absolute_prefixes,
        *(root / item for item in matcher.relative_prefixes),
    ):
        try:
            relative = Path(prefix).relative_to(root)
        except ValueError:
            continue
        if not relative.parts:
            continue
        start = os.fspath(root / relative.parts[0])
        prune_by_start.setdefault(start, set()).add(os.fspath(prefix))
    try:
        with os.scandir(root) as entries:
            starts = [Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)]
    except OSError as exc:
        return [], [f"SCAN_ERROR cannot list scratch root: {exc}"]
    starts.sort(key=lambda item: os.fspath(item).casefold())

    def find_in(start_paths: Sequence[Path], *, direct_files_only: bool = False) -> bytes:
        arguments = [executable, *(os.fspath(item) for item in start_paths)]
        if direct_files_only:
            arguments.extend(("-maxdepth", "1"))
        relevant_prunes = set(matcher.globs)
        for start in start_paths:
            relevant_prunes.update(prune_by_start.get(os.fspath(start), ()))
        if relevant_prunes and not direct_files_only:
            arguments.extend(("(", "-type", "d", "("))
            for index, pattern in enumerate(sorted(relevant_prunes)):
                if index:
                    arguments.append("-o")
                arguments.extend(("-path", pattern))
            arguments.extend((")", "-prune", ")", "-o"))
        arguments.extend(
            (
                "(",
                "-type",
                "f",
                "(",
                "-iname",
                "*.sqlite3",
                "-o",
                "-iname",
                "*.db",
                ")",
                "-size",
                f"+{DEFAULT_MIN_SIZE}c",
                "-print0",
                ")",
            )
        )
        result = subprocess.run(arguments, capture_output=True, timeout=55, check=False)
        if result.returncode != 0:
            detail = os.fsdecode(result.stderr).strip()
            raise RuntimeError(f"find exited {result.returncode}: {detail}")
        return result.stdout

    shards = [starts[index::8] for index in range(8) if starts[index::8]]
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(find_in, shard) for shard in shards]
            futures.append(pool.submit(find_in, (root,), direct_files_only=True))
            outputs = [future.result() for future in as_completed(futures)]
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return [], [f"SCAN_ERROR candidate scan did not complete: {exc}"]
    candidates = [
        Path(os.fsdecode(item)) for output in outputs for item in output.split(b"\0") if item
    ]
    return sorted(candidates, key=lambda item: os.fspath(item).casefold()), []


def _excluded(
    path: Path,
    patterns: Sequence[str] | _ExclusionMatcher,
    scratch_root: Path,
) -> str | None:
    matcher = (
        patterns if isinstance(patterns, _ExclusionMatcher) else _ExclusionMatcher.build(patterns)
    )
    return matcher.reason(path, scratch_root)


def _preliminary_candidate(
    raw_path: Path,
    scratch_root: Path,
    *,
    now_ns: int,
    min_size: int,
    patterns: Sequence[str] | _ExclusionMatcher,
) -> ArchiveCandidate:
    excluded_reason = _excluded(raw_path, patterns, scratch_root)
    if excluded_reason is not None:
        return ArchiveCandidate(raw_path, False, None, None, None, None, excluded_reason)
    safe_path, safety_error = msa_stage_compress._path_safety(raw_path, scratch_root)
    if safety_error is not None or safe_path is None:
        return ArchiveCandidate(
            raw_path, False, None, None, None, None, safety_error or "路徑安全性不明"
        )
    try:
        info = safe_path.lstat()
    except OSError as exc:
        return ArchiveCandidate(
            safe_path, False, None, None, None, None, f"無法讀取檔案資訊: {exc}"
        )
    size = info.st_size
    if stat.S_ISLNK(info.st_mode):
        return ArchiveCandidate(safe_path, False, size, None, None, None, "符號連結一律拒絕")
    if not stat.S_ISREG(info.st_mode):
        return ArchiveCandidate(safe_path, False, size, None, None, None, "不是一般檔案")
    if safe_path.suffix.lower() not in ALLOWED_SUFFIXES:
        return ArchiveCandidate(safe_path, False, size, None, None, None, "只接受 .sqlite3 與 .db")
    if info.st_nlink != 1:
        return ArchiveCandidate(
            safe_path, False, size, None, None, None, f"硬連結數為 {info.st_nlink}, 一律拒絕"
        )
    if info.st_uid != os.getuid():
        return ArchiveCandidate(
            safe_path, False, size, None, None, None, "檔案擁有者不是目前使用者"
        )
    if size <= min_size:
        return ArchiveCandidate(
            safe_path, False, size, None, None, None, f"檔案未超過 {min_size:,} B 門檻"
        )
    if info.st_mtime_ns >= now_ns - int(MIN_IDLE.total_seconds() * 1_000_000_000):
        return ArchiveCandidate(safe_path, False, size, None, None, None, "最近 24 小時內有修改")
    sidecar_reason = msa_stage_compress._sidecar_reason(safe_path, screen_only=True)
    if sidecar_reason is not None:
        return ArchiveCandidate(safe_path, False, size, None, None, None, sidecar_reason)
    return ArchiveCandidate(
        safe_path, False, size, None, None, None, "待檢查 APFS 獨占量與開檔狀態"
    )


def _classify_paths(
    raw_paths: Sequence[Path],
    scratch_root: Path,
    log_dir: Path,
    *,
    now_ns: int,
    min_size: int,
    patterns: Sequence[str],
    private_size: Callable[[Path], int] = private_size_for_path,
    lsof_probe: Callable[
        [Iterable[Path], Path], msa_stage_compress.LsofSnapshot
    ] = msa_stage_compress.inspect_user_open_files,
    estimate: Callable[[Path, str], int] = _estimate_archive_bytes,
    zstd: str | None = None,
) -> list[ArchiveCandidate]:
    executable = zstd if zstd is not None else _zstd_executable()
    matcher = _ExclusionMatcher.build(patterns)
    preliminaries = [
        _preliminary_candidate(
            path,
            scratch_root,
            now_ns=now_ns,
            min_size=min_size,
            patterns=matcher,
        )
        for path in raw_paths
    ]
    safe_paths = [
        item.path for item in preliminaries if item.reason == "待檢查 APFS 獨占量與開檔狀態"
    ]
    if safe_paths:
        lsof = lsof_probe(msa_stage_compress._lsof_targets(safe_paths), log_dir)
    else:
        lsof = msa_stage_compress.LsofSnapshot(frozenset(), frozenset(), None)
    results: list[ArchiveCandidate] = []
    for item in preliminaries:
        if item.reason != "待檢查 APFS 獨占量與開檔狀態":
            results.append(item)
            continue
        path = item.path
        if executable is None:
            results.append(
                ArchiveCandidate(path, False, item.logical_bytes, None, None, None, "找不到 zstd")
            )
            continue
        if lsof.error is not None:
            results.append(
                ArchiveCandidate(path, False, item.logical_bytes, None, None, None, lsof.error)
            )
            continue
        if path in lsof.writers or path in lsof.readers:
            results.append(
                ArchiveCandidate(
                    path, False, item.logical_bytes, None, None, None, "lsof 顯示目前有程序開啟檔案"
                )
            )
            continue
        try:
            with msa_stage_compress._acquire_idle_writer_lock(path, lsof) as writer_lock:
                lock_note = "" if writer_lock.version is None else "; 寫入鎖檔無人持有"
        except ValueError as exc:
            results.append(
                ArchiveCandidate(path, False, item.logical_bytes, None, None, None, str(exc))
            )
            continue
        try:
            connection = msa_stage_compress._begin_exclusive(path)
            try:
                connection.execute("ROLLBACK")
            finally:
                connection.close()
        except (OSError, sqlite3.Error, ValueError) as exc:
            results.append(
                ArchiveCandidate(
                    path,
                    False,
                    item.logical_bytes,
                    None,
                    None,
                    None,
                    f"SQLite exclusive lock 失敗: {exc}",
                )
            )
            continue
        try:
            private = private_size(path)
        except (OSError, ValueError) as exc:
            results.append(
                ArchiveCandidate(
                    path,
                    False,
                    item.logical_bytes,
                    None,
                    None,
                    None,
                    f"無法確認 APFS 獨占量: {exc}",
                )
            )
            continue
        archive_path = Path(f"{path}{ARCHIVE_SUFFIX}")
        metadata_path = Path(f"{path}{METADATA_SUFFIX}")
        if os.path.lexists(archive_path) and (
            archive_path.is_symlink() or not archive_path.is_file()
        ):
            results.append(
                ArchiveCandidate(
                    path, False, item.logical_bytes, private, None, None, "既有 .zst 不是一般檔案"
                )
            )
            continue
        if os.path.lexists(metadata_path) and (
            metadata_path.is_symlink() or not metadata_path.is_file()
        ):
            results.append(
                ArchiveCandidate(
                    path,
                    False,
                    item.logical_bytes,
                    private,
                    None,
                    None,
                    "既有 archived.json 不是一般檔案",
                )
            )
            continue
        try:
            compressed = estimate(path, executable)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            results.append(
                ArchiveCandidate(
                    path,
                    False,
                    item.logical_bytes,
                    private,
                    None,
                    None,
                    f"無法估計 zstd 壓縮大小: {exc}",
                )
            )
            continue
        net = private - compressed
        resumable = os.path.lexists(archive_path)
        if net < MIN_NET_SAVING:
            reason = (
                f"封存省不到空間: 獨占 {_human_bytes(private)}, "
                f"預估壓縮 {_human_bytes(compressed)}, 淨省 {_human_bytes(net)}"
            )
            if resumable:
                reason = "已有 .zst; 將先比對並接續封存; " + reason
            results.append(
                ArchiveCandidate(path, False, item.logical_bytes, private, compressed, net, reason)
            )
            continue
        reason = ("可接續封存" if resumable else "可封存") + lock_note
        results.append(
            ArchiveCandidate(path, True, item.logical_bytes, private, compressed, net, reason)
        )
    return results


def _json_bytes(value: object) -> bytes:
    roundtrip = json.loads(json.dumps(value, ensure_ascii=False))
    return (json.dumps(roundtrip, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode(
        "utf-8"
    )


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_new_file(path: Path, payload: bytes, *, mode: int = 0o600) -> None:
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        mode,
    )
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
    finally:
        os.close(descriptor)


def _publish_no_replace(temporary: Path, destination: Path) -> None:
    """Atomically make a same-volume file visible without replacing an existing path."""
    os.link(temporary, destination, follow_symlinks=False)
    temporary.unlink()
    _fsync_directory(destination.parent)


def _make_temp(directory: Path, stem: str) -> Path:
    descriptor, name = tempfile.mkstemp(
        prefix=f".{stem}.msa-stage-archive-", suffix=".tmp", dir=directory
    )
    os.close(descriptor)
    path = Path(name)
    path.unlink()
    return path


def _stream_zstd_hash(path: Path, executable: str) -> tuple[int, str]:
    process = subprocess.Popen(
        [executable, "-d", "-c", "--", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if process.stdout is None:
        process.kill()
        process.wait()
        raise OSError("無法讀取 zstd 解壓串流")
    try:
        size, digest = _sha256_stream(process.stdout)
        stderr = process.stderr.read() if process.stderr is not None else b""
        return_code = process.wait(timeout=600)
    except BaseException:
        process.kill()
        process.wait()
        raise
    if return_code != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"zstd 解壓驗算失敗: {detail or return_code}")
    return size, digest


def _zstd_test(path: Path, executable: str) -> None:
    result = subprocess.run(
        [executable, "--test", "--", str(path)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"zstd --test 失敗: {result.stderr.strip() or result.returncode}")


def _archive_paths(path: Path) -> tuple[Path, Path]:
    return Path(f"{path}{ARCHIVE_SUFFIX}"), Path(f"{path}{METADATA_SUFFIX}")


def _metadata_for(
    source: Path,
    archive: Path,
    *,
    source_info: os.stat_result,
    original_size: int,
    original_sha256: str,
    archive_size: int,
    archive_sha256: str,
    zstd_version: str,
) -> dict[str, object]:
    mode = stat.S_IMODE(source_info.st_mode)
    command = shlex.join(
        [
            "python",
            "-B",
            "tools/msa_stage_archive.py",
            "restore",
            "--from-list",
            str(archive),
        ]
    )
    return {
        "format_version": 1,
        "original_path": str(source),
        "original_size": original_size,
        "original_sha256": original_sha256,
        "mode": mode,
        "mtime_ns": source_info.st_mtime_ns,
        "archive_path": str(archive),
        "archive_size": archive_size,
        "archive_sha256": archive_sha256,
        "zstd_version": zstd_version,
        "restore_command": command,
        "archived_at": datetime.now(UTC).isoformat(),
    }


def _read_metadata(path: Path) -> dict[str, object]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"封存 metadata 不存在或不是一般檔案: {path}")
    loaded: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("封存 metadata 必須是 JSON object")
    return cast(dict[str, object], loaded)


def _verify_archive_against_source(
    source: Path,
    archive: Path,
    metadata_path: Path,
    *,
    executable: str,
) -> dict[str, object]:
    source_info = source.lstat()
    version = msa_stage_compress.FileVersion.from_stat(source_info)
    if not stat.S_ISREG(source_info.st_mode) or version.nlink != 1:
        raise ValueError("來源類型或硬連結狀態不符")
    source_size = source_info.st_size
    source_sha = _sha256_file(source)
    archive_info = archive.lstat()
    if not stat.S_ISREG(archive_info.st_mode) or archive_info.st_nlink != 1:
        raise ValueError(".zst 不是單一硬連結一般檔案")
    archive_sha = _sha256_file(archive)
    decompressed_size, decompressed_sha = _stream_zstd_hash(archive, executable)
    if decompressed_size != source_size or decompressed_sha != source_sha:
        raise ValueError("既有 .zst 解壓後與來源大小或 SHA-256 不同")
    if os.path.lexists(metadata_path):
        metadata = _read_metadata(metadata_path)
        expected = {
            "original_path": str(source),
            "original_size": source_size,
            "original_sha256": source_sha,
            "mode": stat.S_IMODE(source_info.st_mode),
            "mtime_ns": source_info.st_mtime_ns,
            "archive_path": str(archive),
            "archive_size": archive_info.st_size,
            "archive_sha256": archive_sha,
        }
        for key, value in expected.items():
            if metadata.get(key) != value:
                raise ValueError(f"既有 archived.json 的 {key} 與來源或 .zst 不同")
        return metadata
    return _metadata_for(
        source,
        archive,
        source_info=source_info,
        original_size=source_size,
        original_sha256=source_sha,
        archive_size=archive_info.st_size,
        archive_sha256=archive_sha,
        zstd_version=_zstd_version(executable),
    )


def _fresh_open_check(path: Path, log_dir: Path) -> None:
    snapshot = msa_stage_compress.inspect_user_open_files([path], log_dir)
    if snapshot.error is not None:
        raise ValueError(snapshot.error)
    if path in snapshot.readers or path in snapshot.writers:
        raise ValueError("lsof 顯示目前有程序開啟檔案")
    connection = msa_stage_compress._begin_exclusive(path)
    try:
        connection.execute("ROLLBACK")
    finally:
        connection.close()


def _trash_file(source: Path, expected: os.stat_result) -> Path:
    trash_root = Path.home() / ".Trash"
    trash_identity = msa_compress._probe_trash_writable(trash_root, (source,))
    return msa_compress._move_to_trash(source, trash_root, expected, trash_identity)


def _archive_one(
    path: Path,
    scratch_root: Path,
    log_dir: Path,
    *,
    estimated_archive_bytes: int,
    private_bytes: int,
    executable: str,
    min_size: int = DEFAULT_MIN_SIZE,
    free_bytes: Callable[[Path], int] = lambda parent: shutil.disk_usage(parent).free,
    lsof_probe: Callable[
        [Iterable[Path], Path], msa_stage_compress.LsofSnapshot
    ] = msa_stage_compress.inspect_user_open_files,
) -> ArchiveResult:
    started = time.monotonic()
    temporary: Path | None = None
    writer_lock: msa_stage_compress.IdleWriterLock | None = None
    created_archive = False
    created_metadata = False
    keep_for_resume = False
    archive_version: msa_stage_compress.FileVersion | None = None
    metadata_version: msa_stage_compress.FileVersion | None = None
    source = path
    archive, metadata_path = _archive_paths(source)
    try:
        safe_path, safety_error = msa_stage_compress._path_safety(source, scratch_root)
        if safety_error is not None or safe_path is None:
            raise ValueError(safety_error or "路徑安全性不明")
        source = safe_path
        archive, metadata_path = _archive_paths(source)
        info = source.lstat()
        version = msa_stage_compress.FileVersion.from_stat(info)
        if not stat.S_ISREG(info.st_mode) or version.nlink != 1 or version.uid != os.getuid():
            raise ValueError("來源不是目前使用者擁有的單一硬連結一般檔案")
        if version.size <= min_size:
            raise ValueError(f"來源未超過 {min_size:,} B 門檻")
        if version.mtime_ns >= time.time_ns() - int(MIN_IDLE.total_seconds() * 1_000_000_000):
            raise ValueError("來源最近 24 小時內有修改")
        sidecar_reason = msa_stage_compress._sidecar_reason(source, screen_only=True)
        if sidecar_reason is not None:
            raise ValueError(sidecar_reason)
        lock_targets = msa_stage_compress._lsof_targets([source])
        # lsof runs before we open the lock ourselves; without a lock file there is
        # nothing to look for and the snapshot is never consulted.
        open_files = (
            lsof_probe(lock_targets, log_dir)
            if len(lock_targets) > 1
            else msa_stage_compress.LsofSnapshot(frozenset(), frozenset(), None)
        )
        # Held until the original is in the Trash and read back (released in finally).
        writer_lock = msa_stage_compress._acquire_idle_writer_lock(source, open_files)
        available = free_bytes(source.parent)
        required = estimated_archive_bytes + FREE_SPACE_HEADROOM
        if available < required:
            raise OSError(
                errno.ENOSPC,
                f"空間不足: 可用 {_human_bytes(available)}, 需至少 {_human_bytes(required)}",
            )
        _fresh_open_check(source, log_dir)
        source_info = source.lstat()
        if msa_stage_compress.FileVersion.from_stat(source_info) != version:
            raise ValueError("取得 SQLite lock 後來源資訊改變")
        original_sha = _sha256_file(source)

        if os.path.lexists(archive):
            metadata = _verify_archive_against_source(
                source, archive, metadata_path, executable=executable
            )
            archive_size = cast(int, metadata["archive_size"])
            archive_sha = str(metadata["archive_sha256"])
        else:
            temporary = _make_temp(source.parent, source.name)
            source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                opened_info = os.fstat(source_fd)
                if msa_stage_compress.FileVersion.from_stat(opened_info) != version:
                    raise ValueError("壓縮前來源檔案版本改變")
                output_fd = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                try:
                    with (
                        os.fdopen(os.dup(source_fd), "rb") as input_stream,
                        os.fdopen(output_fd, "wb", closefd=False) as output_stream,
                    ):
                        process = subprocess.run(
                            [executable, "-3", "-T2", "--check", "-c", "-"],
                            stdin=input_stream,
                            stdout=output_stream,
                            stderr=subprocess.PIPE,
                            timeout=1800,
                            check=False,
                        )
                        output_stream.flush()
                        os.fsync(output_stream.fileno())
                    after_fd_info = os.fstat(source_fd)
                finally:
                    os.close(output_fd)
            finally:
                os.close(source_fd)
            if process.returncode != 0:
                details = process.stderr.decode("utf-8", errors="replace").strip()
                raise ValueError(f"zstd 壓縮失敗: {details or process.returncode}")
            if msa_stage_compress.FileVersion.from_stat(after_fd_info) != version:
                raise ValueError("壓縮期間來源檔案資訊改變")
            if _sha256_file(source) != original_sha:
                raise ValueError("壓縮期間來源 SHA-256 改變")
            _zstd_test(temporary, executable)
            decompressed_size, decompressed_sha = _stream_zstd_hash(temporary, executable)
            if decompressed_size != version.size or decompressed_sha != original_sha:
                raise ValueError("解壓串流驗算後的來源大小或 SHA-256 不同")
            archive_size = temporary.stat().st_size
            archive_sha = _sha256_file(temporary)
            archive_info = temporary.lstat()
            if not stat.S_ISREG(archive_info.st_mode) or archive_info.st_nlink != 1:
                raise ValueError("zstd 暫存輸出不是單一硬連結一般檔案")
            current_info = source.lstat()
            if msa_stage_compress.FileVersion.from_stat(current_info) != version:
                raise ValueError("封存檔發佈前來源資訊改變")
            if _sha256_file(source) != original_sha:
                raise ValueError("封存檔發佈前來源 SHA-256 改變")
            sidecar_reason = msa_stage_compress._sidecar_reason(source, writer_lock)
            if sidecar_reason is not None:
                raise ValueError(f"封存檔發佈前出現 SQLite sidecar 或寫入鎖: {sidecar_reason}")
            _fresh_open_check(source, log_dir)
            os.chmod(temporary, 0o600, follow_symlinks=False)
            temp_fd = os.open(temporary, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                os.fsync(temp_fd)
            finally:
                os.close(temp_fd)
            _publish_no_replace(temporary, archive)
            temporary = None
            created_archive = True
            archive_version = msa_stage_compress.FileVersion.from_stat(archive.lstat())
            source_info = source.lstat()
            metadata = _metadata_for(
                source,
                archive,
                source_info=source_info,
                original_size=version.size,
                original_sha256=original_sha,
                archive_size=archive_size,
                archive_sha256=archive_sha,
                zstd_version=_zstd_version(executable),
            )
            metadata_temp = _make_temp(source.parent, metadata_path.name)
            try:
                _write_new_file(metadata_temp, _json_bytes(metadata))
                _publish_no_replace(metadata_temp, metadata_path)
                created_metadata = True
                metadata_version = msa_stage_compress.FileVersion.from_stat(metadata_path.lstat())
            finally:
                metadata_temp.unlink(missing_ok=True)

        current_info = source.lstat()
        if msa_stage_compress.FileVersion.from_stat(current_info) != version:
            raise ValueError("封存前來源資訊改變")
        if _sha256_file(source) != original_sha:
            raise ValueError("封存前來源 SHA-256 改變")
        sidecar_reason = msa_stage_compress._sidecar_reason(source, writer_lock)
        if sidecar_reason is not None:
            raise ValueError(f"封存前出現 SQLite sidecar 或寫入鎖: {sidecar_reason}")
        _fresh_open_check(source, log_dir)
        final_info = source.lstat()
        if msa_stage_compress.FileVersion.from_stat(final_info) != version:
            raise ValueError("移到 Trash 前來源資訊改變")
        keep_for_resume = True
        lock_changed = writer_lock.changed_reason()
        if lock_changed is not None:
            raise ValueError(lock_changed)
        trash_path = _trash_file(source, final_info)
        if os.path.lexists(source) or not trash_path.is_file():
            raise OSError("來源移到 Trash 後讀回檢查失敗")
        return ArchiveResult(
            path=source,
            status="ARCHIVED",
            reason=f"原檔移到 Trash: {trash_path}",
            private_bytes=private_bytes,
            archive_bytes=archive_size,
            net_bytes=private_bytes - archive_size,
            elapsed_seconds=time.monotonic() - started,
        )
    except (
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        return ArchiveResult(
            path=source,
            status="FAILED",
            reason=str(exc),
            private_bytes=private_bytes,
            archive_bytes=archive.stat().st_size
            if archive.is_file() and not archive.is_symlink()
            else None,
            net_bytes=None,
            elapsed_seconds=time.monotonic() - started,
        )
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
        if not keep_for_resume and os.path.lexists(source):
            if created_metadata and metadata_version is not None:
                with suppress(OSError):
                    current_metadata = metadata_path.lstat()
                    if (
                        msa_stage_compress.FileVersion.from_stat(current_metadata)
                        == metadata_version
                    ):
                        metadata_path.unlink()
            if created_archive and archive_version is not None:
                with suppress(OSError):
                    current_archive = archive.lstat()
                    if msa_stage_compress.FileVersion.from_stat(current_archive) == archive_version:
                        archive.unlink()
        if writer_lock is not None:
            writer_lock.release()


def _validate_archive_input(
    path: Path, scratch_root: Path, *, min_size: int = DEFAULT_MIN_SIZE
) -> tuple[Path, Path, Path]:
    safe_path, safety_error = msa_stage_compress._path_safety(path, scratch_root)
    if safety_error is not None or safe_path is None:
        raise ValueError(safety_error or "路徑安全性不明")
    if not safe_path.name.endswith(ARCHIVE_SUFFIX):
        raise ValueError("restore 只接受 .zst 封存檔")
    if safe_path.is_symlink() or not safe_path.is_file():
        raise ValueError(".zst 必須是一般檔案")
    if safe_path.stat().st_nlink != 1:
        raise ValueError(".zst 硬連結數不是 1")
    original = safe_path.with_name(safe_path.name[: -len(ARCHIVE_SUFFIX)])
    if original.suffix.lower() not in ALLOWED_SUFFIXES:
        raise ValueError(".zst 原檔副檔名必須是 .sqlite3 或 .db")
    metadata = Path(f"{original}{METADATA_SUFFIX}")
    _metadata_safe, metadata_error = msa_stage_compress._path_safety(metadata, scratch_root)
    # Metadata exists next to the archive and is not a database path; use the shared path guard
    # only when it exists, then enforce the same scratch and symlink boundary for its parent.
    if metadata_error is not None and os.path.lexists(metadata):
        raise ValueError(metadata_error)
    return safe_path, original, metadata


def _restore_one(
    archive_path: Path,
    scratch_root: Path,
    *,
    executable: str,
    min_size: int = DEFAULT_MIN_SIZE,
    free_bytes: Callable[[Path], int] = lambda parent: shutil.disk_usage(parent).free,
) -> ArchiveResult:
    started = time.monotonic()
    temporary: Path | None = None
    try:
        archive, destination, metadata_path = _validate_archive_input(
            archive_path, scratch_root, min_size=min_size
        )
        metadata = _read_metadata(metadata_path)
        expected = {
            "original_path": str(destination),
            "archive_path": str(archive),
        }
        for key, value in expected.items():
            if metadata.get(key) != value:
                raise ValueError(f"archived.json 的 {key} 不符合封存路徑")
        original_size = metadata.get("original_size")
        original_sha = metadata.get("original_sha256")
        mode = metadata.get("mode")
        mtime_ns = metadata.get("mtime_ns")
        archive_sha = metadata.get("archive_sha256")
        archive_size = metadata.get("archive_size")
        if not all(
            isinstance(item, int) and not isinstance(item, bool)
            for item in (original_size, mode, mtime_ns, archive_size)
        ):
            raise ValueError("archived.json 的大小、權限或時間欄位無效")
        original_size_int = cast(int, original_size)
        mode_int = cast(int, mode)
        mtime_ns_int = cast(int, mtime_ns)
        archive_size_int = cast(int, archive_size)
        if original_size_int <= min_size:
            raise ValueError(f"archived.json 原檔未超過 {min_size:,} B 門檻")
        if (
            not isinstance(original_sha, str)
            or len(original_sha) != 64
            or not isinstance(archive_sha, str)
            or len(archive_sha) != 64
        ):
            raise ValueError("archived.json SHA-256 欄位無效")
        if os.path.lexists(destination):
            raise FileExistsError(f"還原目的地已有檔案，拒絕覆寫: {destination}")
        archive_info = archive.lstat()
        if archive_info.st_size != archive_size_int or _sha256_file(archive) != archive_sha:
            raise ValueError(".zst 大小或 SHA-256 與 archived.json 不符")
        required = original_size_int + FREE_SPACE_HEADROOM
        available = free_bytes(destination.parent)
        if available < required:
            raise OSError(
                errno.ENOSPC,
                f"空間不足: 可用 {_human_bytes(available)}, 需至少 {_human_bytes(required)}",
            )
        temporary = _make_temp(destination.parent, destination.name)
        process = subprocess.Popen(
            [executable, "-d", "-c", "--", str(archive)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if process.stdout is None:
            process.kill()
            process.wait()
            raise ValueError("無法開啟 zstd 解壓串流")
        digest = hashlib.sha256()
        total = 0
        try:
            with temporary.open("wb") as output:
                while chunk := process.stdout.read(CHUNK_SIZE):
                    output.write(chunk)
                    digest.update(chunk)
                    total += len(chunk)
                output.flush()
                os.fsync(output.fileno())
            stderr = process.stderr.read() if process.stderr is not None else b""
            return_code = process.wait(timeout=600)
        except BaseException:
            process.kill()
            process.wait()
            raise
        if return_code != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(f"zstd 還原失敗: {detail or return_code}")
        if total != original_size_int or digest.hexdigest() != original_sha:
            raise ValueError("還原內容大小或 SHA-256 與 archived.json 不符")
        os.chmod(temporary, mode_int, follow_symlinks=False)
        os.utime(
            temporary,
            ns=(temporary.stat().st_atime_ns, mtime_ns_int),
            follow_symlinks=False,
        )
        temp_info = temporary.lstat()
        if stat.S_IMODE(temp_info.st_mode) != mode_int or temp_info.st_mtime_ns != mtime_ns_int:
            raise ValueError("還原檔權限或修改時間恢復失敗")
        msa_stage_compress._quick_check(temporary)
        if os.path.lexists(destination):
            raise FileExistsError(f"還原目的地在提交前出現，拒絕覆寫: {destination}")
        _publish_no_replace(temporary, destination)
        temporary = None
        final_info = destination.lstat()
        if (
            final_info.st_size != original_size_int
            or stat.S_IMODE(final_info.st_mode) != mode_int
            or final_info.st_mtime_ns != mtime_ns_int
            or _sha256_file(destination) != original_sha
        ):
            destination.unlink(missing_ok=True)
            raise ValueError("原子還原後的內容或 metadata 驗算失敗")
        return ArchiveResult(
            path=destination,
            status="RESTORED",
            reason=f"quick_check=ok; 保留封存檔 {archive}",
            private_bytes=None,
            archive_bytes=archive_info.st_size,
            net_bytes=None,
            elapsed_seconds=time.monotonic() - started,
        )
    except (
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        return ArchiveResult(
            path=archive_path,
            status="FAILED",
            reason=str(exc),
            elapsed_seconds=time.monotonic() - started,
        )
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def _append_log(log_dir: Path, record: dict[str, object]) -> None:
    log_path = log_dir / "events.jsonl"
    msa_stage_compress._ensure_log_dir(log_dir.parent, log_dir)
    msa_stage_compress._append_jsonl(log_path, record)


def _print_candidates(candidates: Sequence[ArchiveCandidate], output: TextIO) -> None:
    eligible = [item for item in candidates if item.eligible]
    private = sum(item.private_bytes or 0 for item in eligible)
    archive = sum(item.estimated_archive_bytes or 0 for item in eligible)
    net = sum(item.estimated_net_bytes or 0 for item in eligible)
    output.write(f"掃描 {len(candidates)} 個檔案；可封存 {len(eligible)} 個\n")
    for item in candidates:
        output.write(
            f"{'可封存' if item.eligible else '不可封存'}\t{item.path}\t"
            f"獨占 {_human_bytes(item.private_bytes)}\t"
            f"預估壓縮 {_human_bytes(item.estimated_archive_bytes)}\t"
            f"預估淨省 {_human_bytes(item.estimated_net_bytes)}\t{item.reason}\n"
        )
    output.write(
        f"合計：可封存 {len(eligible)} 檔，獨占 {_human_bytes(private)}，"
        f"估計壓縮 {_human_bytes(archive)}，估計淨省 {_human_bytes(net)}\n"
    )
    output.write("清空垃圾桶後空間才會回來。\n")


def _write_eligible_list(
    path: Path, scratch_root: Path, candidates: Sequence[ArchiveCandidate]
) -> None:
    safe_path, error = msa_stage_compress._path_safety(path, scratch_root)
    if error is not None:
        # The destination is expected to be new; validate its parent without resolving the leaf.
        parent_safe, parent_error = msa_stage_compress._path_safety(path.parent, scratch_root)
        if parent_error is not None or parent_safe is None:
            raise ValueError(error)
        if os.path.lexists(path):
            raise ValueError(error)
        safe_path = parent_safe / path.name
    if safe_path is None or safe_path.is_symlink():
        raise ValueError("eligible list path is unsafe")
    payload = "".join(f"{item.path}\n" for item in candidates if item.eligible).encode("utf-8")
    temporary = _make_temp(safe_path.parent, safe_path.name)
    try:
        _write_new_file(temporary, payload)
        _publish_no_replace(temporary, safe_path)
    finally:
        temporary.unlink(missing_ok=True)


def _confirm_archive(input_stream: TextIO, output: TextIO) -> bool:
    if not input_stream.isatty():
        output.write("archive 需要互動終端機輸入小寫 y。\n")
        return False
    output.write("輸入小寫 y 才會封存列出的檔案:")
    output.flush()
    return input_stream.readline().rstrip("\r\n") == "y"


def _paths_from_args(
    *,
    from_list: Path | None,
    scratch_root: Path,
    restore_mode: bool,
    patterns: Sequence[str],
) -> tuple[list[Path], list[str]]:
    if from_list is not None:
        paths = [
            Path(line).expanduser()
            for line in _read_lines(from_list, scratch_root)
            if not line.startswith("#")
        ]
        return paths, []
    if restore_mode:
        archives = sorted(
            path
            for path in scratch_root.rglob("*.zst")
            if path.name.endswith((".sqlite3.zst", ".db.zst")) and not path.is_symlink()
        )
        return archives, []
    return _discover_paths(scratch_root, patterns)


def _main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    scratch_root: Path | None = None,
    private_size: Callable[[Path], int] = private_size_for_path,
    lsof_probe: Callable[
        [Iterable[Path], Path], msa_stage_compress.LsofSnapshot
    ] = msa_stage_compress.inspect_user_open_files,
    estimate: Callable[[Path, str], int] = _estimate_archive_bytes,
    free_bytes: Callable[[Path], int] | None = None,
    zstd: str | None = None,
) -> int:
    default_scratch, default_logs = _default_roots()
    root = scratch_root or default_scratch
    logs = root / LOG_DIRECTORY_NAME if scratch_root is not None else default_logs
    parser = argparse.ArgumentParser(
        description=("預覽、封存或還原 .task-data/_scratch 中超過 500 MiB 且閒置的 SQLite 檔。"),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "預設執行唯讀 preview。archive 只處理列出的合格檔，並要求互動終端機輸入小寫 y。\n"
            "restore 的 --from-list 要列出 .zst；原始路徑必須不存在，還原後保留 .zst。\n"
            "只接受 .task-data/_scratch 內的單一連結一般檔；data/、備份與專案外路徑拒絕。\n"
            "\nExamples:\n"
            "  msa_stage_archive.py preview --exclude '*/uni5*/*'\n"
            "  msa_stage_archive.py archive --from-list /absolute/owner-archive.txt\n"
            "  msa_stage_archive.py restore --from-list /absolute/archive-list.txt"
        ),
    )
    parser.add_argument(
        "action", nargs="?", choices=("preview", "archive", "restore"), default="preview"
    )
    parser.add_argument(
        "--from-list",
        type=Path,
        help="absolute file paths, one per line; restore expects .zst paths",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="exclude matching absolute or scratch-relative paths; repeatable",
    )
    parser.add_argument(
        "--exclude-list",
        type=Path,
        action="append",
        default=[],
        help="read additional path globs, one per line",
    )
    parser.add_argument(
        "--eligible-list",
        type=Path,
        help="write absolute eligible paths to a new file under scratch",
    )
    parser.add_argument(
        "--min-size-mib",
        type=int,
        default=500,
        help="injectable minimum source size for tests; default 500 MiB",
    )
    args = parser.parse_args(argv)
    output = stdout or sys.stdout
    input_stream = stdin or sys.stdin
    if args.min_size_mib < 0:
        parser.error("--min-size-mib must be non-negative")
    min_size = args.min_size_mib * MIB
    executable = zstd if zstd is not None else _zstd_executable()
    if args.action in {"archive", "restore"} and executable is None:
        output.write("ERROR: 找不到 zstd；請安裝 zstd 後重試。\n")
        return 2
    try:
        patterns = [*args.exclude, *_read_excludes(args.exclude_list, root)]
        paths, scan_errors = _paths_from_args(
            from_list=args.from_list,
            scratch_root=root,
            restore_mode=args.action == "restore",
            patterns=patterns,
        )
    except (OSError, UnicodeError, ValueError) as exc:
        output.write(f"ERROR: {exc}\n")
        return 2

    if args.action == "restore":
        if not paths:
            output.write("找不到待還原的 .zst 封存檔。\n")
            return 0
        for path in paths:
            try:
                safe_archive, destination, metadata_path = _validate_archive_input(
                    path, root, min_size=min_size
                )
                _read_metadata(metadata_path)
                output.write(
                    f"待還原 {safe_archive} -> {destination}; archived.json={metadata_path}\n"
                )
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                output.write(f"不可還原 {path}: {exc}\n")
        results = [
            _restore_one(
                path,
                root,
                executable=cast(str, executable),
                min_size=min_size,
                free_bytes=free_bytes or (lambda parent: shutil.disk_usage(parent).free),
            )
            for path in paths
        ]
        for result in results:
            output.write(
                f"{result.status}\t{result.path}\t{result.reason}\t{result.elapsed_seconds:.3f}s\n"
            )
            _append_log(
                logs,
                {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "action": "restore",
                    **result.as_dict(),
                },
            )
        return 0 if all(result.status == "RESTORED" for result in results) else 1

    unique_paths: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        absolute = Path(os.path.abspath(os.path.expanduser(os.fspath(path))))
        if absolute in seen:
            continue
        seen.add(absolute)
        unique_paths.append(absolute)
    candidates = _classify_paths(
        unique_paths,
        root,
        logs,
        now_ns=time.time_ns(),
        min_size=min_size,
        patterns=patterns,
        private_size=private_size,
        lsof_probe=lsof_probe,
        estimate=estimate,
        zstd=executable,
    )
    _print_candidates(candidates, output)
    for error in scan_errors:
        output.write(f"{error}\n")
    if args.eligible_list is not None:
        try:
            _write_eligible_list(args.eligible_list, root, candidates)
            output.write(f"可封存清單已寫入 {args.eligible_list}\n")
        except (OSError, ValueError) as exc:
            output.write(f"ERROR: 無法寫入可封存清單: {exc}\n")
            return 2
    event_action = "preview" if args.action == "preview" else "archive-preview"
    _append_log(
        logs,
        {
            "time_utc": datetime.now(UTC).isoformat(),
            "action": event_action,
            "files": [item.as_dict() for item in candidates],
            "scan_errors": scan_errors,
        },
    )
    if args.action == "preview":
        output.write("預覽完成；未改動 SQLite 檔。\n")
        return 0
    eligible = [item for item in candidates if item.eligible]
    if not eligible:
        output.write("沒有可封存檔案。\n")
        return 0
    if not _confirm_archive(input_stream, output):
        output.write("已取消；沒有移動來源檔。\n")
        return 1
    results: list[ArchiveResult] = []
    for item in eligible:
        result = _archive_one(
            item.path,
            root,
            logs,
            estimated_archive_bytes=item.estimated_archive_bytes or 0,
            private_bytes=item.private_bytes or 0,
            executable=cast(str, executable),
            min_size=min_size,
            free_bytes=free_bytes or (lambda parent: shutil.disk_usage(parent).free),
            lsof_probe=lsof_probe,
        )
        results.append(result)
        output.write(
            f"{result.status}\t{result.path}\t獨占 {_human_bytes(result.private_bytes)}\t"
            f"壓縮後 {_human_bytes(result.archive_bytes)}\t淨省 {_human_bytes(result.net_bytes)}\t"
            f"{result.reason}\t{result.elapsed_seconds:.3f}s\n"
        )
        _append_log(
            logs,
            {"time_utc": datetime.now(UTC).isoformat(), "action": "archive", **result.as_dict()},
        )
    total_private = sum(item.private_bytes or 0 for item in results if item.status == "ARCHIVED")
    total_archive = sum(item.archive_bytes or 0 for item in results if item.status == "ARCHIVED")
    total_net = sum(item.net_bytes or 0 for item in results if item.status == "ARCHIVED")
    output.write(
        f"封存摘要：成功 {sum(item.status == 'ARCHIVED' for item in results)}/{len(results)}；"
        f"獨占 {_human_bytes(total_private)}，壓縮後 {_human_bytes(total_archive)}，"
        f"淨省 {_human_bytes(total_net)}。\n"
    )
    output.write("清空垃圾桶後空間才會回來。\n")
    return 0 if all(item.status == "ARCHIVED" for item in results) else 1


def main(argv: list[str] | None = None) -> int:
    return _main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
