#!/usr/bin/env python3
"""Record and compare read-only APFS private-size snapshots."""

from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import errno
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

MAIN_CHECKOUT = Path(
    "/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis"
)
SNAPSHOT_FILE = (
    MAIN_CHECKOUT / ".task-data/_scratch/space-snapshots/snapshots.jsonl"
)
_ATTR_BIT_MAP_COUNT = 5
_ATTR_CMNEXT_PRIVATESIZE = 0x00000008
_FSOPT_NOFOLLOW = 0x00000001
_FSOPT_ATTR_CMN_EXTENDED = 0x00000020
_BUFFER_SIZE = 256
_MIN_AVAILABLE_BYTES = 1024**3
_SPACE_CHECK_INTERVAL = 20_000
_CONTAINERS_PARTS = ("Library", "Containers")


class LowSpaceError(RuntimeError):
    """Raised when the data volume is below the configured safety threshold."""


@dataclass(slots=True)
class _Item:
    path: str
    kind: str
    is_root: bool
    private_bytes: int | None = 0
    logical_bytes: int | None = 0
    errors: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "kind": self.kind,
            "is_root": self.is_root,
            "private_bytes": self.private_bytes,
            "logical_bytes": self.logical_bytes,
            "errors": self.errors,
        }


def private_size_for_path(path: str | os.PathLike[str]) -> int:
    """Return the APFS private size using getattrlist's extended common attrs."""
    if sys.platform != "darwin":
        raise OSError("getattrlist private size is available only on macOS")

    class AttrList(ctypes.Structure):
        _fields_ = [
            ("bitmapcount", ctypes.c_uint16),
            ("reserved", ctypes.c_uint16),
            ("commonattr", ctypes.c_uint32),
            ("volattr", ctypes.c_uint32),
            ("dirattr", ctypes.c_uint32),
            ("fileattr", ctypes.c_uint32),
            ("forkattr", ctypes.c_uint32),
        ]

    libc = ctypes.CDLL(None, use_errno=True)
    getattrlist = libc.getattrlist
    getattrlist.argtypes = [
        ctypes.c_char_p,
        ctypes.POINTER(AttrList),
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint,
    ]
    getattrlist.restype = ctypes.c_int

    attrs = AttrList(
        _ATTR_BIT_MAP_COUNT,
        0,
        0,
        0,
        0,
        0,
        _ATTR_CMNEXT_PRIVATESIZE,
    )
    buffer = ctypes.create_string_buffer(_BUFFER_SIZE)
    encoded_path = os.fsencode(path)
    result = getattrlist(
        encoded_path,
        ctypes.byref(attrs),
        buffer,
        ctypes.sizeof(buffer),
        _FSOPT_ATTR_CMN_EXTENDED | _FSOPT_NOFOLLOW,
    )
    if result != 0:
        error_number = ctypes.get_errno() or errno.EIO
        raise OSError(error_number, os.strerror(error_number), os.fspath(path))
    return struct.unpack_from("=Q", buffer.raw, struct.calcsize("=I"))[0]


def _absolute_path(raw_path: str | os.PathLike[str]) -> str:
    return os.path.abspath(os.path.expanduser(os.fspath(raw_path)))


def _under_containers(path: str) -> bool:
    parts = Path(path).parts
    return any(
        parts[index : index + 2] == _CONTAINERS_PARTS
        for index in range(max(0, len(parts) - 1))
    )


def _file_kind(mode: int) -> str:
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISLNK(mode):
        return "symlink"
    return "other"


def _item_for_path(path: str, *, is_root: bool, mode: int) -> _Item:
    return _Item(path=path, kind=_file_kind(mode), is_root=is_root)


def _add_error(root: _Item, child: _Item | None = None) -> None:
    root.errors += 1
    if child is not None:
        child.errors += 1


def _add_walk_error(root: _Item, child: _Item | None = None) -> None:
    _add_error(root, child)
    root.private_bytes = None
    root.logical_bytes = None
    if child is not None:
        child.private_bytes = None
        child.logical_bytes = None


def _add_file_size(
    path: str,
    info: os.stat_result,
    root_item: _Item,
    child_item: _Item | None,
    seen_inodes: set[tuple[int, int]],
) -> None:
    inode_key = (info.st_dev, info.st_ino)
    if inode_key in seen_inodes:
        return
    seen_inodes.add(inode_key)
    try:
        private_bytes = private_size_for_path(path)
    except (OSError, ValueError):
        _add_error(root_item, child_item)
        # Logical size remains useful even when the APFS attribute is unreadable.
        if root_item.logical_bytes is not None:
            root_item.logical_bytes += info.st_size
        if child_item is not None and child_item.logical_bytes is not None:
            child_item.logical_bytes += info.st_size
        if root_item.private_bytes is not None:
            root_item.private_bytes = None
        if child_item is not None:
            child_item.private_bytes = None
        return

    if root_item.private_bytes is not None:
        root_item.private_bytes += private_bytes
    if root_item.logical_bytes is not None:
        root_item.logical_bytes += info.st_size
    if child_item is not None:
        if child_item.private_bytes is not None:
            child_item.private_bytes += private_bytes
        if child_item.logical_bytes is not None:
            child_item.logical_bytes += info.st_size


def _item_child_for(path: str, root_path: str, child_items: dict[str, _Item]) -> _Item | None:
    if path == root_path:
        return None
    first_child = os.path.join(root_path, os.path.relpath(path, root_path).split(os.sep)[0])
    return child_items.get(first_child)


def scan_root(
    raw_path: str | os.PathLike[str],
    *,
    space_check: Callable[[], None] | None = None,
) -> dict[str, object]:
    """Measure one directory tree and its direct children without following links."""
    root_path = _absolute_path(raw_path)
    started = time.perf_counter()
    if _under_containers(root_path):
        root_item = _Item(root_path, "excluded", True, None, None)
        return {
            "path": root_path,
            "elapsed_seconds": time.perf_counter() - started,
            "errors": 0,
            "skipped_symlinks": 0,
            "skipped_filesystems": 0,
            "skipped_containers": 1,
            "items": [root_item.as_dict()],
        }
    try:
        root_stat = os.lstat(root_path)
    except OSError:
        root_item = _Item(root_path, "missing", True, None, None, 1)
        return {
            "path": root_path,
            "elapsed_seconds": time.perf_counter() - started,
            "errors": 1,
            "skipped_symlinks": 0,
            "skipped_filesystems": 0,
            "skipped_containers": 0,
            "items": [root_item.as_dict()],
        }

    root_item = _item_for_path(root_path, is_root=True, mode=root_stat.st_mode)
    children: dict[str, _Item] = {}
    skipped_symlinks = 0
    skipped_filesystems = 0
    skipped_containers = 0

    if stat.S_ISLNK(root_stat.st_mode):
        root_item.kind = "symlink"
        root_item.private_bytes = None
        root_item.logical_bytes = None
        root_item.errors = 1
        return {
            "path": root_path,
            "elapsed_seconds": time.perf_counter() - started,
            "errors": 1,
            "skipped_symlinks": 1,
            "skipped_filesystems": 0,
            "skipped_containers": 0,
            "items": [root_item.as_dict()],
        }

    if not stat.S_ISDIR(root_stat.st_mode):
        if stat.S_ISREG(root_stat.st_mode):
            _add_file_size(root_path, root_stat, root_item, None, set())
        elif stat.S_ISLNK(root_stat.st_mode):
            skipped_symlinks += 1
        return {
            "path": root_path,
            "elapsed_seconds": time.perf_counter() - started,
            "errors": root_item.errors,
            "skipped_symlinks": skipped_symlinks,
            "skipped_filesystems": skipped_filesystems,
            "skipped_containers": skipped_containers,
            "items": [root_item.as_dict()],
        }

    seen_inodes: set[tuple[int, int]] = set()
    stack: list[tuple[str, list[os.DirEntry[str]]]] = []
    try:
        with os.scandir(root_path) as iterator:
            first_level = sorted(iterator, key=lambda entry: entry.name)
    except OSError:
        _add_walk_error(root_item)
        first_level = []

    pending: list[tuple[str, os.stat_result, _Item]] = []
    for entry in first_level:
        child_path = os.path.join(root_path, entry.name)
        try:
            child_stat = entry.stat(follow_symlinks=False)
        except OSError:
            child_item = _Item(child_path, "unknown", False, None, None)
            children[child_path] = child_item
            _add_walk_error(root_item, child_item)
            continue
        child_item = _item_for_path(child_path, is_root=False, mode=child_stat.st_mode)
        children[child_path] = child_item
        pending.append((child_path, child_stat, child_item))

    visited_entries = 0
    for child_path, child_stat, child_item in pending:
        visited_entries += 1
        if (
            space_check is not None
            and visited_entries % _SPACE_CHECK_INTERVAL == 0
        ):
            space_check()
        if stat.S_ISDIR(child_stat.st_mode):
            if child_stat.st_dev != root_stat.st_dev:
                skipped_filesystems += 1
                continue
            if _under_containers(child_path):
                skipped_containers += 1
                continue
            try:
                with os.scandir(child_path) as iterator:
                    entries = sorted(iterator, key=lambda entry: entry.name)
            except OSError:
                _add_walk_error(root_item, child_item)
                continue
            stack.append((child_path, entries))
        elif stat.S_ISREG(child_stat.st_mode):
            _add_file_size(child_path, child_stat, root_item, child_item, seen_inodes)
        elif stat.S_ISLNK(child_stat.st_mode):
            skipped_symlinks += 1

    while stack:
        directory_path, entries = stack.pop()
        if not entries:
            continue
        # Each frame holds only one directory's entries; descendants are pushed
        # after processing so traversal stays iterative and avoids recursion depth.
        child_dirs: list[tuple[str, list[os.DirEntry[str]]]] = []
        for entry in entries:
            visited_entries += 1
            if (
                space_check is not None
                and visited_entries % _SPACE_CHECK_INTERVAL == 0
            ):
                space_check()
            entry_path = os.path.join(directory_path, entry.name)
            child_item = _item_child_for(entry_path, root_path, children)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                _add_walk_error(root_item, child_item)
                continue
            if info.st_dev != root_stat.st_dev:
                skipped_filesystems += 1
                continue
            if stat.S_ISDIR(info.st_mode):
                if _under_containers(entry_path):
                    skipped_containers += 1
                    continue
                try:
                    with os.scandir(entry_path) as iterator:
                        descendants = sorted(iterator, key=lambda item: item.name)
                except OSError:
                    _add_walk_error(root_item, child_item)
                    continue
                child_dirs.append((entry_path, descendants))
            elif stat.S_ISREG(info.st_mode):
                _add_file_size(
                    entry_path, info, root_item, child_item, seen_inodes
                )
            elif stat.S_ISLNK(info.st_mode):
                skipped_symlinks += 1
        stack.extend(reversed(child_dirs))

    items = [root_item.as_dict()]
    items.extend(children[path].as_dict() for path in sorted(children))
    return {
        "path": root_path,
        "elapsed_seconds": time.perf_counter() - started,
        "errors": root_item.errors,
        "skipped_symlinks": skipped_symlinks,
        "skipped_filesystems": skipped_filesystems,
        "skipped_containers": skipped_containers,
        "items": items,
    }


def _default_roots() -> list[str]:
    home = Path.home()
    return [
        str(home / ".codex/worktrees"),
        str(home / ".codex"),
        "/Users/kelvin/VibeCoding-WorkSpace/.task-worktrees",
        str(MAIN_CHECKOUT / ".task-worktrees"),
        str(MAIN_CHECKOUT / ".task-data/_scratch"),
        str(home / ".Trash"),
        "/private/var/vm",
    ]


def _pytest_temp_roots() -> tuple[list[str], float, int]:
    started = time.perf_counter()
    temp_root = tempfile.gettempdir()
    try:
        with os.scandir(temp_root) as iterator:
            matches = sorted(
                entry.path
                for entry in iterator
                if entry.name.startswith("msa-pytest.")
                and not entry.is_symlink()
            )
    except OSError:
        return [], time.perf_counter() - started, 1
    return matches, time.perf_counter() - started, 0


def _capture_metadata() -> dict[str, object]:
    metadata: dict[str, object] = {
        "captured_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "data_volume_available_bytes": None,
        "df_error": None,
        "vm_swapusage": None,
        "vm_swapusage_error": None,
        "origin_main_sha": None,
        "origin_main_sha_error": None,
    }

    try:
        metadata["data_volume_available_bytes"] = _read_available_bytes()
    except (OSError, subprocess.SubprocessError, IndexError, ValueError) as exc:
        metadata["df_error"] = str(exc)

    try:
        result = subprocess.run(
            ["sysctl", "vm.swapusage"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        metadata["vm_swapusage"] = result.stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        metadata["vm_swapusage_error"] = str(exc)

    try:
        result = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parents[1]), "rev-parse", "origin/main"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        metadata["origin_main_sha"] = result.stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        metadata["origin_main_sha_error"] = str(exc)
    return metadata


def _read_available_bytes() -> int:
    result = subprocess.run(
        ["df", "-k", "/System/Volumes/Data"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    lines = result.stdout.splitlines()
    available_index = lines[0].split().index("Available")
    return int(lines[-1].split()[available_index]) * 1024


def create_snapshot(extra_roots: list[str] | None = None) -> dict[str, object]:
    roots = _default_roots()
    if extra_roots:
        roots.extend(extra_roots)
    roots = list(dict.fromkeys(_absolute_path(path) for path in roots))

    pytest_roots, discovery_seconds, discovery_errors = _pytest_temp_roots()
    roots.extend(path for path in pytest_roots if path not in roots)

    metadata = _capture_metadata()
    initial_available = metadata["data_volume_available_bytes"]
    if isinstance(initial_available, int) and initial_available < _MIN_AVAILABLE_BYTES:
        raise LowSpaceError(
            f"可用空間低於 1 GiB ({initial_available} bytes); "
            "尚未開始掃描; 快照未寫入。"
        )

    root_records: list[dict[str, object]] = []
    active_root = ""
    last_space_check = time.perf_counter()

    def check_space(*, force: bool = False) -> None:
        nonlocal last_space_check
        now = time.perf_counter()
        if not force and now - last_space_check < 5:
            return
        last_space_check = now
        available = _read_available_bytes()
        if available < _MIN_AVAILABLE_BYTES:
            raise LowSpaceError(
                f"可用空間低於 1 GiB ({available} bytes); 已完成 "
                f"{len(root_records)} 個根目錄; 正在掃描 {active_root}; 快照未寫入。"
            )

    for root in roots:
        active_root = root
        try:
            check_space(force=True)
            root_records.append(scan_root(root, space_check=check_space))
            check_space(force=True)
        except LowSpaceError:
            raise
        except (OSError, subprocess.SubprocessError, IndexError, ValueError) as exc:
            raise LowSpaceError(
                f"空間安全檢查失敗; 已完成 {len(root_records)} 個根目錄; "
                f"目前根目錄 {active_root}; 快照未寫入: {exc}"
            ) from exc

    record: dict[str, object] = {
        "schema_version": 1,
        **metadata,
        "pytest_temp_root_count": len(pytest_roots),
        "pytest_temp_discovery_seconds": discovery_seconds,
        "pytest_temp_discovery_errors": discovery_errors,
        "roots": root_records,
    }
    # Keep snapshot JSON canonicalizable before writing it to the append-only log.
    return json.loads(json.dumps(record, sort_keys=True))


def _flatten_items(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    candidates: dict[str, list[dict[str, Any]]] = {}
    for root in snapshot.get("roots", []):
        for item in root.get("items", []):
            candidates.setdefault(item["path"], []).append(item)
    flattened: dict[str, dict[str, Any]] = {}
    for path, items in candidates.items():
        flattened[path] = next(
            (item for item in items if item.get("is_root")), items[0]
        )
    return flattened


def _is_descendant(path: str, ancestor: str) -> bool:
    prefix = ancestor.rstrip(os.sep) + os.sep
    return path != ancestor and path.startswith(prefix)


def _known_absence(snapshot: dict[str, Any], path: str) -> bool:
    covering_roots = [
        root
        for root in snapshot.get("roots", [])
        if path == root.get("path") or _is_descendant(path, root.get("path", ""))
    ]
    if not covering_roots:
        return False
    nearest_root = max(covering_roots, key=lambda root: len(root.get("path", "")))
    return nearest_root.get("errors", 1) == 0


def compare_snapshots(
    before: dict[str, Any], after: dict[str, Any], *, limit: int = 30
) -> dict[str, Any]:
    before_items = _flatten_items(before)
    after_items = _flatten_items(after)
    all_paths = set(before_items) | set(after_items)
    rows: list[dict[str, Any]] = []

    for path in all_paths:
        old_item = before_items.get(path)
        new_item = after_items.get(path)
        old_value = (
            (0 if _known_absence(before, path) else None)
            if old_item is None
            else old_item.get("private_bytes")
        )
        new_value = (
            (0 if _known_absence(after, path) else None)
            if new_item is None
            else new_item.get("private_bytes")
        )
        delta = (
            None
            if old_value is None or new_value is None
            else int(new_value) - int(old_value)
        )
        rows.append(
            {
                "path": path,
                "before_private_bytes": old_value,
                "after_private_bytes": new_value,
                "delta_private_bytes": delta,
            }
        )

    rows.sort(
        key=lambda row: (
            row["delta_private_bytes"] is None,
            -abs(row["delta_private_bytes"] or 0),
            row["path"],
        )
    )
    leaf_paths = [
        path
        for path in all_paths
        if not any(_is_descendant(other, path) for other in all_paths)
    ]
    known_leaf_rows = [
        row
        for row in rows
        if row["path"] in leaf_paths and row["delta_private_bytes"] is not None
    ]
    private_delta_total = sum(
        int(row["delta_private_bytes"]) for row in known_leaf_rows
    )
    available_before = before.get("data_volume_available_bytes")
    available_after = after.get("data_volume_available_bytes")
    if available_before is None or available_after is None:
        available_decrease = None
        unattributed = None
    else:
        available_decrease = int(available_before) - int(available_after)
        unattributed = available_decrease - private_delta_total

    displayed_rows = [
        row
        for row in rows
        if row["delta_private_bytes"] is None or row["delta_private_bytes"] != 0
    ]
    return {
        "before_captured_at": before.get("captured_at"),
        "after_captured_at": after.get("captured_at"),
        "available_before_bytes": available_before,
        "available_after_bytes": available_after,
        "available_decrease_bytes": available_decrease,
        "private_delta_total_bytes": private_delta_total,
        "unattributed_bytes": unattributed,
        "unknown_item_count": sum(
            1 for row in rows if row["delta_private_bytes"] is None
        ),
        "items": displayed_rows[:limit],
    }


def _format_size(value: int | None, *, signed: bool = False) -> str:
    if value is None:
        return "未知"
    magnitude = abs(value)
    if magnitude >= 1024**3:
        scaled, unit, precision = value / (1024**3), "GiB", 2
    elif magnitude >= 1024**2:
        scaled, unit, precision = value / (1024**2), "MiB", 2
    elif magnitude >= 1024:
        scaled, unit, precision = value / 1024, "KiB", 1
    else:
        return f"{value:+d} B" if signed else f"{value} B"
    rendered = f"{scaled:+.{precision}f}" if signed else f"{scaled:.{precision}f}"
    return f"{rendered} {unit}"


def format_diff(result: dict[str, Any]) -> str:
    lines = [
        f"快照: {result['before_captured_at']} → {result['after_captured_at']}",
        "可用空間: "
        f"{_format_size(result['available_before_bytes'])} → "
        f"{_format_size(result['available_after_bytes'])}"
        f" (減少量 {_format_size(result['available_decrease_bytes'], signed=True)})",
        "不重疊項目私有大小變化合計: "
        f"{_format_size(result['private_delta_total_bytes'], signed=True)}",
        "未歸因量 (可用空間減少量減合計): "
        f"{_format_size(result['unattributed_bytes'], signed=True)}",
        f"未知項目: {result['unknown_item_count']}",
        "前 30 項 (依私有大小變化絕對值排序):",
    ]
    for row in result["items"]:
        delta = row["delta_private_bytes"]
        lines.append(f"  {_format_size(delta, signed=True):>12}  {row['path']}")
    if not result["items"]:
        lines.append("  (沒有非零或未知項目變化)")
    return "\n".join(lines)


def _append_snapshot(path: Path, record: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as output:
        output.write(json.dumps(record, sort_keys=True, separators=(",", ":")))
        output.write("\n")


def _read_snapshots(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as source:
        for line in source:
            if line.strip():
                records.append(json.loads(line))
    return records


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    snapshot_parser = subparsers.add_parser("snapshot", help="append a space snapshot")
    snapshot_parser.add_argument(
        "--root", action="append", default=[], help="add a directory root to scan"
    )
    snapshot_parser.add_argument(
        "--file", type=Path, default=SNAPSHOT_FILE, help=argparse.SUPPRESS
    )

    diff_parser = subparsers.add_parser("diff", help="compare two snapshots")
    diff_parser.add_argument("--file", type=Path, default=SNAPSHOT_FILE)
    diff_parser.add_argument("--before", type=int, help="zero-based snapshot index")
    diff_parser.add_argument("--after", type=int, help="zero-based snapshot index")
    diff_parser.add_argument("--limit", type=int, default=30)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "snapshot":
        try:
            record = create_snapshot(args.root)
        except LowSpaceError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        _append_snapshot(args.file, record)
        roots = cast(list[dict[str, Any]], record["roots"])
        summary = {
            "snapshot_file": str(args.file),
            "captured_at": record["captured_at"],
            "roots": [
                {
                    "path": root["path"],
                    "elapsed_seconds": round(root["elapsed_seconds"], 3),
                    "errors": root["errors"],
                }
                for root in roots
            ],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    records = _read_snapshots(args.file)
    if args.before is None and args.after is None:
        if len(records) < 2:
            raise SystemExit("diff needs at least two snapshots")
        before_index, after_index = len(records) - 2, len(records) - 1
    else:
        before_index = args.before if args.before is not None else len(records) - 2
        after_index = args.after if args.after is not None else len(records) - 1
    try:
        before = records[before_index]
        after = records[after_index]
    except IndexError as exc:
        raise SystemExit("snapshot index is out of range") from exc
    print(format_diff(compare_snapshots(before, after, limit=args.limit)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
