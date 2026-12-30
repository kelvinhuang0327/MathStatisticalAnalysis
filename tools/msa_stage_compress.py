#!/usr/bin/env python3
"""Safely HFS-compress idle SQLite stage files without changing their bytes.

Opening a compressed file for writing makes the system restore it to full size.
The open-file check sees only the current user's processes; root's read-only backup
and indexing processes do not block it, and read-only handles keep the old inode.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import fnmatch
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO, cast
from urllib.parse import quote

_WORKTREE_ROOT = Path(__file__).resolve().parents[1]
if os.fspath(_WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, os.fspath(_WORKTREE_ROOT))

from lottolab.infrastructure.persistence.project_database_paths import (  # noqa: E402
    canonical_project_root,
)
from tools.msa_space_snapshot import private_size_for_path  # noqa: E402

MIB = 1024**2
GIB = 1024**3
MAX_FILE_BYTES = 500 * MIB
MIN_PRIVATE_NUMERATOR = 9
MIN_PRIVATE_DENOMINATOR = 10
MIN_REDUCTION_NUMERATOR = 3
MIN_REDUCTION_DENOMINATOR = 10
MIN_IDLE = timedelta(hours=24)
UF_COMPRESSED = getattr(stat, "UF_COMPRESSED", 0x20)
MAX_LSOF_BYTES = 64 * MIB
ALLOWED_SUFFIXES = frozenset({".db", ".sqlite3"})


@dataclass(frozen=True, slots=True)
class Candidate:
    path: Path
    eligible: bool
    logical_bytes: int | None
    private_bytes: int | None
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "eligible": self.eligible,
            "logical_bytes": self.logical_bytes,
            "private_bytes": self.private_bytes,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class FileVersion:
    device: int
    inode: int
    size: int
    mode: int
    uid: int
    nlink: int
    mtime_ns: int
    ctime_ns: int
    flags: int

    @classmethod
    def from_stat(cls, info: os.stat_result) -> FileVersion:
        return cls(
            device=info.st_dev,
            inode=info.st_ino,
            size=info.st_size,
            mode=stat.S_IMODE(info.st_mode),
            uid=info.st_uid,
            nlink=info.st_nlink,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
            flags=getattr(info, "st_flags", 0),
        )


@dataclass(frozen=True, slots=True)
class LsofSnapshot:
    writers: frozenset[Path]
    readers: frozenset[Path]
    error: str | None


@dataclass(frozen=True, slots=True)
class CompressionResult:
    path: Path
    status: str
    reason: str
    before_private_bytes: int | None = None
    after_allocated_bytes: int | None = None
    before_sha256: str | None = None
    after_sha256: str | None = None
    elapsed_seconds: float = 0.0

    def as_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "status": self.status,
            "reason": self.reason,
            "before_private_bytes": self.before_private_bytes,
            "after_allocated_bytes": self.after_allocated_bytes,
            "before_sha256": self.before_sha256,
            "after_sha256": self.after_sha256,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
        }


def _default_roots() -> tuple[Path, Path]:
    project_root = canonical_project_root()
    scratch = project_root / ".task-data" / "_scratch"
    return scratch, scratch / "msa_stage_compress_log"


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _normal_absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(os.fspath(path))))


def _path_safety(path: Path, scratch_root: Path) -> tuple[Path | None, str | None]:
    if not path.is_absolute():
        return None, "路徑必須是絕對路徑"
    root = _normal_absolute(scratch_root)
    candidate = _normal_absolute(path)
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        project_root = root.parent.parent
        if _is_within(candidate, project_root / "data"):
            return None, "正式 data/ 路徑一律拒絕"
        return None, "路徑不在專案 .task-data/_scratch/ 內"

    try:
        root_info = root.lstat()
    except OSError as exc:
        return None, f"無法檢查 scratch 根目錄:{exc}"
    if not stat.S_ISDIR(root_info.st_mode):
        return None, "scratch 根目錄不是一般資料夾"

    current = root
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except OSError as exc:
            return None, f"無法檢查路徑元件:{exc}"
        if stat.S_ISLNK(info.st_mode):
            return None, "路徑含符號連結"

    try:
        resolved_root = root.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        return None, f"路徑無法解析:{exc}"
    if not _is_within(resolved, resolved_root):
        return None, "解析後路徑逃出 scratch 根目錄"
    if any("backup" in part.casefold() for part in relative.parts):
        return None, "備份資料夾一律拒絕"
    return resolved, None


def discover_paths(scratch_root: Path) -> tuple[list[Path], list[str]]:
    """List SQLite files under scratch without following symlink directories."""
    candidates: list[Path] = []
    errors: list[str] = []
    root = _normal_absolute(scratch_root)
    if root.is_symlink() or not root.is_dir():
        return [], [f"scratch root is missing or not a directory: {root}"]

    def onerror(error: OSError) -> None:
        errors.append(f"SCAN_ERROR {error.filename or root}: {error}")

    for directory, directory_names, filenames in os.walk(
        root, topdown=True, followlinks=False, onerror=onerror
    ):
        directory_path = Path(directory)
        directory_names[:] = [
            name for name in directory_names if not (directory_path / name).is_symlink()
        ]
        for filename in filenames:
            path = directory_path / filename
            if path.suffix.lower() in ALLOWED_SUFFIXES:
                candidates.append(path)
    return sorted(candidates, key=lambda item: os.fspath(item).casefold()), errors


def _read_paths_file(path: Path) -> list[Path]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [
        Path(line.strip()).expanduser()
        for line in lines
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _sidecar_paths(path: Path) -> tuple[Path, ...]:
    direct = (
        Path(f"{path}-wal"),
        Path(f"{path}-journal"),
        Path(f"{path}-shm"),
        Path(f"{path}.writer.lock"),
        Path(f"{path}.holder.json"),
        Path(f"{path}.lock"),
        path.parent / "holder.json",
        path.parent / "write.lock",
        path.parent / "writer.lock",
        path.parent / "locks" / f"{path.name}.writer.lock",
    )
    return direct


def _writer_lock_path(database: Path) -> Path:
    """The persistent flock file that replay_backfill_store keeps next to a scratch DB."""
    return Path(f"{database}.writer.lock")


def _writer_lock_file_reason(info: os.stat_result) -> str | None:
    """Why this lock file can never count as an unheld leftover, or None."""
    if stat.S_ISLNK(info.st_mode):
        return "寫入鎖 sidecar 是符號連結"
    if not stat.S_ISREG(info.st_mode):
        return "寫入鎖 sidecar 不是一般檔案"
    if info.st_uid != os.getuid():
        return "寫入鎖 sidecar 擁有者不是目前使用者"
    if info.st_nlink != 1:
        return f"寫入鎖 sidecar 硬連結數為 {info.st_nlink}"
    if info.st_size != 0:
        return f"寫入鎖 sidecar 不是 0 位元組(目前 {info.st_size:,} B)"
    return None


@dataclass(slots=True)
class IdleWriterLock:
    """A database's writer lock, held by us; version is None when no lock file exists."""

    path: Path
    version: FileVersion | None = None
    descriptor: int = -1

    def changed_reason(self) -> str | None:
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return None if self.version is None else "寫入鎖檔在處理期間消失"
        except OSError as exc:
            return f"無法檢查寫入鎖檔:{exc}"
        if self.version is None:
            return "寫入鎖檔在處理期間出現"
        if FileVersion.from_stat(info) != self.version:
            return "寫入鎖檔在處理期間被換掉或改變"
        return None

    def release(self) -> None:
        if self.descriptor >= 0:
            os.close(self.descriptor)  # closing the only descriptor drops the flock
            self.descriptor = -1

    def __enter__(self) -> IdleWriterLock:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def _acquire_idle_writer_lock(database: Path, open_files: LsofSnapshot) -> IdleWriterLock:
    """Take an existing, unheld writer lock and keep it until release().

    ``open_files`` must be a snapshot that covered the lock file and was taken before this
    call, so our own descriptor is not in it. The lock file is only read, never created,
    written or removed. Anything that cannot be confirmed raises ValueError.
    """
    lock_path = _writer_lock_path(database)
    try:
        info = lock_path.lstat()
    except FileNotFoundError:
        return IdleWriterLock(lock_path)
    except OSError as exc:
        raise ValueError(f"無法檢查寫入鎖檔:{exc}") from exc
    reason = _writer_lock_file_reason(info)
    if reason is not None:
        raise ValueError(reason)
    version = FileVersion.from_stat(info)
    try:
        descriptor = os.open(
            lock_path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        )
    except OSError as exc:
        raise ValueError(f"無法開啟寫入鎖檔:{exc}") from exc
    held = IdleWriterLock(lock_path, version, descriptor)
    try:
        if FileVersion.from_stat(os.fstat(descriptor)) != version:
            raise ValueError("寫入鎖檔在開啟時被換掉")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("寫入鎖正被其他程序持有(有人在寫)") from exc
        except OSError as exc:
            raise ValueError(f"無法取得寫入鎖:{exc}") from exc
        if open_files.error is not None:
            raise ValueError(f"無法確認寫入鎖檔是否被開啟:{open_files.error}")
        if lock_path in open_files.writers or lock_path in open_files.readers:
            raise ValueError("寫入鎖沒有被持有,但鎖檔被程序開啟")
        changed = held.changed_reason()
        if changed is not None:
            raise ValueError(changed)
    except BaseException:
        held.release()
        raise
    return held


def _lsof_targets(paths: Iterable[Path]) -> list[Path]:
    """The databases plus each writer lock file that lsof also has to look at."""
    targets: list[Path] = []
    for path in paths:
        targets.append(path)
        lock_path = _writer_lock_path(path)
        try:
            info = lock_path.lstat()
        except OSError:
            continue  # absent, or reported by the lock checks themselves
        if _writer_lock_file_reason(info) is None:
            targets.append(lock_path)
    return targets


def _sidecar_reason(
    path: Path, writer_lock: IdleWriterLock | None = None, *, screen_only: bool = False
) -> str | None:
    """Why a sidecar blocks this database.

    Only ``<name>.writer.lock`` may be passed over: either because the caller holds it
    (``writer_lock``), or, with ``screen_only``, as a first screen before acquiring it.
    """
    lock_path = _writer_lock_path(path)
    if writer_lock is not None:
        changed = writer_lock.changed_reason()
        if changed is not None:
            return changed
    for sidecar in _sidecar_paths(path):
        try:
            info = os.lstat(sidecar)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return f"無法檢查 sidecar {sidecar.name}:{exc}"
        if sidecar == lock_path:
            if writer_lock is not None:
                continue  # verified by changed_reason() above
            if screen_only:
                reason = _writer_lock_file_reason(info)
                if reason is not None:
                    return reason
                continue
        if sidecar.name.endswith("-wal"):
            return "存在 -wal sidecar"
        if sidecar.name.endswith("-journal"):
            return "存在 -journal sidecar"
        if sidecar.name.endswith("-shm"):
            return "存在 -shm sidecar"
        if sidecar.name.endswith(".holder.json") or sidecar.name == "holder.json":
            return "存在 holder.json sidecar"
        return "存在寫入鎖 sidecar"
    return None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _sqlite_uri(path: Path, mode: str) -> str:
    return f"file:{quote(path.as_posix(), safe='/')}?mode={mode}"


def _begin_exclusive(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        _sqlite_uri(path, "rw"), uri=True, timeout=0, isolation_level=None
    )
    try:
        connection.execute("BEGIN EXCLUSIVE")
    except BaseException:
        connection.close()
        raise
    return connection


def _quick_check(path: Path) -> None:
    with closing(sqlite3.connect(_sqlite_uri(path, "ro") + "&immutable=1", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        result = connection.execute("PRAGMA quick_check").fetchall()
    if result != [("ok",)]:
        raise ValueError(f"quick_check failed: {result[:3]!r}")


def _file_is_compressed(path: Path) -> bool | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if not hasattr(info, "st_flags"):
        return None
    return bool(getattr(info, "st_flags", 0) & UF_COMPRESSED)


def allocated_size_for_path(path: Path) -> int:
    """Return allocated 512-byte blocks, including HFS-compressed file data."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_blocks < 0:
        raise OSError(f"無法確認一般檔案的實際配置區塊:{path}")
    return info.st_blocks * 512


def parse_lsof_fields(stdout: str) -> list[tuple[int, str, str | None]] | None:
    """Parse lsof -F0pfnat records as (pid, name, access)."""
    normalized = stdout.rstrip("\r\n")
    if not normalized or not normalized.endswith("\0"):
        return None
    pid: int | None = None
    fd: str | None = None
    name: str | None = None
    access: str | None = None
    rows: list[tuple[int, str, str | None]] = []

    def flush() -> bool:
        nonlocal name, access
        if name is None:
            return True
        if pid is None or fd is None:
            return False
        rows.append((pid, name, access))
        name = None
        access = None
        return True

    for field in normalized.split("\0"):
        if not field:
            continue
        field = field.lstrip("\r\n")
        if not field:
            continue
        code, value = field[0], field[1:]
        if code == "p":
            if not flush():
                return None
            try:
                pid = int(value)
            except ValueError:
                return None
            fd = None
        elif code == "f":
            if not flush():
                return None
            fd = value
        elif code == "a":
            if access is not None:
                return None
            access = value.strip()
        elif code == "n":
            if name is not None:
                return None
            name = value
    if not flush() or not rows:
        return None
    return rows


def inspect_user_open_files(
    paths: Iterable[Path], log_dir: Path, *, lsof: str | None = None
) -> LsofSnapshot:
    """Check all current-user descriptors and prove lsof sees this process."""
    selected = sorted({path.resolve(strict=True) for path in paths}, key=os.fspath)
    if not selected:
        return LsofSnapshot(frozenset(), frozenset(), None)
    executable = lsof or shutil.which("lsof")
    if executable is None:
        return LsofSnapshot(frozenset(), frozenset(), "找不到 lsof")

    descriptor = -1
    sentinel: Path | None = None
    try:
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if log_dir.is_symlink() or not stat.S_ISDIR(log_dir.lstat().st_mode):
            return LsofSnapshot(frozenset(), frozenset(), "lsof sentinel 目錄不安全")
        descriptor, sentinel_name = tempfile.mkstemp(
            prefix=".msa-stage-compress-lsof-", dir=log_dir
        )
        sentinel = Path(sentinel_name).resolve(strict=True)
        argv = [executable, "-nP", "-w", "-F0pfnat", "-u", str(os.getuid())]
        result = subprocess.run(
            argv, capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        if sentinel is not None:
            sentinel.unlink(missing_ok=True)
        return LsofSnapshot(frozenset(), frozenset(), f"lsof 查詢失敗:{type(exc).__name__}: {exc}")
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    try:
        if result.args != argv or result.returncode != 0 or result.stderr:
            detail = result.stderr.strip() or f"exit={result.returncode}"
            return LsofSnapshot(frozenset(), frozenset(), f"lsof 結果不完整:{detail}")
        if len(result.stdout.encode("utf-8", errors="replace")) > MAX_LSOF_BYTES:
            return LsofSnapshot(frozenset(), frozenset(), "lsof 輸出超過上限")
        records = parse_lsof_fields(result.stdout)
        if records is None:
            return LsofSnapshot(frozenset(), frozenset(), "lsof 輸出格式無效或遭截斷")

        target_set = set(selected)
        writers: set[Path] = set()
        readers: set[Path] = set()
        sentinel_seen = False
        for _pid, raw_name, access in records:
            try:
                named_path = Path(raw_name).resolve(strict=True)
            except OSError:
                continue
            if named_path == sentinel:
                sentinel_seen = True
            if named_path not in target_set:
                continue
            if access == "r":
                readers.add(named_path)
            else:
                # Write, read/write, or missing access mode is a conservative blocker.
                writers.add(named_path)
        if not sentinel_seen:
            return LsofSnapshot(
                frozenset(), frozenset(), "lsof 未列出自己開啟的 sentinel;檢查未通過"
            )
        return LsofSnapshot(frozenset(writers), frozenset(readers), None)
    finally:
        sentinel.unlink(missing_ok=True)


def candidate(
    raw_path: Path,
    scratch_root: Path,
    *,
    now_ns: int,
    lsof: LsofSnapshot,
    private_size: Callable[[Path], int] = private_size_for_path,
    compressed_probe: Callable[[Path], bool | None] = _file_is_compressed,
    lock_probe: Callable[[Path], None] | None = None,
) -> Candidate:
    safe_path, safety_error = _path_safety(raw_path, scratch_root)
    if safety_error is not None or safe_path is None:
        return Candidate(raw_path, False, None, None, safety_error or "路徑安全性不明")
    path = safe_path
    try:
        info = path.lstat()
    except OSError as exc:
        return Candidate(path, False, None, None, f"無法讀取檔案資訊:{exc}")
    logical = info.st_size
    if stat.S_ISLNK(info.st_mode):
        return Candidate(path, False, logical, None, "符號連結一律拒絕")
    if not stat.S_ISREG(info.st_mode):
        return Candidate(path, False, logical, None, "不是一般檔案")
    if path.suffix.lower() not in ALLOWED_SUFFIXES:
        return Candidate(path, False, logical, None, "只接受 .sqlite3 與 .db")
    if info.st_nlink != 1:
        return Candidate(path, False, logical, None, f"硬連結數為 {info.st_nlink},一律拒絕")
    if info.st_uid != os.getuid():
        return Candidate(path, False, logical, None, "檔案擁有者不是目前使用者")
    mode = stat.S_IMODE(info.st_mode)
    if mode not in {0o600, 0o644}:
        return Candidate(path, False, logical, None, f"權限不是 0600 或 0644(目前 {mode:04o})")
    if logical > MAX_FILE_BYTES:
        return Candidate(path, False, logical, None, "超過 500 MiB")
    if info.st_mtime_ns >= now_ns - int(MIN_IDLE.total_seconds() * 1_000_000_000):
        return Candidate(path, False, logical, None, "最近 24 小時內有修改")
    sidecar_reason = _sidecar_reason(path, screen_only=True)
    if sidecar_reason is not None:
        return Candidate(path, False, logical, None, sidecar_reason)
    try:
        with _acquire_idle_writer_lock(path, lsof) as writer_lock:
            lock_note = "" if writer_lock.version is None else "; 寫入鎖檔無人持有"
    except ValueError as exc:
        return Candidate(path, False, logical, None, str(exc))
    compressed = compressed_probe(path)
    if compressed is True:
        return Candidate(path, False, logical, None, "已設定 UF_COMPRESSED")
    if compressed is None:
        return Candidate(path, False, logical, None, "無法確認 APFS 壓縮旗標")
    try:
        private = private_size(path)
    except (OSError, ValueError) as exc:
        return Candidate(path, False, logical, None, f"無法確認 APFS 獨占量:{exc}")
    if logical <= 0 or private * MIN_PRIVATE_DENOMINATOR < logical * MIN_PRIVATE_NUMERATOR:
        return Candidate(path, False, logical, private, "APFS 獨占量未達檔案大小九成")
    if shutil.which("ditto") is None:
        return Candidate(path, False, logical, private, "找不到 ditto")
    if lsof.error is not None:
        return Candidate(path, False, logical, private, lsof.error)
    if path in lsof.writers:
        return Candidate(path, False, logical, private, "lsof 顯示目前使用者程序有寫入或不明占用")
    try:
        if lock_probe is None:
            connection = _begin_exclusive(path)
            try:
                connection.execute("ROLLBACK")
            finally:
                connection.close()
        else:
            lock_probe(path)
    except (OSError, sqlite3.Error, ValueError) as exc:
        return Candidate(path, False, logical, private, f"SQLite BEGIN EXCLUSIVE 失敗:{exc}")
    reader_note = (
        "; 目前使用者有唯讀 handle,替換後仍讀舊 inode" if path in lsof.readers else ""
    )
    return Candidate(path, True, logical, private, f"可壓縮{lock_note}{reader_note}")


def _format_bytes(value: int | None) -> str:
    if value is None:
        return "未知"
    return f"{value:,} B ({value / GIB:.3f} GiB)"


def _append_jsonl(log_path: Path, record: dict[str, object]) -> None:
    safe_record = cast(dict[str, object], json.loads(json.dumps(record, ensure_ascii=False)))
    log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if log_path.parent.is_symlink():
        raise OSError("log directory is a symbolic link")
    descriptor = os.open(
        log_path,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise OSError("log file is not an owned, single-link regular file")
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8", closefd=False) as stream:
            stream.write(json.dumps(safe_record, ensure_ascii=False, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(descriptor)


def _ensure_log_dir(scratch_root: Path, log_dir: Path) -> None:
    root = _normal_absolute(scratch_root)
    logs = _normal_absolute(log_dir)
    if not _is_within(logs, root):
        raise ValueError("log directory escaped scratch root")
    current = root
    try:
        root_info = current.lstat()
    except OSError as exc:
        raise ValueError(f"scratch root cannot be inspected: {exc}") from exc
    if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
        raise ValueError("scratch root is not a regular directory")
    for part in logs.relative_to(root).parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"log path cannot be inspected: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("log path contains a symbolic link")
    log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = log_dir.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ValueError("log directory is not a regular directory")


def _excluded(path: Path, patterns: Sequence[str]) -> bool:
    rendered = os.fspath(path)
    return any(
        fnmatch.fnmatchcase(rendered, pattern)
        or rendered == pattern
        or rendered.startswith(pattern.rstrip(os.sep) + os.sep)
        for pattern in patterns
    )


def report_candidates(
    paths: Sequence[Path],
    scratch_root: Path,
    log_dir: Path,
    *,
    excluded: Sequence[str] = (),
    private_size: Callable[[Path], int] = private_size_for_path,
    now_ns: int | None = None,
    lsof: LsofSnapshot | None = None,
    lock_probe: Callable[[Path], None] | None = None,
) -> list[Candidate]:
    timestamp = time.time_ns() if now_ns is None else now_ns
    valid_for_lsof: list[Path] = []
    for raw in paths:
        safe, error = _path_safety(raw, scratch_root)
        if error is None and safe is not None:
            try:
                if stat.S_ISREG(safe.lstat().st_mode):
                    valid_for_lsof.append(safe)
            except OSError:
                pass
    snapshot = lsof or inspect_user_open_files(_lsof_targets(valid_for_lsof), log_dir)
    results: list[Candidate] = []
    seen: set[Path] = set()
    for raw in paths:
        identity = _normal_absolute(raw)
        if identity in seen:
            results.append(Candidate(raw, False, None, None, "清單重複路徑"))
            continue
        seen.add(identity)
        if _excluded(identity, excluded):
            results.append(Candidate(identity, False, None, None, "符合 --exclude"))
            continue
        results.append(
            candidate(
                raw,
                scratch_root,
                now_ns=timestamp,
                lsof=snapshot,
                private_size=private_size,
                lock_probe=lock_probe,
            )
        )
    return results


def _print_report(candidates: Sequence[Candidate], output: TextIO) -> None:
    eligible = [item for item in candidates if item.eligible]
    private_sum = sum(item.private_bytes or 0 for item in eligible)
    estimate_min = private_sum * 776 // 1000
    estimate_max = private_sum * 794 // 1000
    output.write(
        "lsof 只檢查目前使用者;root 的備份/索引唯讀程序不阻擋。"
        "唯讀 handle 可繼續讀取原 inode。\n"
    )
    output.write("檔案\t大小\tAPFS 獨占量\t可壓縮\t原因\n")
    for item in candidates:
        output.write(
            f"{item.path}\t{_format_bytes(item.logical_bytes)}\t"
            f"{_format_bytes(item.private_bytes)}\t"
            f"{'是' if item.eligible else '否'}\t{item.reason}\n"
        )
    output.write(f"可壓檔數:{len(eligible)}\n")
    output.write(f"可壓檔 APFS 獨占量:{_format_bytes(private_sum)}\n")
    output.write(
        "估計可省:"
        f"{_format_bytes(estimate_min)} 至 {_format_bytes(estimate_max)} "
        "(依壓縮後占原獨占量 22.4% 至 20.6%估算)\n"
    )


def _temporary_manifest(log_dir: Path, temp_path: Path, source: Path, version: FileVersion) -> Path:
    nonce = temp_path.stem.rsplit("-", 1)[-1]
    manifest = log_dir / f"pending-{nonce}.jsonl"
    record: dict[str, object] = {
        "source": str(source),
        "temporary": str(temp_path),
        "device": version.device,
        "inode": version.inode,
        "created_by_uid": os.getuid(),
    }
    _append_jsonl(manifest, record)
    return manifest


def _make_temporary(path: Path) -> Path:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.msa-stage-compress-", suffix=".tmp", dir=path.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    temporary.unlink()
    return temporary


def _ditto_copy(source: Path, destination: Path) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("ditto")
    if executable is None:
        raise FileNotFoundError(errno.ENOENT, "ditto is unavailable")
    return subprocess.run(
        [executable, "--noclone", "--hfsCompression", str(source), str(destination)],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def compress_one(
    path: Path,
    scratch_root: Path,
    log_dir: Path,
    *,
    private_size: Callable[[Path], int] = private_size_for_path,
    allocated_size: Callable[[Path], int] = allocated_size_for_path,
    compressed_probe: Callable[[Path], bool | None] = _file_is_compressed,
    lsof_probe: Callable[[Iterable[Path], Path], LsofSnapshot] = inspect_user_open_files,
    free_bytes: Callable[[Path], int] = _free_bytes,
    ditto_copy: Callable[[Path, Path], subprocess.CompletedProcess[str]] = _ditto_copy,
    replace: Callable[[Path, Path], None] = os.replace,
) -> CompressionResult:
    started = time.monotonic()
    temporary: Path | None = None
    manifest: Path | None = None
    connection: sqlite3.Connection | None = None
    writer_lock: IdleWriterLock | None = None
    before_private: int | None = None
    after_allocated: int | None = None
    before_sha: str | None = None
    after_sha: str | None = None
    result_status = "SKIP"
    detail = "未開始"
    try:
        safe_path, safety_error = _path_safety(path, scratch_root)
        if safety_error is not None or safe_path is None:
            raise ValueError(safety_error or "path safety check failed")
        path = safe_path
        current_lsof = lsof_probe(_lsof_targets([path]), log_dir)
        if current_lsof.error is not None:
            raise ValueError(current_lsof.error)
        if path in current_lsof.writers:
            raise ValueError("lsof 顯示目前使用者程序有寫入或不明占用")
        info = path.lstat()
        version = FileVersion.from_stat(info)
        if not stat.S_ISREG(info.st_mode) or version.uid != os.getuid() or version.nlink != 1:
            raise ValueError("檔案類型、擁有者或硬連結狀態已改變")
        if path.suffix.lower() not in ALLOWED_SUFFIXES:
            raise ValueError("只接受 .sqlite3 與 .db")
        if version.mode not in {0o600, 0o644}:
            raise ValueError("檔案權限已改變")
        if version.size > MAX_FILE_BYTES:
            raise ValueError("檔案已超過 500 MiB")
        if version.mtime_ns >= time.time_ns() - int(MIN_IDLE.total_seconds() * 1_000_000_000):
            raise ValueError("檔案最近 24 小時內有修改")
        sidecar_reason = _sidecar_reason(path, screen_only=True)
        if sidecar_reason is not None:
            raise ValueError(sidecar_reason)
        writer_lock = _acquire_idle_writer_lock(path, current_lsof)
        sidecar_reason = _sidecar_reason(path, writer_lock)
        if sidecar_reason is not None:
            raise ValueError(sidecar_reason)
        if compressed_probe(path) is not False:
            raise ValueError("來源壓縮旗標無法確認或已壓縮")
        before_private = private_size(path)
        if before_private * 10 < version.size * 9:
            raise ValueError("來源 APFS 獨占量已低於檔案大小九成")
        needed = version.size + GIB
        available = free_bytes(path.parent)
        if available <= needed:
            raise OSError(
                errno.ENOSPC,
                f"空間不足:可用 {_format_bytes(available)},需大於 {_format_bytes(needed)}",
            )

        connection = _begin_exclusive(path)
        if FileVersion.from_stat(path.lstat()) != version:
            raise ValueError("來源在取得 SQLite lock 前已變更")
        check_rows = connection.execute("PRAGMA quick_check").fetchall()
        if check_rows != [("ok",)]:
            raise ValueError(f"來源 quick_check 失敗:{check_rows[:3]!r}")
        before_sha = _sha256(path)
        temporary = _make_temporary(path)
        manifest = _temporary_manifest(log_dir, temporary, path, version)
        copied = ditto_copy(path, temporary)
        if copied.returncode != 0:
            raise ValueError(
                f"ditto 結束碼 {copied.returncode}:{copied.stderr.strip()[:500]}"
            )
        temp_info = temporary.lstat()
        if not stat.S_ISREG(temp_info.st_mode) or stat.S_ISLNK(temp_info.st_mode):
            raise ValueError("ditto 輸出不是一般檔案")
        if temp_info.st_size != version.size:
            raise ValueError("暫存檔大小與來源不同")
        os.chmod(temporary, version.mode, follow_symlinks=False)
        os.utime(
            temporary,
            ns=(temp_info.st_atime_ns, version.mtime_ns),
            follow_symlinks=False,
        )
        temp_info = temporary.lstat()
        if (
            stat.S_IMODE(temp_info.st_mode) != version.mode
            or temp_info.st_mtime_ns != version.mtime_ns
        ):
            raise ValueError("暫存檔權限或修改時間不相同")
        if compressed_probe(temporary) is not True:
            raise ValueError("ditto 結束碼為 0,但輸出沒有 UF_COMPRESSED")
        after_allocated = allocated_size(temporary)
        if after_allocated <= 0:
            raise ValueError("無法確認壓縮暫存檔的實際配置區塊")
        if after_allocated * 10 > before_private * 7:
            raise ValueError("實際配置區塊減少不到三成")
        after_sha = _sha256(temporary)
        if after_sha != before_sha:
            raise ValueError("暫存檔 SHA-256 與來源不同")
        _quick_check(temporary)
        current_info = path.lstat()
        if FileVersion.from_stat(current_info) != version:
            raise ValueError("壓縮期間來源資訊改變")
        current_sha = _sha256(path)
        if current_sha != before_sha:
            raise ValueError("替換前來源 SHA-256 改變")
        sidecar_reason = _sidecar_reason(path, writer_lock)
        if sidecar_reason is not None:
            raise ValueError(f"替換前出現 SQLite sidecar 或寫入鎖:{sidecar_reason}")
        replace(temporary, path)
        temporary = None
        result_status = "COMPRESSED"
        detail = "SHA-256、quick_check、權限、修改時間與壓縮門檻均通過"
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError) as exc:
        result_status = "SKIP" if isinstance(exc, (ValueError, sqlite3.Error)) else "FAILED"
        detail = str(exc)
    finally:
        if connection is not None:
            try:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            connection.close()
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                detail += f";無法清除本工具暫存檔:{exc}"
        if manifest is not None:
            try:
                manifest.unlink(missing_ok=True)
            except OSError as exc:
                detail += f";無法清除本工具暫存記錄:{exc}"
        if writer_lock is not None:
            writer_lock.release()
    elapsed = time.monotonic() - started
    return CompressionResult(
        path=path,
        status=result_status,
        reason=detail,
        before_private_bytes=before_private,
        after_allocated_bytes=after_allocated,
        before_sha256=before_sha,
        after_sha256=after_sha,
        elapsed_seconds=elapsed,
    )


def _acquire_execution_lock(log_dir: Path) -> int:
    lock_path = log_dir / "execute.lock"
    descriptor = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(descriptor)
        raise OSError("execute lock is not an owned regular file")
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def _cleanup_orphan_temporaries(scratch_root: Path, log_dir: Path) -> list[str]:
    """Remove only temp files named by a leftover manifest from this tool."""
    removed: list[str] = []
    for manifest in sorted(log_dir.glob("pending-*.jsonl")):
        try:
            manifest_info = manifest.lstat()
            if (
                not stat.S_ISREG(manifest_info.st_mode)
                or manifest_info.st_uid != os.getuid()
                or manifest_info.st_nlink != 1
            ):
                continue
            rows = [json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines()]
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            record = cast(dict[str, object], row)
            raw_temp = record.get("temporary")
            raw_uid = record.get("created_by_uid")
            if not isinstance(raw_temp, str) or raw_uid != os.getuid():
                continue
            temporary = Path(raw_temp)
            safe, error = _path_safety(temporary, scratch_root)
            if error is not None or safe is None:
                continue
            try:
                info = safe.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_nlink != 1
                    or ".msa-stage-compress-" not in safe.name
                ):
                    continue
                opened = inspect_user_open_files([safe], log_dir)
                if opened.error is not None or safe in opened.writers or safe in opened.readers:
                    continue
                safe.unlink()
                removed.append(str(safe))
            except OSError:
                continue
        with suppress(OSError):
            manifest.unlink(missing_ok=True)
    return removed


def _confirm(input_stream: TextIO, output: TextIO) -> bool:
    if not input_stream.isatty() or not output.isatty():
        output.write("取消:--execute 需要互動終端,請輸入小寫 y。\n")
        return False
    output.write("只會替換列出的自有暫存庫;輸入小寫 y 繼續:")
    output.flush()
    return input_stream.readline().rstrip("\r\n") == "y"


def df_snapshot(root: Path) -> tuple[int | None, str]:
    try:
        result = subprocess.run(
            ["df", "-kP", str(root)], capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"df 無法執行:{exc}"
    if result.returncode != 0 or result.stderr.strip():
        return None, result.stderr.strip() or f"df exit={result.returncode}"
    lines = result.stdout.splitlines()
    if len(lines) < 2:
        return None, "df 輸出格式無效"
    columns = lines[-1].split()
    try:
        free_bytes = int(columns[3]) * 1024
    except (IndexError, ValueError):
        return None, "df 可用空間欄位無效"
    return free_bytes, result.stdout.strip()


def _execute_candidates(
    candidates: Sequence[Candidate],
    scratch_root: Path,
    log_dir: Path,
    *,
    output: TextIO,
    private_size: Callable[[Path], int] = private_size_for_path,
) -> tuple[list[CompressionResult], bool]:
    eligible = sorted(
        (item for item in candidates if item.eligible),
        key=lambda item: (item.logical_bytes or 0, os.fspath(item.path).casefold()),
    )
    results: list[CompressionResult] = []
    if not eligible:
        output.write("沒有可執行的檔案。\n")
        return results, False
    lock_descriptor = _acquire_execution_lock(log_dir)
    try:
        removed = _cleanup_orphan_temporaries(scratch_root, log_dir)
        for orphan in removed:
            output.write(f"清除本工具中斷遺留暫存檔:{orphan}\n")
        for candidate in eligible:
            if candidate.logical_bytes is None:
                continue
            available = _free_bytes(candidate.path.parent)
            required = candidate.logical_bytes + GIB
            if available <= required:
                output.write(
                    f"停止:{candidate.path} 可用 {_format_bytes(available)},"
                    f"須大於檔案大小加 1 GiB({_format_bytes(required)})。\n"
                )
                return results, True
            result = compress_one(candidate.path, scratch_root, log_dir, private_size=private_size)
            results.append(result)
            output.write(
                f"{result.status}: {result.path};{result.reason};"
                f"APFS 實際占用 {_format_bytes(result.before_private_bytes)} → "
                f"{_format_bytes(result.after_allocated_bytes)};"
                f"耗時 {result.elapsed_seconds:.2f}s\n"
            )
            _append_jsonl(
                log_dir / "events.jsonl",
                {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "event": "file_result",
                    **result.as_dict(),
                },
            )
    finally:
        fcntl.flock(lock_descriptor, fcntl.LOCK_UN)
        os.close(lock_descriptor)
    return results, False


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    scratch_root: Path | None = None,
    log_dir: Path | None = None,
    private_size: Callable[[Path], int] = private_size_for_path,
) -> int:
    parser = argparse.ArgumentParser(
        description="預覽或安全地對閒置 SQLite 暫存庫啟用 APFS/HFS 透明壓縮",
        epilog=__doc__,
    )
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--from-list", type=Path, help="文字檔,每行一個絕對資料庫路徑")
    parser.add_argument("--exclude", action="append", default=[], help="排除路徑或 glob;可重複")
    parser.add_argument("--execute", action="store_true", help="經互動確認後逐檔處理")
    args = parser.parse_args(argv)
    output = stdout or sys.stdout
    input_stream = stdin or sys.stdin
    default_scratch, default_log = _default_roots()
    root = scratch_root or default_scratch
    logs = log_dir or default_log
    try:
        _ensure_log_dir(root, logs)
        if args.from_list is None:
            paths, scan_errors = discover_paths(root)
        else:
            paths = _read_paths_file(args.from_list)
            scan_errors = []
        df_before, df_before_text = df_snapshot(root)
        candidates = report_candidates(
            paths,
            root,
            logs,
            excluded=args.exclude,
            private_size=private_size,
        )
    except (OSError, ValueError, UnicodeError) as exc:
        output.write(f"ERROR: {exc}\n")
        return 2

    _print_report(candidates, output)
    for error in scan_errors:
        output.write(f"{error}\n")
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
    _append_jsonl(
        logs / "events.jsonl",
        {
            "time_utc": datetime.now(UTC).isoformat(),
            "run_id": run_id,
            "event": "preview",
            "files": [candidate.as_dict() for candidate in candidates],
            "scan_errors": scan_errors,
        },
    )
    if not args.execute:
        output.write("預覽完成;未改動任何資料庫。\n")
        return 0
    if not _confirm(input_stream, output):
        output.write("取消;沒有替換檔案。\n")
        return 2
    results, stopped_for_space = _execute_candidates(
        candidates, root, logs, output=output, private_size=private_size
    )
    df_after, df_after_text = df_snapshot(root)
    output.write(f"df 可用空間:{_format_bytes(df_before)} → {_format_bytes(df_after)}")
    if df_before is not None and df_after is not None:
        output.write(f";差值 {df_after - df_before:+,} B ({(df_after - df_before) / GIB:+.3f} GiB)")
    output.write("\n")
    private_before = sum(result.before_private_bytes or 0 for result in results)
    allocated_after = sum(result.after_allocated_bytes or 0 for result in results)
    output.write(
        f"已處理檔案前後 APFS 實際占用:{_format_bytes(private_before)} → "
        f"{_format_bytes(allocated_after)};結果數 {len(results)}\n"
    )
    _append_jsonl(
        logs / "events.jsonl",
        {
            "time_utc": datetime.now(UTC).isoformat(),
            "run_id": run_id,
            "event": "execution_summary",
            "results": [result.as_dict() for result in results],
            "stopped_for_space": stopped_for_space,
            "df_before_bytes": df_before,
            "df_after_bytes": df_after,
            "df_before": df_before_text,
            "df_after": df_after_text,
            "selected_private_before_bytes": private_before,
            "selected_allocated_after_bytes": allocated_after,
        },
    )
    if stopped_for_space:
        return 3
    return 0 if all(result.status == "COMPRESSED" for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
