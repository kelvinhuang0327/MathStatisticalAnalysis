"""Preview or remove old pre-write APFS clone backups, keeping only the newest.

``msa_merge`` makes an APFS clone of the production database before every write and
records it in ``data/databases/MERGE_CHANGELOG.jsonl``. Clones that stay around keep old
blocks alive, so this tool keeps the newest ``--keep`` clone(s) and lists the rest.

The default run only previews. ``--execute`` needs an interactive terminal and a lowercase
``y``; deleted files cannot be recovered. Recorded candidates must be APFS clones with
matching backup names. Unlisted timed replay backups require an older SQLite change counter,
or the same counter and page count plus an identical full-file SHA-256. They also require no
sidecars or open handles and no active merge lock or lease. Everything else is listed with the
reason it is kept.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol, TextIO, cast

if __package__:
    from .msa_delete import (
        CANONICAL_REPO,
        CONFIRMATION_TIMEOUT_SECONDS,
        NEAR_ZERO_RECLAIM_BYTES,
        _is_interactive,  # pyright: ignore[reportPrivateUsage]
        _read_confirmation,  # pyright: ignore[reportPrivateUsage]
    )
    from .msa_main_freshness import check_main_freshness, check_official_tool_version
    from .msa_scratch_clone_guard import (
        _sqlite_header_version,  # pyright: ignore[reportPrivateUsage]
    )
    from .msa_space_snapshot import private_size_for_path
    from .msa_stale_clones import (
        _parse_lsof_fields as _parse_user_lsof_fields,  # pyright: ignore[reportPrivateUsage]
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.msa_delete import (
        CANONICAL_REPO,
        CONFIRMATION_TIMEOUT_SECONDS,
        NEAR_ZERO_RECLAIM_BYTES,
        _is_interactive,  # pyright: ignore[reportPrivateUsage]
        _read_confirmation,  # pyright: ignore[reportPrivateUsage]
    )
    from tools.msa_main_freshness import check_main_freshness, check_official_tool_version
    from tools.msa_scratch_clone_guard import (
        _sqlite_header_version,  # pyright: ignore[reportPrivateUsage]
    )
    from tools.msa_space_snapshot import private_size_for_path
    from tools.msa_stale_clones import (
        _parse_lsof_fields as _parse_user_lsof_fields,  # pyright: ignore[reportPrivateUsage]
    )

TOOL_NAME = "msa_backup_retention"
LOG_RELATIVE_PATH = Path(".task-data/_scratch/msa_backup_retention_log/backup_retention.jsonl")
CHANGELOG_RELATIVE_PATH = Path("data/databases/MERGE_CHANGELOG.jsonl")
BACKUPS_RELATIVE_PATH = Path("data/databases/backups")
GIB = 1024**3

# Names written by tools/msa_merge.py: "<target>.<UTC time>.<uuid hex>.sqlite3" and
# "<target>.<uuid hex>.pre-explicit-activation.sqlite3".
_TIMED_BACKUP_NAME = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*\.sqlite3\.\d{8}T\d{6}Z\.[0-9a-f]{32}\.sqlite3$"
)
_ACTIVATION_BACKUP_NAME = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*\.[0-9a-f]{32}\.pre-explicit-activation\.sqlite3$"
)
_ORPHAN_NAME = re.compile(r"replay-backfill\.sqlite3\.(\d{8}T\d{6}Z)\.[0-9a-f]{32}\.sqlite3")
_LOCKS = Path("data/databases/locks")

Action = Literal["KEEP", "DELETE", "SKIP"]
_MAX_LSOF_OUTPUT_BYTES = 1_048_576
_MAX_LSOF_COVERAGE_OUTPUT_BYTES = 16 * 1_048_576


class RetentionError(Exception):
    """The backup set cannot be classified safely, so nothing may be deleted."""


@dataclass(frozen=True)
class _FileIdentity:
    device: int
    inode: int
    mode: int
    size: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def from_stat(cls, info: os.stat_result) -> _FileIdentity:
        return cls(
            device=info.st_dev,
            inode=info.st_ino,
            mode=info.st_mode,
            size=info.st_size,
            mtime_ns=info.st_mtime_ns,
            ctime_ns=info.st_ctime_ns,
        )


@dataclass(frozen=True)
class _LsofCoverageEvidence:
    """Independent, exact-scope proof needed before an empty listing is clear."""

    executable: str
    version: str
    target: str
    query_argv: tuple[str, ...]
    return_code: int
    identity: _FileIdentity
    query_output_sha256: str
    coverage_argv: tuple[str, ...]
    coverage_return_code: int
    coverage_stdout: str
    coverage_stderr: str
    coverage_output_sha256: str
    sentinel_directory: str
    sentinel_path: str
    sentinel_pid: int
    output_complete: bool
    all_processes_visible: bool
    target_scope_complete: bool
    permission_errors_absent: bool
    target_opened: bool

    def validates(
        self,
        executable: str,
        version: str,
        target: Path,
        argv: Sequence[str],
        result: subprocess.CompletedProcess[str],
        identity: _FileIdentity,
    ) -> bool:
        query_output = f"{result.stdout}\0{result.stderr}".encode()
        coverage_output = f"{self.coverage_stdout}\0{self.coverage_stderr}".encode()
        target_realpath = str(target)
        matches = _parse_user_lsof_output(
            self.coverage_stdout,
            sentinel_realpath=self.sentinel_path,
            target_realpaths={target_realpath},
        )
        expected_coverage_argv = (
            executable,
            "-nP",
            "-w",
            "-F",
            "pn",
            "-u",
            str(os.getuid()),
        )
        return (
            self.executable == executable
            and self.version == version
            and self.target == target_realpath
            and self.query_argv == tuple(argv)
            and self.return_code == result.returncode
            and result.args == list(argv)
            and self.return_code in {0, 1}
            and self.identity == identity
            and self.query_output_sha256 == hashlib.sha256(query_output).hexdigest()
            and self.coverage_argv == expected_coverage_argv
            and self.coverage_return_code == 0
            and self.coverage_stderr == ""
            and len(coverage_output) <= _MAX_LSOF_COVERAGE_OUTPUT_BYTES
            and self.coverage_output_sha256 == hashlib.sha256(coverage_output).hexdigest()
            and self.sentinel_pid == os.getpid()
            and Path(self.sentinel_path).parent == Path(self.sentinel_directory)
            and Path(self.sentinel_directory).parts[-3:]
            == (".task-data", "_scratch", LOG_RELATIVE_PATH.parent.name)
            and matches is not None
            and matches.sentinel_visible
            and self.target_opened == bool(matches.target_pids[target_realpath])
            and self.output_complete
            and self.all_processes_visible
            and self.target_scope_complete
            and self.permission_errors_absent
        )


LsofCoverageProbe = Callable[
    [str, str, Path, Sequence[str], subprocess.CompletedProcess[str], _FileIdentity],
    _LsofCoverageEvidence | None,
]


class _PerUserLsofMatches(Protocol):
    sentinel_visible: bool
    target_pids: dict[str, set[int]]


@dataclass(frozen=True)
class Runtime:
    """Everything that touches the machine, injectable for tests."""

    root: Path
    private_size: Callable[[Path], int]
    open_check: Callable[[Path], str | None]
    freshness: Callable[[Sequence[str]], int]
    free_bytes: Callable[[Path], int]
    now: Callable[[], datetime]
    lock_check: Callable[[Path], str | None] | None = None
    backups_override: Path | None = None
    changelog_override: Path | None = None
    log_override: Path | None = None

    @property
    def backups_dir(self) -> Path:
        return self.backups_override or self.root / BACKUPS_RELATIVE_PATH

    @property
    def changelog_path(self) -> Path:
        return self.changelog_override or self.root / CHANGELOG_RELATIVE_PATH

    @property
    def log_path(self) -> Path:
        return self.log_override or self.root / LOG_RELATIVE_PATH


@dataclass(frozen=True)
class Row:
    path: Path
    action: Action
    reason: str
    logical_bytes: int | None
    private_bytes: int | None
    created_utc: str | None
    changelog_time_utc: str | None
    mtime_ns: int | None
    inode: int | None
    device: int | None = None
    mode: int | None = None
    ctime_ns: int | None = None
    change_counter: int | None = None
    page_count: int | None = None
    content_sha256: str | None = None
    retained_path: Path | None = None
    retained_sha256: str | None = None

    def as_log(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "action": self.action,
            "reason": self.reason,
            "logical_bytes": self.logical_bytes,
            "private_bytes": self.private_bytes,
            "created_utc": self.created_utc,
            "changelog_time_utc": self.changelog_time_utc,
            "mtime_ns": self.mtime_ns,
            "inode": self.inode,
            "device": self.device,
            "mode": self.mode,
            "ctime_ns": self.ctime_ns,
            "change_counter": self.change_counter,
            "page_count": self.page_count,
            "content_sha256": self.content_sha256,
            "retained_path": str(self.retained_path) if self.retained_path is not None else None,
            "retained_sha256": self.retained_sha256,
        }


@dataclass(frozen=True)
class Plan:
    backups_dir: Path
    keep: int
    changelog_rows: int
    rows: tuple[Row, ...]

    @property
    def kept(self) -> tuple[Row, ...]:
        return tuple(row for row in self.rows if row.action == "KEEP")

    @property
    def deletions(self) -> tuple[Row, ...]:
        return tuple(row for row in self.rows if row.action == "DELETE")

    def signature(
        self,
    ) -> tuple[
        tuple[
            str,
            str,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            int | None,
            str | None,
            str | None,
            str | None,
        ],
        ...,
    ]:
        """Identity of the KEEP/DELETE decisions; unrelated skipped files do not count."""
        return tuple(
            (
                row.action,
                str(row.path),
                row.logical_bytes,
                row.mtime_ns,
                row.inode,
                row.device,
                row.mode,
                row.ctime_ns,
                row.change_counter,
                row.page_count,
                row.content_sha256,
                str(row.retained_path) if row.retained_path is not None else None,
                row.retained_sha256,
            )
            for row in self.rows
            if row.action != "SKIP"
        )

    def reclaim_estimate(self) -> tuple[int, int]:
        """Known private bytes of the deletions and how many sizes were unknown."""
        known = sum(row.private_bytes or 0 for row in self.deletions)
        unknown = sum(1 for row in self.deletions if row.private_bytes is None)
        return known, unknown


@dataclass(frozen=True)
class _ChangelogBackup:
    path: str
    kind: str | None
    time: datetime | None
    time_text: str | None
    line: int


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class _DuplicateKeyError(ValueError):
    pass


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            raise _DuplicateKeyError
        fields[key] = value
    return fields


def _read_changelog(path: Path) -> tuple[list[_ChangelogBackup], int]:
    """Return one entry per backup path (the latest) and the number of changelog rows."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RetentionError(f"無法讀取 MERGE_CHANGELOG.jsonl：{exc}") from exc
    entries: dict[str, _ChangelogBackup] = {}
    row_count = 0
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            value: object = json.loads(line, object_pairs_hook=_unique_fields)
        except _DuplicateKeyError as exc:
            raise RetentionError(
                f"MERGE_CHANGELOG.jsonl 第 {line_number} 行含重複 JSON 欄位；整批停止。"
            ) from exc
        except json.JSONDecodeError as exc:
            raise RetentionError(
                f"MERGE_CHANGELOG.jsonl 第 {line_number} 行不是合法 JSON；"
                "無法判斷哪一份最新，整批停止。"
            ) from exc
        row_count += 1
        if not isinstance(value, dict):
            continue
        record = cast(dict[str, object], value)
        backup = record.get("backup")
        if not isinstance(backup, str) or not backup:
            continue
        kind_value = record.get("backup_kind")
        kind = kind_value if isinstance(kind_value, str) else None
        time_value = record.get("time_utc")
        parsed = _parse_time(time_value)
        if kind in {"apfs_clone", "atomic_exchange"} and parsed is None:
            raise RetentionError(
                f"MERGE_CHANGELOG.jsonl 第 {line_number} 行是 {kind}，但 time_utc 缺少或"
                "無法解析；無法判斷哪一份最新，整批停止。"
            )
        entry = _ChangelogBackup(
            path=backup,
            kind=kind,
            time=parsed,
            time_text=time_value if isinstance(time_value, str) else None,
            line=line_number,
        )
        previous = entries.get(backup)
        if previous is None or _order_key(entry) >= _order_key(previous):
            entries[backup] = entry
    return list(entries.values()), row_count


def _order_key(entry: _ChangelogBackup) -> tuple[datetime, int]:
    return entry.time or datetime.min.replace(tzinfo=UTC), entry.line


def _name_skip_reason(name: str) -> str | None:
    if name.endswith(".gz"):
        return ".gz 壓縮檔，這個工具一律不處理"
    if ".sha256" in name:
        return ".sha256 雜湊檔，這個工具一律不處理"
    if name.startswith("ARCHIVE_INDEX"):
        return "ARCHIVE_INDEX 索引檔，這個工具一律不處理"
    if name.startswith("_quarantine_"):
        return "_quarantine_ 隔離項目，這個工具一律不處理"
    return None


def _name_is_backup_shaped(name: str) -> bool:
    return bool(_TIMED_BACKUP_NAME.fullmatch(name) or _ACTIVATION_BACKUP_NAME.fullmatch(name))


def _created_utc(info: os.stat_result) -> str | None:
    birth = getattr(info, "st_birthtime", None)
    if not isinstance(birth, (int, float)):
        return None
    return datetime.fromtimestamp(birth, UTC).isoformat(timespec="seconds")


def _row(
    path: Path,
    action: Action,
    reason: str,
    runtime: Runtime,
    *,
    info: os.stat_result | None,
    entry: _ChangelogBackup | None = None,
) -> Row:
    private: int | None = None
    logical: int | None = None
    if info is not None and stat.S_ISREG(info.st_mode):
        logical = info.st_size
        try:
            private = runtime.private_size(path)
        except OSError:
            private = None
    return Row(
        path=path,
        action=action,
        reason=reason,
        logical_bytes=logical,
        private_bytes=private,
        created_utc=_created_utc(info) if info is not None else None,
        changelog_time_utc=entry.time_text if entry is not None else None,
        mtime_ns=info.st_mtime_ns if info is not None else None,
        inode=info.st_ino if info is not None else None,
        device=info.st_dev if info is not None else None,
        mode=info.st_mode if info is not None else None,
        ctime_ns=info.st_ctime_ns if info is not None else None,
    )


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def _sha256_file(path: Path) -> str:
    """Hash a file without loading a full backup into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _classify_changelog_entry(entry: _ChangelogBackup, runtime: Runtime) -> tuple[Row, bool]:
    """Return the row and whether it is an eligible candidate (before ranking)."""
    path = Path(entry.path)
    backups_dir = runtime.backups_dir
    if not path.is_absolute() or os.path.normpath(path) != str(path) or path.parent != backups_dir:
        reason = "不直接位於 data/databases/backups/ 底下，不處理"
        return _row(path, "SKIP", reason, runtime, info=None, entry=entry), False
    info = _lstat(path)
    if info is None:
        reason = "changelog 指到但檔案已不存在"
        return _row(path, "SKIP", reason, runtime, info=None, entry=entry), False
    if stat.S_ISLNK(info.st_mode):
        return _row(path, "SKIP", "是符號連結，不處理", runtime, info=info, entry=entry), False
    if not stat.S_ISREG(info.st_mode):
        return _row(path, "SKIP", "不是一般檔案，不處理", runtime, info=info, entry=entry), False
    name_reason = _name_skip_reason(path.name)
    if name_reason is not None:
        return _row(path, "SKIP", name_reason, runtime, info=info, entry=entry), False
    if entry.kind not in {"apfs_clone", "atomic_exchange"}:
        reason = (
            "changelog 標示 full_copy 備份，不處理"
            if entry.kind == "full_copy"
            else f"changelog 的 backup_kind={entry.kind!r}，不是受支援的備份類型，不處理"
        )
        return _row(path, "SKIP", reason, runtime, info=info, entry=entry), False
    if not _name_is_backup_shaped(path.name):
        reason = "檔名不符合 msa_merge 寫入前備份的兩種格式，不處理"
        return _row(path, "SKIP", reason, runtime, info=info, entry=entry), False
    open_reason = runtime.open_check(path)
    if open_reason is not None:
        return _row(path, "SKIP", open_reason, runtime, info=info, entry=entry), False
    return _row(path, "SKIP", "eligible", runtime, info=info, entry=entry), True


def _classify_unlisted(path: Path, runtime: Runtime) -> Row:
    info = _lstat(path)
    name_reason = _name_skip_reason(path.name)
    if name_reason is not None:
        reason = name_reason
    elif info is not None and stat.S_ISLNK(info.st_mode):
        reason = "是符號連結，不處理"
    elif info is not None and stat.S_ISDIR(info.st_mode):
        reason = "是資料夾，不處理"
    else:
        reason = "不在 MERGE_CHANGELOG.jsonl 的備份紀錄裡，不處理"
    return _row(path, "SKIP", reason, runtime, info=info)


def _merge_lock_reason(root: Path) -> str | None:
    locks = root / _LOCKS
    lease = locks / "replay-backfill.sqlite3.lease.json"
    lock = locks / "replay-backfill.sqlite3.writer.lock"
    if locks.is_symlink():
        return "merge 鎖目錄是符號連結，無法確認狀態，不處理"
    if os.path.lexists(lease):
        return "msa_merge lease 存在，不處理"
    try:
        descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"無法檢查 writer.lock（{exc}），不處理"
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return "writer.lock 不是一般檔案，不處理"
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "writer.lock 被持有，不處理"
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    except OSError as exc:
        return f"無法檢查 writer.lock（{exc}），不處理"
    finally:
        os.close(descriptor)
    return "msa_merge lease 存在，不處理" if os.path.lexists(lease) else None


def _orphan_row(
    path: Path,
    runtime: Runtime,
    retained: Sequence[Row],
    formal_evidence: dict[str, tuple[_FileIdentity, str] | None],
) -> Row:
    fallback = _classify_unlisted(path, runtime)
    info = _lstat(path)
    if _name_skip_reason(path.name) is not None or info is None or not stat.S_ISREG(info.st_mode):
        return fallback
    match = _ORPHAN_NAME.fullmatch(path.name)
    if match is None:
        reason = "不在 MERGE_CHANGELOG.jsonl；檔名不符合中斷 merge 備份格式，不處理"
        return _row(path, "SKIP", reason, runtime, info=info)

    def skip(reason: str) -> Row:
        return _row(path, "SKIP", reason + "，不處理", runtime, info=info)

    try:
        stamp = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return skip("備份檔名時間無效")
    if not retained:
        return skip("沒有可比較的 changelog 保留備份")
    try:
        retained_headers: list[tuple[Row, datetime, int, int]] = []
        for row in retained:
            kept_match = _ORPHAN_NAME.fullmatch(row.path.name)
            if kept_match is None:
                return skip("保留備份檔名不是可比較的時間格式")
            kept_stamp = datetime.strptime(kept_match.group(1), "%Y%m%dT%H%M%SZ")
            kept_counter, kept_pages, _ = _sqlite_header_version(row.path)
            retained_headers.append((row, kept_stamp.replace(tzinfo=UTC), kept_counter, kept_pages))
        if stamp >= min(item[1] for item in retained_headers):
            return _identical_formal_orphan_row(path, runtime, retained, info, formal_evidence)
        counter, pages, _ = _sqlite_header_version(path)
    except (OSError, ValueError) as exc:
        return skip(f"無法讀取有效 SQLite 檔頭或保留備份時間（{exc}）")
    minimum_retained_counter = min(item[2] for item in retained_headers)
    if counter > minimum_retained_counter:
        return skip("檔頭變更計數不小於保留備份")
    for suffix in ("-wal", "-journal", "-shm"):
        if os.path.lexists(str(path) + suffix):
            return skip(f"存在 SQLite 旁檔 {suffix}")
    open_reason = runtime.open_check(path)
    if open_reason is not None:
        return skip(open_reason)
    lock_reason = (runtime.lock_check or _merge_lock_reason)(runtime.root)
    if lock_reason is not None:
        return skip(lock_reason)

    content_sha256: str | None = None
    retained_path: Path | None = None
    retained_sha256: str | None = None
    if counter == minimum_retained_counter:
        same_header = [
            row
            for row, _, kept_counter, kept_pages in retained_headers
            if kept_counter == counter and kept_pages == pages
        ]
        if not same_header:
            return skip("檔頭變更計數不小於保留備份且頁數不同")
        candidate_identity = _FileIdentity.from_stat(info)
        try:
            if not _identity_is_unchanged(path, candidate_identity):
                return skip("計算 SHA-256 前檔案身分已改變")
            candidate_sha256 = _sha256_file(path)
            if not _identity_is_unchanged(path, candidate_identity):
                return skip("計算 SHA-256 時檔案身分已改變")
            for kept_row in same_header:
                kept_info = kept_row.path.lstat()
                if not _row_identity_is_unchanged(kept_info, kept_row):
                    return skip("計算 SHA-256 前保留備份身分已改變")
                kept_sha256 = _sha256_file(kept_row.path)
                if not _row_identity_is_unchanged(kept_row.path.lstat(), kept_row):
                    return skip("計算 SHA-256 時保留備份身分已改變")
                if candidate_sha256 == kept_sha256:
                    content_sha256 = candidate_sha256
                    retained_path = kept_row.path
                    retained_sha256 = kept_sha256
                    break
        except OSError as exc:
            return skip(f"無法計算完整 SHA-256（{exc}）")
        if content_sha256 is None:
            return skip("檔頭變更計數和頁數相同，但完整 SHA-256 不同")

    reason = "中斷的 merge 留下的未登記備份"
    if content_sha256 is not None:
        reason = f"內容和保留備份完全相同；SHA-256 {content_sha256}"
    row = _row(path, "DELETE", reason, runtime, info=info)
    return replace(
        row,
        change_counter=counter,
        page_count=pages,
        content_sha256=content_sha256,
        retained_path=retained_path,
        retained_sha256=retained_sha256,
    )


def _last_changelog_after_sha256(path: Path) -> str | None:
    """Return the final non-empty changelog record's after_sha256, if valid."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            value: object = json.loads(line, object_pairs_hook=_unique_fields)
        except (json.JSONDecodeError, _DuplicateKeyError):
            return None
        if not isinstance(value, dict):
            return None
        digest = cast(dict[str, object], value).get("after_sha256")
        return digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None
    return None


def _identical_formal_orphan_row(
    path: Path,
    runtime: Runtime,
    retained: Sequence[Row],
    info: os.stat_result,
    formal_evidence: dict[str, tuple[_FileIdentity, str] | None],
) -> Row:
    """Apply the narrow interrupted-import exception to a recent unlisted backup."""
    def skip(reason: str) -> Row:
        return _row(
            path,
            "SKIP",
            "檔名時間不早於保留備份；" + reason + "，不處理",
            runtime,
            info=info,
        )

    formal = runtime.root / "data" / "databases" / "replay-backfill.sqlite3"
    formal_info = _lstat(formal)
    if formal_info is None or not stat.S_ISREG(formal_info.st_mode):
        return skip("正式庫不存在或不是一般檔案")
    try:
        candidate_counter, candidate_pages, candidate_size = _sqlite_header_version(path)
        formal_counter, formal_pages, formal_size = _sqlite_header_version(formal)
    except (OSError, ValueError) as exc:
        return skip(f"無法讀取正式庫或候選 SQLite 檔頭（{exc}）")
    if (candidate_size, candidate_counter, candidate_pages) != (
        formal_size,
        formal_counter,
        formal_pages,
    ):
        return skip("候選與正式庫大小、檔頭變更計數或頁數不同")

    retained_proof: Row | None = None
    for row in retained:
        retained_info = _lstat(row.path)
        if retained_info is None or not stat.S_ISREG(retained_info.st_mode):
            continue
        try:
            _sqlite_header_version(row.path)
        except (OSError, ValueError):
            continue
        retained_proof = row
        break
    if retained_proof is None:
        return skip("沒有仍存在且檔頭可讀的 changelog 保留備份")
    for suffix in ("-wal", "-journal", "-shm"):
        if os.path.lexists(str(path) + suffix):
            return skip(f"存在 SQLite 旁檔 {suffix}")
    open_reason = runtime.open_check(path)
    if open_reason is not None:
        return skip(open_reason)
    lock_reason = (runtime.lock_check or _merge_lock_reason)(runtime.root)
    if lock_reason is not None:
        return skip(lock_reason)
    try:
        protected = _pending_batch_protected_backups(runtime)
    except RetentionError as exc:
        return skip(f"無法確認未完成批次（{exc}）")
    if protected:
        return skip("存在未完成的匯入批次")

    last_after = _last_changelog_after_sha256(runtime.changelog_path)
    if last_after is None:
        return skip("MERGE_CHANGELOG 最後一筆缺少有效 after_sha256")
    formal_identity = _FileIdentity.from_stat(formal_info)
    candidate_identity = _FileIdentity.from_stat(info)
    try:
        if not _identity_is_unchanged(path, candidate_identity):
            return skip("計算 SHA-256 前正式庫或候選檔案身分已改變")
        formal_key = str(formal)
        if formal_key not in formal_evidence:
            if not _identity_is_unchanged(formal, formal_identity):
                formal_evidence[str(formal)] = None
                return skip("計算 SHA-256 前正式庫或候選檔案身分已改變")
            formal_sha = _sha256_file(formal)
            formal_evidence[formal_key] = (
                (formal_identity, formal_sha)
                if _identity_is_unchanged(formal, formal_identity)
                else None
            )
        cached = formal_evidence[formal_key]
        if cached is None or cached[0] != formal_identity:
            return skip("計算正式庫 SHA-256 時檔案身分已改變")
        formal_sha = cached[1]
        if not _identity_is_unchanged(formal, formal_identity):
            return skip("計算正式庫 SHA-256 後檔案身分已改變")
        if formal_sha != last_after:
            return skip("正式庫 SHA-256 不等於 MERGE_CHANGELOG 最後一筆 after_sha256")
        candidate_sha = _sha256_file(path)
        if not _identity_is_unchanged(path, candidate_identity) or not _identity_is_unchanged(
            formal, formal_identity
        ):
            return skip("計算候選 SHA-256 時正式庫或候選檔案身分已改變")
        if candidate_sha != formal_sha:
            return skip("候選 SHA-256 不等於正式庫 SHA-256")
    except OSError as exc:
        return skip(f"無法計算正式庫或候選完整 SHA-256（{exc}）")

    row = _row(
        path,
        "DELETE",
        f"內容和正式庫完全相同；SHA-256 {formal_sha}",
        runtime,
        info=info,
    )
    return replace(
        row,
        change_counter=candidate_counter,
        page_count=candidate_pages,
        content_sha256=candidate_sha,
        retained_path=retained_proof.path,
        retained_sha256=formal_sha,
    )


def _pending_batch_protected_backups(runtime: Runtime) -> frozenset[Path]:
    """Protect the pre-batch backup while any pending-batch-check marker exists."""
    protected: set[Path] = set()
    candidates: list[Path] = [
        runtime.root
        / ".task-data"
        / "_scratch"
        / "msa-merge-batch-integrity"
        / ".replay-backfill.sqlite3.pending-batch-check.json",
        runtime.backups_dir / ".replay-backfill.sqlite3.pending-batch-check.json",
    ]
    if runtime.backups_override is not None and runtime.backups_dir.is_dir():
        try:
            for entry in sorted(runtime.backups_dir.glob(".*.pending-batch-check.json")):
                if entry not in candidates:
                    candidates.append(entry)
        except OSError:
            pass
    for marker in candidates:
        if not os.path.lexists(marker):
            continue
        if marker.is_symlink() or not marker.is_file():
            raise RetentionError(f"待整批檢查標記檔異常，拒絕刪除備份：{marker}")
        try:
            parsed: object = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RetentionError(f"待整批檢查標記檔無法解析，拒絕刪除備份：{marker}") from exc
        if not isinstance(parsed, dict):
            raise RetentionError(f"待整批檢查標記檔格式錯誤，拒絕刪除備份：{marker}")
        record = cast(dict[str, object], parsed)
        backup_raw = record.get("batch_backup_path")
        if not isinstance(backup_raw, str) or not backup_raw:
            raise RetentionError(f"待整批檢查標記檔缺少整批前備份路徑：{marker}")
        protected.add(Path(backup_raw))
    return frozenset(protected)


def build_plan(
    runtime: Runtime,
    keep: int,
    *,
    protect_paths: frozenset[Path] = frozenset(),
    formal_evidence: dict[str, tuple[_FileIdentity, str] | None] | None = None,
) -> Plan:
    """Classify every file in the backups folder; nothing is changed."""
    if keep < 1:
        raise RetentionError("--keep 必須是 1 以上；這個工具不會把備份全部刪光。")
    backups_dir = runtime.backups_dir
    if backups_dir.is_symlink() or not backups_dir.is_dir():
        raise RetentionError(f"備份資料夾不存在或是符號連結：{backups_dir}")
    effective_protect = protect_paths or _pending_batch_protected_backups(runtime)
    entries, changelog_rows = _read_changelog(runtime.changelog_path)

    rows: list[Row] = []
    eligible: list[tuple[_ChangelogBackup, Row]] = []
    listed: set[str] = set()
    for entry in sorted(entries, key=_order_key):
        listed.add(entry.path)
        row, is_eligible = _classify_changelog_entry(entry, runtime)
        if is_eligible:
            eligible.append((entry, row))
        else:
            rows.append(row)

    newest_first = sorted(eligible, key=lambda pair: _order_key(pair[0]), reverse=True)
    ranked: list[Row] = []
    for rank, (entry, row) in enumerate(newest_first, start=1):
        if rank <= keep:
            action: Action = "KEEP"
            reason = f"保留：changelog 時間排序第 {rank} 新（只留最新 {keep} 份）"
        elif row.path in effective_protect:
            action = "KEEP"
            reason = "保留：整批檢查通過前保留之整批前備份"
        else:
            action = "DELETE"
            reason = f"可刪：changelog 時間排序第 {rank} 新，比保留的最新 {keep} 份舊"
        ranked.append(
            replace(
                row,
                action=action,
                reason=reason,
                changelog_time_utc=entry.time_text,
            )
        )
    ranked.reverse()  # oldest first, so the kept (newest) file is listed last
    retained = [row for row in ranked if row.action == "KEEP"]
    listed_normalized = {
        os.path.normpath(name if os.path.isabs(name) else str(runtime.root / name))
        for name in listed
    }
    orphaned: list[Row] = []
    shared_formal_evidence = formal_evidence if formal_evidence is not None else {}
    for name in sorted(os.listdir(backups_dir)):
        path = backups_dir / name
        if str(path) in listed_normalized:
            continue
        row = _orphan_row(path, runtime, retained, shared_formal_evidence)
        (orphaned if row.action == "DELETE" else rows).append(row)
    skipped = sorted(rows, key=lambda item: str(item.path))
    return Plan(
        backups_dir=backups_dir,
        keep=keep,
        changelog_rows=changelog_rows,
        rows=tuple(ranked + orphaned + skipped),
    )


def _format_bytes(value: int | None, *, missing: str = "未知") -> str:
    if value is None:
        return missing
    if value >= GIB // 100:
        return f"{value / GIB:.2f} GiB"
    if value >= 1024**2:
        return f"{value / 1024**2:.1f} MiB"
    return f"{value} B"


def _write_json_preview(plan: Plan, output: TextIO) -> None:
    known, unknown = plan.reclaim_estimate()
    counts = {"KEEP": 0, "SKIP": 0, "DELETE": 0}
    rows: list[dict[str, object]] = []
    for row in plan.rows:
        counts[row.action] += 1
        rows.append(
            {
                "path": str(row.path),
                "action": row.action,
                "reason": row.reason,
                "logical_bytes": row.logical_bytes,
                "private_bytes": row.private_bytes,
            }
        )
    report = {
        "preview_only": True,
        "rows": rows,
        "counts": counts,
        "estimated_delete_private_bytes_known": known,
        "delete_private_bytes_unknown_count": unknown,
        "physical_reclaimed_bytes": None,
    }
    output.write(json.dumps(report, ensure_ascii=False) + "\n")


def print_plan(plan: Plan, output: TextIO) -> None:
    output.write(f"備份資料夾：{plan.backups_dir}\n")
    output.write(
        f"MERGE_CHANGELOG.jsonl 共 {plan.changelog_rows} 筆；"
        f"只留最新 {plan.keep} 份 apfs_clone／atomic_exchange 備份\n"
    )
    for row in plan.rows:
        if row.change_counter is not None:
            output.write("[中斷 merge 的未登記備份]\n")
        label = {"KEEP": "保留", "DELETE": "可刪", "SKIP": "不處理"}[row.action]
        output.write(f"[{label}] {row.path}\n")
        missing = "—" if row.action == "SKIP" else "未知"
        output.write(
            f"    邏輯大小 {_format_bytes(row.logical_bytes, missing=missing)}；"
            f"APFS 私有大小 {_format_bytes(row.private_bytes, missing=missing)}；"
            f"建立時間 {row.created_utc or '未知'}；"
            f"changelog 時間 {row.changelog_time_utc or '—'}\n"
        )
        output.write(f"    原因：{row.reason}\n")
        if row.change_counter is not None:
            output.write(f"    檔頭變更計數 {row.change_counter}；頁數 {row.page_count}\n")
    known, unknown = plan.reclaim_estimate()
    note = f"（另有 {unknown} 筆私有大小未知，未計入）" if unknown else ""
    output.write(
        f"合計：保留 {len(plan.kept)} 份；可刪 {len(plan.deletions)} 份；"
        f"預估可回收私有大小 {_format_bytes(known)}{note}\n"
        "（私有大小只是估計：幾份 clone 彼此共用的區塊，要全部刪掉才會釋放。）\n"
        "（clone 的建立時間沿用原檔，不是備份時間；排序只看 changelog 時間。）\n"
    )
    if known <= NEAR_ZERO_RECLAIM_BYTES and unknown == 0 and plan.deletions:
        output.write(
            "備份私有大小合計接近 0；複本共用區塊可能要和其他舊複本整組刪除才會釋出，請執行：\n"
            f"cd {CANONICAL_REPO} && {CANONICAL_REPO}/.venv/bin/python -B "
            "tools/msa_clone_group_reclaim.py\n"
        )


def _append_log(path: Path, record: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
        stream.write(line)
        stream.flush()
        os.fsync(stream.fileno())


def _parse_lsof_names(stdout: str) -> tuple[tuple[int, str | None, str], ...] | None:
    """Parse complete ``-F0pcfn`` rows, including lsof's single separator LF."""
    if not stdout:
        return ()
    if "\r" in stdout:
        return None
    normalized = stdout.replace("\0\n", "\0")
    if not normalized.endswith("\0") or "\n" in normalized:
        return None
    fields = normalized[:-1].split("\0")
    rows: list[tuple[int, str | None, str]] = []
    pid: int | None = None
    command: str | None = None
    have_fd = False
    have_name = False
    for field in fields:
        if not field:
            return None
        key, value = field[0], field[1:]
        if key == "p":
            if pid is not None and (not have_fd or not have_name):
                return None
            if not value.isascii() or not value.isdecimal() or int(value) < 1:
                return None
            pid = int(value)
            command = None
            have_fd = False
            have_name = False
        elif key == "c":
            if pid is None or command is not None or have_fd or not value:
                return None
            if any(unicodedata.category(character) == "Cc" for character in value):
                return None
            command = value
        elif key == "f":
            if pid is None or not value or (have_fd and not have_name):
                return None
            have_fd = True
            have_name = False
        elif key == "n":
            if pid is None or not have_fd or have_name or not value or not value.startswith("/"):
                return None
            if any(unicodedata.category(character) == "Cc" for character in value):
                return None
            rows.append((pid, command, value))
            have_name = True
        else:
            return None
    if pid is not None and (not have_fd or not have_name):
        return None
    return tuple(rows)


def _format_lsof_open_reason(records: Sequence[tuple[int, str | None, str]]) -> str:
    processes: dict[int, str | None] = {}
    for pid, command, _name in records:
        if pid not in processes or (processes[pid] is None and command is not None):
            processes[pid] = command
    labels = [
        f"PID {pid}（{command}）" if command is not None else f"PID {pid}"
        for pid, command in sorted(processes.items())
    ]
    return f"lsof 顯示目標檔案仍被開啟：{'、'.join(labels)}；等它結束後重跑，不處理"


# macOS lsof 4.91 prints the entire -v banner on stderr. Match the full reply,
# including the final line, so truncation between fields cannot look successful.
_MACOS_LSOF_VERSION = re.compile(
    "lsof version information:\n"
    r"    revision: (4\.91)\n"
    r"    latest revision: ftp://lsof\.itap\.purdue\.edu/pub/tools/unix/lsof/\n"
    r"    latest FAQ: ftp://lsof\.itap\.purdue\.edu/pub/tools/unix/lsof/FAQ\n"
    r"    latest man page: ftp://lsof\.itap\.purdue\.edu/pub/tools/unix/lsof/lsof_man\n"
    "    configuration info: libproc-based\n"
    "    Anyone can list all files.\n"
    "    /dev warnings are disabled.\n"
    "    Kernel ID check is disabled.\n"
)


def _parse_lsof_version(stdout: str, stderr: str) -> str | None:
    """Recognize a single version stream. The banner says nothing about query coverage."""
    if bool(stdout) == bool(stderr) or len((stdout or stderr).encode("utf-8")) > 4096:
        return None
    if stdout:
        match = re.fullmatch(r"lsof version ([0-9]+(?:\.[0-9]+)+)\n?", stdout)
    else:
        match = _MACOS_LSOF_VERSION.fullmatch(stderr)
    return match.group(1) if match else None


def _parse_user_lsof_output(
    stdout: str, *, sentinel_realpath: str, target_realpaths: set[str]
) -> _PerUserLsofMatches | None:
    """Parse a complete line-oriented per-user lsof listing with the shared parser."""
    if not stdout or not stdout.endswith("\n") or "\r" in stdout or "\x00" in stdout:
        return None
    return _parse_user_lsof_fields(
        stdout,
        sentinel_realpath=sentinel_realpath,
        target_realpaths=target_realpaths,
    )


def make_lsof_coverage_probe(output_dir: Path) -> LsofCoverageProbe:
    """Return a sentinel-backed, single-user lsof visibility probe."""

    def probe(
        executable: str,
        version: str,
        target: Path,
        query_argv: Sequence[str],
        result: subprocess.CompletedProcess[str],
        identity: _FileIdentity,
    ) -> _LsofCoverageEvidence | None:
        sentinel_path: Path | None = None
        sentinel_realpath = ""
        coverage_argv = [
            executable,
            "-nP",
            "-w",
            "-F",
            "pn",
            "-u",
            str(os.getuid()),
        ]
        coverage_result: subprocess.CompletedProcess[str] | None = None
        cleanup_failed = False
        try:
            task_scratch = output_dir.parent.parent
            if (
                output_dir.name != LOG_RELATIVE_PATH.parent.name
                or output_dir.parent.name != "_scratch"
                or task_scratch.name != ".task-data"
            ):
                return None
            for directory in (task_scratch.parent, task_scratch, output_dir.parent, output_dir):
                try:
                    info = directory.lstat()
                except FileNotFoundError:
                    directory.mkdir(mode=0o700)
                    info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    return None
            with tempfile.NamedTemporaryFile(
                mode="w+b",
                prefix=".msa-backup-retention-sentinel-",
                dir=output_dir,
                delete=False,
            ) as sentinel:
                sentinel_path = Path(sentinel.name)
                sentinel_realpath = str(sentinel_path.resolve(strict=True))
                coverage_result = subprocess.run(
                    coverage_argv,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return None
        finally:
            if sentinel_path is not None:
                try:
                    sentinel_path.unlink(missing_ok=True)
                except OSError:
                    cleanup_failed = True

        if cleanup_failed or sentinel_path is None:
            return None
        if coverage_result.args != coverage_argv or coverage_result.returncode != 0:
            return None
        if coverage_result.stderr:
            return None
        coverage_bytes = len(f"{coverage_result.stdout}\0{coverage_result.stderr}".encode())
        if coverage_bytes > _MAX_LSOF_COVERAGE_OUTPUT_BYTES:
            return None
        matches = _parse_user_lsof_output(
            coverage_result.stdout,
            sentinel_realpath=sentinel_realpath,
            target_realpaths={str(target)},
        )
        if matches is None or not matches.sentinel_visible:
            return None
        query_output = f"{result.stdout}\0{result.stderr}".encode()
        coverage_output = f"{coverage_result.stdout}\0{coverage_result.stderr}".encode()
        return _LsofCoverageEvidence(
            executable=executable,
            version=version,
            target=str(target),
            query_argv=tuple(query_argv),
            return_code=result.returncode,
            identity=identity,
            query_output_sha256=hashlib.sha256(query_output).hexdigest(),
            coverage_argv=tuple(coverage_argv),
            coverage_return_code=coverage_result.returncode,
            coverage_stdout=coverage_result.stdout,
            coverage_stderr=coverage_result.stderr,
            coverage_output_sha256=hashlib.sha256(coverage_output).hexdigest(),
            sentinel_directory=str(output_dir.resolve(strict=True)),
            sentinel_path=sentinel_realpath,
            sentinel_pid=os.getpid(),
            output_complete=True,
            all_processes_visible=True,
            target_scope_complete=True,
            permission_errors_absent=True,
            target_opened=bool(matches.target_pids[str(target)]),
        )

    return probe


def _identity_is_unchanged(path: Path, identity: _FileIdentity) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and _FileIdentity.from_stat(info) == identity


def _row_identity_is_unchanged(info: os.stat_result, row: Row) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and row.device == info.st_dev
        and row.inode == info.st_ino
        and row.mode == info.st_mode
        and row.logical_bytes == info.st_size
        and row.mtime_ns == info.st_mtime_ns
        and row.ctime_ns == info.st_ctime_ns
    )


def _readonly_sqlite_open_reason(row: Row) -> str | None:
    """Confirm a retained backup still has its previewed identity and opens read-only."""
    try:
        if not _row_identity_is_unchanged(row.path.lstat(), row):
            return "保留備份不存在或身分已改變"
    except OSError:
        return "保留備份不存在或身分已改變"

    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(f"{row.path.as_uri()}?mode=ro", uri=True, timeout=1.0)
        connection.execute("PRAGMA schema_version").fetchone()
    except (OSError, sqlite3.Error, ValueError) as exc:
        return f"保留備份無法唯讀開啟（{exc}）"
    finally:
        if connection is not None:
            connection.close()

    try:
        if not _row_identity_is_unchanged(row.path.lstat(), row):
            return "唯讀開啟期間保留備份身分已改變"
    except OSError:
        return "唯讀開啟後保留備份已不存在"
    return None


def _retained_readonly_reason(plan: Plan, deletion: Row) -> str | None:
    if deletion.retained_path is None:
        return None
    retained = next((row for row in plan.kept if row.path == deletion.retained_path), None)
    if retained is None:
        return "找不到對應的保留備份"
    return _readonly_sqlite_open_reason(retained)


def _lsof_open_reason(path: Path, *, coverage_probe: LsofCoverageProbe | None = None) -> str | None:
    """Return None only for a positively covered no-open observation.

    The normal CLI has no independent process-coverage attestation, so an empty lsof
    result remains UNKNOWN and is skipped. Positive, identity-matched observations are
    sufficient to prove occupancy and are kept even if other coverage is incomplete.
    """
    try:
        initial_info = path.lstat()
        if not stat.S_ISREG(initial_info.st_mode):
            return "目標不是一般檔案，無法核實占用狀態，不處理"
        identity = _FileIdentity.from_stat(initial_info)
        target = path.resolve(strict=True)
        target_stat = target.stat()
        if _FileIdentity.from_stat(target_stat) != identity:
            return "目標路徑解析期間檔案身分改變，無法核實，不處理"
    except OSError as exc:
        return f"無法核實目標檔案身分（{exc}），不處理"

    lsof = shutil.which("lsof")
    if lsof is None:
        return "找不到 lsof，無法確認檔案沒有被開啟，不處理"
    version_argv = [lsof, "-v"]
    try:
        version_result = subprocess.run(
            version_argv,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        version = _parse_lsof_version(version_result.stdout, version_result.stderr)
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        return f"lsof 版本無法核實（{type(exc).__name__}），不處理"
    if version_result.returncode != 0 or version is None or version_result.args != version_argv:
        return "lsof 工具版本或版本輸出不完整，無法核實占用狀態，不處理"

    argv = [lsof, "-nP", "-F0pcfn", "--", str(target)]
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"lsof 無法執行完整查詢（{type(exc).__name__}），不處理"
    if result.args != argv:
        return "lsof 查詢命令與預期不符，無法核實，不處理"
    if result.stderr.strip():
        return "lsof stderr 有警告或錯誤，結果不完整，不處理"
    if len(result.stdout.encode("utf-8", errors="replace")) > _MAX_LSOF_OUTPUT_BYTES:
        return "lsof 輸出超過安全上限，完整性 UNKNOWN，不處理"
    names = _parse_lsof_names(result.stdout)
    if names is None:
        return "lsof 輸出格式無效或遭截斷，完整性 UNKNOWN，不處理"

    if names:
        for _pid, _command, raw_name in names:
            try:
                alias_info = Path(raw_name).stat()
            except OSError:
                return "lsof 列出無法核對身分的路徑，完整性 UNKNOWN，不處理"
            if _FileIdentity.from_stat(alias_info) != identity:
                return "lsof 列出的檔案身分與目標不同，無法核實，不處理"
        if not _identity_is_unchanged(path, identity):
            return "目標在 lsof 查詢期間被替換或變更，不處理"
        return _format_lsof_open_reason(names)

    if result.returncode not in {0, 1}:
        return f"lsof 結束碼 {result.returncode}，無法確認檔案沒有被開啟，不處理"
    if not _identity_is_unchanged(path, identity):
        return "目標在 lsof 查詢期間被替換或變更，不處理"
    if coverage_probe is None:
        return "lsof 沒有列出占用，但缺少完整程序可見性證據，狀態 UNKNOWN，不處理"
    try:
        evidence = coverage_probe(lsof, version, target, argv, result, identity)
    except Exception:
        return "lsof 完整涵蓋探測失敗，狀態 UNKNOWN，不處理"
    if evidence is None or not evidence.validates(lsof, version, target, argv, result, identity):
        return "lsof 無占用結果缺少有效的完整涵蓋證據，狀態 UNKNOWN，不處理"
    if not _identity_is_unchanged(path, identity):
        return "目標在 lsof 查詢期間被替換或變更，不處理"
    if evidence.target_opened:
        return "lsof 顯示目標檔案仍被開啟，不處理"
    return None


def default_runtime() -> Runtime:
    """The real machine; the root is the main checkout that owns data/."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from lottolab.infrastructure.persistence.project_database_paths import (
        canonical_project_root,
    )

    root = canonical_project_root()
    coverage_probe = make_lsof_coverage_probe(root / LOG_RELATIVE_PATH.parent)
    return Runtime(
        root=root,
        private_size=private_size_for_path,
        open_check=lambda path: _lsof_open_reason(path, coverage_probe=coverage_probe),
        freshness=lambda args: check_main_freshness(TOOL_NAME, args, repo_path=root),
        free_bytes=lambda path: shutil.disk_usage(path).free,
        now=lambda: datetime.now(UTC),
    )


def _timestamp(runtime: Runtime) -> str:
    return runtime.now().astimezone(UTC).isoformat(timespec="seconds")


def _log_result(
    runtime: Runtime, event: str, plan: Plan | None, detail: str, **extra: object
) -> None:
    record: dict[str, object] = {
        "time_utc": _timestamp(runtime),
        "tool": TOOL_NAME,
        "event": event,
        "detail": detail,
        "keep": plan.keep if plan is not None else None,
    }
    record.update(extra)
    _append_log(runtime.log_path, record)


def _execute(
    args: Sequence[str],
    runtime: Runtime,
    keep: int,
    input_stream: TextIO,
    output: TextIO,
    *,
    approval: Callable[[Plan], bool] | None = None,
    protect_paths: frozenset[Path] = frozenset(),
) -> int:
    if approval is None and not _is_interactive(input_stream):
        output.write("--execute 拒絕：stdin 不是互動終端，無法確認。\n")
        return 1
    formal_evidence: dict[str, tuple[_FileIdentity, str] | None] = {}
    plan = build_plan(runtime, keep, protect_paths=protect_paths, formal_evidence=formal_evidence)
    print_plan(plan, output)
    if approval is not None and not approval(plan):
        output.write("佇列核准的備份清單已改變；沒有刪除任何檔案。\n")
        _log_result(runtime, "APPROVED_PLAN_REJECTED", plan, "no file deleted")
        return 1
    if not plan.deletions:
        output.write("沒有可刪的備份；沒有變更任何檔案。\n")
        return 0

    if approval is None:
        output.write("刪除後無法復原。\n請輸入小寫 y 確認執行：")
        output.flush()
        confirmation = _read_confirmation(input_stream)
        if confirmation is None:
            output.write(
                f"\n確認逾時（{CONFIRMATION_TIMEOUT_SECONDS} 秒未回應）；"
                "沒有刪除任何檔案。\n"
            )
            _log_result(runtime, "CONFIRMATION_TIMED_OUT", plan, "no file deleted")
            return 1
        if confirmation.strip() != "y":
            output.write("未輸入小寫 y；沒有刪除任何檔案。\n")
            _log_result(runtime, "CONFIRMATION_DECLINED", plan, "no file deleted")
            return 1

    # The preview may have sat on screen for a while: re-check freshness and rebuild the list.
    freshness_status = runtime.freshness(args)
    if freshness_status != 0:
        output.write("重新 freshness 檢查未通過；沒有刪除任何檔案。\n")
        _log_result(runtime, "FRESHNESS_FAILED", plan, "no file deleted")
        return freshness_status
    current = build_plan(
        runtime, keep, protect_paths=protect_paths, formal_evidence=formal_evidence
    )
    if current.signature() != plan.signature():
        output.write(
            "候選清單與預覽不同（備份或 changelog 有變動）；整批取消，沒有刪除任何檔案。\n"
        )
        _log_result(runtime, "PLAN_CHANGED", plan, "no file deleted")
        return 1

    for row in current.deletions:
        retained_reason = _retained_readonly_reason(current, row)
        if retained_reason is not None:
            output.write(
                f"保留備份狀態不安全（{row.retained_path}：{retained_reason}）；"
                "整批取消，沒有刪除任何檔案。\n"
            )
            _log_result(runtime, "PLAN_CHANGED", plan, "no file deleted")
            return 1

    free_before = runtime.free_bytes(runtime.backups_dir)
    _log_result(
        runtime,
        "EXECUTE_STARTED",
        current,
        "deleting",
        planned_deletions=[row.as_log() for row in current.deletions],
        kept=[row.as_log() for row in current.kept],
        free_bytes_before=free_before,
    )
    deleted: list[str] = []
    failure: str | None = None
    for row in current.deletions:
        try:
            info = row.path.lstat()
            if not _row_identity_is_unchanged(info, row):
                raise OSError("檔案在刪除前已改變")
            open_reason = runtime.open_check(row.path)
            if open_reason is not None:
                raise OSError(f"刪除前占用狀態不安全：{open_reason}")
            info = row.path.lstat()
            if not _row_identity_is_unchanged(info, row):
                raise OSError("占用檢查期間檔案身分或內容狀態改變")
            retained_reason = _retained_readonly_reason(current, row)
            if retained_reason is not None:
                raise OSError(f"刪除前保留備份狀態不安全：{retained_reason}")
            os.unlink(row.path)
        except OSError as exc:
            failure = f"{row.path}: {exc}"
            _log_result(runtime, "FILE_FAILED", current, failure, path=str(row.path))
            break
        deleted.append(str(row.path))
        _log_result(runtime, "FILE_DELETED", current, "unlinked", **row.as_log())
        output.write(f"已刪除 {row.path}\n")
        retained_reason = _retained_readonly_reason(current, row)
        if retained_reason is not None:
            failure = f"{row.retained_path}: 刪除後保留備份狀態不安全：{retained_reason}"
            _log_result(runtime, "FILE_FAILED", current, failure, path=str(row.retained_path))
            break

    free_after = runtime.free_bytes(runtime.backups_dir)
    try:
        _log_result(
            runtime,
            "EXECUTE_FINISHED",
            current,
            "failed" if failure else "ok",
            deleted=deleted,
            failure=failure,
            free_bytes_before=free_before,
            free_bytes_after=free_after,
        )
    except OSError as exc:
        output.write(f"警告：檔案已刪除，但最後一筆紀錄寫入失敗：{exc}\n")
    output.write(
        f"執行前可用空間 {_format_bytes(free_before)}；執行後 {_format_bytes(free_after)}\n"
        f"紀錄：{runtime.log_path}\n"
    )
    if failure is not None:
        output.write(f"刪除中斷：{failure}\n")
        return 1
    output.write(f"完成：刪除 {len(deleted)} 份。\n")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    runtime: Runtime | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    approval: Callable[[Plan], bool] | None = None,
    protect_paths: frozenset[Path] = frozenset(),
) -> int:
    action_args = list(sys.argv[1:] if argv is None else argv)
    output = stdout or sys.stdout
    input_stream = stdin or sys.stdin
    version_status = check_official_tool_version(
        TOOL_NAME, action_args, tool_path=Path(__file__), stdout=output, stderr=output
    )
    if version_status:
        return version_status
    parser = argparse.ArgumentParser(description="預覽或刪除舊的 msa_merge 寫入前 APFS clone 備份")
    parser.add_argument("--keep", type=int, default=1, help="保留最新幾份（預設 1，最少 1）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true", help="以 JSON 預覽精確位元組")
    mode.add_argument(
        "--execute",
        action="store_true",
        help="互動確認後才刪除；必須輸入小寫 y；刪除後無法復原",
    )
    parsed = parser.parse_args(action_args)
    try:
        active = runtime or default_runtime()
        if parsed.json:
            diagnostics = io.StringIO()
            with redirect_stdout(diagnostics), redirect_stderr(diagnostics):
                freshness_status = active.freshness(action_args)
            if diagnostics.tell():
                sys.stderr.write(diagnostics.getvalue())
                return freshness_status or 1
        else:
            freshness_status = active.freshness(action_args)
        if freshness_status != 0:
            return freshness_status
        if parsed.execute:
            return _execute(
                action_args,
                active,
                parsed.keep,
                input_stream,
                output,
                approval=approval,
                protect_paths=protect_paths,
            )
        plan = build_plan(active, parsed.keep, protect_paths=protect_paths)
    except (RetentionError, OSError, ValueError) as exc:
        errors = sys.stderr if parsed.json else output
        errors.write(f"{TOOL_NAME}: {exc}\n")
        return 1
    if parsed.json:
        _write_json_preview(plan, output)
        return 0
    output.write("只預覽，沒有刪除任何東西。\n")
    print_plan(plan, output)
    output.write("要刪除請加 --execute，由 Owner 在終端機輸入 y 確認。\n")
    return 0


def execute_approved_cleanup(
    approval: Callable[[Plan], bool],
    *,
    runtime: Runtime | None = None,
    stdout: TextIO | None = None,
    protect_paths: frozenset[Path] = frozenset(),
) -> int:
    """Execute the official retention workflow after a caller's bound approval."""
    return main(
        ["--execute"],
        runtime=runtime,
        stdout=stdout,
        approval=approval,
        protect_paths=protect_paths,
    )


if __name__ == "__main__":
    raise SystemExit(main())
