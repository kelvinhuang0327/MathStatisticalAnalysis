#!/usr/bin/env python3
"""Report stale scratch copies of the formal replay database.

This tool only reads file metadata, SQLite headers, lsof output, and review
metadata. It never opens a database connection and never changes a candidate.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import stat
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

try:
    from msa_space_snapshot import private_size_for_path
except ImportError:  # imported as tools.msa_stale_clones by pytest
    from tools.msa_space_snapshot import private_size_for_path


DEFAULT_MIN_BYTES = 1024**3
_SQLITE_HEADER = b"SQLite format 3\x00"
_SIDECAR_SUFFIXES = ("-wal", "-shm")
_RECENT_FOLDER_HOURS = 6
_RECENT_PROMPT_HOURS = 48
_OPEN_PR_QUERY_LIMIT = 1000
_OFFICIAL_NAMES = {
    "replay-backfill.sqlite3",
    "replay-backfill.db",
    "replay.db",
    "replay-before-schema.db",
}


def _empty_reasons() -> list[str]:
    return []


@dataclass(slots=True)
class Component:
    path: Path
    logical_bytes: int
    mtime_ns: int
    private_bytes: int | None
    error: str | None = None
    lsof_checked: bool = False
    lsof_opened: bool | None = None
    lsof_detail: str | None = None


@dataclass(slots=True)
class Clone:
    path: Path
    change_counter: int
    page_count: int
    components: list[Component]
    reasons: list[str] = field(default_factory=_empty_reasons)

    @property
    def logical_bytes(self) -> int:
        return sum(component.logical_bytes for component in self.components)

    @property
    def private_bytes(self) -> int | None:
        if any(component.private_bytes is None for component in self.components):
            return None
        return sum(component.private_bytes or 0 for component in self.components)

    @property
    def newest_mtime_ns(self) -> int:
        return max(component.mtime_ns for component in self.components)


@dataclass(slots=True)
class VersionGroup:
    change_counter: int
    page_count: int
    clones: list[Clone]
    deletable: bool = False

    @property
    def logical_bytes(self) -> int:
        return sum(clone.logical_bytes for clone in self.clones)

    @property
    def private_bytes(self) -> int | None:
        values = [clone.private_bytes for clone in self.clones]
        if any(value is None for value in values):
            return None
        return sum(value or 0 for value in values)


@dataclass(frozen=True, slots=True)
class ScanSummary:
    group_count: int
    clone_count: int
    deletable_clone_count: int
    retained_clone_count: int
    deletable_private_bytes: int
    list_path: Path
    report_path: Path


def _utc_text(timestamp_ns: int) -> str:
    return dt.datetime.fromtimestamp(timestamp_ns / 1_000_000_000, tz=dt.UTC).isoformat(
        timespec="seconds"
    )


def _safe_regular_file(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    return info


def _sqlite_header(path: Path) -> tuple[tuple[int, int] | None, str | None]:
    """Read only the first 32 bytes needed for the SQLite identity fields."""
    try:
        with path.open("rb") as handle:
            header = handle.read(32)
    except OSError as exc:
        return None, str(exc)
    if len(header) < 32 or header[:16] != _SQLITE_HEADER:
        return None, None
    version = int.from_bytes(header[24:28], "big"), int.from_bytes(header[28:32], "big")
    return version, None


def _walk_files(root: Path) -> tuple[list[Path], list[str]]:
    files: list[Path] = []
    errors: list[str] = []

    def onerror(exc: OSError) -> None:
        errors.append(f"無法完整掃描 {exc.filename or root}: {exc}")

    for current, directories, filenames in os.walk(root, onerror=onerror):
        current_path = Path(current)
        safe_directories: list[str] = []
        for name in sorted(directories):
            child = current_path / name
            try:
                info = child.lstat()
            except OSError as exc:
                errors.append(f"無法檢查目錄 {child}: {exc}")
                continue
            if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
                safe_directories.append(name)
        directories[:] = safe_directories
        files.extend(current_path / name for name in sorted(filenames))
    return files, errors


def _component(path: Path) -> Component:
    before = _safe_regular_file(path)
    if before is None:
        return Component(path, 0, 0, None, "檔案在掃描期間消失或不是一般檔案")
    try:
        private_bytes = private_size_for_path(path)
    except OSError as exc:
        private_bytes = None
        error = f"APFS 私有大小無法量測：{exc}"
    else:
        error = None
    after = _safe_regular_file(path)
    if after is None or (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    ) != (after.st_ino, after.st_size, after.st_mtime_ns):
        error = "檔案在掃描期間有變動，先保留"
    return Component(path, before.st_size, before.st_mtime_ns, private_bytes, error)


def _discover_clones(scratch_root: Path, min_bytes: int) -> tuple[list[Clone], list[str]]:
    files, errors = _walk_files(scratch_root)
    clones: list[Clone] = []
    for path in files:
        name = path.name.casefold()
        if name.endswith(_SIDECAR_SUFFIXES):
            continue
        try:
            info = path.lstat()
        except OSError as exc:
            errors.append(f"無法檢查檔案 {path}: {exc}")
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            continue
        if info.st_size < min_bytes:
            continue
        header, header_error = _sqlite_header(path)
        if header_error:
            errors.append(f"無法讀取 SQLite 檔頭 {path}: {header_error}")
            continue
        if header is None:
            continue
        components = [_component(path)]
        for suffix in _SIDECAR_SUFFIXES:
            sidecar = Path(f"{path}{suffix}")
            try:
                sidecar_info = sidecar.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                components.append(Component(sidecar, 0, 0, None, f"無法檢查 sidecar：{exc}"))
            else:
                if stat.S_ISREG(sidecar_info.st_mode) and not stat.S_ISLNK(sidecar_info.st_mode):
                    components.append(_component(sidecar))
                else:
                    components.append(
                        Component(sidecar, 0, 0, None, "sidecar 不是一般檔案，先保留")
                    )
        clones.append(Clone(path, header[0], header[1], components))
    return clones, errors


def _read_changelog_sources(path: Path, project_root: Path) -> tuple[set[str], str | None]:
    sources: set[str] = set()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return sources, f"無法讀取 MERGE_CHANGELOG：{exc}"
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            parsed: object = json.loads(line)
        except json.JSONDecodeError as exc:
            return sources, f"MERGE_CHANGELOG 第 {line_number} 行 JSON 無效：{exc}"
        if not isinstance(parsed, dict):
            return sources, f"MERGE_CHANGELOG 第 {line_number} 行不是 JSON 物件"
        row = cast(dict[str, object], parsed)
        source = row.get("source")
        for raw in _string_values(source):
            source_path = Path(os.path.expanduser(raw))
            if not source_path.is_absolute():
                source_path = project_root / source_path
            sources.add(os.path.normpath(str(source_path)))
    return sources, None


def _string_values(value: object) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in cast(list[object], value):
            yield from _string_values(item)
    elif isinstance(value, dict):
        for item in cast(dict[str, object], value).values():
            yield from _string_values(item)


def _open_pr_reference_texts() -> tuple[list[str], str | None]:
    try:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "open",
                "--json",
                "number,headRefName,title,body",
                "--limit",
                str(_OPEN_PR_QUERY_LIMIT),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except Exception as exc:
        return [], f"無法查詢開放 PR，引用覆蓋不完整：{exc}"
    if result.returncode != 0:
        return [], (
            f"無法查詢開放 PR，引用覆蓋不完整：{result.stderr.strip() or result.returncode}"
        )
    try:
        parsed: object = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        return [], f"開放 PR 回傳 JSON 無效，引用覆蓋不完整：{exc}"
    if not isinstance(parsed, list):
        return [], "開放 PR 回傳值不是清單，引用覆蓋不完整"
    rows = cast(list[object], parsed)
    if len(rows) >= _OPEN_PR_QUERY_LIMIT:
        return [], (f"開放 PR 查詢達上限 {_OPEN_PR_QUERY_LIMIT} 筆，結果可能截斷，引用覆蓋不完整")
    references: list[str] = []
    for index, raw_row in enumerate(rows, start=1):
        if not isinstance(raw_row, dict):
            return [], f"開放 PR 第 {index} 筆不是 JSON 物件，引用覆蓋不完整"
        row = cast(dict[str, object], raw_row)
        number = row.get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            return [], f"開放 PR 第 {index} 筆 number 缺漏或格式無效，引用覆蓋不完整"
        fields: list[str] = []
        for field_name in ("headRefName", "title", "body"):
            value = row.get(field_name)
            if not isinstance(value, str):
                return [], (f"開放 PR #{number} 欄位 {field_name} 缺漏或格式無效，引用覆蓋不完整")
            fields.append(value)
        references.append("\n".join((str(number), *fields)))
    return references, None


def _recent_next_round_prompts(scratch_root: Path, now_ns: int) -> tuple[list[str], list[str]]:
    cutoff_ns = now_ns - int(_RECENT_PROMPT_HOURS * 3600 * 1_000_000_000)
    texts: list[str] = []
    errors: list[str] = []
    try:
        folders = sorted(scratch_root.glob("next-round-*"))
    except OSError as exc:
        return texts, [f"無法列出 next-round prompts：{exc}"]
    for folder in folders:
        info = _safe_directory(folder)
        if info is None:
            continue
        files, walk_errors = _walk_files(folder)
        errors.extend(walk_errors)
        for path in files:
            if path.suffix.casefold() not in {".txt", ".md"}:
                continue
            file_info = _safe_regular_file(path)
            if file_info is None or file_info.st_mtime_ns < cutoff_ns:
                continue
            try:
                texts.append(path.read_text(encoding="utf-8").casefold())
            except (OSError, UnicodeError) as exc:
                errors.append(f"無法讀取近期 prompt {path}: {exc}")
    return texts, errors


def _safe_directory(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return info if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode) else None


def _folder_activity(path: Path, now_ns: int) -> tuple[bool, str | None]:
    cutoff_ns = now_ns - int(_RECENT_FOLDER_HOURS * 3600 * 1_000_000_000)
    files, errors = _walk_files(path)
    for file_path in files:
        info = _safe_regular_file(file_path)
        if info is not None and info.st_mtime_ns >= cutoff_ns:
            return True, str(file_path)
    if errors:
        return True, "; ".join(errors)
    return False, None


def _is_official_clone(path: Path, scratch_root: Path) -> bool:
    relative_parts = [part.casefold() for part in path.relative_to(scratch_root).parts]
    if any(
        part in {"stage", "staging"} or part.startswith(("stage-", "stage_"))
        for part in relative_parts[:-1]
    ):
        return False
    name = path.name.casefold()
    return (
        name.startswith(("formal-clone", "formal_clone", "replay-backfill"))
        or name in _OFFICIAL_NAMES
    )


def _pending_merge_marker(path: Path, scratch_root: Path) -> tuple[Path | None, str | None]:
    current = path.parent
    while current.is_relative_to(scratch_root):
        marker = current / "MERGE_PENDING.json"
        try:
            marker.lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            return None, f"無法檢查待合併標記 {marker}: {exc}"
        else:
            return marker, None
        if current == scratch_root:
            break
        current = current.parent
    return None, None


LsofExecutor = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(slots=True)
class _LsofMatches:
    sentinel_visible: bool
    target_pids: dict[str, set[int]]


def _parse_lsof_fields(
    stdout: str,
    *,
    sentinel_realpath: str,
    target_realpaths: set[str],
    match_descendants: bool = False,
) -> _LsofMatches | None:
    """Parse all ``-F pn`` records, retaining only the sentinel and target matches."""
    if stdout and not stdout.endswith("\n"):
        return None
    target_pids: dict[str, set[int]] = {path: set() for path in target_realpaths}
    sentinel_visible = False
    current_pid: int | None = None
    current_pid_has_name = False
    for line in stdout.splitlines():
        if not line:
            return None
        field_name, value = line[0], line[1:]
        if field_name == "p":
            if current_pid is not None and not current_pid_has_name:
                return None
            if not value.isascii() or not value.isdecimal() or int(value) < 1:
                return None
            current_pid = int(value)
            current_pid_has_name = False
        elif field_name == "f":
            if current_pid is None:
                return None
        elif field_name == "n":
            if current_pid is None:
                return None
            current_pid_has_name = True
            if value == sentinel_realpath and current_pid == os.getpid():
                sentinel_visible = True
            if value in target_pids:
                target_pids[value].add(current_pid)
            elif match_descendants:
                named_path = os.path.normpath(value)
                for target_realpath in target_realpaths:
                    prefix = target_realpath.rstrip(os.sep) + os.sep
                    if named_path.startswith(prefix):
                        target_pids[target_realpath].add(current_pid)
        else:
            return None
    if current_pid is not None and not current_pid_has_name:
        return None
    return _LsofMatches(sentinel_visible, target_pids)


def _unknown_lsof_results(
    paths: Sequence[Path], reason: str
) -> dict[Path, tuple[bool | None, str | None]]:
    return {path: (None, reason) for path in paths}


def _lsof_status(
    paths: Sequence[Path],
    output_dir: Path,
    *,
    executor: LsofExecutor | None = None,
    match_descendants: bool = False,
) -> dict[Path, tuple[bool | None, str | None]]:
    """Check all paths with one per-user open-file listing and an open sentinel."""
    targets = list(dict.fromkeys(paths))
    if not targets:
        return {}

    target_realpaths: dict[Path, str] = {}
    target_signatures: dict[Path, tuple[int, int]] = {}
    try:
        for path in targets:
            target_realpaths[path] = str(path.resolve(strict=True))
            info = path.stat()
            target_signatures[path] = (info.st_dev, info.st_ino)
    except OSError as exc:
        return _unknown_lsof_results(targets, f"目標在 lsof 查詢前消失或無法解析：{exc}")

    sentinel_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w+b", prefix=".msa-lsof-sentinel-", dir=output_dir, delete=False
        ) as sentinel:
            sentinel_path = Path(sentinel.name)
            sentinel_realpath = str(sentinel_path.resolve(strict=True))
            args = ["lsof", "-nP", "-w", "-F", "pn", "-u", str(os.getuid())]

            run = executor if executor is not None else subprocess.run
            try:
                result = run(
                    args,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=15,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                if isinstance(exc, FileNotFoundError):
                    reason = "找不到 lsof"
                elif isinstance(exc, subprocess.TimeoutExpired):
                    reason = "lsof 執行逾時"
                else:
                    reason = "lsof 執行失敗"
                return _unknown_lsof_results(targets, f"無法確認程序狀態：{reason}：{exc}")

            if result.returncode != 0:
                return _unknown_lsof_results(targets, f"lsof 回傳非零退出碼：{result.returncode}")
            if result.stderr:
                return _unknown_lsof_results(targets, "lsof stderr 有內容，結果不完整")
            matches = _parse_lsof_fields(
                result.stdout,
                sentinel_realpath=sentinel_realpath,
                target_realpaths=set(target_realpaths.values()),
                match_descendants=match_descendants,
            )
            if matches is None:
                return _unknown_lsof_results(targets, "lsof -F 輸出格式無效，結果不完整")
            if not matches.sentinel_visible:
                return _unknown_lsof_results(
                    targets, "lsof 正向哨兵缺席或未對應本程序 PID，結果不完整"
                )

            try:
                for path in targets:
                    if str(path.resolve(strict=True)) != target_realpaths[path]:
                        raise FileNotFoundError(path)
                    info = path.stat()
                    if target_signatures[path] != (info.st_dev, info.st_ino):
                        raise FileNotFoundError(path)
            except OSError as exc:
                return _unknown_lsof_results(targets, f"目標在 lsof 查詢期間消失或被替換：{exc}")

            results: dict[Path, tuple[bool | None, str | None]] = {}
            for path in targets:
                realpath = target_realpaths[path]
                pids = sorted(matches.target_pids[realpath])
                if pids:
                    results[path] = (True, ", ".join(str(pid) for pid in pids))
                else:
                    results[path] = (False, None)
            return results
    except OSError as exc:
        return _unknown_lsof_results(targets, f"無法建立或讀取 lsof 正向哨兵：{exc}")
    finally:
        if sentinel_path is not None:
            sentinel_path.unlink(missing_ok=True)


def lsof_status(
    paths: Sequence[Path],
    output_dir: Path,
    *,
    executor: LsofExecutor | None = None,
    match_descendants: bool = False,
) -> dict[Path, tuple[bool | None, str | None]]:
    """Shared per-user lsof observation entry point for sibling tools."""
    return _lsof_status(paths, output_dir, executor=executor, match_descendants=match_descendants)


def _check_lsof_components(
    components: Sequence[Component], output_dir: Path, *, executor: LsofExecutor | None = None
) -> None:
    observations = _lsof_status(
        [component.path for component in components], output_dir, executor=executor
    )
    for component in components:
        if component.path in observations:
            component.lsof_checked = True
            component.lsof_opened, component.lsof_detail = observations[component.path]


def _text_mentions_clone(text: str, clone: Clone, scratch_root: Path) -> bool:
    normalized_text = text.casefold()
    full_path = os.path.normpath(str(clone.path)).casefold()
    relative_path = clone.path.relative_to(scratch_root).as_posix().casefold()
    folder_name = clone.path.parent.name.casefold()
    return (
        full_path in normalized_text
        or relative_path in normalized_text
        or bool(folder_name and folder_name in normalized_text)
    )


def _add_retention_reasons(
    clone: Clone,
    *,
    project_root: Path,
    scratch_root: Path,
    sources: set[str],
    pr_bodies: list[str],
    prompt_texts: list[str],
    global_reasons: list[str],
    now_ns: int,
    folder_activity: dict[Path, tuple[bool, str | None]],
) -> None:
    clone.reasons.extend(global_reasons)
    data_root = project_root / "data"
    try:
        if clone.path.is_relative_to(data_root):
            clone.reasons.append("位於 data/ 底下")
    except OSError:
        clone.reasons.append("無法確認是否位於 data/ 底下")
    if not _is_official_clone(clone.path, scratch_root):
        clone.reasons.append("不是可辨識的正式 replay-backfill 複本；未讀取 SQLite schema")
    source_match = any(
        os.path.normpath(str(component.path)) in sources for component in clone.components
    )
    if source_match:
        clone.reasons.append("資料庫或 sidecar 路徑出現在 MERGE_CHANGELOG.jsonl 的 source 欄")

    marker, marker_error = _pending_merge_marker(clone.path, scratch_root)
    if marker is not None:
        clone.reasons.append(f"所在目錄含待合併資料庫標記：{marker}")
    if marker_error:
        clone.reasons.append(marker_error)

    if clone.path.parent not in folder_activity:
        folder_activity[clone.path.parent] = _folder_activity(clone.path.parent, now_ns)
    active, detail = folder_activity[clone.path.parent]
    if active:
        clone.reasons.append(f"所在資料夾 6 小時內有檔案改動：{detail}")

    for component in clone.components:
        if component.error:
            clone.reasons.append(f"{component.path}: {component.error}")
        if component.lsof_opened is True:
            clone.reasons.append(
                f"lsof 顯示有程序開啟 {component.path}（PID {component.lsof_detail}）"
            )
        elif component.lsof_opened is None:
            detail = component.lsof_detail or "尚未完成 lsof 檢查"
            clone.reasons.append(f"無法確認 {component.path} 是否被使用：{detail}")

    candidate_texts = [*pr_bodies, *prompt_texts]
    if any(_text_mentions_clone(text, clone, scratch_root) for text in candidate_texts):
        clone.reasons.append(
            "路徑或資料夾名出現在開放 PR 說明、標題、分支名或 48 小時內 next-round prompt"
        )
    if clone.private_bytes is None:
        clone.reasons.append("APFS 私有大小未知")


def _group_clones(clones: list[Clone]) -> list[VersionGroup]:
    grouped: dict[tuple[int, int], list[Clone]] = defaultdict(list)
    for clone in clones:
        grouped[(clone.change_counter, clone.page_count)].append(clone)
    groups: list[VersionGroup] = []
    for (change_counter, page_count), members in sorted(grouped.items()):
        groups.append(VersionGroup(change_counter, page_count, members))
    return groups


def _format_bytes(value: int | None) -> str:
    if value is None:
        return "未知"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    amount = float(value)
    unit_index = 0
    while amount >= 1024 and unit_index < len(units) - 1:
        amount /= 1024
        unit_index += 1
    return f"{amount:.2f} {units[unit_index]}"


def _render_report(
    groups: list[VersionGroup],
    *,
    observed_at: dt.datetime,
    global_reasons: list[str],
    list_path: Path,
) -> str:
    clones = [clone for group in groups for clone in group.clones]
    deletable_clones = [clone for group in groups if group.deletable for clone in group.clones]
    estimated_private = sum(clone.private_bytes or 0 for clone in deletable_clones)
    lines = [
        "# _scratch 舊資料庫複本清點",
        "",
        f"- 掃描時間：{observed_at.isoformat(timespec='seconds')}",
        f"- 版本組：{len(groups)}；複本：{len(clones)}；"
        f"可刪複本：{len(deletable_clones)}；保留複本：{len(clones) - len(deletable_clones)}",
        f"- 清單：`{list_path}`",
        f"- 可刪項目 APFS 私有大小合計：{_format_bytes(estimated_private)}。"
        "這是逐檔私有大小總和，不保證等於刪除後 df 的差值。",
        "- 同組全刪才會釋出共用頁面；若同組有任何複本保留，整組不列入刪除清單。",
        "- 本報告與 holders 清單不同：此工具保留近期改動資料夾、開放 PR，",
        "  以及 48 小時內 next-round prompt 提及項目，並要求整個版本組全數可刪。",
        "  holders 用 msa_duplicate_state 判斷任務、對話及背景工作是否結束。",
        "  清單用途不同；交 Owner 前以 holders 依據及 msa_delete 預覽為準。",
        "- 本工具只讀 32-byte SQLite 檔頭，不以 sqlite3 連線；"
        "正式複本依檔名慣例識別，未知名稱一律保留。",
        "- lsof 每次掃描只列出本使用者的開檔，並以保持開啟的同 volume 哨兵檔驗證正向可見；"
        "「本使用者可見程序中未見開啟」只描述本次掃描，msa_delete 執行時會再查一次。",
        "",
        "## 版本組",
        "",
        "| change counter | page count | 複本數 | 邏輯合計 | 私有合計 | 可刪 | 保留 |",
        "|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for group in groups:
        deletable_count = len(group.clones) if group.deletable else 0
        retained_count = len(group.clones) - deletable_count
        lines.append(
            f"| {group.change_counter} | {group.page_count} | {len(group.clones)} | "
            f"{_format_bytes(group.logical_bytes)} | {_format_bytes(group.private_bytes)} | "
            f"{deletable_count} | {retained_count} |"
        )
    if global_reasons:
        lines.extend(["", "## 全域檢查問題", ""])
        lines.extend(f"- {reason}" for reason in global_reasons)
    lines.extend(["", "## 複本明細", ""])
    for group in groups:
        state = "可刪（整組）" if group.deletable else "保留（整組不列）"
        lines.append(f"### 版本 ({group.change_counter}, {group.page_count}) — {state}")
        lines.append("")
        for clone in group.clones:
            lines.append(
                f"- `{clone.path}` — 邏輯 {_format_bytes(clone.logical_bytes)}；"
                f"APFS 私有 {_format_bytes(clone.private_bytes)}；"
                f"mtime {_utc_text(clone.newest_mtime_ns)}"
            )
            for component in clone.components:
                lines.append(
                    f"  - `{component.path}`：邏輯 {_format_bytes(component.logical_bytes)}；"
                    f"私有 {_format_bytes(component.private_bytes)}；"
                    f"mtime {_utc_text(component.mtime_ns)}"
                )
                if component.lsof_opened is False:
                    lines.append("    - lsof：本使用者可見程序中未見開啟")
                elif component.lsof_opened is True:
                    lines.append(
                        f"    - lsof：本使用者可見程序中有程序開啟（PID {component.lsof_detail}）"
                    )
                else:
                    detail = component.lsof_detail or "尚未完成 lsof 檢查"
                    lines.append(f"    - lsof：無法確認（{detail}）")
            if clone.reasons:
                lines.extend(f"  - 保留原因：{reason}" for reason in clone.reasons)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _validate_output_directory(project_root: Path, out: Path) -> Path:
    scratch_root = project_root / ".task-data" / "_scratch"
    candidate = out if out.is_absolute() else Path.cwd() / out
    candidate = Path(os.path.abspath(candidate))
    if candidate == scratch_root or not candidate.is_relative_to(scratch_root):
        raise ValueError("--out 必須位於專案 .task-data/_scratch/ 底下")
    if "b649" in str(candidate).casefold() or any(
        part.casefold() == "lotterynew" for part in candidate.parts
    ):
        raise ValueError("--out 含有受保護路徑名稱")
    current = Path(candidate.anchor)
    for part in candidate.parts[1:]:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("--out 路徑不可包含 symlink")
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


def _existing_path(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def scan_and_write(
    project_root: str | os.PathLike[str],
    out: str | os.PathLike[str],
    *,
    min_bytes: int = DEFAULT_MIN_BYTES,
    now: dt.datetime | None = None,
    lsof_executor: LsofExecutor | None = None,
) -> ScanSummary:
    if min_bytes < 1:
        raise ValueError("min_bytes 必須大於 0")
    root = Path(project_root).resolve(strict=True)
    scratch_root = root / ".task-data" / "_scratch"
    if _safe_directory(root / ".task-data") is None:
        raise ValueError(".task-data 不存在或不是一般目錄")
    if _safe_directory(scratch_root) is None:
        raise ValueError(f"scratch root 不存在或不是一般目錄：{scratch_root}")
    output_dir = _validate_output_directory(root, Path(out))
    observed_at = now or dt.datetime.now(dt.UTC)
    if observed_at.tzinfo is None:
        raise ValueError("now 必須包含時區")
    observed_at = observed_at.astimezone(dt.UTC)
    now_ns = int(observed_at.timestamp() * 1_000_000_000)

    clones, walk_errors = _discover_clones(scratch_root, min_bytes)
    sources, changelog_error = _read_changelog_sources(
        root / "data" / "databases" / "MERGE_CHANGELOG.jsonl", root
    )
    pr_bodies, pr_error = _open_pr_reference_texts()
    prompt_texts, prompt_errors = _recent_next_round_prompts(scratch_root, now_ns)
    global_reasons = [*walk_errors, *prompt_errors]
    if changelog_error:
        global_reasons.append(changelog_error)
    if pr_error:
        global_reasons.append(pr_error)

    components = [component for clone in clones for component in clone.components]
    _check_lsof_components(components, output_dir, executor=lsof_executor)

    folder_activity: dict[Path, tuple[bool, str | None]] = {}
    for clone in clones:
        _add_retention_reasons(
            clone,
            project_root=root,
            scratch_root=scratch_root,
            sources=sources,
            pr_bodies=pr_bodies,
            prompt_texts=prompt_texts,
            global_reasons=global_reasons,
            now_ns=now_ns,
            folder_activity=folder_activity,
        )
    groups = _group_clones(clones)
    for group in groups:
        group.deletable = all(not clone.reasons for clone in group.clones)

    stamp = observed_at.strftime("%Y%m%dT%H%M%SZ")
    list_path = output_dir / f"stale_clones_{stamp}.txt"
    report_path = output_dir / "report.md"
    if _existing_path(list_path):
        raise FileExistsError(f"刪除清單已存在：{list_path}")
    if _existing_path(report_path) and _safe_regular_file(report_path) is None:
        raise ValueError("report.md 必須是一般檔案，不能是 symlink 或特殊檔案")
    deletable_clones = [clone for group in groups if group.deletable for clone in group.clones]
    list_lines = [
        f"# Generated at {observed_at.isoformat(timespec='seconds')} UTC",
        "# One absolute path per line; a group is included only when every copy is deletable.",
    ]
    list_lines.extend(
        str(component.path) for clone in deletable_clones for component in clone.components
    )
    list_path.write_text("\n".join(list_lines) + "\n", encoding="utf-8")
    report_path.write_text(
        _render_report(
            groups,
            observed_at=observed_at,
            global_reasons=global_reasons,
            list_path=list_path,
        ),
        encoding="utf-8",
    )
    return ScanSummary(
        group_count=len(groups),
        clone_count=len(clones),
        deletable_clone_count=len(deletable_clones),
        retained_clone_count=len(clones) - len(deletable_clones),
        deletable_private_bytes=sum(clone.private_bytes or 0 for clone in deletable_clones),
        list_path=list_path,
        report_path=report_path,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="唯讀清點 _scratch 舊正式資料庫複本")
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="位於 .task-data/_scratch/ 下的輸出目錄",
    )
    parser.add_argument(
        "--min-gib",
        type=float,
        default=1.0,
        help="SQLite 主檔最小邏輯大小（GiB，預設 1）",
    )
    args = parser.parse_args(argv)
    if not math.isfinite(args.min_gib) or args.min_gib <= 0:
        parser.error("--min-gib 必須是有限且大於 0 的數值")
    try:
        summary = scan_and_write(
            args.project_root,
            args.out,
            min_bytes=int(args.min_gib * 1024**3),
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"清點失敗：{exc}\n")
    print(
        f"版本組 {summary.group_count} 個、可刪 {summary.deletable_clone_count} 份、"
        f"預估私有至少 {summary.deletable_private_bytes / 1024**3:.2f} GiB、"
        f"清單 {summary.list_path}"
    )
    print(f"報告：{summary.report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
