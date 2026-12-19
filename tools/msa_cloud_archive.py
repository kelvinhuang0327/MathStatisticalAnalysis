#!/usr/bin/env python3
# ruff: noqa: RUF001
"""Classify and stream-archive old task-data directories.

This tool never deletes local files.  ``delete-list`` only writes path lists for
``tools/msa_delete.py --from-list``; execution remains an Owner action.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import plistlib
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

if __package__:
    from .msa_space_snapshot import scan_root
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.msa_space_snapshot import scan_root


MAIN_CHECKOUT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
DEFAULT_OUTPUT = MAIN_CHECKOUT / ".task-data/_scratch/ar1r-taskdata-cloud-archive-20261215"
DEFAULT_ARCHIVE_PARENT = "msa-gdrive:"
DEFAULT_DRIVE_ROOT_ID = "1vMly7Qh_H9lVcqsWlWnxl0ZW0e--JC_i"
_archive_parent = DEFAULT_ARCHIVE_PARENT
_drive_root_folder_id: str | None = DEFAULT_DRIVE_ROOT_ID
DEFAULT_BATCH_NAME = "MSATASKDATA-20261215 MathStatisticalAnalysis old task-data archive"
MIB = 1024**2
GIB = 1024**3
MIN_FREE_BYTES = int(1.5 * GIB)
MAX_BATCH_BYTES = 5 * GIB
ARCHIVEABLE_CATEGORIES = frozenset({"UNIQUE", "REGENERABLE", "REFERENCED_BY_IGNORED_SOURCE"})
RCLONE_TPS_LIMIT = "1"
RCLONE_DRIVE_CHUNK_SIZE = "64M"
OLD_TASKDATA_CUTOFF = dt.date(2026, 12, 9)
REFERENCE_WINDOW_NS = 7 * 24 * 60 * 60 * 1_000_000_000
_DATE_DIR_RE = re.compile(r"^\d{8}$")
_SHA40_RE = re.compile(r"(?i)\b[0-9a-f]{40}\b")
_CACHE_DIRS = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".venv",
        "venv",
        "node_modules",
    }
)
_GENERATED_SUFFIXES = (".pyc", ".pyo")


class ArchiveError(RuntimeError):
    """An archive operation could not be completed safely."""


@dataclass(slots=True)
class Progress:
    output_dir: Path
    interval_seconds: float = 600.0
    space_provider: Callable[[], int] = field(default_factory=lambda: available_bytes)
    uploaded_bytes: int = 0
    last_write: float = field(default_factory=time.monotonic)

    def update(
        self,
        message: str,
        *,
        sent_bytes: int | None = None,
        force: bool = False,
    ) -> None:
        now = time.monotonic()
        if not force and now - self.last_write < self.interval_seconds:
            return
        self.last_write = now
        timestamp = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        uploaded = self.uploaded_bytes if sent_bytes is None else sent_bytes
        free_bytes = self.space_provider()
        line = f"{timestamp} {message} uploaded_bytes={uploaded} free_bytes={free_bytes}\n"
        with (self.output_dir / "progress.log").open("a", encoding="utf-8") as stream:
            stream.write(line)
        print(line, end="", flush=True)


@dataclass(frozen=True, slots=True)
class TreeStats:
    file_count: int
    member_count: int
    latest_mtime_ns: int
    cache_only: bool
    signature: str
    rebuild_kinds: tuple[str, ...]


def _json_safe(value: Any) -> Any:
    """Round-trip JSON before comparison or persistence, as required by MSA."""
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_value = _json_safe(value)
    path.write_text(
        json.dumps(safe_value, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ArchiveError(f"JSON 根節點不是物件：{path}")
    return cast(dict[str, Any], value)


def _run(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: int = 300,
    check: bool = False,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    try:
        result = subprocess.run(
            list(argv),
            cwd=cwd,
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ArchiveError(f"指令失敗：{shlex.join(argv)}：{exc}") from exc
    if check and result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise ArchiveError(f"指令回傳 {result.returncode}：{shlex.join(argv)}；{stderr}")
    return result


def _rclone_flags(*, upload: bool = False) -> list[str]:
    flags = ["--tpslimit", RCLONE_TPS_LIMIT]
    if _drive_root_folder_id is not None:
        flags.extend(["--drive-root-folder-id", _drive_root_folder_id])
    if upload:
        flags.extend(["--drive-chunk-size", RCLONE_DRIVE_CHUNK_SIZE])
    return flags


def _configure_remote_from_index(index: Mapping[str, Any]) -> None:
    global _archive_parent, _drive_root_folder_id

    archive_parent = index.get("archive_parent", DEFAULT_ARCHIVE_PARENT)
    drive_root_folder_id = index.get("drive_root_folder_id", DEFAULT_DRIVE_ROOT_ID)
    if not isinstance(archive_parent, str) or not archive_parent.startswith("msa-gdrive:"):
        raise ArchiveError(f"archive_parent 必須是 msa-gdrive: 路徑：{archive_parent}")
    if drive_root_folder_id is not None and (
        not isinstance(drive_root_folder_id, str) or not drive_root_folder_id
    ):
        raise ArchiveError(f"drive_root_folder_id 格式錯誤：{drive_root_folder_id}")
    _archive_parent = archive_parent
    _drive_root_folder_id = drive_root_folder_id


def available_bytes() -> int:
    """Read free space for the APFS data volume."""
    result = _run(["df", "-k", "/System/Volumes/Data"], timeout=30, check=True)
    lines = result.stdout.decode("utf-8", errors="replace").splitlines()
    if len(lines) < 2:
        raise ArchiveError("df 沒有回傳資料磁碟用量")
    header = lines[0].split()
    row = lines[-1].split()
    try:
        return int(row[header.index("Available")]) * 1024
    except (ValueError, IndexError) as exc:
        raise ArchiveError("無法解析 df 可用空間") from exc


def check_space() -> int:
    free = available_bytes()
    if free < MIN_FREE_BYTES:
        raise ArchiveError(
            f"BLOCKED_LOW_SPACE：可用空間 {free} bytes 低於 1.5 GiB；已暫停掃描／上傳"
        )
    return free


def walk_tree(
    path: Path,
    *,
    space_check: Callable[[], int] | None = check_space,
    progress: Progress | None = None,
) -> TreeStats:
    """Inspect a directory without following symlinks."""
    root_info = path.lstat()
    if not path.is_dir() or path.is_symlink():
        raise ArchiveError(f"分類目標不是實體目錄：{path}")
    latest_mtime = root_info.st_mtime_ns
    file_count = 0
    member_count = 1  # The directory itself is the first tar member.
    signature = hashlib.sha256()
    signature.update(
        f".{os.sep}{root_info.st_dev}:{root_info.st_ino}:{root_info.st_mode}:"
        f"{root_info.st_size}:{root_info.st_mtime_ns}:{root_info.st_ctime_ns}\0".encode()
    )
    root_cache = path.name in _CACHE_DIRS or _is_pytest_temp(path.name)
    cache_only = True
    rebuildable_content = root_cache
    rebuild_kinds: set[str] = set()
    if root_cache:
        rebuild_kinds.add(_rebuild_kind(path.name))
    stack: list[tuple[Path, bool]] = [(path, root_cache)]
    visited = 0
    while stack:
        directory, inherited_cache = stack.pop()
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as exc:
            raise ArchiveError(f"無法讀取目錄：{directory}：{exc}") from exc
        for entry in entries:
            visited += 1
            if space_check is not None and visited % 20_000 == 0:
                space_check()
                if progress is not None:
                    progress.update(f"CLASSIFY_TREE_SCANNING path={path}")
            if "\n" in entry.name or "\r" in entry.name:
                raise ArchiveError(f"tar 清單無法安全核對含換行字元的名稱：{entry.path}")
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise ArchiveError(f"無法讀取項目中繼資料：{entry.path}：{exc}") from exc
            child = Path(entry.path)
            latest_mtime = max(latest_mtime, info.st_mtime_ns)
            member_count += 1
            relative = child.relative_to(path).as_posix()
            signature.update(
                f"{relative}\0{info.st_dev}:{info.st_ino}:{info.st_mode}:"
                f"{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}\0".encode(
                    "utf-8", errors="surrogateescape"
                )
            )
            if entry.is_dir(follow_symlinks=False):
                child_cache = inherited_cache or entry.name in _CACHE_DIRS
                if entry.name in _CACHE_DIRS or _is_pytest_temp(entry.name):
                    rebuildable_content = True
                    rebuild_kinds.add(_rebuild_kind(entry.name))
                stack.append((child, child_cache))
                continue
            file_count += 1
            if inherited_cache or _generated_file(entry.name):
                rebuildable_content = True
                if _generated_file(entry.name):
                    rebuild_kinds.add(_rebuild_kind(entry.name))
            else:
                cache_only = False
    cache_only = cache_only and rebuildable_content
    return TreeStats(
        file_count,
        member_count,
        latest_mtime,
        cache_only,
        signature.hexdigest(),
        tuple(sorted(rebuild_kinds)),
    )


def _is_pytest_temp(name: str) -> bool:
    return name.startswith("pytest-") or bool(re.fullmatch(r"msa-pytest\.[A-Za-z0-9]{6}", name))


def _generated_file(name: str) -> bool:
    return (
        name.endswith(_GENERATED_SUFFIXES) or name == ".coverage" or name.startswith(".coverage.")
    )


def _rebuild_kind(name: str) -> str:
    folded = name.casefold()
    if folded in {".pytest_cache"} or _is_pytest_temp(name):
        return "pytest-cache"
    if folded in {"__pycache__", ".pyc", ".pyo"} or name.endswith(_GENERATED_SUFFIXES):
        return "python-bytecode"
    if folded in {".venv", "venv"}:
        return "python-virtualenv"
    if folded == "node_modules":
        return "node-modules"
    if folded == ".ruff_cache":
        return "ruff-cache"
    if folded == ".mypy_cache":
        return "mypy-cache"
    if folded == ".coverage" or folded.startswith(".coverage."):
        return "coverage-data"
    return "generated-cache"


def rebuild_method_for_record(stats: TreeStats, snapshot_commit: str | None) -> str:
    if snapshot_commit is not None:
        return f"recreate exact source snapshot from Git commit {snapshot_commit}"
    instructions = {
        "pytest-cache": "rerun the associated pytest command to regenerate pytest cache files",
        "python-bytecode": "import or compile the preserved Python sources to regenerate bytecode",
        "python-virtualenv": (
            "recreate the environment from the repository's pinned dependency files"
        ),
        "node-modules": "run npm ci from the preserved package lockfile",
        "ruff-cache": "run Ruff with its cache enabled to regenerate cache entries",
        "mypy-cache": "rerun mypy for the same source tree to regenerate cache entries",
        "coverage-data": "rerun the associated tests with coverage enabled",
        "generated-cache": "rerun the generating test or tool for this cache",
    }
    methods = [instructions[kind] for kind in stats.rebuild_kinds]
    if not methods:
        raise ArchiveError("REGENERABLE 項目沒有可說明的重建方式")
    return "; ".join(methods)


class ReferenceMatcher:
    """A small Aho-Corasick matcher for candidate directory path strings."""

    def __init__(self, patterns: Mapping[str, set[str]]) -> None:
        self.transitions: list[dict[str, int]] = [{}]
        self.failures: list[int] = [0]
        self.outputs: list[list[tuple[str, int]]] = [[]]
        self.pattern_lengths: dict[str, int] = {}
        for pattern, targets in patterns.items():
            if not pattern:
                continue
            self.pattern_lengths[pattern] = len(pattern)
            state = 0
            for char in pattern:
                next_state = self.transitions[state].get(char)
                if next_state is None:
                    next_state = len(self.transitions)
                    self.transitions[state][char] = next_state
                    self.transitions.append({})
                    self.failures.append(0)
                    self.outputs.append([])
                state = next_state
            self.outputs[state].append((pattern, len(targets)))
        self.pattern_targets = {pattern: set(targets) for pattern, targets in patterns.items()}
        self.max_pattern_length = max(self.pattern_lengths.values(), default=1)
        queue: deque[int] = deque()
        for state in self.transitions[0].values():
            queue.append(state)
        while queue:
            state = queue.popleft()
            for char, next_state in self.transitions[state].items():
                queue.append(next_state)
                failure = self.failures[state]
                while failure and char not in self.transitions[failure]:
                    failure = self.failures[failure]
                self.failures[next_state] = self.transitions[failure].get(char, 0)
                self.outputs[next_state].extend(self.outputs[self.failures[next_state]])

    @staticmethod
    def _path_boundary(char: str) -> bool:
        return char.isalnum() or char in "_.-"

    def search(self, text: str) -> set[str]:
        found: set[str] = set()
        state = 0
        for index, char in enumerate(text):
            while state and char not in self.transitions[state]:
                state = self.failures[state]
            state = self.transitions[state].get(char, 0)
            for pattern, _target_count in self.outputs[state]:
                start = index - self.pattern_lengths[pattern] + 1
                previous = text[start - 1] if start > 0 else ""
                following = text[index + 1] if index + 1 < len(text) else ""
                if previous and self._path_boundary(previous):
                    continue
                if following and self._path_boundary(following):
                    continue
                found.update(self.pattern_targets[pattern])
        return found


def candidate_patterns(records: Sequence[Mapping[str, Any]]) -> dict[str, set[str]]:
    patterns: dict[str, set[str]] = {}
    for record in records:
        target = str(record["path"])
        variants = {target, target.rstrip("/") + "/"}
        if " " in target:
            variants.add(target.replace(" ", "\\ "))
        if target.startswith(str(MAIN_CHECKOUT) + os.sep):
            variants.add(Path(target).relative_to(MAIN_CHECKOUT).as_posix())
        for variant in variants:
            patterns.setdefault(variant, set()).add(target)
    return patterns


def _iter_files(root: Path) -> Iterator[Path]:
    if not root.exists():
        return
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name, reverse=True)
        except OSError as exc:
            raise ArchiveError(f"無法掃描參照來源：{current}：{exc}") from exc
        for entry in entries:
            path = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                stack.append(path)
            elif entry.is_file(follow_symlinks=False):
                yield path


def _scan_reference_file(path: Path, matcher: ReferenceMatcher) -> set[str]:
    try:
        with path.open("rb") as stream:
            prefix = stream.read(4096)
            if b"\x00" in prefix:
                return set()
            found: set[str] = set()
            tail = ""
            block = prefix
            overlap = matcher.max_pattern_length - 1
            while block:
                text = tail + block.decode("utf-8", errors="ignore")
                found.update(matcher.search(text))
                tail = text[-overlap:] if overlap else ""
                block = stream.read(1024 * 1024)
    except OSError as exc:
        raise ArchiveError(f"無法讀取參照來源：{path}：{exc}") from exc
    return found


def _collect_plist_strings(value: Any) -> str:
    values: list[str] = []
    if isinstance(value, str):
        values.append(value)
    elif isinstance(value, Mapping):
        mapping_value = cast(Mapping[Any, Any], value)
        for item in mapping_value.values():
            values.append(_collect_plist_strings(item))
    elif isinstance(value, list):
        list_value = cast(list[Any], value)
        for item in list_value:
            values.append(_collect_plist_strings(item))
    return "\n".join(values)


def collect_reference_matches(
    records: Sequence[Mapping[str, Any]],
    *,
    repo: Path,
    launch_agents_dir: Path | None,
    replay_db: Path | None,
    excluded_scratch_roots: Sequence[Path] = (),
    now_ns: int | None = None,
) -> dict[str, list[str]]:
    """Search only the reference sources named by the task prompt."""
    matcher = ReferenceMatcher(candidate_patterns(records))
    matched: dict[str, set[str]] = {str(item["path"]): set() for item in records}

    source_roots = [repo / name for name in ("src", "tools", "config", "scripts", ".github")]
    for root in source_roots:
        if not root.exists():
            continue
        if not root.is_dir():
            raise ArchiveError(f"引用來源路徑不是目錄：{root}")
        for path in _iter_files(root):
            for target in _scan_reference_file(path, matcher):
                matched[target].add(str(path))

    locations = repo / "data/databases/database-locations.json"
    if not locations.is_file():
        raise ArchiveError(f"必要的資料庫位置設定不存在：{locations}")
    for target in _scan_reference_file(locations, matcher):
        matched[target].add(str(locations))

    if launch_agents_dir is not None and not launch_agents_dir.is_dir():
        raise ArchiveError(f"LaunchAgents 目錄不存在或無法讀取：{launch_agents_dir}")
    if launch_agents_dir is not None:
        for plist_path in sorted(launch_agents_dir.glob("*.plist")):
            try:
                plist_bytes = plist_path.read_bytes()
                value = plistlib.loads(plist_bytes)
                text = _collect_plist_strings(value)
            except (plistlib.InvalidFileException, ValueError):
                try:
                    text = plist_path.read_bytes().decode("utf-8", errors="ignore")
                except OSError as exc:
                    raise ArchiveError(f"無法讀取 LaunchAgents plist：{plist_path}：{exc}") from exc
            except OSError as exc:
                raise ArchiveError(f"無法讀取 LaunchAgents plist：{plist_path}：{exc}") from exc
            for target in matcher.search(text):
                matched[target].add(str(plist_path))

    task_scratch = repo / ".task-data/_scratch"
    excluded_scratch = {Path(os.path.abspath(path)) for path in excluded_scratch_roots}

    def scan_scratch_path(path: Path) -> None:
        if any(path == excluded or excluded in path.parents for excluded in excluded_scratch):
            return
        for target in _scan_reference_file(path, matcher):
            matched[target].add(str(path))

    if task_scratch.is_dir():
        for next_round in sorted(task_scratch.glob("next-round-*")):
            if next_round.is_dir():
                for path in _iter_files(next_round):
                    suffix = path.suffix.casefold()
                    if (
                        path.name.casefold() == "readme.md"
                        or path.name.casefold().startswith("prompt")
                        or suffix in {".txt", ".md"}
                    ):
                        scan_scratch_path(path)

        cutoff = (now_ns or time.time_ns()) - REFERENCE_WINDOW_NS
        related_scratch_ids: set[str] = set()
        for guard_dir in sorted(task_scratch.glob("run-guard-*")):
            if not guard_dir.is_dir():
                continue
            for path in _iter_files(guard_dir):
                try:
                    recent = path.stat().st_mtime_ns >= cutoff
                except OSError as exc:
                    raise ArchiveError(f"無法讀取 run-guard 紀錄時間：{path}：{exc}") from exc
                if recent:
                    scan_scratch_path(path)
                    relative = path.relative_to(guard_dir)
                    if relative.parts:
                        related_scratch_ids.add(relative.parts[0])

        for task_id in sorted(related_scratch_ids):
            related_dirs = [task_scratch / task_id]
            related_dirs.extend(sorted(task_scratch.glob(f"{task_id}-*")))
            for related_dir in related_dirs:
                if related_dir.is_dir() and related_dir not in excluded_scratch:
                    for path in _iter_files(related_dir):
                        scan_scratch_path(path)

    if replay_db is not None:
        for target in _scan_replay_database(replay_db, matcher):
            matched[target].add(str(replay_db))

    return {path: sorted(sources) for path, sources in matched.items()}


def _scan_replay_database(path: Path, matcher: ReferenceMatcher) -> set[str]:
    if not path.is_file():
        raise ArchiveError(f"唯讀 replay 資料庫複本不存在：{path}")
    uri = f"file:{path.as_posix()}?mode=ro&immutable=1"
    found: set[str] = set()
    try:
        connection = sqlite3.connect(uri, uri=True)
        connection.execute("PRAGMA query_only=ON")
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        scanned_columns = 0
        for table_row in tables:
            table = str(table_row[0])
            quoted_table = '"' + table.replace('"', '""') + '"'
            columns = connection.execute(f"PRAGMA table_info({quoted_table})").fetchall()
            wanted = [
                str(column[1])
                for column in columns
                if str(column[1]).casefold() in {"manifest_json", "provenance", "source_locator"}
            ]
            for column in wanted:
                scanned_columns += 1
                quoted_column = '"' + column.replace('"', '""') + '"'
                # All candidate paths are under the project's .task-data tree.
                # Filter in SQLite before returning large manifests to Python,
                # then apply the exact boundary-aware matcher below.
                cursor = connection.execute(
                    f"SELECT {quoted_column} FROM {quoted_table} "
                    f"WHERE instr(CAST({quoted_column} AS TEXT), '.task-data/') > 0"
                )
                for row in cursor:
                    value = row[0]
                    if isinstance(value, bytes):
                        text = value.decode("utf-8", errors="ignore")
                    elif value is None:
                        continue
                    else:
                        text = str(value)
                    found.update(matcher.search(text))
        connection.close()
    except sqlite3.Error as exc:
        raise ArchiveError(f"唯讀 replay 資料庫查詢失敗：{path}：{exc}") from exc
    if scanned_columns == 0:
        raise ArchiveError(f"replay DB 找不到 manifest_json 或 provenance 欄位：{path}")
    return found


def protected_matches(path: str, protected_entries: Iterable[str]) -> str | None:
    candidate = Path(os.path.abspath(path))
    for raw in protected_entries:
        entry = raw.strip()
        if not entry or entry.startswith("#"):
            continue
        entry = os.path.expanduser(entry)
        protected = Path(os.path.abspath(entry))
        try:
            candidate.relative_to(protected)
        except ValueError:
            continue
        return str(protected)
    return None


def _load_protected_entries(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ArchiveError(f"無法讀取 protected_paths.txt：{path}：{exc}") from exc


def _lsof_open_candidates(root: Path, candidates: Sequence[Path], lsof: str = "lsof") -> set[str]:
    """Mark candidates with any open descendant; incomplete lsof results are fatal."""
    absolute_root = Path(os.path.abspath(root))
    candidate_paths = {str(Path(os.path.abspath(path))) for path in candidates}
    result = _run([lsof, "-nP", "-F", "n", "+D", str(absolute_root)], timeout=900)
    stderr = result.stderr.decode("utf-8", errors="replace").strip()
    if result.returncode not in {0, 1} or stderr:
        detail = stderr or f"exit status {result.returncode}"
        raise ArchiveError(f"lsof 檢查不完整，保留候選目錄：{absolute_root}：{detail}")
    opened: set[str] = set()
    for line in result.stdout.decode("utf-8", errors="replace").splitlines():
        if not line.startswith("n"):
            continue
        try:
            relative = Path(os.path.abspath(line[1:])).relative_to(absolute_root)
        except ValueError:
            continue
        if relative.parts:
            candidate = str(absolute_root / relative.parts[0])
            if candidate in candidate_paths:
                opened.add(candidate)
    return opened


def _snapshot_commit(path: Path, repo: Path) -> str | None:
    candidate_commits: set[str] = set()
    for file_path in _iter_files(path):
        if file_path.suffix.casefold() not in {".json", ".md", ".txt", ".yaml", ".yml"}:
            continue
        try:
            content = file_path.read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            raise ArchiveError(f"無法讀取 snapshot metadata：{file_path}：{exc}") from exc
        candidate_commits.update(match.group(0).lower() for match in _SHA40_RE.finditer(content))
    if not candidate_commits:
        return None

    local_files: dict[str, str] = {}
    for file_path in _iter_files(path):
        if file_path.is_symlink():
            return None
        relative = file_path.relative_to(path).as_posix()
        local_files[relative] = hashlib.sha256(file_path.read_bytes()).hexdigest()
    if not local_files:
        return None

    for commit in sorted(candidate_commits):
        probe = _run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(repo),
                "ls-tree",
                "-r",
                "-z",
                "--full-tree",
                commit,
            ],
            timeout=120,
        )
        if probe.returncode != 0:
            continue
        git_paths: dict[str, str] = {}
        for entry in probe.stdout.split(b"\0"):
            if not entry:
                continue
            try:
                metadata, raw_path = entry.split(b"\t", 1)
                mode, kind, oid = metadata.decode("ascii").split(" ")
                if kind == "blob" and mode != "120000":
                    git_paths[raw_path.decode("utf-8", errors="surrogateescape")] = oid
            except (ValueError, UnicodeDecodeError):
                continue
        for prefix in ("", "src", "tools", "config", "scripts", ".github"):
            expected: dict[str, str] = {}
            for git_path, oid in git_paths.items():
                marker = prefix + "/" if prefix else ""
                if not prefix or git_path.startswith(marker):
                    relative = git_path[len(marker) :] if marker else git_path
                    expected[relative] = oid
            if set(expected) != set(local_files):
                continue
            matches = True
            for relative, oid in expected.items():
                content = _run(
                    ["git", "-c", "core.fsmonitor=false", "-C", str(repo), "cat-file", "blob", oid],
                    timeout=120,
                )
                if (
                    content.returncode != 0
                    or hashlib.sha256(content.stdout).hexdigest() != local_files[relative]
                ):
                    matches = False
                    break
            if matches:
                return commit
    return None


def classify_record(
    *,
    path: str,
    root_path: str,
    private_bytes: int,
    latest_mtime_ns: int,
    opened: bool,
    protected_by: str | None,
    references: Sequence[str],
    cache_only: bool,
    snapshot_commit: str | None,
    cutoff_ns: int,
    ignored_reference_sources: Sequence[str] = (),
) -> tuple[str, str]:
    if protected_by is not None:
        return "PROTECTED", f"protected_paths.txt: {protected_by}"
    ignored_only_reference = False
    if references:
        ignored_keys = {_reference_source_key(source) for source in ignored_reference_sources}
        nonignored = [
            source for source in references if _reference_source_key(source) not in ignored_keys
        ]
        if ignored_keys and not nonignored:
            ignored_only_reference = True
        else:
            return "REFERENCED", "path appears in " + ", ".join(references[:3])
    if opened:
        return "ACTIVE", "lsof reports an open handle"
    if latest_mtime_ns >= cutoff_ns:
        return "ACTIVE", "modified within the last 7 days"
    if private_bytes < MIB:
        return "CLONE_ONLY", "APFS private size is below 1 MiB"
    if snapshot_commit is not None:
        return "REGENERABLE", f"exact Git snapshot of commit {snapshot_commit}"
    if cache_only:
        return "REGENERABLE", "contents consist only of rebuildable caches"
    if ignored_only_reference:
        return (
            "REFERENCED_BY_IGNORED_SOURCE",
            "path appears only in ignored reference sources: " + ", ".join(references),
        )
    return "UNIQUE", "no protected, reference, activity, clone-only, or cache evidence"


def _reference_source_key(source: str | Path) -> str:
    return os.path.realpath(os.path.abspath(source))


def _normalize_ignored_reference_sources(sources: Sequence[str | Path]) -> tuple[str, ...]:
    normalized: set[str] = set()
    for source in sources:
        path = Path(source)
        if not path.is_absolute():
            raise ArchiveError(f"忽略引用來源必須是絕對路徑：{source}")
        normalized.add(_reference_source_key(path))
    return tuple(sorted(normalized))


def _ignored_reference_impacts(
    reference_sources: Mapping[str, Sequence[str]], ignored_sources: Sequence[str]
) -> dict[str, list[str]]:
    impacts: dict[str, list[str]] = {source: [] for source in ignored_sources}
    source_keys = {_reference_source_key(source): source for source in ignored_sources}
    for target, sources in reference_sources.items():
        for source in sources:
            ignored_source = source_keys.get(_reference_source_key(source))
            if ignored_source is not None:
                impacts[ignored_source].append(target)
    return {source: sorted(paths) for source, paths in impacts.items()}


def make_batch_plan(
    records: Sequence[dict[str, Any]],
    out_dir: Path,
    *,
    batch_name_prefix: str = DEFAULT_BATCH_NAME,
) -> list[dict[str, Any]]:
    eligible = sorted(
        (item for item in records if item.get("category") in ARCHIVEABLE_CATEGORIES),
        key=lambda item: (-int(item["private_bytes"]), str(item["path"])),
    )
    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    size = 0
    for item in eligible:
        item_size = int(item["private_bytes"])
        if item_size > MAX_BATCH_BYTES:
            item["upload_status"] = "BLOCKED_OVERSIZE"
            item["blocked_reason"] = (
                f"單一目錄私有大小 {item_size} bytes 超過 5 GiB；需拆成可還原分卷"
            )
            continue
        if current and size + item_size > MAX_BATCH_BYTES:
            groups.append(current)
            current = []
            size = 0
        current.append(item)
        size += item_size
    if current:
        groups.append(current)

    plans: list[dict[str, Any]] = []
    for index, group in enumerate(groups, start=1):
        batch_id = f"batch-{index:02d}"
        batch_name = f"{batch_name_prefix} {batch_id}"
        for item in group:
            item["batch_id"] = batch_id
            item["batch_name"] = batch_name
        regen = [item for item in group if item["category"] == "REGENERABLE"]
        unique = [
            item for item in group if item["category"] in {"UNIQUE", "REFERENCED_BY_IGNORED_SOURCE"}
        ]
        private_bytes = sum(int(item["private_bytes"]) for item in group)
        if private_bytes > MAX_BATCH_BYTES:
            raise ArchiveError(f"內部錯誤：{batch_id} 超過 5 GiB 上限")
        plan = {
            "batch_id": batch_id,
            "batch_name": batch_name,
            "max_private_bytes": MAX_BATCH_BYTES,
            "categories": sorted({str(item["category"]) for item in group}),
            "paths": [str(item["path"]) for item in group],
            "regenerable_paths": [str(item["path"]) for item in regen],
            "unique_paths": [str(item["path"]) for item in unique],
            "regenerable_private_bytes": sum(int(item["private_bytes"]) for item in regen),
            "unique_private_bytes": sum(int(item["private_bytes"]) for item in unique),
            "planned_private_bytes": private_bytes,
        }
        write_json(out_dir / "batches" / f"{batch_id}.json", plan)
        plans.append(plan)
    write_json(
        out_dir / "batches" / "all-batches.json",
        {
            "batch_id": "all-batches",
            "batch_name": batch_name_prefix,
            "paths": [str(item["path"]) for item in eligible if item.get("batch_id")],
        },
    )
    return plans


def _is_old_taskdata_candidate(name: str) -> bool:
    if name == "_archive":
        return True
    if not _DATE_DIR_RE.fullmatch(name):
        return False
    try:
        directory_date = dt.date(int(name[:4]), int(name[4:6]), int(name[6:8]))
    except ValueError:
        return False
    return directory_date < OLD_TASKDATA_CUTOFF


def _worktree_paths(repo: Path) -> list[Path]:
    result = _run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(repo),
            "worktree",
            "list",
            "--porcelain",
        ],
        timeout=60,
    )
    if result.returncode != 0:
        raise ArchiveError("無法取得 Git worktree 清單；候選範圍檢查不完整")
    return [
        Path(os.path.abspath(line.removeprefix("worktree ")))
        for line in result.stdout.decode("utf-8", errors="replace").splitlines()
        if line.startswith("worktree ")
    ]


def _uncommitted_worktree_for(candidate: Path, worktrees: Sequence[Path]) -> str | None:
    absolute_candidate = Path(os.path.abspath(candidate))
    for worktree in worktrees:
        absolute_worktree = Path(os.path.abspath(worktree))
        overlaps = (
            absolute_candidate == absolute_worktree
            or absolute_candidate in absolute_worktree.parents
            or absolute_worktree in absolute_candidate.parents
        )
        if not overlaps:
            continue
        result = _run(
            [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(absolute_worktree),
                "status",
                "--porcelain",
                "--untracked-files=all",
            ],
            timeout=60,
        )
        if result.returncode != 0:
            return f"無法判定 worktree 狀態：{absolute_worktree}"
        if result.stdout.strip():
            return f"與未提交 worktree 重疊：{absolute_worktree}"
    return None


def classify_roots(
    roots: Sequence[Path],
    *,
    repo: Path,
    output_dir: Path,
    protected_file: Path,
    launch_agents_dir: Path | None,
    replay_db: Path | None,
    lsof: str = "lsof",
    now_ns: int | None = None,
    ignore_reference_sources: Sequence[str | Path] = (),
    batch_name_prefix: str = DEFAULT_BATCH_NAME,
    archive_parent: str = DEFAULT_ARCHIVE_PARENT,
    drive_root_folder_id: str | None = DEFAULT_DRIVE_ROOT_ID,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    progress = Progress(output_dir)
    check_space()
    if not archive_parent.startswith("msa-gdrive:"):
        raise ArchiveError(f"archive_parent 必須是 msa-gdrive: 路徑：{archive_parent}")
    if drive_root_folder_id == "":
        raise ArchiveError("drive_root_folder_id 不可為空字串")
    current_ns = time.time_ns() if now_ns is None else now_ns
    ignored_sources = _normalize_ignored_reference_sources(ignore_reference_sources)
    cutoff_ns = current_ns - REFERENCE_WINDOW_NS
    protected_entries = _load_protected_entries(protected_file)
    repo_root = Path(os.path.realpath(repo))
    if len(roots) != 1:
        raise ArchiveError(f"本任務只接受一個專案內資料根目錄，收到 {len(roots)} 個")
    root = Path(os.path.realpath(roots[0]))
    expected_root = Path(os.path.realpath(repo_root / ".task-data"))
    if root != expected_root or not root.is_dir() or root.is_symlink():
        raise ArchiveError(f"候選根目錄必須是主庫專案內 .task-data：{root}")

    progress.update(f"CLASSIFY_PREFILTER_START root={root}", force=True)
    try:
        with os.scandir(root) as iterator:
            entries = sorted(iterator, key=lambda entry: entry.name)
    except OSError as exc:
        raise ArchiveError(f"無法列出候選根目錄：{root}：{exc}") from exc

    worktrees = _worktree_paths(repo_root)
    candidates: list[Path] = []
    exclusions: list[dict[str, str]] = []
    reserved_names = {"_scratch", "planner", "databases", "database-copies", "db-copies"}
    for entry in entries:
        candidate = Path(entry.path)
        if not entry.is_dir(follow_symlinks=False):
            continue
        if entry.name.casefold() in reserved_names or "bk1" in entry.name.casefold():
            exclusions.append({"path": str(candidate), "reason": "reserved_by_task_scope"})
            continue
        if not _is_old_taskdata_candidate(entry.name):
            exclusions.append(
                {"path": str(candidate), "reason": "not_old_date_directory_or_archive"}
            )
            continue
        protected_by = protected_matches(str(candidate), protected_entries)
        if protected_by:
            exclusions.append({"path": str(candidate), "reason": f"protected_by:{protected_by}"})
            continue
        worktree_reason = _uncommitted_worktree_for(candidate, worktrees)
        if worktree_reason:
            exclusions.append({"path": str(candidate), "reason": worktree_reason})
            continue
        candidates.append(candidate)

    if not candidates:
        raise ArchiveError("過濾後沒有舊日期目錄或 _archive 候選；未寫出刪除清單")
    progress.update(f"CLASSIFY_CANDIDATES count={len(candidates)}", force=True)

    raw_records: list[dict[str, Any]] = []
    for index, candidate in enumerate(candidates, start=1):
        check_space()

        def candidate_space_check() -> None:
            check_space()

        result = cast(
            dict[str, Any],
            scan_root(candidate, space_check=candidate_space_check),
        )
        if int(result.get("errors", 0)):
            raise ArchiveError(f"APFS 私有大小掃描有錯誤：{candidate}")
        items_value = result.get("items", [])
        if not isinstance(items_value, list):
            raise ArchiveError(f"APFS 掃描結果格式錯誤：{candidate}")
        items = cast(list[object], items_value)
        root_item = next(
            (
                cast(dict[str, Any], item)
                for item in items
                if isinstance(item, dict) and cast(dict[str, Any], item).get("is_root")
            ),
            None,
        )
        if root_item is None or root_item.get("kind") != "directory":
            raise ArchiveError(f"候選不是可量測的實體目錄：{candidate}")
        private_bytes = root_item.get("private_bytes")
        if not isinstance(private_bytes, int):
            raise ArchiveError(f"APFS 私有大小無法量測：{candidate}")
        raw_records.append(
            {
                "path": str(candidate),
                "root_path": str(root),
                "private_bytes": private_bytes,
                "logical_bytes": root_item.get("logical_bytes"),
            }
        )
        if index % 20 == 0:
            progress.update(f"CLASSIFY_SIZE_MEASURED count={index}")

    open_candidates = _lsof_open_candidates(root, candidates, lsof=lsof)
    progress.update(f"CLASSIFY_LSOF_DONE open_candidates={len(open_candidates)}", force=True)
    reference_sources = collect_reference_matches(
        raw_records,
        repo=repo_root,
        launch_agents_dir=launch_agents_dir,
        replay_db=replay_db,
        excluded_scratch_roots=[output_dir],
        now_ns=current_ns,
    )

    classified: list[dict[str, Any]] = []
    for index, item in enumerate(raw_records, start=1):
        path = Path(item["path"])
        stats = walk_tree(path, progress=progress)
        protected_by = protected_matches(item["path"], protected_entries)
        refs = reference_sources.get(item["path"], [])
        snapshot_commit = _snapshot_commit(path, repo_root)
        category, reason = classify_record(
            path=item["path"],
            root_path=item["root_path"],
            private_bytes=int(item["private_bytes"]),
            latest_mtime_ns=stats.latest_mtime_ns,
            opened=item["path"] in open_candidates,
            protected_by=protected_by,
            references=refs,
            cache_only=stats.cache_only,
            snapshot_commit=snapshot_commit,
            cutoff_ns=cutoff_ns,
            ignored_reference_sources=ignored_sources,
        )
        rebuild_method = None
        if category == "REGENERABLE":
            rebuild_method = rebuild_method_for_record(stats, snapshot_commit)
        classified.append(
            {
                **item,
                "category": category,
                "reason": reason,
                "file_count": stats.file_count,
                "tar_member_count": stats.member_count,
                "latest_mtime_ns": stats.latest_mtime_ns,
                "tree_signature": stats.signature,
                "protected_by": protected_by,
                "reference_sources": refs,
                "open_in_lsof": item["path"] in open_candidates,
                "snapshot_commit": snapshot_commit,
                "rebuild_method": rebuild_method,
                "rebuild_kinds": list(stats.rebuild_kinds),
                "archive_filename": None,
                "sha256": None,
                "cloud_path": None,
                "restore_command": None,
                "upload_status": None,
                "verify_status": None,
            }
        )
        if index % 100 == 0:
            progress.update(f"CLASSIFY_ASSIGNED count={index}")

    plans = make_batch_plan(classified, output_dir, batch_name_prefix=batch_name_prefix)
    missing_source_roots = [
        str(repo_root / name)
        for name in ("src", "tools", "config", "scripts", ".github")
        if not (repo_root / name).exists()
    ]
    index_data: dict[str, Any] = {
        "schema_version": 2,
        "observed_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "root": str(root),
        "repo": str(repo_root),
        "reference_scan": {
            "protected_file": str(protected_file),
            "launch_agents_dir": str(launch_agents_dir) if launch_agents_dir else None,
            "replay_db": str(replay_db) if replay_db else None,
        },
        "batch_name_prefix": batch_name_prefix,
        "batches": plans,
        "records": classified,
        "exclusions": exclusions,
        "missing_reference_source_roots": missing_source_roots,
    }
    if archive_parent != DEFAULT_ARCHIVE_PARENT or drive_root_folder_id != DEFAULT_DRIVE_ROOT_ID:
        index_data["archive_parent"] = archive_parent
        index_data["drive_root_folder_id"] = drive_root_folder_id
    ignored_impacts = _ignored_reference_impacts(reference_sources, ignored_sources)
    if ignored_sources:
        index_data["ignored_reference_sources"] = ignored_impacts
    write_json(output_dir / "index.json", index_data)
    classification_summary = _classification_summary(classified, [root])
    if ignored_sources:
        classification_summary["ignored_reference_sources"] = ignored_impacts
    write_json(
        output_dir / "classification.json",
        classification_summary,
    )
    _write_classification_csv(output_dir / "classification.csv", classified)
    write_json(output_dir / "exclusions.json", {"root": str(root), "exclusions": exclusions})
    progress.update(
        f"CLASSIFY_COMPLETE dirs={len(classified)} batches={len(plans)} excluded={len(exclusions)}",
        force=True,
    )
    return index_data


def _classification_summary(
    records: Sequence[Mapping[str, Any]], roots: Sequence[Path]
) -> dict[str, Any]:
    categories = ["PROTECTED", "REFERENCED", "ACTIVE", "CLONE_ONLY", "REGENERABLE", "UNIQUE"]
    if any(item.get("category") == "REFERENCED_BY_IGNORED_SOURCE" for item in records):
        categories.append("REFERENCED_BY_IGNORED_SOURCE")
    by_root: dict[str, dict[str, dict[str, Any]]] = {}
    for root in roots:
        root_name = str(root)
        by_root[root_name] = {}
        for category in categories:
            matches = [
                item
                for item in records
                if item["root_path"] == root_name and item["category"] == category
            ]
            private_bytes = sum(int(item["private_bytes"]) for item in matches)
            by_root[root_name][category] = {
                "directory_count": len(matches),
                "private_bytes": private_bytes,
                "private_gib": round(private_bytes / GIB, 6),
            }
    sample_categories = ["PROTECTED", "REFERENCED", "ACTIVE"]
    if "REFERENCED_BY_IGNORED_SOURCE" in categories:
        sample_categories.append("REFERENCED_BY_IGNORED_SOURCE")
    samples = {
        category: [
            {
                "path": str(item["path"]),
                "evidence": str(item["reason"]),
                "sources": list(item.get("reference_sources", []))[:3],
            }
            for item in records
            if item["category"] == category
        ][:10]
        for category in sample_categories
    }
    return {
        "root_summaries": by_root,
        "total_directory_count": len(records),
        "no_delete_evidence_samples": samples,
    }


def _write_classification_csv(path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    fields = [
        "root_path",
        "path",
        "category",
        "private_bytes",
        "private_gib",
        "file_count",
        "tar_member_count",
        "reason",
        "snapshot_commit",
    ]
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for record in records:
            writer.writerow(
                {
                    **{name: record.get(name, "") for name in fields},
                    "private_gib": round(int(record["private_bytes"]) / GIB, 6),
                }
            )


def _selection_paths(path: Path) -> list[str]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [
            line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
    if isinstance(value, dict):
        json_object = cast(dict[str, Any], value)
        paths = json_object.get("paths")
        if isinstance(paths, list):
            return [str(item) for item in cast(list[Any], paths)]
    if isinstance(value, list):
        return [str(item) for item in cast(list[Any], value)]
    raise ArchiveError(f"清單需是 JSON paths 或逐行路徑：{path}")


def load_index(path: Path) -> dict[str, Any]:
    index = read_json(path)
    if not isinstance(index.get("records"), list):
        raise ArchiveError(f"索引缺少 records：{path}")
    return index


# Compare the original index strings. Never resolve or open these locations.
_PLANNING_SOURCES = frozenset(
    {
        f"{MAIN_CHECKOUT}/.task-data/_scratch/gzip-net-plan-20261213/summary.csv",
        f"{MAIN_CHECKOUT}/.task-data/_scratch/run-guard-20261215/"
        "P0_SPACE_RECLAIM_20261215/dated-taskdata-candidates.txt",
    }
)


def _candidate_references(path: str, records: list[dict[str, Any]]) -> dict[str, Any]:
    sources: set[str] = set()
    beyond_preview: set[str] = set()
    uncertainties: set[str] = set()
    if len(records) > 1:
        uncertainties.add("DUPLICATE_CANDIDATE")
    for record in records:
        raw = record.get("reference_sources")
        if not isinstance(raw, list):
            uncertainties.add("MISSING_OR_INVALID_SOURCES")
            continue
        if not raw:
            uncertainties.add("EMPTY_SOURCES")
        for position, source in enumerate(cast(list[object], raw)):
            if not isinstance(source, str) or not source.strip():
                uncertainties.add("INVALID_SOURCE")
                continue
            sources.add(source)
            if position >= 3:
                beyond_preview.add(source)
    other = sources - _PLANNING_SOURCES
    classification = "HAS_OTHER_REFERENCES" if other else "PLANNING_ONLY"
    return {
        "path": path,
        "record_count": len(records),
        "reference_sources": sorted(sources),
        "reference_source_count": len(sources),
        "planning_sources": sorted(sources & _PLANNING_SOURCES),
        "other_sources": sorted(other),
        "beyond_first_three": sorted(beyond_preview),
        "classification": "UNKNOWN" if uncertainties else classification,
        "uncertainties": sorted(uncertainties),
    }


def build_reference_report(index: object) -> dict[str, Any]:
    """Explain only recorded references, without rechecking source files or eligibility."""
    if not isinstance(index, dict):
        raise ArchiveError("索引必須是 JSON 物件")
    data = cast(dict[str, Any], index)
    records = data.get("records")
    if not isinstance(records, list):
        raise ArchiveError("索引缺少 records 陣列")
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in cast(list[object], records):
        if not isinstance(item, dict):
            raise ArchiveError("索引 records 項目必須是物件")
        record = cast(dict[str, Any], item)
        path = record.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ArchiveError("索引候選缺少有效 path")
        grouped.setdefault(path, []).append(record)

    observed = data.get("observed_at")
    roots = data.get("missing_reference_source_roots")
    missing: list[str] | None = None
    if isinstance(roots, list):
        entries = cast(list[object], roots)
        if all(isinstance(entry, str) and entry.strip() for entry in entries):
            missing = sorted(set(cast(list[str], entries)))
    return {
        "scope": "INDEX_ONLY",
        "observed_at": observed if isinstance(observed, str) and observed.strip() else None,
        "missing_reference_source_roots": missing,
        "coverage": "NO_MISSING_ROOTS_REPORTED" if missing == [] else "UNKNOWN",
        "candidates": [
            _candidate_references(path, group) for path, group in sorted(grouped.items())
        ],
        "disposition": "NO_RELEASE_AUTHORIZED",
    }


def write_reference_report(index: Path, expected_sha256: str, output: Path) -> None:
    """Parse the exact bytes whose SHA was checked and create a new private report."""
    try:
        payload = index.read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        if digest != expected_sha256:
            raise ArchiveError("索引 SHA-256 不符")
        report = build_reference_report(json.loads(payload))
        report["index_sha256"] = digest
        text = json.dumps(_json_safe(report), ensure_ascii=False, sort_keys=True, indent=2)
        if hashlib.sha256(index.read_bytes()).hexdigest() != digest:
            raise ArchiveError("產生報告期間索引已變動")
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text + "\n")
    except (ValueError, OSError) as exc:
        raise ArchiveError(f"無法產生離線引用報告：{exc}") from exc


_SHA256_RE = re.compile(r"(?i)^[0-9a-f]{64}$")
_REFERENCE_UNCERTAINTIES = frozenset(
    {
        "DUPLICATE_CANDIDATE",
        "MISSING_OR_INVALID_SOURCES",
        "EMPTY_SOURCES",
        "INVALID_SOURCE",
    }
)
_REFERENCE_IMPACT_TOP_FIELDS = frozenset(
    {
        "scope",
        "output_mode",
        "observed_at",
        "missing_reference_source_roots_sha256",
        "coverage",
        "index_sha256",
        "candidate_count",
        "candidates",
        "disposition",
    }
)
_REFERENCE_IMPACT_CANDIDATE_FIELDS = frozenset(
    {
        "candidate_path_sha256",
        "record_count",
        "reference_source_count",
        "reference_sources_sha256",
        "planning_sources_sha256",
        "other_sources_sha256",
        "beyond_first_three_sha256",
        "classification",
        "uncertainties",
    }
)


def _sha256_value(value: object, label: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise ArchiveError(f"{label} 必須是 64 位 SHA-256")
    return value.lower()


def _strict_sha256_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ArchiveError(f"{label} 必須是陣列")
    items = [_sha256_value(item, label) for item in cast(list[object], value)]
    if items != sorted(set(items)):
        raise ArchiveError(f"{label} 必須排序且不得重複")
    return items


def _validate_hashed_reference_report(
    report: object,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(report, dict):
        raise ArchiveError("遮罩引用報告必須是 JSON 物件")
    data = cast(dict[str, Any], report)
    if set(data) != set(_REFERENCE_IMPACT_TOP_FIELDS):
        raise ArchiveError("遮罩引用報告欄位不符")
    if data["scope"] != "INDEX_ONLY" or data["output_mode"] != "HASH_PATHS":
        raise ArchiveError("只接受 INDEX_ONLY/HASH_PATHS 報告")
    if data["disposition"] != "NO_RELEASE_AUTHORIZED":
        raise ArchiveError("引用報告不得授權釋出")
    index_sha256 = _sha256_value(data["index_sha256"], "index_sha256")
    candidates_raw = data["candidates"]
    count = data["candidate_count"]
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ArchiveError("candidate_count 必須是非負整數")
    if not isinstance(candidates_raw, list):
        raise ArchiveError("candidate_count 與 candidates 不符")
    candidates_list = cast(list[object], candidates_raw)
    if len(candidates_list) != count:
        raise ArchiveError("candidate_count 與 candidates 不符")
    coverage = data["coverage"]
    if coverage not in ("UNKNOWN", "NO_MISSING_ROOTS_REPORTED"):
        raise ArchiveError("coverage 值不符")
    observed_at = data["observed_at"]
    if observed_at is not None:
        if not isinstance(observed_at, str):
            raise ArchiveError("observed_at 格式不符")
        try:
            parsed_observed_at = dt.datetime.fromisoformat(observed_at)
        except ValueError as exc:
            raise ArchiveError("observed_at 格式不符") from exc
        if parsed_observed_at.tzinfo is None:
            raise ArchiveError("observed_at 必須包含時區")
    roots = _strict_sha256_list(
        data["missing_reference_source_roots_sha256"],
        "missing_reference_source_roots_sha256",
    )
    if (coverage == "NO_MISSING_ROOTS_REPORTED") != (roots == []):
        raise ArchiveError("coverage 與 missing reference roots 不一致")

    clean_candidates: list[dict[str, Any]] = []
    candidate_hashes: set[str] = set()
    for raw in candidates_list:
        if not isinstance(raw, dict):
            raise ArchiveError("候選列必須是 JSON 物件")
        item = cast(dict[str, Any], raw)
        if set(item) != set(_REFERENCE_IMPACT_CANDIDATE_FIELDS):
            raise ArchiveError("候選列欄位不符")
        candidate_hash = _sha256_value(item["candidate_path_sha256"], "candidate_path_sha256")
        if candidate_hash in candidate_hashes:
            raise ArchiveError("candidate_path_sha256 重複")
        candidate_hashes.add(candidate_hash)

        record_count = item["record_count"]
        ref_count = item["reference_source_count"]
        if any(
            isinstance(number, bool) or not isinstance(number, int) or number < 0
            for number in (record_count, ref_count)
        ):
            raise ArchiveError("候選筆數必須是非負整數")
        if record_count < 1:
            raise ArchiveError("record_count 必須大於 0")
        references = _strict_sha256_list(
            item["reference_sources_sha256"], "reference_sources_sha256"
        )
        planning = _strict_sha256_list(item["planning_sources_sha256"], "planning_sources_sha256")
        other = _strict_sha256_list(item["other_sources_sha256"], "other_sources_sha256")
        beyond = _strict_sha256_list(item["beyond_first_three_sha256"], "beyond_first_three_sha256")
        if (
            ref_count != len(references)
            or set(planning) & set(other)
            or set(planning) | set(other) != set(references)
        ):
            raise ArchiveError("引用來源的總數或分類分割不一致")
        if not set(beyond) <= set(references):
            raise ArchiveError("beyond_first_three 超出候選來源")
        classification = item["classification"]
        uncertainties = item["uncertainties"]
        if not isinstance(uncertainties, list) or any(
            not isinstance(value, str) or value not in _REFERENCE_UNCERTAINTIES
            for value in cast(list[object], uncertainties)
        ):
            raise ArchiveError("uncertainties 含未知欄位")
        if uncertainties != sorted(set(cast(list[str], uncertainties))):
            raise ArchiveError("uncertainties 必須排序且不得重複")
        expected_classification = (
            "UNKNOWN" if uncertainties else "HAS_OTHER_REFERENCES" if other else "PLANNING_ONLY"
        )
        if classification != expected_classification:
            raise ArchiveError("classification 與 uncertainty/reference 分類不一致")
        clean_candidates.append(
            {
                "candidate_path_sha256": candidate_hash,
                "record_count": record_count,
                "reference_source_count": ref_count,
                "reference_sources_sha256": references,
                "planning_sources_sha256": planning,
                "other_sources_sha256": other,
                "beyond_first_three_sha256": beyond,
                "classification": classification,
                "uncertainties": list(cast(list[str], uncertainties)),
            }
        )
    clean_candidates = sorted(clean_candidates, key=lambda item: item["candidate_path_sha256"])
    clean = {
        "scope": "INDEX_ONLY",
        "output_mode": "HASH_PATHS",
        "observed_at": observed_at,
        "missing_reference_source_roots_sha256": roots,
        "coverage": coverage,
        "index_sha256": index_sha256,
        "candidate_count": count,
        "candidates": clean_candidates,
        "disposition": "NO_RELEASE_AUTHORIZED",
    }
    return clean, clean_candidates


def build_reference_impact(report: object, report_sha256: str) -> dict[str, Any]:
    """Build a masked reverse index without examining any referenced path."""
    expected_sha = _sha256_value(report_sha256, "report_sha256")
    clean, candidates = _validate_hashed_reference_report(report)
    source_edges: dict[str, dict[str, list[str]]] = {}
    association_count = 0
    for candidate in candidates:
        candidate_hash = candidate["candidate_path_sha256"]
        for role, field_name in (
            ("planning", "planning_sources_sha256"),
            ("other", "other_sources_sha256"),
            ("beyond_first_three", "beyond_first_three_sha256"),
        ):
            for source_hash in cast(list[str], candidate[field_name]):
                edge = source_edges.setdefault(
                    source_hash,
                    {"planning": [], "other": [], "beyond_first_three": []},
                )
                if candidate_hash not in edge[role]:
                    edge[role].append(candidate_hash)
                    if role != "beyond_first_three":
                        association_count += 1

    source_impacts: list[dict[str, Any]] = []
    for source_hash, roles in sorted(source_edges.items()):
        planning_candidates = sorted(roles["planning"])
        other_candidates = sorted(roles["other"])
        beyond_candidates = sorted(roles["beyond_first_three"])
        all_candidates = sorted(set(planning_candidates) | set(other_candidates))
        source_impacts.append(
            {
                "source_sha256": source_hash,
                "candidate_count": len(all_candidates),
                "planning_candidate_count": len(planning_candidates),
                "other_candidate_count": len(other_candidates),
                "beyond_first_three_candidate_count": len(beyond_candidates),
                "candidate_path_sha256": all_candidates,
                "planning_candidate_path_sha256": planning_candidates,
                "other_candidate_path_sha256": other_candidates,
                "beyond_first_three_candidate_path_sha256": beyond_candidates,
            }
        )
    uncertainty_counts: dict[str, int] = {}
    for candidate in candidates:
        for code in candidate["uncertainties"]:
            uncertainty_counts[code] = uncertainty_counts.get(code, 0) + 1
    unresolved: list[str] = [
        cast(str, candidate["candidate_path_sha256"])
        for candidate in candidates
        if candidate["classification"] == "UNKNOWN"
    ]
    status = "UNKNOWN_SCOPE" if clean["coverage"] == "UNKNOWN" or unresolved else "RECONCILED"
    return {
        "schema_version": 1,
        "status": status,
        "output_mode": "HASH_PATHS",
        "input_report_sha256": expected_sha,
        "index_sha256": clean["index_sha256"],
        "scope": clean["scope"],
        "observed_at": clean["observed_at"],
        "coverage": clean["coverage"],
        "disposition": "NO_RELEASE_AUTHORIZED",
        "counts": {
            "candidate_count": len(candidates),
            "unique_source_count": len(source_edges),
            "reference_association_count": association_count,
            "planning_association_count": sum(
                item["planning_candidate_count"] for item in source_impacts
            ),
            "other_association_count": sum(
                item["other_candidate_count"] for item in source_impacts
            ),
            "beyond_first_three_association_count": sum(
                item["beyond_first_three_candidate_count"] for item in source_impacts
            ),
            "missing_reference_source_root_count": len(
                clean["missing_reference_source_roots_sha256"]
            ),
            "unknown_candidate_count": len(unresolved),
            "uncertainty_counts": uncertainty_counts,
        },
        "missing_reference_source_roots_sha256": clean["missing_reference_source_roots_sha256"],
        "unknown_candidate_path_sha256": unresolved,
        "candidates": candidates,
        "source_impacts": source_impacts,
        "minimum_followup_evidence": (
            "具時間戳且與單一來源 SHA-256 綁定的原始引用證據；"
            "只核對共同來源，不推定內容可釋出或可移除。"
        ),
    }


def _read_pinned_regular_file(path: Path, label: str) -> bytes:
    if not path.is_absolute() or path.is_symlink():
        raise ArchiveError(f"{label} 必須是絕對一般檔案")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ArchiveError(f"無法讀取 {label}") from exc
    try:
        before = os.fstat(fd)
        if not os.path.isfile(path) or not stat.S_ISREG(before.st_mode):
            raise ArchiveError(f"{label} 必須是一般檔案")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        after = os.fstat(fd)
        current = path.stat(follow_symlinks=False)
        identity_before = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        identity_after = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        )
        identity_path = (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
            current.st_ctime_ns,
        )
        if identity_before != identity_after or identity_before != identity_path:
            raise ArchiveError(f"{label} 讀取期間已改變")
        return b"".join(chunks)
    finally:
        os.close(fd)


def write_reference_impact(report_path: Path, expected_sha256: str, output: Path) -> None:
    """Validate a fixed masked report and exclusively create a private reverse index."""
    try:
        payload = _read_pinned_regular_file(report_path, "report")
        digest = hashlib.sha256(payload).hexdigest()
        if digest != _sha256_value(expected_sha256, "report_sha256"):
            raise ArchiveError("report SHA-256 不符")

        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            value: dict[str, Any] = {}
            for key, item in pairs:
                if key in value:
                    raise ArchiveError("report 含重複 JSON key")
                value[key] = item
            return value

        impact = build_reference_impact(
            json.loads(payload, object_pairs_hook=unique_object), digest
        )
        if hashlib.sha256(_read_pinned_regular_file(report_path, "report")).hexdigest() != digest:
            raise ArchiveError("report 產生反向索引期間已改變")
        if not output.is_absolute() or output.is_symlink():
            raise ArchiveError("output 必須是絕對且非 symlink 路徑")
        fd = os.open(
            output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(
                json.dumps(_json_safe(impact), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
            )
            stream.flush()
            os.fsync(stream.fileno())
    except (ValueError, OSError) as exc:
        raise ArchiveError(f"無法產生離線引用反向索引：{exc}") from exc


_REFERENCE_IMPACT_OUTPUT_FIELDS = frozenset(
    {
        "schema_version",
        "status",
        "output_mode",
        "input_report_sha256",
        "index_sha256",
        "scope",
        "observed_at",
        "coverage",
        "disposition",
        "counts",
        "missing_reference_source_roots_sha256",
        "unknown_candidate_path_sha256",
        "candidates",
        "source_impacts",
        "minimum_followup_evidence",
    }
)
_REFERENCE_SOURCE_EVIDENCE_FIELDS = frozenset(
    {
        "source_path_sha256",
        "source_content_sha256",
        "impact_sha256",
        "observed_at",
        "scope",
        "index_sha256",
        "candidate_path_sha256",
    }
)


def _validate_reference_impact_snapshot(
    impact: object,
    *,
    strict_types: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(impact, dict):
        raise ArchiveError("impact 必須是 JSON 物件")
    data = cast(dict[str, Any], impact)
    if set(data) != set(_REFERENCE_IMPACT_OUTPUT_FIELDS):
        raise ArchiveError("impact 欄位不符")
    if isinstance(data["schema_version"], bool) or data["schema_version"] != 1:
        raise ArchiveError("impact schema_version 不支援")
    report_fields = (
        "scope",
        "output_mode",
        "observed_at",
        "missing_reference_source_roots_sha256",
        "coverage",
        "index_sha256",
        "candidates",
        "disposition",
    )
    report = {field_name: data[field_name] for field_name in report_fields}
    counts = data.get("counts")
    if not isinstance(counts, dict):
        raise ArchiveError("impact counts 格式不符")
    report["candidate_count"] = cast(dict[str, Any], counts).get("candidate_count")
    expected = build_reference_impact(
        report, _sha256_value(data["input_report_sha256"], "input_report_sha256")
    )
    expected["schema_version"] = 1
    round_tripped_data = json.loads(json.dumps(data))
    round_tripped_expected = json.loads(json.dumps(expected))
    if round_tripped_data != round_tripped_expected or (
        strict_types
        and json.dumps(round_tripped_data, sort_keys=True)
        != json.dumps(round_tripped_expected, sort_keys=True)
    ):
        raise ArchiveError("impact 內部欄位或關聯不一致")
    return data, cast(list[dict[str, Any]], data["source_impacts"])


def _aware_timestamp(value: object, label: str) -> dt.datetime:
    if not isinstance(value, str):
        raise ArchiveError(f"{label} 必須含時區的 ISO 8601 時間")
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise ArchiveError(f"{label} 必須含時區的 ISO 8601 時間") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ArchiveError(f"{label} 必須含時區")
    return parsed


def _sha256_set(value: object, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ArchiveError(f"{label} 必須是陣列")
    items = [_sha256_value(item, label) for item in cast(list[object], value)]
    if len(items) != len(set(items)):
        raise ArchiveError(f"{label} 不得重複")
    return sorted(items)


def _load_source_evidence(
    evidence: object,
    *,
    impact: Mapping[str, Any],
    impact_sha256: str,
    source_impacts: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    if not isinstance(evidence, dict):
        raise ArchiveError("evidence 必須是 JSON 物件")
    data = cast(dict[str, Any], evidence)
    if (
        set(data) != {"schema_version", "entries"}
        or isinstance(data["schema_version"], bool)
        or data["schema_version"] != 1
    ):
        raise ArchiveError("evidence 欄位或 schema_version 不符")
    entries = data["entries"]
    if not isinstance(entries, list):
        raise ArchiveError("evidence entries 必須是陣列")

    observed_impact = impact.get("observed_at")
    if observed_impact is None:
        raise ArchiveError("impact 缺少可供比較的觀察時間")
    impact_time = _aware_timestamp(observed_impact, "impact observed_at")
    impact_index_sha256 = _sha256_value(impact["index_sha256"], "index_sha256")
    sources_by_id = {
        _sha256_value(item["source_sha256"], "source_path_sha256"): item for item in source_impacts
    }
    clean_entries: list[dict[str, Any]] = []
    entries_by_source: dict[str, dict[str, Any]] = {}
    for raw in cast(list[object], entries):
        if not isinstance(raw, dict):
            raise ArchiveError("evidence entry 必須是 JSON 物件")
        entry = cast(dict[str, Any], raw)
        if set(entry) != set(_REFERENCE_SOURCE_EVIDENCE_FIELDS):
            raise ArchiveError("evidence entry 欄位不符")
        source_path_sha256 = _sha256_value(entry["source_path_sha256"], "source_path_sha256")
        if source_path_sha256 not in sources_by_id:
            raise ArchiveError("evidence 含有 impact 未列出的來源 ID")
        if source_path_sha256 in entries_by_source:
            raise ArchiveError("evidence 含有衝突或重複的來源 ID")
        source_content_sha256 = _sha256_value(
            entry["source_content_sha256"], "source_content_sha256"
        )
        if _sha256_value(entry["impact_sha256"], "impact_sha256") != impact_sha256:
            raise ArchiveError("evidence 綁定的 impact 已過期")
        if entry["scope"] != impact["scope"]:
            raise ArchiveError("evidence scope 與 impact 不符")
        if _sha256_value(entry["index_sha256"], "index_sha256") != impact_index_sha256:
            raise ArchiveError("evidence 原始索引 SHA-256 與 impact 不符")
        observed_at = entry["observed_at"]
        if _aware_timestamp(observed_at, "evidence observed_at") < impact_time:
            raise ArchiveError("evidence 早於 impact 觀察時間，輸入已過期")

        candidate_hashes = _sha256_set(entry["candidate_path_sha256"], "candidate_path_sha256")
        impact_candidates = set(sources_by_id[source_path_sha256]["candidate_path_sha256"])
        if not candidate_hashes or not set(candidate_hashes) <= impact_candidates:
            raise ArchiveError("evidence 候選集合與來源影響範圍衝突")
        clean_entry = {
            "source_path_sha256": source_path_sha256,
            "source_content_sha256": source_content_sha256,
            "impact_sha256": impact_sha256,
            "observed_at": observed_at,
            "scope": impact["scope"],
            "index_sha256": impact_index_sha256,
            "candidate_path_sha256": candidate_hashes,
        }
        entries_by_source[source_path_sha256] = clean_entry
        clean_entries.append(clean_entry)
    return sorted(clean_entries, key=lambda item: item["source_path_sha256"]), entries_by_source


def _candidate_source_coverage(
    impact: Mapping[str, Any],
    impact_sha256: str,
    evidence_sha256: str | None,
    entries: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Count only validated (candidate path, source path) pairs within this index."""
    path_ids = {source["source_sha256"] for source in impact["source_impacts"]}
    path_ids.update(row["candidate_path_sha256"] for row in impact["candidates"])
    matched: dict[str, set[str]] = {}
    for entry in entries:
        if entry["source_content_sha256"] in path_ids:
            raise ArchiveError("來源內容 SHA-256 與已列路徑識別碼混用")
        for candidate_id in entry["candidate_path_sha256"]:
            matched.setdefault(candidate_id, set()).add(entry["source_path_sha256"])

    rows: list[dict[str, Any]] = []
    matched_count = 0
    for candidate in impact["candidates"]:
        candidate_id = candidate["candidate_path_sha256"]
        expected = set(cast(list[str], candidate["reference_sources_sha256"]))
        verified = matched.get(candidate_id, set())
        missing = expected - verified
        matched_count += len(verified)
        rows.append(
            {
                "candidate_path_sha256": candidate_id,
                "expected": len(expected),
                "matched": len(verified),
                "missing": len(missing),
                "matched_source_path_sha256": sorted(verified),
                "missing_source_path_sha256": sorted(missing),
                "has_evidence": bool(verified),
                "listed_status": (
                    "NO_LISTED_SOURCES"
                    if not expected
                    else "ALL_LISTED_MATCHED"
                    if not missing
                    else "PARTIAL"
                    if verified
                    else "NO_EVIDENCE"
                ),
            }
        )
    pair_count = impact["counts"]["reference_association_count"]
    return {
        "schema_version": 1,
        "input_impact_sha256": impact_sha256,
        "index_sha256": impact["index_sha256"],
        "evidence_sha256": evidence_sha256,
        "scope": impact["scope"],
        "coverage": impact["coverage"],
        "status": impact["status"],
        "observed_at": impact["observed_at"],
        "output_mode": "HASH_PATHS",
        "disposition": "NO_RELEASE_AUTHORIZED",
        "missing_reference_source_roots_sha256": impact["missing_reference_source_roots_sha256"],
        "counts": {
            "candidate_count": len(rows),
            "unique_source_count": impact["counts"]["unique_source_count"],
            "singleton_source_count": sum(
                s["candidate_count"] == 1 for s in impact["source_impacts"]
            ),
            "expected": pair_count,
            "matched": matched_count,
            "missing": pair_count - matched_count,
            "missing_reference_source_root_count": len(
                impact["missing_reference_source_roots_sha256"]
            ),
        },
        "candidates": rows,
    }


def build_reference_source_gaps(
    impact: object,
    impact_sha256: str,
    *,
    evidence: object | None = None,
    evidence_sha256: str | None = None,
    candidate_coverage: bool = False,
) -> dict[str, Any]:
    """Reconcile independently timestamped, masked source evidence in memory only."""
    expected_impact_sha256 = _sha256_value(impact_sha256, "impact_sha256")
    clean_impact, source_impacts = _validate_reference_impact_snapshot(
        impact, strict_types=candidate_coverage
    )
    evidence_entries: list[dict[str, Any]] = []
    entries_by_source: dict[str, dict[str, Any]] = {}
    if evidence is None:
        if evidence_sha256 is not None:
            raise ArchiveError("未提供 evidence 時不可提供 evidence SHA-256")
    else:
        if evidence_sha256 is None:
            raise ArchiveError("提供 evidence 時必須固定 evidence SHA-256")
        evidence_sha256 = _sha256_value(evidence_sha256, "evidence_sha256")
        evidence_entries, entries_by_source = _load_source_evidence(
            evidence,
            impact=clean_impact,
            impact_sha256=expected_impact_sha256,
            source_impacts=source_impacts,
        )

    if candidate_coverage:
        if (
            isinstance(evidence, dict)
            and type(cast(dict[str, Any], evidence)["schema_version"]) is not int
        ):
            raise ArchiveError("evidence schema_version 必須是整數")
        return _candidate_source_coverage(
            clean_impact, expected_impact_sha256, evidence_sha256, evidence_entries
        )

    gaps: list[dict[str, Any]] = []
    shared_source_count = 0
    shared_nonplanning_source_count = 0
    matched_associations = 0
    covered_candidates: set[str] = set()
    for source in source_impacts:
        candidate_hashes = list(cast(list[str], source["candidate_path_sha256"]))
        if len(candidate_hashes) <= 1:
            continue
        shared_source_count += 1
        if source["other_candidate_count"] > 0:
            shared_nonplanning_source_count += 1
        source_id = cast(str, source["source_sha256"])
        evidence_entry = entries_by_source.get(source_id)
        evidence_candidates: set[str] = set()
        if evidence_entry is not None:
            evidence_candidates = set(cast(list[str], evidence_entry["candidate_path_sha256"]))
        matched_associations += len(evidence_candidates)
        covered_candidates.update(evidence_candidates)
        missing_candidates = sorted(set(candidate_hashes) - evidence_candidates)
        gaps.append(
            {
                "source_path_sha256": source_id,
                "candidate_count": len(candidate_hashes),
                "planning_candidate_count": source["planning_candidate_count"],
                "other_candidate_count": source["other_candidate_count"],
                "beyond_first_three_candidate_count": source["beyond_first_three_candidate_count"],
                "candidate_path_sha256": candidate_hashes,
                "planning_candidate_path_sha256": source["planning_candidate_path_sha256"],
                "other_candidate_path_sha256": source["other_candidate_path_sha256"],
                "beyond_first_three_candidate_path_sha256": source[
                    "beyond_first_three_candidate_path_sha256"
                ],
                "missing_candidate_path_sha256": missing_candidates,
                "evidence_status": (
                    "PENDING_EVIDENCE"
                    if evidence_entry is None
                    else "PARTIAL_EVIDENCE"
                    if missing_candidates
                    else "EVIDENCE_ALIGNED"
                ),
            }
        )
    pending_count = sum(item["evidence_status"] != "EVIDENCE_ALIGNED" for item in gaps)
    evidence_status = (
        "NOT_PROVIDED" if evidence is None else "PENDING" if pending_count else "ALIGNED"
    )
    return {
        "schema_version": 1,
        "status": clean_impact["status"],
        "evidence_status": evidence_status,
        "output_mode": "HASH_PATHS",
        "input_impact_sha256": expected_impact_sha256,
        "input_report_sha256": clean_impact["input_report_sha256"],
        "index_sha256": clean_impact["index_sha256"],
        "scope": clean_impact["scope"],
        "observed_at": clean_impact["observed_at"],
        "coverage": clean_impact["coverage"],
        "disposition": "NO_RELEASE_AUTHORIZED",
        "counts": {
            **clean_impact["counts"],
            "shared_source_count": shared_source_count,
            "shared_nonplanning_source_count": shared_nonplanning_source_count,
            "matched_shared_source_candidate_association_count": matched_associations,
            "covered_candidate_count": len(covered_candidates),
            "pending_shared_source_count": pending_count,
        },
        "missing_reference_source_roots_sha256": clean_impact[
            "missing_reference_source_roots_sha256"
        ],
        "unknown_candidate_path_sha256": clean_impact["unknown_candidate_path_sha256"],
        "evidence_sha256": evidence_sha256,
        "evidence_entries": evidence_entries,
        "common_source_gaps": gaps,
        "hash_semantics": {
            "source_path_sha256": "遮罩索引中來源路徑的識別雜湊；只用來連接 impact。",
            "source_content_sha256": "獨立佐證所指來源內容的雜湊；不作為路徑或候選連接鍵。",
            "evidence_sha256": "本次佐證 JSON 位元組的固定 SHA-256。",
        },
    }


def build_reference_source_requests(source_gap_report: object) -> dict[str, Any]:
    """Order masked source requests by marginal candidate coverage, never release."""
    if not isinstance(source_gap_report, dict):
        raise ArchiveError("source gap report 必須是 JSON 物件")
    report = cast(dict[str, Any], source_gap_report)
    gaps = report.get("common_source_gaps")
    counts = report.get("counts")
    roots = report.get("missing_reference_source_roots_sha256")
    if not isinstance(gaps, list) or not isinstance(counts, dict) or not isinstance(roots, list):
        raise ArchiveError("source gap report 欄位格式錯誤")
    gap_rows = cast(list[Any], gaps)
    count_values = cast(dict[str, Any], counts)
    root_hashes = cast(list[Any], roots)
    if any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in root_hashes):
        raise ArchiveError("source request missing-root hash is invalid")

    pending: list[dict[str, Any]] = []
    for raw_gap in gap_rows:
        if not isinstance(raw_gap, dict):
            raise ArchiveError("source gap row 格式錯誤")
        gap = cast(dict[str, Any], raw_gap)
        if gap.get("evidence_status") == "EVIDENCE_ALIGNED":
            continue
        source_hash = gap.get("source_path_sha256")
        missing = gap.get("missing_candidate_path_sha256")
        other = gap.get("other_candidate_path_sha256")
        if (
            not isinstance(source_hash, str)
            or not _SHA256_RE.fullmatch(source_hash)
            or not isinstance(missing, list)
            or not isinstance(other, list)
        ):
            raise ArchiveError("source request hash fields are invalid")
        missing_values = cast(list[Any], missing)
        other_values = cast(list[Any], other)
        if any(
            not isinstance(item, str) or not _SHA256_RE.fullmatch(item)
            for item in [*missing_values, *other_values]
        ):
            raise ArchiveError("source request candidate hash is invalid")
        missing_hashes = [cast(str, item) for item in missing_values]
        other_hashes = [cast(str, item) for item in other_values]
        if len(set(missing_hashes)) != len(missing_hashes) or len(set(other_hashes)) != len(
            other_hashes
        ):
            raise ArchiveError("source request candidate hashes contain duplicates")
        pending.append(
            {
                "source_path_sha256": source_hash,
                "missing_candidate_path_sha256": sorted(missing_hashes),
                "other_candidate_path_sha256": sorted(set(other_hashes) & set(missing_hashes)),
            }
        )

    unlisted: set[str] = set()
    requests: list[dict[str, Any]] = []
    while pending:
        ranked: list[tuple[int, int, int, str, dict[str, Any]]] = []
        for item in pending:
            missing = set(cast(list[str], item["missing_candidate_path_sha256"]))
            other = set(cast(list[str], item["other_candidate_path_sha256"]))
            new_candidates = missing - unlisted
            new_nonplanning = other - unlisted
            ranked.append(
                (
                    -len(new_nonplanning),
                    -len(new_candidates),
                    -len(missing),
                    cast(str, item["source_path_sha256"]),
                    item,
                )
            )
        _, _, _, _, selected = min(ranked, key=lambda row: row[:4])
        missing = set(cast(list[str], selected["missing_candidate_path_sha256"]))
        other = set(cast(list[str], selected["other_candidate_path_sha256"]))
        incremental = missing - unlisted
        incremental_nonplanning = other - unlisted
        unlisted.update(missing)
        requests.append(
            {
                "request_number": len(requests) + 1,
                "source_path_sha256": selected["source_path_sha256"],
                "incremental_nonplanning_candidate_count": len(incremental_nonplanning),
                "incremental_candidate_count": len(incremental),
                "cumulative_unique_candidate_count": len(unlisted),
                "remaining_candidate_association_count": len(missing),
                "missing_candidate_path_sha256": sorted(missing),
            }
        )
        pending.remove(selected)

    output = {
        "schema_version": 1,
        "status": report.get("status"),
        "evidence_status": report.get("evidence_status"),
        "output_mode": "HASH_PATHS",
        "input_impact_sha256": report.get("input_impact_sha256"),
        "disposition": "NO_RELEASE_AUTHORIZED",
        "counts": {
            "request_count": len(requests),
            "incremental_candidate_count": len(unlisted),
            "remaining_candidate_association_count": sum(
                item["remaining_candidate_association_count"] for item in requests
            ),
            "pending_shared_source_count": count_values.get("pending_shared_source_count"),
            "covered_candidate_count": count_values.get("covered_candidate_count"),
            "missing_reference_source_root_count": len(root_hashes),
        },
        "missing_reference_source_roots_sha256": root_hashes,
        "requests": requests,
    }
    return cast(dict[str, Any], json.loads(json.dumps(output, sort_keys=True)))


def _validated_candidate_coverage_report(coverage_report: object) -> dict[str, Any]:
    """Validate and canonicalize the masked per-candidate coverage snapshot."""
    fields = {
        "schema_version",
        "input_impact_sha256",
        "index_sha256",
        "evidence_sha256",
        "scope",
        "coverage",
        "status",
        "observed_at",
        "output_mode",
        "disposition",
        "missing_reference_source_roots_sha256",
        "counts",
        "candidates",
    }
    if not isinstance(coverage_report, dict):
        raise ArchiveError("candidate coverage 必須是 JSON 物件")
    report = cast(dict[str, Any], coverage_report)
    if set(report) != fields:
        raise ArchiveError("candidate coverage 欄位不符")
    if type(report["schema_version"]) is not int or report["schema_version"] != 1:
        raise ArchiveError("candidate coverage schema_version 不符")
    if (
        report["scope"] != "INDEX_ONLY"
        or report["output_mode"] != "HASH_PATHS"
        or report["disposition"] != "NO_RELEASE_AUTHORIZED"
    ):
        raise ArchiveError("candidate coverage scope/output/disposition 不符")
    if not isinstance(report["status"], str) or not isinstance(report["coverage"], str):
        raise ArchiveError("candidate coverage status 欄位格式錯誤")
    _aware_timestamp(report["observed_at"], "candidate coverage observed_at")
    input_impact_sha256 = _sha256_value(report["input_impact_sha256"], "input_impact_sha256")
    index_sha256 = _sha256_value(report["index_sha256"], "index_sha256")
    evidence_sha256 = report["evidence_sha256"]
    if evidence_sha256 is not None:
        evidence_sha256 = _sha256_value(evidence_sha256, "evidence_sha256")

    roots = _sha256_set(
        report["missing_reference_source_roots_sha256"],
        "missing_reference_source_roots_sha256",
    )
    raw_counts = report["counts"]
    count_fields = {
        "candidate_count",
        "unique_source_count",
        "singleton_source_count",
        "expected",
        "matched",
        "missing",
        "missing_reference_source_root_count",
    }
    if not isinstance(raw_counts, dict):
        raise ArchiveError("candidate coverage counts 欄位不符")
    counts = cast(dict[str, Any], raw_counts)
    if set(counts) != count_fields:
        raise ArchiveError("candidate coverage counts 欄位不符")
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise ArchiveError("candidate coverage counts 必須是非負整數")
    if counts["missing_reference_source_root_count"] != len(roots):
        raise ArchiveError("candidate coverage missing-root count 不符")

    raw_candidates = report["candidates"]
    if not isinstance(raw_candidates, list):
        raise ArchiveError("candidate coverage candidates 必須是陣列")
    candidate_fields = {
        "candidate_path_sha256",
        "expected",
        "matched",
        "missing",
        "matched_source_path_sha256",
        "missing_source_path_sha256",
        "has_evidence",
        "listed_status",
    }
    candidates: list[dict[str, Any]] = []
    seen_candidates: set[str] = set()
    source_counts: dict[str, int] = {}
    expected_total = 0
    matched_total = 0
    missing_total = 0
    for raw_candidate in cast(list[Any], raw_candidates):
        if not isinstance(raw_candidate, dict):
            raise ArchiveError("candidate coverage row 欄位不符")
        candidate = cast(dict[str, Any], raw_candidate)
        if set(candidate) != candidate_fields:
            raise ArchiveError("candidate coverage row 欄位不符")
        candidate_id = _sha256_value(candidate["candidate_path_sha256"], "candidate_path_sha256")
        if candidate_id in seen_candidates:
            raise ArchiveError("candidate coverage contains duplicate candidate")
        seen_candidates.add(candidate_id)
        numbers = (candidate["expected"], candidate["matched"], candidate["missing"])
        if any(type(value) is not int or value < 0 for value in numbers):
            raise ArchiveError("candidate coverage row counts must be non-negative integers")
        matched_sources = _sha256_set(
            candidate["matched_source_path_sha256"], "matched_source_path_sha256"
        )
        missing_sources = _sha256_set(
            candidate["missing_source_path_sha256"], "missing_source_path_sha256"
        )
        if set(matched_sources) & set(missing_sources):
            raise ArchiveError("candidate coverage matched/missing source overlap")
        if (
            candidate["expected"] != len(matched_sources) + len(missing_sources)
            or candidate["matched"] != len(matched_sources)
            or candidate["missing"] != len(missing_sources)
        ):
            raise ArchiveError("candidate coverage row counts do not match source ids")
        if type(candidate["has_evidence"]) is not bool:
            raise ArchiveError("candidate coverage has_evidence must be boolean")
        expected_status = (
            "NO_LISTED_SOURCES"
            if candidate["expected"] == 0
            else "ALL_LISTED_MATCHED"
            if candidate["missing"] == 0
            else "PARTIAL"
            if candidate["matched"]
            else "NO_EVIDENCE"
        )
        if (
            candidate["has_evidence"] != bool(matched_sources)
            or candidate["listed_status"] != expected_status
        ):
            raise ArchiveError("candidate coverage evidence status does not match source ids")
        for source_id in [*matched_sources, *missing_sources]:
            source_counts[source_id] = source_counts.get(source_id, 0) + 1
        expected_total += candidate["expected"]
        matched_total += candidate["matched"]
        missing_total += candidate["missing"]
        candidates.append(
            {
                "candidate_path_sha256": candidate_id,
                "expected": candidate["expected"],
                "matched": candidate["matched"],
                "missing": candidate["missing"],
                "matched_source_path_sha256": matched_sources,
                "missing_source_path_sha256": missing_sources,
                "has_evidence": candidate["has_evidence"],
                "listed_status": expected_status,
            }
        )

    if (
        counts["candidate_count"] != len(candidates)
        or counts["unique_source_count"] != len(source_counts)
        or counts["singleton_source_count"] != sum(value == 1 for value in source_counts.values())
        or counts["expected"] != expected_total
        or counts["matched"] != matched_total
        or counts["missing"] != missing_total
    ):
        raise ArchiveError("candidate coverage aggregate counts do not match rows")

    normalized = {
        "schema_version": 1,
        "input_impact_sha256": input_impact_sha256,
        "index_sha256": index_sha256,
        "evidence_sha256": evidence_sha256,
        "scope": report["scope"],
        "coverage": report["coverage"],
        "status": report["status"],
        "observed_at": report["observed_at"],
        "output_mode": report["output_mode"],
        "disposition": report["disposition"],
        "missing_reference_source_roots_sha256": roots,
        "counts": dict(counts),
        "candidates": sorted(candidates, key=lambda item: item["candidate_path_sha256"]),
    }
    return cast(dict[str, Any], _json_safe(normalized))


def build_complete_reference_source_requests(coverage_report: object) -> dict[str, Any]:
    """List missing masked sources and hypothetical candidate completion milestones."""
    report = _validated_candidate_coverage_report(coverage_report)
    source_candidates: dict[str, set[str]] = {}
    requestable_candidates: set[str] = set()
    no_source_candidates: list[str] = []
    originally_complete_candidates: set[str] = set()
    originally_partial_candidates: set[str] = set()
    originally_no_evidence_candidates: set[str] = set()
    remaining_sources_by_candidate: dict[str, int] = {}
    all_candidates = {cast(str, item["candidate_path_sha256"]) for item in report["candidates"]}
    missing_pairs: set[tuple[str, str]] = set()
    for candidate in report["candidates"]:
        candidate_id = cast(str, candidate["candidate_path_sha256"])
        missing_sources = cast(list[str], candidate["missing_source_path_sha256"])
        if candidate["listed_status"] == "ALL_LISTED_MATCHED":
            originally_complete_candidates.add(candidate_id)
        elif candidate["listed_status"] == "PARTIAL":
            originally_partial_candidates.add(candidate_id)
        elif candidate["listed_status"] == "NO_EVIDENCE":
            originally_no_evidence_candidates.add(candidate_id)
        if candidate["listed_status"] == "NO_LISTED_SOURCES":
            no_source_candidates.append(candidate_id)
        if missing_sources:
            remaining_sources_by_candidate[candidate_id] = len(missing_sources)
        for source_id in missing_sources:
            pair = (candidate_id, source_id)
            if pair in missing_pairs:
                raise ArchiveError("candidate coverage contains duplicate missing pair")
            missing_pairs.add(pair)
            requestable_candidates.add(candidate_id)
            source_candidates.setdefault(source_id, set()).add(candidate_id)

    pending = dict(source_candidates)
    requested_pairs: set[tuple[str, str]] = set()
    supplemented_candidates: set[str] = set()
    assumed_completed_candidates: set[str] = set()
    requests: list[dict[str, Any]] = []
    while pending:
        ranked = [
            (
                -len(candidate_ids - supplemented_candidates),
                -len(candidate_ids),
                source_id,
            )
            for source_id, candidate_ids in pending.items()
        ]
        _, _, selected_source = min(ranked)
        selected_candidates = pending.pop(selected_source)
        newly_supplemented = selected_candidates - supplemented_candidates
        supplemented_candidates.update(selected_candidates)
        selected_pairs = {(candidate_id, selected_source) for candidate_id in selected_candidates}
        if not selected_pairs <= missing_pairs or selected_pairs & requested_pairs:
            raise ArchiveError("complete source requests contain a repeated or unexpected pair")
        requested_pairs.update(selected_pairs)
        newly_completed: set[str] = set()
        for candidate_id in selected_candidates:
            remaining_sources = remaining_sources_by_candidate[candidate_id]
            if remaining_sources <= 0:
                raise ArchiveError("complete source request would complete a candidate twice")
            remaining_sources_by_candidate[candidate_id] = remaining_sources - 1
            if remaining_sources == 1:
                newly_completed.add(candidate_id)
        assumed_completed_candidates.update(newly_completed)
        requests.append(
            {
                "request_number": len(requests) + 1,
                "source_path_sha256": selected_source,
                "missing_candidate_count": len(selected_candidates),
                "missing_candidate_path_sha256": sorted(selected_candidates),
                "newly_supplemented_candidate_count": len(newly_supplemented),
                "cumulative_supplemented_candidate_count": len(supplemented_candidates),
                "remaining_candidate_count": len(
                    (requestable_candidates - supplemented_candidates) | set(no_source_candidates)
                ),
                "assumed_newly_completed_candidate_count": len(newly_completed),
                "assumed_cumulative_completed_candidate_count": len(assumed_completed_candidates),
                "remaining_source_candidate_count": sum(
                    remaining > 0 for remaining in remaining_sources_by_candidate.values()
                ),
                "missing_association_count": len(selected_pairs),
                "remaining_missing_association_count": len(missing_pairs - requested_pairs),
            }
        )

    if requested_pairs != missing_pairs:
        raise ArchiveError("complete source request plan does not cover each missing pair once")
    output = {
        "schema_version": 1,
        "status": report["status"],
        "coverage": report["coverage"],
        "observed_at": report["observed_at"],
        "output_mode": "COMPLETE_SOURCE_REQUESTS",
        "input_impact_sha256": report["input_impact_sha256"],
        "index_sha256": report["index_sha256"],
        "candidate_coverage_sha256": None,
        "disposition": "NO_RELEASE_AUTHORIZED",
        "planning_assumption": (
            "排序沿用原規則；補滿里程碑假設每個來源都能補齊其列出的缺漏關聯，所有新增與累計補滿均為規劃值，不是已取得來源證明，也不宣稱全域最優。"
        ),
        "counts": {
            "candidate_count": len(all_candidates),
            "unique_source_count": report["counts"]["unique_source_count"],
            "singleton_source_count": report["counts"]["singleton_source_count"],
            "expected_association_count": report["counts"]["expected"],
            "matched_association_count": report["counts"]["matched"],
            "missing_association_count": report["counts"]["missing"],
            "unique_missing_source_count": len(source_candidates),
            "requestable_candidate_count": len(requestable_candidates),
            "unrequestable_no_source_candidate_count": len(no_source_candidates),
            "missing_reference_source_root_count": len(
                report["missing_reference_source_roots_sha256"]
            ),
            "request_count": len(requests),
            "planned_supplemented_candidate_count": len(supplemented_candidates),
            "remaining_candidate_count": len(
                (requestable_candidates - supplemented_candidates) | set(no_source_candidates)
            ),
            "originally_complete_candidate_count": len(originally_complete_candidates),
            "originally_partial_candidate_count": len(originally_partial_candidates),
            "originally_no_evidence_candidate_count": len(originally_no_evidence_candidates),
            "no_listed_source_candidate_count": len(no_source_candidates),
            "assumed_newly_completed_candidate_count": len(assumed_completed_candidates),
            "assumed_total_completed_candidate_count": len(
                originally_complete_candidates | assumed_completed_candidates
            ),
            "remaining_source_candidate_count": sum(
                remaining > 0 for remaining in remaining_sources_by_candidate.values()
            ),
        },
        "missing_reference_source_roots_sha256": report["missing_reference_source_roots_sha256"],
        "unrequestable_no_source_candidate_path_sha256": sorted(no_source_candidates),
        "requests": requests,
    }
    return cast(dict[str, Any], _json_safe(output))


def write_complete_reference_source_requests(
    impact_path: Path,
    impact_sha256: str,
    coverage_path: Path,
    coverage_sha256: str,
    output: Path,
) -> None:
    """Verify a pinned coverage file against its impact, then write one masked plan."""
    try:
        impact_payload = _read_pinned_regular_file(impact_path, "impact")
        actual_impact_sha256 = hashlib.sha256(impact_payload).hexdigest()
        if actual_impact_sha256 != _sha256_value(impact_sha256, "impact_sha256"):
            raise ArchiveError("impact SHA-256 不符")
        coverage_payload = _read_pinned_regular_file(coverage_path, "candidate coverage")
        actual_coverage_sha256 = hashlib.sha256(coverage_payload).hexdigest()
        if actual_coverage_sha256 != _sha256_value(coverage_sha256, "coverage_sha256"):
            raise ArchiveError("candidate coverage SHA-256 不符")

        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            value: dict[str, Any] = {}
            for key, item in pairs:
                if key in value:
                    raise ArchiveError("輸入含重複 JSON key")
                value[key] = item
            return value

        impact_data = json.loads(impact_payload, object_pairs_hook=unique_object)
        coverage_data = json.loads(coverage_payload, object_pairs_hook=unique_object)
        recomputed = build_reference_source_gaps(
            impact_data, actual_impact_sha256, candidate_coverage=True
        )
        normalized_coverage = _validated_candidate_coverage_report(coverage_data)
        normalized_recomputed = _validated_candidate_coverage_report(recomputed)
        if _json_safe(normalized_coverage) != _json_safe(normalized_recomputed):
            raise ArchiveError("candidate coverage does not match the pinned impact")
        requests = build_complete_reference_source_requests(normalized_coverage)
        requests["candidate_coverage_sha256"] = actual_coverage_sha256
        requests = cast(dict[str, Any], _json_safe(requests))

        if hashlib.sha256(_read_pinned_regular_file(impact_path, "impact")).hexdigest() != (
            actual_impact_sha256
        ):
            raise ArchiveError("產生補件清單期間 impact 已變動")
        if (
            hashlib.sha256(
                _read_pinned_regular_file(coverage_path, "candidate coverage")
            ).hexdigest()
            != actual_coverage_sha256
        ):
            raise ArchiveError("產生補件清單期間 candidate coverage 已變動")
        if not output.is_absolute() or output.is_symlink():
            raise ArchiveError("output 必須是絕對且非 symlink 路徑")
        fd = os.open(
            output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(
                json.dumps(_json_safe(requests), ensure_ascii=False, sort_keys=True, indent=2)
                + "\n"
            )
            stream.flush()
            os.fsync(stream.fileno())
    except (ValueError, OSError) as exc:
        raise ArchiveError(f"無法產生完整離線來源補件清單：{exc}") from exc


def write_reference_source_gaps(
    impact_path: Path,
    impact_sha256: str,
    evidence_path: Path | None,
    evidence_sha256: str | None,
    output: Path,
    requests_output: Path | None = None,
    *,
    candidate_coverage: bool = False,
) -> None:
    """Validate pinned masked inputs and exclusively write a hashed-only report."""
    try:
        impact_payload = _read_pinned_regular_file(impact_path, "impact")
        actual_impact_sha256 = hashlib.sha256(impact_payload).hexdigest()
        if actual_impact_sha256 != _sha256_value(impact_sha256, "impact_sha256"):
            raise ArchiveError("impact SHA-256 不符")

        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            value: dict[str, Any] = {}
            for key, item in pairs:
                if key in value:
                    raise ArchiveError("輸入含重複 JSON key")
                value[key] = item
            return value

        impact_data = json.loads(impact_payload, object_pairs_hook=unique_object)
        evidence_data: object | None = None
        actual_evidence_sha256: str | None = None
        if evidence_path is not None:
            if evidence_sha256 is None:
                raise ArchiveError("提供 evidence 時必須固定 evidence SHA-256")
            evidence_payload = _read_pinned_regular_file(evidence_path, "evidence")
            actual_evidence_sha256 = hashlib.sha256(evidence_payload).hexdigest()
            if actual_evidence_sha256 != _sha256_value(evidence_sha256, "evidence_sha256"):
                raise ArchiveError("evidence SHA-256 不符")
            evidence_data = json.loads(evidence_payload, object_pairs_hook=unique_object)
        elif evidence_sha256 is not None:
            raise ArchiveError("未提供 evidence 時不可提供 evidence SHA-256")

        report = build_reference_source_gaps(
            impact_data,
            actual_impact_sha256,
            evidence=evidence_data,
            evidence_sha256=actual_evidence_sha256,
            candidate_coverage=candidate_coverage,
        )
        outputs = [(output, report)]
        if requests_output is not None:
            if candidate_coverage:
                raise ArchiveError("requests-output requires the shared-source report")
            if requests_output == output:
                raise ArchiveError("output and requests_output must differ")
            outputs.append((requests_output, build_reference_source_requests(report)))
        else:
            if (
                hashlib.sha256(_read_pinned_regular_file(impact_path, "impact")).hexdigest()
                != actual_impact_sha256
            ):
                raise ArchiveError("產生佐證報告期間 impact 已變動")
            if evidence_path is not None and (
                hashlib.sha256(_read_pinned_regular_file(evidence_path, "evidence")).hexdigest()
                != actual_evidence_sha256
            ):
                raise ArchiveError("產生佐證報告期間 evidence 已變動")
        for destination, _ in outputs:
            if not destination.is_absolute() or destination.is_symlink():
                raise ArchiveError("output 必須是絕對且非 symlink 路徑")
            if os.path.lexists(destination):
                raise ArchiveError("output already exists")
        for destination, value in outputs:
            fd = os.open(
                destination,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(
                    json.dumps(_json_safe(value), ensure_ascii=False, sort_keys=True, indent=2)
                    + "\n"
                )
                stream.flush()
                os.fsync(stream.fileno())
    except (ValueError, OSError) as exc:
        raise ArchiveError(f"無法產生離線來源佐證報告：{exc}") from exc


def record_map(index: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    records = index.get("records")
    if not isinstance(records, list):
        raise ArchiveError("索引 records 格式錯誤")
    typed_records = cast(list[dict[str, Any]], records)
    return {str(item["path"]): item for item in typed_records}


def _remote_path(batch_name: str, child: str) -> str:
    parent = _archive_parent.rstrip("/")
    separator = "" if parent.endswith(":") else "/"
    return f"{parent}{separator}{batch_name}/{child}"


def _tar_command(path: Path, tar: str = "tar") -> list[str]:
    return [tar, "-cf", "-", "-C", str(path.parent), path.name]


def _stream_to_rclone(
    source_path: Path,
    destination: str,
    *,
    rclone: str,
    tar: str,
    progress: Progress,
) -> tuple[str, int]:
    check_space()
    tar_process = subprocess.Popen(_tar_command(source_path, tar), stdout=subprocess.PIPE)
    if tar_process.stdout is None:
        tar_process.kill()
        raise ArchiveError("tar 沒有提供 stdout")
    rclone_process = subprocess.Popen(
        [rclone, "rcat", destination, *_rclone_flags(upload=True)],
        stdin=subprocess.PIPE,
    )
    if rclone_process.stdin is None:
        tar_process.kill()
        rclone_process.kill()
        raise ArchiveError("rclone rcat 沒有提供 stdin")
    digest = hashlib.sha256()
    sent_bytes = 0
    last_space_check = time.monotonic()
    try:
        while block := tar_process.stdout.read(1024 * 1024):
            digest.update(block)
            rclone_process.stdin.write(block)
            sent_bytes += len(block)
            now = time.monotonic()
            if now - last_space_check >= 60:
                check_space()
                progress.update(
                    f"UPLOAD_STREAM path={source_path} remote={destination}",
                    sent_bytes=progress.uploaded_bytes + sent_bytes,
                )
                last_space_check = now
    except (BrokenPipeError, OSError, ArchiveError) as exc:
        for process in (tar_process, rclone_process):
            if process.poll() is None:
                process.terminate()
        for process in (tar_process, rclone_process):
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        raise ArchiveError(f"串流上傳中止：{source_path}：{exc}") from exc
    finally:
        rclone_process.stdin.close()
        tar_process.stdout.close()
    tar_rc = tar_process.wait()
    rclone_rc = rclone_process.wait()
    if tar_rc != 0 or rclone_rc != 0:
        raise ArchiveError(
            f"串流上傳失敗：tar_rc={tar_rc} rclone_rc={rclone_rc} path={source_path}"
        )
    return digest.hexdigest(), sent_bytes


def _remote_list(rclone: str, remote: str) -> set[str]:
    result = _run(
        [
            rclone,
            "lsf",
            remote,
            "--files-only",
            "--max-depth",
            "1",
            *_rclone_flags(),
        ],
        timeout=300,
    )
    if result.returncode not in {0, 3}:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise ArchiveError(f"無法列出雲端批次內容：{remote}：{stderr}")
    return {
        line.strip()
        for line in result.stdout.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    }


def _ensure_batch_folder(rclone: str, batch_name: str, *, exists_ok: bool) -> None:
    parent_list = _run(
        [
            rclone,
            "lsf",
            _archive_parent,
            "--dirs-only",
            "--max-depth",
            "1",
            *_rclone_flags(),
        ],
        timeout=300,
    )
    if parent_list.returncode not in {0, 3}:
        stderr = parent_list.stderr.decode("utf-8", errors="replace").strip()
        raise ArchiveError(f"無法列出雲端封存根目錄：{stderr}")
    folders = {
        line.strip().rstrip("/")
        for line in parent_list.stdout.decode("utf-8", errors="replace").splitlines()
    }
    if batch_name in folders:
        if not exists_ok:
            raise ArchiveError(f"雲端批次資料夾已存在，拒絕覆寫：{batch_name}")
        return
    remote = _remote_path(batch_name, "files")
    result = _run(
        [rclone, "mkdir", remote, *_rclone_flags()],
        timeout=300,
    )
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise ArchiveError(f"建立雲端目錄失敗：{remote}：{stderr}")


def _verify_stream(
    remote_path: str,
    *,
    rclone: str,
    tar: str,
    progress: Progress,
) -> tuple[str, int, int, int]:
    check_space()
    rclone_process = subprocess.Popen(
        [rclone, "cat", remote_path, *_rclone_flags()],
        stdout=subprocess.PIPE,
    )
    if rclone_process.stdout is None:
        rclone_process.kill()
        raise ArchiveError("rclone cat 沒有提供 stdout")
    tar_process = subprocess.Popen([tar, "-tf", "-"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    if tar_process.stdin is None or tar_process.stdout is None:
        rclone_process.kill()
        tar_process.kill()
        raise ArchiveError("tar -t 沒有建立標準串流")
    tar_stdin = tar_process.stdin
    tar_stdout = tar_process.stdout
    rclone_stdout = rclone_process.stdout
    digest = hashlib.sha256()
    stream_bytes = 0
    pump_error: list[Exception] = []
    last_progress = time.monotonic()

    def pump() -> None:
        nonlocal stream_bytes, last_progress
        try:
            while block := rclone_stdout.read(1024 * 1024):
                digest.update(block)
                stream_bytes += len(block)
                tar_stdin.write(block)
                now = time.monotonic()
                if now - last_progress >= 60:
                    check_space()
                    progress.update(
                        f"VERIFY_STREAM remote={remote_path} remote_stream_bytes={stream_bytes}"
                    )
                    last_progress = now
        except (BrokenPipeError, OSError) as exc:
            pump_error.append(exc)
        finally:
            tar_stdin.close()
            rclone_stdout.close()

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    member_count = 0
    file_count = 0
    while line := tar_stdout.readline():
        member_count += 1
        if not line.rstrip(b"\r\n").endswith(b"/"):
            file_count += 1
    thread.join()
    tar_stdout.close()
    rclone_rc = rclone_process.wait()
    tar_rc = tar_process.wait()
    if pump_error or rclone_rc != 0 or tar_rc != 0:
        raise ArchiveError(
            f"雲端串流核對失敗：rclone_rc={rclone_rc} tar_rc={tar_rc} "
            f"error={pump_error[0] if pump_error else 'none'} remote={remote_path}"
        )
    progress.update(
        f"VERIFY_STREAM_DONE remote={remote_path} "
        f"remote_stream_bytes={stream_bytes} members={member_count}",
        force=True,
    )
    return digest.hexdigest(), stream_bytes, file_count, member_count


def upload_selection(
    selection_path: Path,
    *,
    index_path: Path,
    output_dir: Path,
    rclone: str = "rclone",
    tar: str = "tar",
) -> dict[str, Any]:
    index = load_index(index_path)
    _configure_remote_from_index(index)
    records = record_map(index)
    selected_paths = _selection_paths(selection_path)
    if not selected_paths:
        raise ArchiveError(f"上傳清單是空的：{selection_path}")
    if len(selected_paths) != len(set(selected_paths)):
        raise ArchiveError(f"上傳清單有重複路徑：{selection_path}")
    selection_doc = read_json(selection_path)
    batch_id = str(selection_doc.get("batch_id", ""))
    batch_name = str(selection_doc.get("batch_name", ""))
    if not batch_id or not batch_name:
        raise ArchiveError(f"批次清單缺少 batch_id 或 batch_name：{selection_path}")
    selected_records: list[dict[str, Any]] = []
    for path_string in selected_paths:
        record = records.get(path_string)
        if record is None or record.get("category") not in ARCHIVEABLE_CATEGORIES:
            raise ArchiveError(f"上傳清單含不允許的分類：{path_string}")
        if record.get("batch_id") != batch_id or record.get("batch_name") != batch_name:
            raise ArchiveError(f"路徑不屬於指定批次：{path_string}")
        selected_records.append(record)
    planned_private_bytes = sum(int(item["private_bytes"]) for item in selected_records)
    if planned_private_bytes > MAX_BATCH_BYTES:
        raise ArchiveError(f"批次私有大小超過 5 GiB：{planned_private_bytes} > {MAX_BATCH_BYTES}")
    for record in selected_records:
        record["verify_status"] = None
        record["upload_status"] = "RECHECKING"
    write_json(index_path, index)
    _ensure_batch_folder(rclone, batch_name, exists_ok=True)
    progress = Progress(output_dir)
    progress.update(
        f"UPLOAD_BATCH_START batch={batch_name} selected={len(selected_paths)}", force=True
    )

    for path_string in selected_paths:
        record = records.get(path_string)
        if record is None:
            raise ArchiveError(f"清單路徑不在索引：{path_string}")
        if record.get("category") not in ARCHIVEABLE_CATEGORIES:
            raise ArchiveError(f"selection contains a forbidden category: {path_string}")
        source_path = Path(path_string)
        if not source_path.is_dir() or source_path.is_symlink():
            record["upload_status"] = "BLOCKED_SOURCE_MISSING"
            record["verify_status"] = None
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise ArchiveError(f"封存來源已不存在或不是實體目錄：{source_path}")
        try:
            source_stats_before = walk_tree(source_path, progress=progress)
        except ArchiveError:
            record["upload_status"] = "BLOCKED_SOURCE_UNREADABLE"
            record["verify_status"] = None
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise
        if (
            source_stats_before.member_count != int(record.get("tar_member_count", -1))
            or source_stats_before.file_count != int(record.get("file_count", -1))
            or source_stats_before.latest_mtime_ns != int(record.get("latest_mtime_ns", -1))
            or source_stats_before.signature != record.get("tree_signature")
        ):
            record["upload_status"] = "BLOCKED_SOURCE_CHANGED"
            record["verify_status"] = None
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise ArchiveError(f"source changed since classification: {source_path}")
        archive_filename = str(record.get("archive_filename") or "")
        if not archive_filename:
            slug = re.sub(r"[^A-Za-z0-9._-]+", "_", source_path.name).strip("._") or "directory"
            short = hashlib.sha256(path_string.encode("utf-8")).hexdigest()[:10]
            root_label = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(str(record["root_path"])).name)
            archive_filename = f"{root_label}__{slug}__{short}.tar"
        files_remote = _remote_path(batch_name, "files")
        existing = _remote_list(rclone, files_remote)
        attempts = cast(list[dict[str, Any]], record.get("remote_attempts") or [])
        remote_filename = archive_filename
        if remote_filename in existing and record.get("sha256"):
            remote_path = _remote_path(batch_name, f"files/{remote_filename}")
            try:
                found_sha, found_bytes, found_files, found_members = _verify_stream(
                    remote_path, rclone=rclone, tar=tar, progress=progress
                )
            except ArchiveError:
                found_sha = ""
                found_bytes = found_files = found_members = -1
            if (
                found_sha == record.get("sha256")
                and found_bytes == record.get("stream_bytes")
                and found_files == record.get("file_count")
                and found_members == record.get("tar_member_count")
            ):
                record.update(
                    {
                        "cloud_path": remote_path,
                        "verify_status": "PASS",
                        "upload_status": "VERIFIED_EXISTING",
                    }
                )
                write_json(index_path, index)
                progress.update(f"UPLOAD_SKIP_REVERIFIED path={path_string}", force=True)
                continue
        attempt = 0
        while remote_filename in existing:
            attempts.append({"filename": remote_filename, "status": "EXISTS_UNVERIFIED"})
            attempt += 1
            remote_filename = f"{Path(archive_filename).stem}.retry{attempt:02d}.tar"
        remote_path = _remote_path(batch_name, f"files/{remote_filename}")
        try:
            digest, stream_bytes = _stream_to_rclone(
                source_path, remote_path, rclone=rclone, tar=tar, progress=progress
            )
            source_stats_after = walk_tree(source_path, progress=progress)
            if source_stats_after != source_stats_before:
                raise ArchiveError(f"source changed during upload: {source_path}")
        except ArchiveError:
            record["upload_status"] = "UPLOAD_FAILED"
            record["verify_status"] = None
            record["remote_attempts"] = attempts
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise
        record.update(
            {
                "archive_filename": remote_filename,
                "sha256": digest,
                "stream_bytes": stream_bytes,
                "file_count": source_stats_before.file_count,
                "tar_member_count": source_stats_before.member_count,
                "cloud_path": remote_path,
                "restore_command": _restore_command(
                    remote_path,
                    Path(str(record["root_path"])),
                    _drive_root_folder_id,
                ),
                "upload_status": "UPLOADED",
                "verify_status": None,
                "remote_attempts": attempts,
            }
        )
        write_json(index_path, index)
        try:
            verify_sha, verify_bytes, verify_files, verify_members = _verify_stream(
                remote_path, rclone=rclone, tar=tar, progress=progress
            )
        except ArchiveError:
            record["verify_status"] = "FAIL"
            record["upload_status"] = "VERIFY_FAILED"
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise
        expected = {
            "sha256": digest,
            "stream_bytes": stream_bytes,
            "file_count": source_stats_before.file_count,
            "tar_member_count": source_stats_before.member_count,
        }
        observed = {
            "sha256": verify_sha,
            "stream_bytes": verify_bytes,
            "file_count": verify_files,
            "tar_member_count": verify_members,
        }
        if observed != expected:
            record["verify_status"] = "FAIL"
            record["upload_status"] = "VERIFY_FAILED"
            record["verify_observed"] = observed
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise ArchiveError(
                f"上傳後串流核對不符：{path_string} expected={expected} observed={observed}"
            )
        record["verify_status"] = "PASS"
        record["upload_status"] = "VERIFIED"
        write_json(index_path, index)
        progress.uploaded_bytes += stream_bytes
        progress.update(
            f"UPLOAD_COMPLETE path={path_string} remote={remote_path}",
            sent_bytes=progress.uploaded_bytes,
            force=True,
        )

    if selected_records and all(item.get("verify_status") == "PASS" for item in selected_records):
        try:
            _write_batch_metadata(
                output_dir=output_dir / "batches" / batch_id,
                index=index,
                selection_records=selected_records,
                rclone=rclone,
                batch_name=batch_name,
            )
        except ArchiveError:
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise
    write_json(index_path, index)
    return index


def _restore_command(
    remote_path: str,
    original_parent: Path,
    drive_root_folder_id: str | None = DEFAULT_DRIVE_ROOT_ID,
) -> str:
    # ``-k`` keeps existing files, so a restore does not overwrite local data.
    root_flag = (
        f" --drive-root-folder-id {drive_root_folder_id}"
        if drive_root_folder_id is not None
        else ""
    )
    return (
        f"rclone cat {shlex.quote(remote_path)}{root_flag}"
        f" | tar -xkf - -C {shlex.quote(str(original_parent))}"
    )


def verify_selection(
    selection_path: Path,
    *,
    index_path: Path,
    rclone: str,
    tar: str,
    output_dir: Path,
) -> dict[str, Any]:
    index = load_index(index_path)
    _configure_remote_from_index(index)
    records = record_map(index)
    selected_paths = _selection_paths(selection_path)
    selection_doc = read_json(selection_path)
    batch_id = str(selection_doc.get("batch_id", ""))
    batch_name = str(selection_doc.get("batch_name", ""))
    if not batch_id or not batch_name:
        raise ArchiveError(f"批次清單缺少 batch_id 或 batch_name：{selection_path}")
    if len(selected_paths) != len(set(selected_paths)):
        raise ArchiveError(f"核對清單有重複路徑：{selection_path}")
    selected_records: list[dict[str, Any]] = []
    for path in selected_paths:
        record = records.get(path)
        if record is None or record.get("category") not in ARCHIVEABLE_CATEGORIES:
            raise ArchiveError(f"核對清單含不允許的分類：{path}")
        if record.get("batch_id") != batch_id or record.get("batch_name") != batch_name:
            raise ArchiveError(f"路徑不屬於指定批次：{path}")
        record["verify_status"] = "VERIFYING"
        selected_records.append(record)
    if not selected_paths:
        raise ArchiveError(f"核對清單是空的：{selection_path}")
    if sum(int(item["private_bytes"]) for item in selected_records) > MAX_BATCH_BYTES:
        raise ArchiveError(f"核對批次超過 5 GiB：{batch_id}")
    write_json(index_path, index)
    progress = Progress(output_dir)
    for path_string in selected_paths:
        record = records.get(path_string)
        if record is None:
            raise ArchiveError(f"批次路徑不在索引：{path_string}")
        remote_path = record.get("cloud_path")
        if not isinstance(remote_path, str) or not remote_path:
            record["verify_status"] = "FAIL_NO_CLOUD_PATH"
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise ArchiveError(f"索引沒有雲端路徑：{path_string}")
        try:
            digest, stream_bytes, file_count, member_count = _verify_stream(
                remote_path, rclone=rclone, tar=tar, progress=progress
            )
        except ArchiveError:
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise
        expected = {
            "sha256": record.get("sha256"),
            "stream_bytes": record.get("stream_bytes"),
            "file_count": record.get("file_count"),
            "tar_member_count": record.get("tar_member_count"),
        }
        observed = {
            "sha256": digest,
            "stream_bytes": stream_bytes,
            "file_count": file_count,
            "tar_member_count": member_count,
        }
        if observed != expected:
            record["verify_status"] = "FAIL"
            record["upload_status"] = "VERIFY_FAILED"
            record["verify_observed"] = observed
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise ArchiveError(
                f"串流核對不符：{path_string} expected={expected} observed={observed}"
            )
        record["verify_status"] = "PASS"
        record["upload_status"] = "VERIFIED"
        write_json(index_path, index)
        progress.update(f"VERIFY_PASS path={path_string}", force=True)
    if selected_records and all(item.get("verify_status") == "PASS" for item in selected_records):
        try:
            _write_batch_metadata(
                output_dir=output_dir / "batches" / batch_id,
                index=index,
                selection_records=[records[path] for path in selected_paths if path in records],
                rclone=rclone,
                batch_name=batch_name,
            )
        except ArchiveError:
            _invalidate_batch_passes(selected_records)
            write_json(index_path, index)
            raise
    return index


def _invalidate_batch_passes(records: Sequence[dict[str, Any]]) -> None:
    for record in records:
        if record.get("verify_status") == "PASS":
            record["verify_status"] = "BATCH_FAILED"
            record["upload_status"] = "BATCH_FAILED"
        elif record.get("upload_status") == "RECHECKING":
            record["verify_status"] = None
            record["upload_status"] = "PENDING_RETRY"


def _write_batch_metadata(
    *,
    output_dir: Path,
    index: Mapping[str, Any],
    selection_records: Sequence[Mapping[str, Any]],
    rclone: str,
    batch_name: str,
) -> None:
    verified = [
        item
        for item in selection_records
        if item.get("category") in ARCHIVEABLE_CATEGORIES and item.get("verify_status") == "PASS"
    ]
    output_dir.mkdir(parents=True, exist_ok=True)
    catalog_path = output_dir / "CATALOG.csv"
    fields = [
        "original_path",
        "category",
        "private_bytes",
        "archive_filename",
        "sha256",
        "file_count",
        "tar_member_count",
        "cloud_path",
        "restore_command",
        "snapshot_commit",
        "rebuild_method",
        "verify_status",
    ]
    with catalog_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for item in verified:
            writer.writerow(
                {
                    "original_path": item.get("path"),
                    **{name: item.get(name, "") for name in fields if name != "original_path"},
                }
            )
    sums_path = output_dir / "SHA256SUMS"
    sums_path.write_text(
        "".join(f"{item['sha256']}  {item['archive_filename']}\n" for item in verified),
        encoding="utf-8",
    )
    readme_path = output_dir / "README.md"
    readme_path.write_text(
        "\n".join(
            [
                f"# {batch_name}",
                "",
                f"Verified directories: {len(verified)}",
                f"Verified stream bytes: {sum(int(item['stream_bytes']) for item in verified)}",
                f"Planned private bytes: {sum(int(item['private_bytes']) for item in verified)}",
                "",
                "Each `files/*.tar` is a streamed tar archive. Restore a directory with its "
                "`restore_command` from `CATALOG.csv`; `tar -k` preserves any existing "
                "local files.",
                "The SHA-256 values cover the exact tar byte streams. `file_count` excludes "
                "directory entries; `tar_member_count` includes them.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    for local_path in (readme_path, catalog_path, sums_path):
        remote_path = _remote_path(batch_name, local_path.name)
        remote_files = _remote_list(rclone, _remote_path(batch_name, ""))
        if local_path.name in remote_files:
            result = _run(
                [rclone, "cat", remote_path, *_rclone_flags()],
                timeout=300,
            )
            if result.returncode == 0 and result.stdout == local_path.read_bytes():
                continue
            raise ArchiveError(f"雲端 metadata 已存在且內容不同，拒絕覆寫：{remote_path}")
        result = _run(
            [
                rclone,
                "copyto",
                str(local_path),
                remote_path,
                *_rclone_flags(upload=True),
            ],
            timeout=300,
        )
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            raise ArchiveError(f"metadata 上傳失敗：{remote_path}：{stderr}")
        verify = _run(
            [rclone, "cat", remote_path, *_rclone_flags()],
            timeout=300,
        )
        if verify.returncode != 0 or verify.stdout != local_path.read_bytes():
            raise ArchiveError(f"metadata 上傳後核對失敗：{remote_path}")


def recheck_selection(
    batch_path: Path,
    *,
    index_path: Path,
    output_dir: Path,
    repo: Path,
    protected_file: Path,
    launch_agents_dir: Path | None,
    replay_db: Path,
    lsof: str = "lsof",
    ignore_reference_sources: Sequence[str | Path] = (),
) -> dict[str, Any]:
    """Refresh local identity, mutation, use, and reference evidence before deletion."""
    index = load_index(index_path)
    ignored_sources = _normalize_ignored_reference_sources(ignore_reference_sources)
    saved_ignored = index.get("ignored_reference_sources")
    if isinstance(saved_ignored, dict):
        saved_source_map = cast(dict[str, Any], saved_ignored)
        if set(saved_source_map) != set(ignored_sources):
            raise ArchiveError("recheck 的 --ignore-reference-source 必須與 classify 完全相同")
    records = record_map(index)
    selected_paths = _selection_paths(batch_path)
    if len(selected_paths) != len(set(selected_paths)):
        raise ArchiveError(f"重查清單有重複路徑：{batch_path}")
    eligible = [
        records[path]
        for path in selected_paths
        if path in records
        and records[path].get("category") in ARCHIVEABLE_CATEGORIES
        and records[path].get("verify_status") == "PASS"
        and records[path].get("upload_status") in {"VERIFIED", "VERIFIED_EXISTING"}
    ]
    for record in eligible:
        record["recheck_status"] = "PENDING"
        record["recheck_reason"] = None
        record["rechecked_at"] = None
    write_json(index_path, index)
    if not eligible:
        report: dict[str, Any] = {
            "observed_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "eligible_verified_count": 0,
            "passed_count": 0,
            "blocked_count": 0,
            "outcomes": [],
        }
        if ignored_sources:
            report["ignored_reference_sources"] = {source: [] for source in ignored_sources}
        write_json(output_dir / "recheck.json", report)
        return report

    repo_root = Path(os.path.realpath(repo))
    root = Path(os.path.realpath(str(index.get("root", ""))))
    expected_root = Path(os.path.realpath(repo_root / ".task-data"))
    if root != expected_root or not root.is_dir() or root.is_symlink():
        message = f"候選根目錄身分不符：{root}"
        for record in eligible:
            record.update({"recheck_status": "BLOCKED", "recheck_reason": message})
        write_json(index_path, index)
        raise ArchiveError(message)

    protected_entries = _load_protected_entries(protected_file)
    worktrees = _worktree_paths(repo_root)
    paths: list[Path] = []
    outcomes: dict[str, dict[str, Any]] = {}
    for record in eligible:
        path_string = str(record["path"])
        path = Path(path_string)
        reason: str | None = None
        if (
            not path.is_absolute()
            or path.parent != root
            or not _is_old_taskdata_candidate(path.name)
            or path.is_symlink()
            or not path.is_dir()
            or str(record.get("root_path")) != str(root)
        ):
            reason = "候選路徑不再符合專案內第一層舊 task-data 身分"
        if reason is None:
            reason = _uncommitted_worktree_for(path, worktrees)
        if reason is not None:
            outcomes[path_string] = {"status": "BLOCKED", "reason": reason}
            record.update({"recheck_status": "BLOCKED", "recheck_reason": reason})
        else:
            paths.append(path)

    progress = Progress(output_dir)
    progress.update(f"DELETE_RECHECK_START selected={len(paths)}", force=True)
    try:
        opened: set[str] = _lsof_open_candidates(root, paths, lsof=lsof) if paths else set()
        raw_records = [{"path": str(path), "root_path": str(root)} for path in paths]
        references: dict[str, list[str]] = (
            collect_reference_matches(
                raw_records,
                repo=repo_root,
                launch_agents_dir=launch_agents_dir,
                replay_db=replay_db,
                excluded_scratch_roots=[output_dir],
            )
            if paths
            else {}
        )
    except ArchiveError as exc:
        message = f"重查來源不完整，阻擋所有待刪項目：{exc}"
        for record in eligible:
            if record.get("recheck_status") == "PENDING":
                record.update({"recheck_status": "BLOCKED", "recheck_reason": message})
                outcomes[str(record["path"])] = {"status": "BLOCKED", "reason": message}
        write_json(index_path, index)
        report = {
            "observed_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "eligible_verified_count": len(eligible),
            "passed_count": 0,
            "blocked_count": len(eligible),
            "outcomes": outcomes,
        }
        if ignored_sources:
            report["ignored_reference_sources"] = {source: [] for source in ignored_sources}
        write_json(output_dir / "recheck.json", report)
        raise

    current_ns = time.time_ns()
    cutoff_ns = current_ns - REFERENCE_WINDOW_NS
    for path in paths:
        path_string = str(path)
        record = records[path_string]
        reasons: list[str] = []
        try:
            if protected_matches(path_string, protected_entries) is not None:
                reasons.append("路徑目前列於 protected_paths.txt")
            tree_stats = walk_tree(path, progress=progress)

            def candidate_space_check() -> None:
                check_space()

            size_result = cast(dict[str, Any], scan_root(path, space_check=candidate_space_check))
            if int(size_result.get("errors", 0)):
                raise ArchiveError(f"APFS 私有大小重查失敗：{path}")
            size_items = cast(list[object], size_result.get("items", []))
            root_item = next(
                (
                    cast(dict[str, Any], item)
                    for item in size_items
                    if isinstance(item, dict) and cast(dict[str, Any], item).get("is_root")
                ),
                None,
            )
            if root_item is None or root_item.get("kind") != "directory":
                raise ArchiveError(f"APFS 重查目標不是目錄：{path}")
            private_bytes = root_item.get("private_bytes")
            if not isinstance(private_bytes, int):
                raise ArchiveError(f"APFS 私有大小無法重查：{path}")
            if private_bytes != int(record.get("private_bytes", -1)):
                reasons.append("APFS 私有大小自上次分類後改變")
            if tree_stats.signature != record.get("tree_signature"):
                reasons.append("目錄身分或內容自上次分類後改變")
            if (
                tree_stats.file_count != int(record.get("file_count", -1))
                or tree_stats.member_count != int(record.get("tar_member_count", -1))
                or tree_stats.latest_mtime_ns != int(record.get("latest_mtime_ns", -1))
            ):
                reasons.append("目錄檔案數、成員數或最新修改時間改變")
            refs = references.get(path_string, [])
            ignored_keys = {_reference_source_key(source) for source in ignored_sources}
            blocking_refs = [
                source for source in refs if _reference_source_key(source) not in ignored_keys
            ]
            if blocking_refs:
                label = "目前有未忽略引用：" if ignored_sources else "目前有引用："
                reasons.append(label + ", ".join(blocking_refs[:3]))
            if path_string in opened:
                reasons.append("lsof 目前回報目錄有開啟中的檔案")
            snapshot_commit = _snapshot_commit(path, repo_root)
            fresh_category, fresh_reason = classify_record(
                path=path_string,
                root_path=str(root),
                private_bytes=private_bytes,
                latest_mtime_ns=tree_stats.latest_mtime_ns,
                opened=path_string in opened,
                protected_by=protected_matches(path_string, protected_entries),
                references=refs,
                cache_only=tree_stats.cache_only,
                snapshot_commit=snapshot_commit,
                cutoff_ns=cutoff_ns,
                ignored_reference_sources=ignored_sources,
            )
            if fresh_category != record.get("category"):
                reasons.append(f"重新分類為 {fresh_category}：{fresh_reason}")
            if snapshot_commit != record.get("snapshot_commit"):
                reasons.append("Git 快照身分改變")
            if fresh_category == "REGENERABLE":
                fresh_rebuild_method = rebuild_method_for_record(tree_stats, snapshot_commit)
                if fresh_rebuild_method != record.get("rebuild_method"):
                    reasons.append("可重建方式自上次分類後改變")
            evidence = {
                "private_bytes": private_bytes,
                "tree_signature": tree_stats.signature,
                "file_count": tree_stats.file_count,
                "tar_member_count": tree_stats.member_count,
                "latest_mtime_ns": tree_stats.latest_mtime_ns,
                "fresh_category": fresh_category,
                "snapshot_commit": snapshot_commit,
                "reference_sources": refs,
                "open_in_lsof": path_string in opened,
            }
            status = "PASS" if not reasons else "BLOCKED"
            reason = (
                "identity, change, occupancy, and reference recheck passed"
                if not reasons
                else "; ".join(reasons)
            )
            outcomes[path_string] = {"status": status, "reason": reason, **evidence}
            record.update(
                {
                    "recheck_status": status,
                    "recheck_reason": reason,
                    "rechecked_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                    "recheck_evidence": evidence,
                }
            )
        except (ArchiveError, OSError, ValueError) as exc:
            reason = f"重查無法判明，保留：{exc}"
            outcomes[path_string] = {"status": "BLOCKED", "reason": reason}
            record.update(
                {
                    "recheck_status": "BLOCKED",
                    "recheck_reason": reason,
                    "rechecked_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                }
            )
        progress.update(
            f"DELETE_RECHECK path={path_string} status={record['recheck_status']}",
            force=True,
        )

    report = {
        "observed_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "eligible_verified_count": len(eligible),
        "passed_count": sum(item.get("status") == "PASS" for item in outcomes.values()),
        "blocked_count": sum(item.get("status") == "BLOCKED" for item in outcomes.values()),
        "outcomes": outcomes,
    }
    if ignored_sources:
        report["ignored_reference_sources"] = _ignored_reference_impacts(
            references, ignored_sources
        )
    write_json(index_path, index)
    write_json(output_dir / "recheck.json", report)
    return report


def delete_lists(
    categories: Sequence[str],
    *,
    batch_path: Path,
    index_path: Path,
    output_dir: Path,
) -> list[Path]:
    allowed_categories = set(ARCHIVEABLE_CATEGORIES)
    requested = set(categories)
    if not requested or not requested <= allowed_categories:
        raise ArchiveError("delete-list 只接受 UNIQUE、REGENERABLE、REFERENCED_BY_IGNORED_SOURCE")
    index = load_index(index_path)
    records = record_map(index)
    selected = _selection_paths(batch_path)
    if len(selected) != len(set(selected)):
        raise ArchiveError(f"總批次清單有重複路徑：{batch_path}")
    excluded_paths = {str(item.get("path")) for item in index.get("exclusions", [])}
    targets: list[str] = []
    for path_string in selected:
        record = records.get(path_string)
        if record is None:
            raise ArchiveError(f"批次路徑不在分類索引：{path_string}")
        category = str(record.get("category"))
        if category not in requested:
            continue
        if record.get("verify_status") != "PASS":
            continue
        if record.get("upload_status") not in {"VERIFIED", "VERIFIED_EXISTING"}:
            continue
        if record.get("recheck_status") != "PASS":
            continue
        if category == "REGENERABLE" and not record.get("rebuild_method"):
            raise ArchiveError(f"REGENERABLE 缺少重建方式：{path_string}")
        if category not in allowed_categories:
            raise ArchiveError(f"安全分類遭拒：{path_string} {category}")
        if not Path(path_string).is_absolute():
            raise ArchiveError(f"刪除清單路徑不是絕對路徑：{path_string}")
        if path_string in excluded_paths:
            raise ArchiveError(f"排除集合出現在刪除候選：{path_string}")
        targets.append(path_string)
    targets = sorted(set(targets))
    forbidden = {"PROTECTED", "REFERENCED", "ACTIVE", "CLONE_ONLY"}
    for path_string in targets:
        if records[path_string].get("category") in forbidden:
            raise ArchiveError(f"禁止類別出現在刪除清單：{path_string}")
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "delete-list-all.txt"
    path.write_text("".join(f"{target}\n" for target in targets), encoding="utf-8")
    out_paths = [path]
    write_json(
        output_dir / "delete-list-all.json",
        {
            "batch": str(batch_path),
            "requested_categories": sorted(requested),
            "path_count": len(targets),
            "lists": [str(path) for path in out_paths],
            "paths": targets,
            "excluded_intersection_count": 0,
        },
    )
    return out_paths


def _classify_command(args: argparse.Namespace) -> None:
    if args.no_drive_root_folder_id and args.drive_root_folder_id:
        raise ArchiveError("--drive-root-folder-id 與 --no-drive-root-folder-id 不可同時使用")
    if args.drive_root_folder_id:
        drive_root_folder_id: str | None = args.drive_root_folder_id
    elif args.no_drive_root_folder_id or args.archive_parent:
        drive_root_folder_id = None
    else:
        drive_root_folder_id = DEFAULT_DRIVE_ROOT_ID
    classify_roots(
        [Path(root) for root in args.roots],
        repo=Path(args.repo),
        output_dir=Path(args.output_dir),
        protected_file=Path(args.protected_file),
        launch_agents_dir=Path(args.launch_agents_dir) if args.launch_agents_dir else None,
        replay_db=Path(args.replay_db),
        lsof=args.lsof,
        ignore_reference_sources=args.ignore_reference_source or (),
        batch_name_prefix=args.batch_name_prefix or DEFAULT_BATCH_NAME,
        archive_parent=args.archive_parent or DEFAULT_ARCHIVE_PARENT,
        drive_root_folder_id=drive_root_folder_id,
    )
    print(f"CLASSIFICATION_INDEX={Path(args.output_dir) / 'index.json'}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT))
    subparsers = parser.add_subparsers(dest="command", required=True)

    classify_parser = subparsers.add_parser("classify")
    classify_parser.add_argument("roots", nargs="+")
    classify_parser.add_argument("--repo", default=str(MAIN_CHECKOUT))
    classify_parser.add_argument(
        "--protected-file", default=str(MAIN_CHECKOUT / "tools/protected_paths.txt")
    )
    classify_parser.add_argument(
        "--launch-agents-dir", default="/Users/kelvin/Library/LaunchAgents"
    )
    classify_parser.add_argument("--replay-db", required=True)
    classify_parser.add_argument("--lsof", default="lsof")
    classify_parser.add_argument(
        "--batch-name-prefix",
        default=None,
        help="unique cloud batch name prefix; defaults to the historical prefix",
    )
    classify_parser.add_argument(
        "--archive-parent",
        default=None,
        help="msa-gdrive: parent path for new archive batches",
    )
    classify_parser.add_argument(
        "--drive-root-folder-id",
        default=None,
        help="Google Drive folder ID override; defaults to the historical archive root",
    )
    classify_parser.add_argument(
        "--no-drive-root-folder-id",
        action="store_true",
        help="use the configured rclone remote root without a folder ID override",
    )
    classify_parser.add_argument(
        "--ignore-reference-source",
        action="append",
        default=None,
        metavar="ABSOLUTE_PATH",
        help="treat references caused only by this source file as archivable",
    )

    upload_parser = subparsers.add_parser("upload")
    upload_parser.add_argument("selection")
    upload_parser.add_argument("--index", default=str(DEFAULT_OUTPUT / "index.json"))
    upload_parser.add_argument("--rclone", default="rclone")
    upload_parser.add_argument("--tar", default="tar")

    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("selection")
    verify_parser.add_argument("--index", default=str(DEFAULT_OUTPUT / "index.json"))
    verify_parser.add_argument("--rclone", default="rclone")
    verify_parser.add_argument("--tar", default="tar")

    recheck_parser = subparsers.add_parser("recheck")
    recheck_parser.add_argument("--batch", required=True)
    recheck_parser.add_argument("--index", default=str(DEFAULT_OUTPUT / "index.json"))
    recheck_parser.add_argument("--repo", default=str(MAIN_CHECKOUT))
    recheck_parser.add_argument(
        "--protected-file", default=str(MAIN_CHECKOUT / "tools/protected_paths.txt")
    )
    recheck_parser.add_argument("--launch-agents-dir", default="/Users/kelvin/Library/LaunchAgents")
    recheck_parser.add_argument("--replay-db", required=True)
    recheck_parser.add_argument("--lsof", default="lsof")
    recheck_parser.add_argument(
        "--ignore-reference-source",
        action="append",
        default=None,
        metavar="ABSOLUTE_PATH",
        help="same source files passed to classify; repeat to ignore more sources",
    )

    delete_parser = subparsers.add_parser("delete-list")
    delete_parser.add_argument(
        "categories",
        nargs="+",
        choices=["UNIQUE", "REGENERABLE", "REFERENCED_BY_IGNORED_SOURCE"],
    )
    delete_parser.add_argument("--batch", required=True)
    delete_parser.add_argument("--index", default=str(DEFAULT_OUTPUT / "index.json"))

    reference_parser = subparsers.add_parser(
        "reference-report", help="Explain references from a pinned index offline"
    )
    reference_parser.add_argument("--index", required=True)
    reference_parser.add_argument("--expected-index-sha256", required=True)
    reference_parser.add_argument("--output", required=True)

    impact_parser = subparsers.add_parser(
        "reference-impact", help="Build a reverse index from a masked reference report offline"
    )
    impact_parser.add_argument("--report", required=True)
    impact_parser.add_argument("--report-sha256", required=True)
    impact_parser.add_argument("--output", required=True)

    evidence_parser = subparsers.add_parser(
        "reference-evidence",
        help="Reconcile a pinned masked impact with optional independent evidence offline",
    )
    evidence_parser.add_argument("--impact", required=True)
    evidence_parser.add_argument("--impact-sha256", required=True)
    evidence_parser.add_argument("--evidence")
    evidence_parser.add_argument("--evidence-sha256")
    evidence_parser.add_argument("--candidate-coverage-input")
    evidence_parser.add_argument("--candidate-coverage-sha256")
    evidence_parser.add_argument("--output", required=True)
    mode = evidence_parser.add_mutually_exclusive_group()
    mode.add_argument("--requests-output")
    mode.add_argument(
        "--candidate-coverage",
        action="store_true",
        help="Count evidence for every listed candidate/source pair, including singletons",
    )
    mode.add_argument(
        "--complete-source-requests",
        action="store_true",
        help="Write a complete masked request plan from pinned candidate coverage",
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "classify":
            _classify_command(args)
        elif args.command == "reference-report":
            write_reference_report(Path(args.index), args.expected_index_sha256, Path(args.output))
        elif args.command == "reference-impact":
            write_reference_impact(Path(args.report), args.report_sha256, Path(args.output))
        elif args.command == "reference-evidence":
            if args.complete_source_requests:
                if (
                    args.evidence
                    or args.evidence_sha256
                    or args.requests_output
                    or args.candidate_coverage
                    or not args.candidate_coverage_input
                    or not args.candidate_coverage_sha256
                ):
                    raise ArchiveError(
                        "complete-source-requests requires only impact and "
                        "pinned candidate coverage"
                    )
                write_complete_reference_source_requests(
                    Path(args.impact),
                    args.impact_sha256,
                    Path(args.candidate_coverage_input),
                    args.candidate_coverage_sha256,
                    Path(args.output),
                )
            else:
                if args.candidate_coverage_input or args.candidate_coverage_sha256:
                    raise ArchiveError(
                        "candidate-coverage input is only valid with complete-source-requests"
                    )
                write_reference_source_gaps(
                    Path(args.impact),
                    args.impact_sha256,
                    Path(args.evidence) if args.evidence else None,
                    args.evidence_sha256,
                    Path(args.output),
                    Path(args.requests_output) if args.requests_output else None,
                    candidate_coverage=args.candidate_coverage,
                )
        elif args.command == "upload":
            upload_selection(
                Path(args.selection),
                index_path=Path(args.index),
                output_dir=Path(args.output_dir),
                rclone=args.rclone,
                tar=args.tar,
            )
            print(f"UPLOAD_INDEX={args.index}")
        elif args.command == "verify":
            verify_selection(
                Path(args.selection),
                index_path=Path(args.index),
                rclone=args.rclone,
                tar=args.tar,
                output_dir=Path(args.output_dir),
            )
            print(f"VERIFY_INDEX={args.index}")
        elif args.command == "recheck":
            report = recheck_selection(
                Path(args.batch),
                index_path=Path(args.index),
                output_dir=Path(args.output_dir),
                repo=Path(args.repo),
                protected_file=Path(args.protected_file),
                launch_agents_dir=Path(args.launch_agents_dir) if args.launch_agents_dir else None,
                replay_db=Path(args.replay_db),
                lsof=args.lsof,
                ignore_reference_sources=args.ignore_reference_source or (),
            )
            print(
                "DELETE_RECHECK="
                f"{report['passed_count']} passed / {report['blocked_count']} blocked"
            )
        elif args.command == "delete-list":
            paths = delete_lists(
                args.categories,
                batch_path=Path(args.batch),
                index_path=Path(args.index),
                output_dir=Path(args.output_dir),
            )
            for path in paths:
                print(path)
        else:
            parser.error(f"未知子命令：{args.command}")
    except ArchiveError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
