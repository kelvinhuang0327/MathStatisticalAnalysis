#!/usr/bin/env python3
"""Record and compare read-only APFS private-size snapshots."""

from __future__ import annotations

import argparse
import ctypes
import datetime as dt
import errno
import json
import os
import plistlib
import re
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, cast

try:
    import fcntl
except ImportError:  # pragma: no cover - fcntl is unavailable on some platforms.
    fcntl = None  # type: ignore[assignment]

MAIN_CHECKOUT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
SNAPSHOT_FILE = MAIN_CHECKOUT / ".task-data/_scratch/space-snapshots/snapshots.jsonl"
_ATTR_BIT_MAP_COUNT = 5
_ATTR_CMNEXT_PRIVATESIZE = 0x00000008
_FSOPT_NOFOLLOW = 0x00000001
_FSOPT_ATTR_CMN_EXTENDED = 0x00000020
_BUFFER_SIZE = 256
_MIN_AVAILABLE_BYTES = 1024**3
_SPACE_CHECK_INTERVAL = 20_000
_PROTECTED_CONTAINER_PARTS = (
    ("Library", "Containers"),
    ("Library", "Group Containers"),
)
_SWAP_FIELD_RE = re.compile(
    r"\b(?P<field>total|used)\s*=\s*(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>[MG])\b",
    re.IGNORECASE,
)
_F_LOG2PHYS_EXT = 65
_LOG2PHYS_STRUCT = struct.Struct("=Iqq")
_LOG2PHYS_HOLE_FLAG = 0x1
_UF_COMPRESSED = getattr(stat, "UF_COMPRESSED", 0x20)


class _AttrList(ctypes.Structure):
    _fields_ = [
        ("bitmapcount", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16),
        ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32),
        ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


def _load_getattrlist() -> Any | None:
    if sys.platform != "darwin":
        return None
    getattrlist: Any = ctypes.CDLL(None, use_errno=True).getattrlist
    getattrlist.argtypes = [
        ctypes.c_char_p,
        ctypes.POINTER(_AttrList),
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint,
    ]
    getattrlist.restype = ctypes.c_int
    return getattrlist


_GETATTRLIST = _load_getattrlist()


class LowSpaceError(RuntimeError):
    """Raised when the data volume is below the configured safety threshold."""


@dataclass(slots=True)
class _ReclaimFile:
    path: str
    device: int
    inode: int
    size_bytes: int
    file_flags: int
    identity: tuple[int, ...] | None = None
    link_count: int = 1
    directory_entry_identity: tuple[int, int, str] | None = None
    extents: list[tuple[int, int]] | None = None
    unknown_reason: str | None = None


@dataclass(slots=True)
class _PathSnapshot:
    identity: tuple[int, ...] | None
    children: tuple[str, ...] | None = None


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
    if _GETATTRLIST is None:
        raise OSError("getattrlist is unavailable on this platform")

    attrs = _AttrList(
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
    result = _GETATTRLIST(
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
        parts[index : index + 2] in _PROTECTED_CONTAINER_PARTS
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
        if space_check is not None and visited_entries % _SPACE_CHECK_INTERVAL == 0:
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
            if space_check is not None and visited_entries % _SPACE_CHECK_INTERVAL == 0:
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
                _add_file_size(entry_path, info, root_item, child_item, seen_inodes)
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


def default_roots(*, home: Path | None = None, temp_root: str | None = None) -> list[str]:
    home = Path.home() if home is None else home
    temp_root = tempfile.gettempdir() if temp_root is None else temp_root
    return [
        str(home / ".codex/worktrees"),
        str(home / ".codex"),
        "/System/Volumes/VM",
        str(MAIN_CHECKOUT.parent / ".task-worktrees"),
        str(MAIN_CHECKOUT / ".task-worktrees"),
        str(MAIN_CHECKOUT / ".task-data/_scratch"),
        str(home / "Library/Caches"),
        temp_root,
        str(home / ".claude"),
        str(home / "Library/Application Support/Claude"),
        str(home / "Library/Logs"),
        str(home / ".Trash"),
        "/private/var/vm",
    ]


def pytest_temp_roots(
    temp_root: str | None = None,
) -> tuple[list[str], float, int]:
    started = time.perf_counter()
    temp_root = tempfile.gettempdir() if temp_root is None else temp_root
    try:
        with os.scandir(temp_root) as iterator:
            matches = sorted(
                entry.path
                for entry in iterator
                if entry.name.startswith("msa-pytest.") and not entry.is_symlink()
            )
    except OSError:
        return [], time.perf_counter() - started, 1
    return matches, time.perf_counter() - started, 0


def parse_swapusage(value: str) -> tuple[int, int]:
    """Parse vm.swapusage total and used values into bytes (M/G are binary)."""
    fields: dict[str, int] = {}
    for match in _SWAP_FIELD_RE.finditer(value):
        field = match.group("field").casefold()
        multiplier = 1024**2 if match.group("unit").upper() == "M" else 1024**3
        byte_count = Decimal(match.group("value")) * multiplier
        fields[field] = int(byte_count.to_integral_value(rounding=ROUND_HALF_UP))
    if "total" not in fields or "used" not in fields:
        raise ValueError("vm.swapusage must contain total and used values with M or G units")
    return fields["total"], fields["used"]


def _parse_aware_timestamp(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def parse_apfs_volume_snapshot(
    info: Mapping[str, object],
    apfs: Mapping[str, object],
    *,
    data_available_bytes: int | None,
    swap_text: str | None,
    captured_at: str,
) -> dict[str, object]:
    """Build a fast APFS volume snapshot without walking directory trees."""
    result: dict[str, object] = {
        "schema_version": 1,
        "captured_at": captured_at,
        "status": "UNKNOWN",
        "container_id": None,
        "container_free_bytes": None,
        "data_volume_device": None,
        "data_volume_available_bytes": data_available_bytes,
        "volumes": [],
        "swap": {"total_bytes": None, "used_bytes": None},
        "swap_vm_volume_included": False,
        "errors": [],
    }
    errors: list[str] = []
    if _parse_aware_timestamp(captured_at) is None:
        errors.append("snapshot time is missing, invalid, or lacks a timezone")
    if str(info.get("FilesystemType", "")).casefold() != "apfs":
        errors.append("data-volume filesystem is missing or is not APFS")
    container_id = info.get("APFSContainerReference")
    data_device = info.get("DeviceIdentifier")
    raw_containers = apfs.get("Containers")
    if not isinstance(container_id, str) or not container_id:
        errors.append("data APFS container identity is missing")
    if not isinstance(data_device, str) or not data_device:
        errors.append("data APFS volume identity is missing")
    if not isinstance(raw_containers, list):
        errors.append("APFS container list is unavailable")

    matching: list[Mapping[str, object]] = []
    if isinstance(raw_containers, list) and isinstance(container_id, str):
        containers: list[object] = cast(list[object], raw_containers)
        for candidate in containers:
            if not isinstance(candidate, dict):
                errors.append("invalid APFS container record")
                continue
            container = cast(dict[str, object], candidate)
            if container.get("ContainerReference") == container_id:
                matching.append(container)
    if len(matching) != 1:
        errors.append("data APFS container does not match exactly one listed container")
    if len(matching) == 1:
        container = matching[0]
        free_bytes = container.get("CapacityFree")
        raw_volumes = container.get("Volumes")
        if type(free_bytes) is not int or free_bytes < 0:
            errors.append("APFS container free capacity is missing or invalid")
        else:
            result["container_free_bytes"] = free_bytes
        if not isinstance(raw_volumes, list) or not raw_volumes:
            errors.append("APFS volume list is missing or empty")
        else:
            volumes: list[dict[str, object]] = []
            seen_devices: set[str] = set()
            data_role_devices: list[str] = []
            vm_role_devices: list[str] = []
            raw_volume_items: list[object] = cast(list[object], raw_volumes)
            for candidate in raw_volume_items:
                if not isinstance(candidate, dict):
                    errors.append("invalid APFS volume record")
                    continue
                volume = cast(dict[str, object], candidate)
                device = volume.get("DeviceIdentifier")
                roles = volume.get("Roles")
                used_bytes = volume.get("CapacityInUse")
                if not isinstance(device, str) or not device or device in seen_devices:
                    errors.append("APFS volume identity is missing or duplicated")
                    continue
                role_items: list[object] = (
                    cast(list[object], roles) if isinstance(roles, list) else []
                )
                if not isinstance(roles, list) or not all(
                    isinstance(role, str) for role in role_items
                ):
                    errors.append("APFS volume roles are missing or invalid")
                    continue
                if type(used_bytes) is not int or used_bytes < 0:
                    errors.append("APFS volume used capacity is missing or invalid")
                    continue
                seen_devices.add(device)
                normalized_roles = sorted(cast(list[str], role_items))
                if len(normalized_roles) != len(set(normalized_roles)):
                    errors.append("APFS volume roles are duplicated")
                    continue
                volumes.append(
                    {"device": device, "roles": normalized_roles, "used_bytes": used_bytes}
                )
                if "Data" in normalized_roles:
                    data_role_devices.append(device)
                if "VM" in normalized_roles:
                    vm_role_devices.append(device)
            if len(data_role_devices) != 1 or data_role_devices[0] != data_device:
                errors.append("listed container lacks one identified Data volume")
            if len(vm_role_devices) != 1:
                errors.append("listed container must contain exactly one VM volume")
            if (
                len(data_role_devices) == 1
                and len(vm_role_devices) == 1
                and data_role_devices[0] == vm_role_devices[0]
            ):
                errors.append("Data and VM roles must identify distinct volumes")
            if not errors:
                result["container_id"] = container_id
                result["data_volume_device"] = data_device
                result["volumes"] = sorted(volumes, key=lambda volume: str(volume["device"]))
                result["swap_vm_volume_included"] = len(vm_role_devices) == 1
    if swap_text is None:
        errors.append("vm.swapusage is unavailable")
    else:
        try:
            total_bytes, used_bytes = parse_swapusage(swap_text)
        except ValueError as exc:
            errors.append(str(exc))
        else:
            result["swap"] = {"total_bytes": total_bytes, "used_bytes": used_bytes}
            if used_bytes > total_bytes:
                errors.append("vm.swapusage used capacity exceeds total capacity")
    if type(data_available_bytes) is not int or data_available_bytes < 0:
        errors.append("Data volume df available capacity is missing or invalid")
    result["errors"] = errors
    result["status"] = (
        "COMPLETE" if not errors else "PARTIAL" if result["container_id"] else "UNKNOWN"
    )
    return cast(dict[str, object], json.loads(json.dumps(result, sort_keys=True)))


def _volume_command(command: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(command, check=True, capture_output=True, timeout=timeout)


def capture_volume_snapshot() -> dict[str, object]:
    """Capture container and volume counters using only bounded system queries."""
    captured_at = dt.datetime.now().astimezone().isoformat(timespec="microseconds")
    errors: list[str] = []
    info: Mapping[str, object] = {}
    apfs: Mapping[str, object] = {}
    data_available: int | None = None
    swap_text: str | None = None
    try:
        info = cast(
            Mapping[str, object],
            plistlib.loads(
                _volume_command(["diskutil", "info", "-plist", "/System/Volumes/Data"], 5).stdout
            ),
        )
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException) as exc:
        errors.append(f"Data volume identity: {exc}")
    try:
        apfs = cast(
            Mapping[str, object],
            plistlib.loads(_volume_command(["diskutil", "apfs", "list", "-plist"], 5).stdout),
        )
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException) as exc:
        errors.append(f"APFS volume list: {exc}")
    try:
        data_available = _read_available_bytes()
    except (OSError, subprocess.SubprocessError, IndexError, ValueError) as exc:
        errors.append(f"Data volume df: {exc}")
    try:
        swap_text = _volume_command(["sysctl", "vm.swapusage"], 5).stdout.decode().strip()
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        errors.append(f"vm.swapusage: {exc}")
    snapshot = parse_apfs_volume_snapshot(
        info,
        apfs,
        data_available_bytes=data_available,
        swap_text=swap_text,
        captured_at=captured_at,
    )
    if errors:
        combined = [*cast(list[str], snapshot["errors"]), *errors]
        snapshot["errors"] = list(dict.fromkeys(combined))
        snapshot["status"] = "UNKNOWN"
    return snapshot


def _volume_records(value: object) -> dict[str, dict[str, object]] | None:
    if not isinstance(value, list):
        return None
    records: dict[str, dict[str, object]] = {}
    for candidate in cast(list[object], value):
        if not isinstance(candidate, dict):
            return None
        record = cast(dict[str, object], candidate)
        device = record.get("device")
        roles = record.get("roles")
        used = record.get("used_bytes")
        if (
            not isinstance(device, str)
            or not device
            or device in records
            or not isinstance(roles, list)
            or type(used) is not int
            or used < 0
        ):
            return None
        role_values = cast(list[object], roles)
        if not all(isinstance(role, str) for role in role_values):
            return None
        role_strings = cast(list[str], role_values)
        if not role_strings or len(role_strings) != len(set(role_strings)):
            return None
        records[device] = record
    return records


def _complete_volume_snapshot(
    value: Mapping[str, object], label: str
) -> tuple[list[str], dt.datetime | None]:
    errors: list[str] = []
    if type(value.get("schema_version")) is not int or value.get("schema_version") != 1:
        errors.append("snapshot schema is missing or unsupported")
    if value.get("status") != "COMPLETE":
        errors.append("snapshot is not marked COMPLETE")
    recorded_errors = value.get("errors")
    if not isinstance(recorded_errors, list) or recorded_errors:
        errors.append("snapshot contains errors or has no error list")
    container_id = value.get("container_id")
    if not isinstance(container_id, str) or not container_id:
        errors.append("container identity is missing")
    captured_at = _parse_aware_timestamp(value.get("captured_at"))
    if captured_at is None:
        errors.append("snapshot time is missing, invalid, or lacks a timezone")
    for key, field_label in (
        ("container_free_bytes", "container free capacity"),
        ("data_volume_available_bytes", "Data available capacity"),
    ):
        counter = value.get(key)
        if type(counter) is not int or counter < 0:
            errors.append(f"{field_label} is missing or invalid")
    data_device = value.get("data_volume_device")
    if not isinstance(data_device, str) or not data_device:
        errors.append("Data volume identity is missing")
    records = _volume_records(value.get("volumes"))
    if records is None or not records:
        errors.append("volume records are missing or invalid")
    else:
        data_matches = [
            device for device, row in records.items() if "Data" in cast(list[str], row["roles"])
        ]
        vm_matches = [
            device for device, row in records.items() if "VM" in cast(list[str], row["roles"])
        ]
        if len(data_matches) != 1 or data_matches[0] != data_device:
            errors.append("Data volume identity does not match exactly one Data role")
        if len(vm_matches) != 1:
            errors.append("snapshot does not identify exactly one VM volume")
        if len(data_matches) == 1 and len(vm_matches) == 1 and data_matches[0] == vm_matches[0]:
            errors.append("Data and VM roles must identify distinct volumes")
    swap = value.get("swap")
    if not isinstance(swap, dict):
        errors.append("swap counters are missing")
    else:
        swap_record = cast(dict[str, object], swap)
        total = swap_record.get("total_bytes")
        used = swap_record.get("used_bytes")
        if (
            type(total) is not int
            or total < 0
            or type(used) is not int
            or used < 0
            or (type(total) is int and type(used) is int and used > total)
        ):
            errors.append("swap counters are missing or invalid")
    if value.get("swap_vm_volume_included") is not True:
        errors.append("VM volume inclusion is not verified")
    return [f"{label}: {item}" for item in errors], captured_at


def compare_volume_snapshots(
    before: Mapping[str, object], after: Mapping[str, object]
) -> dict[str, object]:
    """Compare two complete snapshots from the same APFS container."""
    result: dict[str, object] = {
        "status": "UNKNOWN",
        "before_captured_at": before.get("captured_at"),
        "after_captured_at": after.get("captured_at"),
        "container_free_delta_bytes": None,
        "data_used_release_bytes": None,
        "vm_used_release_bytes": None,
        "other_volume_used_release_bytes": None,
        "volume_used_release_total_bytes": None,
        "unattributed_residual_bytes": None,
        "df_available_delta_bytes": None,
        "swap_used_delta_bytes": None,
        "swap_is_separate_from_volume_equation": True,
        "errors": [],
    }
    errors: list[str] = []
    before_errors, before_time = _complete_volume_snapshot(before, "before")
    after_errors, after_time = _complete_volume_snapshot(after, "after")
    errors.extend(before_errors)
    errors.extend(after_errors)
    if before.get("status") != "COMPLETE" or after.get("status") != "COMPLETE":
        errors.append("one or both volume snapshots are incomplete")
    if before_time is not None and after_time is not None and after_time < before_time:
        errors.append("snapshot times are not monotonic")
    if not before.get("container_id") or before.get("container_id") != after.get("container_id"):
        errors.append("container identity is missing or changed")
    old_by_device = _volume_records(before.get("volumes"))
    new_by_device = _volume_records(after.get("volumes"))
    if old_by_device is None or new_by_device is None:
        errors.append("volume records are missing or invalid")
        result["errors"] = errors
        return result
    if not old_by_device or old_by_device.keys() != new_by_device.keys():
        errors.append("volume identities differ")
    releases: dict[str, int] = {}
    if not errors:
        for device, old in old_by_device.items():
            new = new_by_device[device]
            if old.get("roles") != new.get("roles"):
                errors.append(f"volume roles changed for {device}")
                continue
            old_used, new_used = old.get("used_bytes"), new.get("used_bytes")
            if type(old_used) is not int or type(new_used) is not int:
                errors.append(f"volume use is missing for {device}")
                continue
            releases[device] = old_used - new_used
    old_free_value = before.get("container_free_bytes")
    new_free_value = after.get("container_free_bytes")
    if type(old_free_value) is not int or type(new_free_value) is not int:
        errors.append("container free capacity is missing")
    if errors:
        result["errors"] = errors
        return result
    old_free = cast(int, old_free_value)
    new_free = cast(int, new_free_value)
    total_release = sum(releases.values())
    free_delta = new_free - old_free
    result["status"] = "COMPLETE"
    result["container_free_delta_bytes"] = free_delta
    result["volume_used_release_total_bytes"] = total_release
    result["unattributed_residual_bytes"] = free_delta - total_release
    old_df = before.get("data_volume_available_bytes")
    new_df = after.get("data_volume_available_bytes")
    result["df_available_delta_bytes"] = (
        new_df - old_df if type(old_df) is int and type(new_df) is int else None
    )
    old_data_value, new_data_value = (
        before.get("data_volume_device"),
        after.get("data_volume_device"),
    )
    old_data = old_data_value if isinstance(old_data_value, str) else ""
    new_data = new_data_value if isinstance(new_data_value, str) else ""
    data_release_bytes: int | None = None
    if old_data != new_data or old_data not in old_by_device:
        result["status"] = "PARTIAL"
        result["errors"] = ["Data volume identity is missing or changed"]
    else:
        data_release_bytes = releases[old_data]
        result["data_used_release_bytes"] = data_release_bytes
    old_vm = {
        device
        for device, item in old_by_device.items()
        if isinstance(item.get("roles"), list) and "VM" in cast(list[str], item["roles"])
    }
    new_vm = {
        device
        for device, item in new_by_device.items()
        if isinstance(item.get("roles"), list) and "VM" in cast(list[str], item["roles"])
    }
    if old_vm != new_vm or len(old_vm) != 1:
        result["status"] = "PARTIAL"
        result["errors"] = ["VM volume identity is missing or changed"]
    else:
        vm_device = next(iter(old_vm))
        result["vm_used_release_bytes"] = releases[vm_device]
        result["other_volume_used_release_bytes"] = (
            total_release - releases[vm_device] - (data_release_bytes or 0)
        )
    old_swap, new_swap = before.get("swap"), after.get("swap")
    if isinstance(old_swap, dict) and isinstance(new_swap, dict):
        old_swap_values = cast(dict[str, object], old_swap)
        new_swap_values = cast(dict[str, object], new_swap)
        old_used, new_used = (
            old_swap_values.get("used_bytes"),
            new_swap_values.get("used_bytes"),
        )
        if type(old_used) is int and type(new_used) is int:
            result["swap_used_delta_bytes"] = new_used - old_used
    return result


def _capture_metadata() -> dict[str, object]:
    metadata: dict[str, object] = {
        "captured_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "data_volume_available_bytes": None,
        "df_error": None,
        "vm_swapusage": None,
        "vm_swapusage_error": None,
        "swap": {"total_bytes": None, "used_bytes": None},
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
        swapusage = result.stdout.strip()
        metadata["vm_swapusage"] = swapusage
        try:
            total_bytes, used_bytes = parse_swapusage(swapusage)
        except ValueError as exc:
            metadata["vm_swapusage_error"] = str(exc)
        else:
            metadata["swap"] = {
                "total_bytes": total_bytes,
                "used_bytes": used_bytes,
            }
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
    roots = default_roots()
    if extra_roots:
        roots.extend(extra_roots)
    roots = list(dict.fromkeys(_absolute_path(path) for path in roots))

    pytest_roots, discovery_seconds, discovery_errors = pytest_temp_roots()
    roots.extend(path for path in pytest_roots if path not in roots)

    metadata = _capture_metadata()
    initial_available = metadata["data_volume_available_bytes"]
    if isinstance(initial_available, int) and initial_available < _MIN_AVAILABLE_BYTES:
        raise LowSpaceError(
            f"可用空間低於 1 GiB ({initial_available} bytes); 尚未開始掃描; 快照未寫入。"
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
        "schema_version": 2,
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
        flattened[path] = next((item for item in items if item.get("is_root")), items[0])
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


def _leaf_paths(paths: set[str]) -> set[str]:
    """Return paths without descendants using indexed separator-prefix lookups."""
    paths_by_descendant_prefix: dict[str, list[str]] = {}
    for path in paths:
        descendant_prefix = path.rstrip(os.sep) + os.sep
        paths_by_descendant_prefix.setdefault(descendant_prefix, []).append(path)

    non_leaf_paths: set[str] = set()
    for path in paths:
        for separator_index, character in enumerate(path):
            if character != os.sep:
                continue
            prefix = path[: separator_index + 1]
            for ancestor in paths_by_descendant_prefix.get(prefix, ()):
                if ancestor != path:
                    non_leaf_paths.add(ancestor)
    return paths - non_leaf_paths


def _swap_value(snapshot: dict[str, Any], field: str) -> tuple[int | None, bool]:
    swap = snapshot.get("swap")
    if not isinstance(swap, dict):
        return None, True
    swap_values = cast(dict[str, object], swap)
    if field not in swap_values:
        return None, True
    value = swap_values[field]
    if type(value) is not int or value < 0:
        return None, False
    return value, False


def _swap_delta(
    before: dict[str, Any], after: dict[str, Any], field: str
) -> tuple[int | None, int | None, int | None, bool]:
    old_value, old_missing = _swap_value(before, field)
    new_value, new_missing = _swap_value(after, field)
    delta = new_value - old_value if old_value is not None and new_value is not None else None
    return old_value, new_value, delta, old_missing or new_missing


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
        delta = None if old_value is None or new_value is None else int(new_value) - int(old_value)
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
    leaf_paths = _leaf_paths(all_paths)
    known_leaf_rows = [
        row for row in rows if row["path"] in leaf_paths and row["delta_private_bytes"] is not None
    ]
    private_delta_total = sum(int(row["delta_private_bytes"]) for row in known_leaf_rows)
    available_before = before.get("data_volume_available_bytes")
    available_after = after.get("data_volume_available_bytes")
    if available_before is None or available_after is None:
        available_decrease = None
        unattributed = None
    else:
        available_decrease = int(available_before) - int(available_after)
        unattributed = available_decrease - private_delta_total

    swap_total_before, swap_total_after, swap_total_delta, swap_total_missing = _swap_delta(
        before, after, "total_bytes"
    )
    swap_used_before, swap_used_after, swap_used_delta, swap_used_missing = _swap_delta(
        before, after, "used_bytes"
    )
    swap_vm_root_included = any(
        root.get("path") == "/System/Volumes/VM"
        for snapshot in (before, after)
        for root in snapshot.get("roots", [])
    )
    if unattributed is None:
        unattributed_after_swap = None
        swap_adjustment = None
    elif swap_vm_root_included:
        # /System/Volumes/VM is already in the APFS size delta; never subtract it twice.
        unattributed_after_swap = unattributed
        swap_adjustment = 0
    elif swap_total_delta is None:
        unattributed_after_swap = None
        swap_adjustment = None
    else:
        swap_adjustment = swap_total_delta
        unattributed_after_swap = unattributed - swap_adjustment

    displayed_rows = [
        row for row in rows if row["delta_private_bytes"] is None or row["delta_private_bytes"] != 0
    ]
    return {
        "before_captured_at": before.get("captured_at"),
        "after_captured_at": after.get("captured_at"),
        "available_before_bytes": available_before,
        "available_after_bytes": available_after,
        "available_decrease_bytes": available_decrease,
        "private_delta_total_bytes": private_delta_total,
        "unattributed_bytes": unattributed,
        "swap_total_before_bytes": swap_total_before,
        "swap_total_after_bytes": swap_total_after,
        "swap_total_delta_bytes": swap_total_delta,
        "swap_total_field_missing": swap_total_missing,
        "swap_used_before_bytes": swap_used_before,
        "swap_used_after_bytes": swap_used_after,
        "swap_used_delta_bytes": swap_used_delta,
        "swap_used_field_missing": swap_used_missing,
        "swap_vm_root_included": swap_vm_root_included,
        "swap_adjustment_bytes": swap_adjustment,
        "unattributed_after_swap_bytes": unattributed_after_swap,
        "unknown_item_count": sum(1 for row in rows if row["delta_private_bytes"] is None),
        "items": displayed_rows[:limit],
    }


def _nonnegative_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _scratch_root_view(
    snapshot: dict[str, Any], root_path: str
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]], list[str]]:
    errors: list[str] = []
    roots = snapshot.get("roots")
    if not isinstance(roots, list):
        return None, {}, ["roots is not a list"]
    roots = cast(list[Any], roots)
    root_records = [cast(dict[str, Any], root) for root in roots if isinstance(root, dict)]
    matching = [root for root in root_records if root.get("path") == root_path]
    if len(matching) != 1:
        return None, {}, [f"target root match count is {len(matching)}"]
    root = matching[0]
    if _nonnegative_int(root.get("errors")) != 0:
        errors.append("target root has read errors")
    items = root.get("items")
    if not isinstance(items, list):
        return root, {}, [*errors, "target root items is not a list"]
    items = cast(list[Any], items)
    item_records = [cast(dict[str, Any], item) for item in items if isinstance(item, dict)]
    root_items = [
        item
        for item in item_records
        if item.get("path") == root_path and item.get("is_root") is True
    ]
    if len(root_items) != 1:
        errors.append(f"root item match count is {len(root_items)}")
    children: dict[str, dict[str, Any]] = {}
    conflicting_paths: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        typed_item = cast(dict[str, Any], item)
        if typed_item.get("is_root") is True:
            continue
        path = typed_item.get("path")
        if not isinstance(path, str) or os.path.dirname(path) != root_path:
            errors.append("root has a malformed or non-direct child item")
            continue
        prior = children.get(path)
        if prior is None:
            children[path] = typed_item
        elif any(
            prior.get(field) != typed_item.get(field)
            for field in ("kind", "private_bytes", "logical_bytes", "errors")
        ):
            conflicting_paths.add(path)
        # Identical duplicate paths are represented once; root totals stay authoritative.
    for path in conflicting_paths:
        children[path] = {"path": path, "private_bytes": None, "logical_bytes": None, "errors": 1}
    for item in root_items:
        if _nonnegative_int(item.get("errors")) != 0:
            errors.append("root summary item has read errors")
    return root, children, errors


def _plan_reason_index(
    plan: dict[str, Any], root_path: str
) -> tuple[dict[str, set[tuple[str, str]]], int, list[str]]:
    errors: list[str] = []
    if plan.get("status") != "COMPLETE":
        errors.append("reclaim plan status is not COMPLETE")
    if _parse_aware_timestamp(plan.get("observed_at")) is None:
        errors.append("reclaim plan observed_at is missing or invalid")
    entries = plan.get("items")
    if not isinstance(entries, list):
        return {}, 0, [*errors, "reclaim plan items is not a list"]
    entries = cast(list[Any], entries)
    reason_index: dict[str, set[tuple[str, str]]] = {}
    duplicate_rows = 0
    for raw_entry in entries:
        if not isinstance(raw_entry, dict):
            errors.append("reclaim plan has a non-object item")
            continue
        entry = cast(dict[str, Any], raw_entry)
        raw_path = entry.get("path")
        if not isinstance(raw_path, str) or not os.path.isabs(raw_path):
            errors.append("reclaim plan has a missing or non-absolute path")
            continue
        path = os.path.abspath(raw_path)
        if path != root_path and not _is_descendant(path, root_path):
            continue
        category = entry.get("category")
        reason = entry.get("reason")
        if (
            not isinstance(category, str)
            or not category
            or not isinstance(reason, str)
            or not reason
        ):
            errors.append("reclaim plan has a missing category or reason")
            continue
        values = reason_index.setdefault(path, set())
        if values:
            duplicate_rows += 1
        values.add((category, reason))
    return reason_index, duplicate_rows, errors


def attribute_scratch_delta(
    before: dict[str, Any],
    after: dict[str, Any],
    plan: dict[str, Any] | None,
    *,
    root_path: str,
) -> dict[str, Any]:
    """Join historical private-byte deltas to bounded reclaim-plan reasons.

    This function reads supplied records only. Plan logical sizes are never used as
    private-size measurements, and a historical reason is never a deletion grant.
    """
    root_path = os.path.abspath(root_path)
    before_at = _parse_aware_timestamp(before.get("captured_at"))
    after_at = _parse_aware_timestamp(after.get("captured_at"))
    base: dict[str, Any] = {
        "status": "UNKNOWN",
        "root_path": root_path,
        "before_captured_at": before.get("captured_at"),
        "after_captured_at": after.get("captured_at"),
        "reclaim_plan_observed_at": plan.get("observed_at") if plan is not None else None,
        "plan_provided": plan is not None,
        "historical_classification_only": True,
        "cleanup_permission": False,
        "errors": [],
    }
    errors: list[str] = []
    before_schema = before.get("schema_version")
    after_schema = after.get("schema_version")
    if type(before_schema) is not int or type(after_schema) is not int:
        errors.append("snapshot schema_version is missing or invalid")
    elif before_schema != 2 or after_schema != 2:
        errors.append("snapshot schema_version is unsupported")
    elif before_schema != after_schema:
        errors.append("snapshot schema_version differs")
    if before_at is None or after_at is None:
        errors.append("snapshot timestamp is missing, naive, or invalid")
    elif after_at <= before_at:
        errors.append("after snapshot is not later than before snapshot")

    before_root, before_items, before_errors = _scratch_root_view(before, root_path)
    after_root, after_items, after_errors = _scratch_root_view(after, root_path)
    errors.extend(f"before: {error}" for error in before_errors)
    errors.extend(f"after: {error}" for error in after_errors)
    if errors or before_root is None or after_root is None:
        return {**base, "errors": errors or ["target root is unavailable"]}

    before_summary = next(
        item
        for item in before_root["items"]
        if item.get("path") == root_path and item.get("is_root") is True
    )
    after_summary = next(
        item
        for item in after_root["items"]
        if item.get("path") == root_path and item.get("is_root") is True
    )
    before_private = _nonnegative_int(before_summary.get("private_bytes"))
    after_private = _nonnegative_int(after_summary.get("private_bytes"))
    before_logical = _nonnegative_int(before_summary.get("logical_bytes"))
    after_logical = _nonnegative_int(after_summary.get("logical_bytes"))
    if before_private is None or after_private is None:
        errors.append("root private_bytes is missing or invalid")
    if before_logical is None or after_logical is None:
        errors.append("root logical_bytes is missing or invalid")
    if errors:
        return {**base, "errors": errors}

    if plan is None:
        reason_index, duplicate_plan_rows = {}, 0
        plan_errors = ["reclaim plan was not provided; reason attribution is UNKNOWN"]
    else:
        reason_index, duplicate_plan_rows, plan_errors = _plan_reason_index(plan, root_path)
    all_paths = set(before_items) | set(after_items)
    reason_totals: dict[tuple[str, str], dict[str, Any]] = {}
    growth_rows: list[dict[str, Any]] = []
    known_private_delta = 0
    classified_private_delta = 0
    unclassified_private_delta = 0
    unknown_path_count = 0
    unknown_reason_count = 0
    counts = {key: 0 for key in ("added", "grown", "shrunk", "disappeared", "unchanged", "unknown")}

    def classify(path: str) -> tuple[str, str] | None:
        candidates = [
            (candidate, choices)
            for candidate, choices in reason_index.items()
            if candidate == path or _is_descendant(path, candidate)
        ]
        if not candidates:
            return None
        longest = max(len(candidate) for candidate, _ in candidates)
        choices = {
            value
            for candidate, values in candidates
            if len(candidate) == longest
            for value in values
        }
        return next(iter(choices)) if len(choices) == 1 else None

    for path in sorted(all_paths):
        old_item = before_items.get(path)
        new_item = after_items.get(path)
        if old_item is None:
            old_value = 0
        else:
            old_value = _nonnegative_int(old_item.get("private_bytes"))
            if _nonnegative_int(old_item.get("errors")) != 0:
                old_value = None
        if new_item is None:
            new_value = 0
        else:
            new_value = _nonnegative_int(new_item.get("private_bytes"))
            if _nonnegative_int(new_item.get("errors")) != 0:
                new_value = None
        if old_value is None or new_value is None:
            unknown_path_count += 1
            counts["unknown"] += 1
            continue
        delta = new_value - old_value
        known_private_delta += delta
        if old_item is None:
            counts["added"] += 1
        elif new_item is None:
            counts["disappeared"] += 1
        elif delta > 0:
            counts["grown"] += 1
        elif delta < 0:
            counts["shrunk"] += 1
        else:
            counts["unchanged"] += 1
        reason = classify(path)
        if delta > 0:
            growth_rows.append(
                {
                    "relative_path": os.path.relpath(path, root_path),
                    "change": "added" if old_item is None else "grown",
                    "before_private_bytes": old_value,
                    "after_private_bytes": new_value,
                    "private_delta_bytes": delta,
                    "category": reason[0] if reason is not None else None,
                    "reason": reason[1] if reason is not None else None,
                }
            )
        if reason is None:
            unknown_reason_count += 1
            unclassified_private_delta += delta
            continue
        classified_private_delta += delta
        total = reason_totals.setdefault(
            reason,
            {
                "category": reason[0],
                "reason": reason[1],
                "path_count": 0,
                "private_delta_bytes": 0,
            },
        )
        total["path_count"] += 1
        total["private_delta_bytes"] += delta

    if known_private_delta != classified_private_delta + unclassified_private_delta:
        errors.append("reason totals do not reconcile to known path deltas")
    root_private_delta = cast(int, after_private) - cast(int, before_private)
    residual = root_private_delta - known_private_delta
    reconciliation_complete = unknown_path_count == 0 and residual == 0
    volume_before = _nonnegative_int(before.get("data_volume_available_bytes"))
    volume_after = _nonnegative_int(after.get("data_volume_available_bytes"))
    plan_valid = not plan_errors
    if not unknown_path_count and residual != 0:
        status = "FAIL"
    elif reconciliation_complete and plan_valid and unknown_reason_count == 0:
        status = "COMPLETE"
    else:
        status = "PARTIAL"
    return {
        **base,
        "status": status,
        "errors": errors + plan_errors,
        "before_root_private_bytes": before_private,
        "after_root_private_bytes": after_private,
        "root_private_delta_bytes": root_private_delta,
        "before_root_logical_bytes": before_logical,
        "after_root_logical_bytes": after_logical,
        "root_logical_delta_bytes": cast(int, after_logical) - cast(int, before_logical),
        "available_space_delta_bytes": (
            volume_after - volume_before
            if volume_before is not None and volume_after is not None
            else None
        ),
        "comparable_path_count": len(all_paths),
        "unknown_path_count": unknown_path_count,
        "path_change_counts": counts,
        "known_path_private_delta_bytes": known_private_delta,
        "root_reconciliation_residual_bytes": residual if unknown_path_count == 0 else None,
        "root_reconciliation_status": (
            "PASS" if reconciliation_complete else "FAIL" if unknown_path_count == 0 else "UNKNOWN"
        ),
        "classified_private_delta_bytes": classified_private_delta,
        "unclassified_private_delta_bytes": unclassified_private_delta,
        "unknown_reason_count": unknown_reason_count,
        "duplicate_plan_rows": duplicate_plan_rows,
        "plan_status": plan.get("status") if plan is not None else "NOT_PROVIDED",
        "plan_is_preview_only": (
            plan.get("estimates_are_preview_only") is True if plan is not None else None
        ),
        "reason_totals": [reason_totals[key] for key in sorted(reason_totals)],
        "path_growth_totals": growth_rows,
    }


def limit_scratch_attribution(result: dict[str, Any], limit: int) -> dict[str, Any]:
    if limit < 0:
        raise ValueError("display limit must be nonnegative")
    rows = result.get("reason_totals", [])
    ordered = sorted(
        rows,
        key=lambda row: (
            -abs(row["private_delta_bytes"]),
            row["category"],
            row["reason"],
        ),
    )
    displayed = ordered[:limit]
    omitted = ordered[limit:]
    growth = sorted(
        (row for row in result.get("path_growth_totals", []) if row["private_delta_bytes"] > 0),
        key=lambda row: (-row["private_delta_bytes"], row["relative_path"]),
    )
    displayed_growth = growth[:limit]
    omitted_growth = growth[limit:]
    limited = {key: value for key, value in result.items() if key != "path_growth_totals"}
    return {
        **limited,
        "reason_totals": displayed,
        "reason_totals_total_count": len(ordered),
        "reason_totals_displayed_count": len(displayed),
        "reason_totals_omitted_count": len(omitted),
        "reason_totals_omitted_private_delta_bytes": sum(
            row["private_delta_bytes"] for row in omitted
        ),
        "path_growth_top": displayed_growth,
        "path_growth_candidate_count": len(growth),
        "path_growth_total_private_delta_bytes": sum(row["private_delta_bytes"] for row in growth),
        "path_growth_omitted_count": len(omitted_growth),
        "path_growth_omitted_private_delta_bytes": sum(
            row["private_delta_bytes"] for row in omitted_growth
        ),
    }


def format_scratch_attribution(result: dict[str, Any], *, limit: int = 30) -> str:
    displayed = limit_scratch_attribution(result, limit)
    lines = [
        f"離線歸因狀態: {result['status']}",
        f"計畫: {result.get('plan_status')} (提供={result.get('plan_provided')})",
        f"快照: {result.get('before_captured_at')} → {result.get('after_captured_at')}",
        "私有位元組: "
        f"{_format_size(result.get('before_root_private_bytes'))} → "
        f"{_format_size(result.get('after_root_private_bytes'))} "
        f"(Δ {_format_size(result.get('root_private_delta_bytes'), signed=True)})",
        "邏輯位元組變化 (獨立指標): "
        f"{_format_size(result.get('root_logical_delta_bytes'), signed=True)}",
        "卷可用空間變化 (獨立指標): "
        f"{_format_size(result.get('available_space_delta_bytes'), signed=True)}",
        "路徑私有 delta 對帳: "
        f"{result.get('root_reconciliation_status')} / "
        f"殘差 {_format_size(result.get('root_reconciliation_residual_bytes'), signed=True)}",
        f"路徑變化數: {result.get('path_change_counts')}",
        "未分類 private delta: "
        f"{_format_size(result.get('unclassified_private_delta_bytes'), signed=True)}; "
        f"UNKNOWN 路徑/原因: {result.get('unknown_path_count')} / "
        f"{result.get('unknown_reason_count')}",
        "歷史保留理由僅作歸因. 不授權現在刪除.",
        "保留理由前 N 項 (依 private delta 絕對值排序): "
        f"{displayed['reason_totals_displayed_count']}/{displayed['reason_totals_total_count']}; "
        f"省略 {displayed['reason_totals_omitted_count']} 項, "
        "省略項 private delta 合計 "
        f"{_format_size(displayed['reason_totals_omitted_private_delta_bytes'], signed=True)}",
        "私有空間正增長合計: "
        f"{_format_size(displayed['path_growth_total_private_delta_bytes'], signed=True)}; "
        "Top N: "
        f"{len(displayed['path_growth_top'])}/{displayed['path_growth_candidate_count']}; "
        f"省略 {displayed['path_growth_omitted_count']} 項, "
        "省略項 private delta 合計 "
        f"{_format_size(displayed['path_growth_omitted_private_delta_bytes'], signed=True)}",
    ]
    for row in displayed["reason_totals"]:
        lines.append(
            f"  {row['category']} | {row['reason']}: {row['path_count']} paths, "
            f"private Δ {_format_size(row['private_delta_bytes'], signed=True)}"
        )
    for row in displayed["path_growth_top"]:
        reason = (
            f" | {row['category']}: {row['reason']}"
            if row["category"] is not None and row["reason"] is not None
            else " | 保留理由 UNKNOWN"
        )
        lines.append(
            f"  {_format_size(row['private_delta_bytes'], signed=True):>12} "
            f"{row['relative_path']} ({row['change']}){reason}"
        )
    for error in result.get("errors", []):
        lines.append(f"  UNKNOWN: {error}")
    return "\n".join(lines)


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
    items = result["items"]

    def format_swap_delta(delta_key: str, missing_key: str) -> str:
        if result[missing_key]:
            return "舊快照無此欄"
        return _format_size(result[delta_key], signed=True)

    if result["swap_total_field_missing"] and not result["swap_vm_root_included"]:
        unattributed_after_swap = "舊快照無此欄"
    else:
        unattributed_after_swap = _format_size(result["unattributed_after_swap_bytes"], signed=True)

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
        "swap 合計變化 (total_bytes): "
        f"{format_swap_delta('swap_total_delta_bytes', 'swap_total_field_missing')}",
        "swap 使用量變化 (used_bytes): "
        f"{format_swap_delta('swap_used_delta_bytes', 'swap_used_field_missing')}",
        f"扣除 swap 後的未歸因量: {unattributed_after_swap}",
        "扣除算法: 未歸因量減 swap total_bytes 變化; 若任一快照含 /System/Volumes/VM 根目錄, "
        "視為已計入私有大小變化合計, 調整量為 0, 避免重複扣除.",
        f"未知項目: {result['unknown_item_count']}",
        f"前 {len(items)} 項 (依私有大小變化絕對值排序):",
    ]
    for row in items:
        delta = row["delta_private_bytes"]
        lines.append(f"  {_format_size(delta, signed=True):>12}  {row['path']}")
    if not items:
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


def default_reclaim_keep_roots() -> list[Path]:
    """Return the project and workspace roots whose files must be retained."""
    workspace = MAIN_CHECKOUT.parent
    return [
        MAIN_CHECKOUT / "data/databases",
        MAIN_CHECKOUT / ".task-data",
        MAIN_CHECKOUT / ".task-worktrees",
        MAIN_CHECKOUT / ".worktrees",
        workspace / ".task-data",
        workspace / ".task-worktrees",
    ]


def _reclaim_supported() -> bool:
    return sys.platform == "darwin" and callable(
        getattr(fcntl, "fcntl", None) if fcntl is not None else None
    )


def is_compressed_file(file_flags: int) -> bool:
    """Return whether Darwin file flags report UF_COMPRESSED."""
    return bool(file_flags & _UF_COMPRESSED)


def iter_file_physical_extents(file_descriptor: int, file_size: int) -> Iterator[tuple[int, int]]:
    """Yield physical (device offset, length) extents without reading file data."""
    if fcntl is None or not callable(getattr(fcntl, "fcntl", None)):
        raise OSError("fcntl is unavailable")
    if file_size < 0:
        raise ValueError("file size cannot be negative")

    file_offset = 0
    while file_offset < file_size:
        remaining = file_size - file_offset
        request = _LOG2PHYS_STRUCT.pack(0, remaining, file_offset)
        response = fcntl.fcntl(file_descriptor, _F_LOG2PHYS_EXT, request)
        if len(response) < _LOG2PHYS_STRUCT.size:
            raise OSError("F_LOG2PHYS_EXT returned a truncated result")

        flags, contiguous_bytes, device_offset = _LOG2PHYS_STRUCT.unpack_from(response)
        if contiguous_bytes <= 0 or contiguous_bytes > remaining:
            raise OSError(
                "F_LOG2PHYS_EXT returned an invalid contiguous length "
                f"({contiguous_bytes}) at file offset {file_offset}"
            )
        if flags & ~_LOG2PHYS_HOLE_FLAG:
            raise OSError(f"F_LOG2PHYS_EXT returned unknown flags 0x{flags:x}")
        if device_offset >= 0 and not (flags & _LOG2PHYS_HOLE_FLAG):
            yield device_offset, contiguous_bytes
        # A negative device offset or the hole flag represents an unallocated
        # logical range. Advance by the kernel-reported range either way.
        file_offset += contiguous_bytes


def read_file_physical_extents(file_descriptor: int, file_size: int) -> list[tuple[int, int]]:
    """Return physical (device offset, length) extents without reading file data."""
    return list(iter_file_physical_extents(file_descriptor, file_size))


def _collect_regular_files(
    paths: list[str], *, device_filter: set[int] | None = None
) -> tuple[
    dict[str, _ReclaimFile],
    list[str],
    list[dict[str, str]],
    int,
    dict[str, _PathSnapshot],
]:
    files: dict[str, _ReclaimFile] = {}
    missing: list[str] = []
    issues: list[dict[str, str]] = []
    path_snapshots: dict[str, _PathSnapshot] = {}
    skipped_symlinks = 0
    pending = [_absolute_path(path) for path in reversed(paths)]
    visited_paths: set[str] = set()
    visited_directories: set[tuple[int, int]] = set()

    while pending:
        path = pending.pop()
        if path in visited_paths:
            continue
        visited_paths.add(path)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            missing.append(path)
            path_snapshots[path] = _PathSnapshot(identity=None)
            continue
        except OSError as exc:
            issues.append({"path": path, "error": str(exc)})
            path_snapshots[path] = _PathSnapshot(identity=None)
            continue

        identity = _stat_identity(info)
        path_snapshots[path] = _PathSnapshot(identity=identity)
        if stat.S_ISLNK(info.st_mode):
            skipped_symlinks += 1
            continue
        if device_filter is not None and info.st_dev not in device_filter:
            continue
        if stat.S_ISDIR(info.st_mode):
            directory_identity = (info.st_dev, info.st_ino)
            if directory_identity in visited_directories:
                continue
            visited_directories.add(directory_identity)
            try:
                with os.scandir(path) as directory:
                    child_paths = tuple(
                        sorted(os.path.join(path, entry.name) for entry in directory)
                    )
                    children = list(reversed(child_paths))
                path_snapshots[path] = _PathSnapshot(identity=identity, children=child_paths)
            except OSError as exc:
                issues.append({"path": path, "error": str(exc)})
                continue
            pending.extend(children)
            continue
        if not stat.S_ISREG(info.st_mode):
            continue

        try:
            directory_entry_identity = _directory_entry_identity(path)
        except OSError as exc:
            issues.append({"path": path, "error": f"parent directory identity unavailable: {exc}"})
            directory_entry_identity = None
        files[path] = _ReclaimFile(
            path=path,
            device=info.st_dev,
            inode=info.st_ino,
            size_bytes=info.st_size,
            file_flags=int(getattr(info, "st_flags", 0)),
            identity=identity,
            link_count=info.st_nlink,
            directory_entry_identity=directory_entry_identity,
            unknown_reason=(
                None
                if directory_entry_identity is not None
                else "parent directory identity unavailable"
            ),
        )

    return files, sorted(set(missing)), issues, skipped_symlinks, path_snapshots


def _stat_identity(info: os.stat_result) -> tuple[int, ...]:
    """Return metadata that must remain stable while measuring a file tree."""
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_nlink,
        int(getattr(info, "st_flags", 0)),
    )


def _directory_entry_identity(path: str) -> tuple[int, int, str]:
    parent = os.stat(os.path.dirname(path) or os.sep)
    basename = unicodedata.normalize("NFC", os.path.basename(path)).casefold()
    return parent.st_dev, parent.st_ino, basename


def _validate_path_snapshots(
    snapshots: dict[str, _PathSnapshot], *, scope: str, skip_paths: set[str] | None = None
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for path, snapshot in snapshots.items():
        if skip_paths is not None and path in skip_paths:
            continue
        if snapshot.identity is None:
            try:
                os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                issues.append(
                    {"path": path, "error": f"{scope} path could not be rechecked: {exc}"}
                )
            else:
                issues.append({"path": path, "error": f"{scope} path appeared during scan"})
            continue

        try:
            info = os.lstat(path)
            if _stat_identity(info) != snapshot.identity:
                issues.append({"path": path, "error": f"{scope} path identity changed during scan"})
                continue
            if snapshot.children is not None:
                with os.scandir(path) as directory:
                    children = tuple(sorted(os.path.join(path, entry.name) for entry in directory))
                if children != snapshot.children:
                    issues.append(
                        {"path": path, "error": f"{scope} directory entries changed during scan"}
                    )
        except OSError as exc:
            issues.append({"path": path, "error": f"{scope} path could not be rechecked: {exc}"})
    return issues


def _mark_changed_census_entries(
    files: dict[str, _ReclaimFile], issues: list[dict[str, str]]
) -> None:
    issue_by_path = {os.path.normpath(issue["path"]): issue for issue in issues}
    for entry in files.values():
        parent = entry.path
        while parent:
            issue = issue_by_path.get(os.path.normpath(parent))
            if issue is not None:
                entry.extents = None
                entry.unknown_reason = f"filesystem changed during scan: {issue['error']}"
                break
            next_parent = os.path.dirname(parent)
            if next_parent == parent:
                break
            parent = next_parent


def _validate_file_entries(files: dict[str, _ReclaimFile], *, scope: str) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for entry in files.values():
        try:
            info = os.lstat(entry.path)
            if entry.identity is None or _stat_identity(info) != entry.identity:
                raise OSError("file identity or metadata changed during scan")
            directory_entry_identity = _directory_entry_identity(entry.path)
            if directory_entry_identity != entry.directory_entry_identity:
                raise OSError("file directory-entry identity changed during scan")
        except OSError as exc:
            issues.append(
                {"path": entry.path, "error": f"{scope} file could not be verified: {exc}"}
            )
            entry.extents = None
            entry.unknown_reason = f"filesystem changed during scan: {exc}"
    return issues


def _read_entry_extents(
    entry: _ReclaimFile,
    extent_reader: Callable[[int, int], list[tuple[int, int]]],
) -> None:
    if entry.unknown_reason is not None:
        return
    if is_compressed_file(entry.file_flags):
        entry.unknown_reason = "compressed file (UF_COMPRESSED)"
        return

    open_flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    open_flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        file_descriptor = os.open(entry.path, open_flags)
    except OSError as exc:
        entry.unknown_reason = f"open failed: {exc}"
        return

    try:
        info = os.fstat(file_descriptor)
        if entry.identity is None or _stat_identity(info) != entry.identity:
            entry.unknown_reason = "file identity or metadata changed before extent read"
            return
        if not stat.S_ISREG(info.st_mode):
            entry.unknown_reason = "file changed type during scan"
            return
        if (info.st_dev, info.st_ino) != (entry.device, entry.inode):
            entry.unknown_reason = "file identity changed during scan"
            return
        if info.st_size != entry.size_bytes:
            entry.unknown_reason = "file size changed during scan"
            return
        if is_compressed_file(int(getattr(info, "st_flags", 0))):
            entry.unknown_reason = "compressed file (UF_COMPRESSED)"
            return

        physical_extents = extent_reader(file_descriptor, info.st_size)
        after_read = os.fstat(file_descriptor)
        if _stat_identity(after_read) != entry.identity:
            entry.unknown_reason = "file identity or metadata changed during extent read"
            return
        path_info = os.lstat(entry.path)
        if _stat_identity(path_info) != entry.identity:
            entry.unknown_reason = "file path changed during extent read"
            return
        if _directory_entry_identity(entry.path) != entry.directory_entry_identity:
            entry.unknown_reason = "file directory-entry identity changed during extent read"
            return
        ranges: list[tuple[int, int]] = []
        for device_offset, length in physical_extents:
            if device_offset < 0 or length <= 0:
                raise OSError("extent reader returned an invalid physical extent")
            ranges.append((device_offset, device_offset + length))
        entry.extents = _merge_physical_ranges(ranges)
    except (OSError, ValueError, OverflowError) as exc:
        entry.unknown_reason = f"extent lookup failed: {exc}"
    finally:
        os.close(file_descriptor)


def _merge_physical_ranges(
    ranges: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if start < 0 or end <= start:
            raise ValueError("physical ranges must have a non-negative start and length")
        if merged and start <= merged[-1][1]:
            old_start, old_end = merged[-1]
            merged[-1] = (old_start, max(old_end, end))
        else:
            merged.append((start, end))
    return merged


def _range_bytes(ranges: list[tuple[int, int]]) -> int:
    return sum(end - start for start, end in ranges)


def _ranges_by_device(
    files: dict[str, _ReclaimFile],
) -> dict[int, list[tuple[int, int]]]:
    ranges: dict[int, list[tuple[int, int]]] = {}
    for entry in files.values():
        if entry.extents is None:
            continue
        ranges.setdefault(entry.device, []).extend(entry.extents)
    return {
        device: _merge_physical_ranges(device_ranges) for device, device_ranges in ranges.items()
    }


def _target_ranges_and_unique_bytes(
    files: dict[str, _ReclaimFile],
) -> tuple[dict[int, list[tuple[int, int]]], dict[str, int]]:
    """Sweep known target extents once to get device unions and per-file exclusives."""
    events_by_device: dict[int, list[tuple[int, int, str]]] = {}
    unique_bytes = {path: 0 for path, entry in files.items() if entry.extents is not None}
    for path, entry in files.items():
        if entry.extents is None:
            continue
        events = events_by_device.setdefault(entry.device, [])
        for start, end in entry.extents:
            events.append((start, 1, path))
            events.append((end, -1, path))

    target_ranges: dict[int, list[tuple[int, int]]] = {}
    for device, events in events_by_device.items():
        events.sort(key=lambda event: event[0])
        active_paths: set[str] = set()
        merged_ranges: list[tuple[int, int]] = []
        previous_position: int | None = None
        event_index = 0
        while event_index < len(events):
            position = events[event_index][0]
            if previous_position is not None and active_paths and position > previous_position:
                if len(active_paths) == 1:
                    unique_bytes[next(iter(active_paths))] += position - previous_position
                if merged_ranges and merged_ranges[-1][1] == previous_position:
                    merged_ranges[-1] = (merged_ranges[-1][0], position)
                else:
                    merged_ranges.append((previous_position, position))

            next_event_index = event_index
            while next_event_index < len(events) and events[next_event_index][0] == position:
                next_event_index += 1
            for _, delta, path in events[event_index:next_event_index]:
                if delta < 0:
                    active_paths.discard(path)
            for _, delta, path in events[event_index:next_event_index]:
                if delta > 0:
                    active_paths.add(path)
            previous_position = position
            event_index = next_event_index

        if merged_ranges:
            target_ranges[device] = merged_ranges
    return target_ranges, unique_bytes


def _range_length_index(
    ranges: list[tuple[int, int]],
) -> tuple[list[int], list[int], list[int]]:
    """Index a sorted range union by starts, ends, and cumulative byte lengths."""
    starts: list[int] = []
    ends: list[int] = []
    cumulative_bytes = [0]
    for start, end in ranges:
        starts.append(start)
        ends.append(end)
        cumulative_bytes.append(cumulative_bytes[-1] + end - start)
    return starts, ends, cumulative_bytes


def _intersection_bytes_with_range_index(
    ranges: list[tuple[int, int]],
    range_index: tuple[list[int], list[int], list[int]] | None,
) -> int:
    """Intersect ranges with an indexed union without rebuilding or rescanning it."""
    if range_index is None:
        return 0
    starts, ends, cumulative_bytes = range_index
    if not starts:
        return 0

    total = 0
    for query_start, query_end in ranges:
        first = bisect_right(ends, query_start)
        after_last = bisect_left(starts, query_end)
        if first >= after_last:
            continue
        if after_last - first == 1:
            total += max(
                0,
                min(ends[first], query_end) - max(starts[first], query_start),
            )
            continue

        last = after_last - 1
        total += ends[first] - max(starts[first], query_start)
        total += min(ends[last], query_end) - starts[last]
        total += cumulative_bytes[last] - cumulative_bytes[first + 1]
    return total


def _local_snapshot_count() -> tuple[int | None, str | None]:
    try:
        result = subprocess.run(
            ["tmutil", "listlocalsnapshots", "/"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    count = sum(
        line.strip().startswith("com.apple.TimeMachine.") for line in result.stdout.splitlines()
    )
    return count, None


def _read_target_list(path: Path) -> list[str]:
    if not path.is_absolute():
        raise ValueError("--from-list must be an absolute path")
    target_paths: list[str] = []
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        item = raw_line.strip()
        if not item or item.startswith("#"):
            continue
        if not os.path.isabs(item):
            raise ValueError(f"target list line {line_number} is not an absolute path: {item}")
        target_paths.append(_absolute_path(item))
    return list(dict.fromkeys(target_paths))


def calculate_set_reclaim(
    target_paths: list[str],
    keep_roots: list[str],
    *,
    min_keeper_mib: int = 512,
    extent_reader: Callable[[int, int], list[tuple[int, int]]] | None = None,
    snapshot_counter: Callable[[], tuple[int | None, str | None]] | None = None,
) -> dict[str, Any]:
    """Measure the union of target extents not shared with retained files."""
    if min_keeper_mib < 0:
        raise ValueError("--min-keeper-mib must be zero or greater")
    if not target_paths:
        raise ValueError("target list contains no paths")
    read_extents = extent_reader or read_file_physical_extents
    count_snapshots = snapshot_counter or _local_snapshot_count

    (
        targets,
        target_missing,
        target_issues,
        target_symlinks,
        target_snapshots,
    ) = _collect_regular_files(target_paths)
    target_devices = {entry.device for entry in targets.values()}

    keeper_roots_missing: list[str] = []
    keeper_issues: list[dict[str, str]] = []
    keeper_symlinks = 0
    keepers: dict[str, _ReclaimFile] = {}
    keeper_snapshots: dict[str, _PathSnapshot] = {}
    if target_devices:
        (
            all_keepers,
            keeper_roots_missing,
            keeper_issues,
            keeper_symlinks,
            keeper_snapshots,
        ) = _collect_regular_files(keep_roots, device_filter=target_devices)
        target_path_set = set(targets)
        target_directory_entries = {
            (entry.device, entry.inode, entry.directory_entry_identity)
            for entry in targets.values()
            if entry.directory_entry_identity is not None
        }
        min_keeper_bytes = min_keeper_mib * 1024**2
        keepers = {
            path: entry
            for path, entry in all_keepers.items()
            if path not in target_path_set
            and entry.size_bytes >= min_keeper_bytes
            and (
                entry.directory_entry_identity is None
                or (entry.device, entry.inode, entry.directory_entry_identity)
                not in target_directory_entries
            )
        }

    target_inode_entry_keys: dict[tuple[int, int], set[tuple[int, int, str]]] = {}
    for entry in targets.values():
        key = (entry.device, entry.inode)
        if entry.directory_entry_identity is not None:
            target_inode_entry_keys.setdefault(key, set()).add(entry.directory_entry_identity)
    for entry in targets.values():
        if entry.directory_entry_identity is None:
            entry.unknown_reason = "target directory-entry identity unavailable"
            continue
        target_path_count = len(target_inode_entry_keys[(entry.device, entry.inode)])
        if entry.link_count != target_path_count:
            entry.unknown_reason = (
                "target inode has hard links outside target set "
                f"(link count {entry.link_count}, target paths {target_path_count})"
            )

    for entry in (*targets.values(), *keepers.values()):
        _read_entry_extents(entry, read_extents)

    target_census_issues = _validate_path_snapshots(
        target_snapshots, scope="target", skip_paths=set(targets)
    )
    keeper_census_issues = _validate_path_snapshots(
        keeper_snapshots, scope="keeper", skip_paths=set(keepers)
    )
    target_census_issues.extend(_validate_file_entries(targets, scope="target"))
    keeper_census_issues.extend(_validate_file_entries(keepers, scope="keeper"))
    _mark_changed_census_entries(targets, target_census_issues)
    _mark_changed_census_entries(keepers, keeper_census_issues)
    target_issues.extend(target_census_issues)
    keeper_issues.extend(keeper_census_issues)

    target_ranges, target_unique_bytes = _target_ranges_and_unique_bytes(targets)
    keeper_ranges = _ranges_by_device(keepers)
    keeper_range_indexes = {
        device: _range_length_index(ranges) for device, ranges in keeper_ranges.items()
    }
    total_target_union = sum(_range_bytes(ranges) for ranges in target_ranges.values())
    shared_with_keepers = sum(
        _intersection_bytes_with_range_index(target_ranges.get(device, []), range_index)
        for device, range_index in keeper_range_indexes.items()
    )
    known_reclaim = total_target_union - shared_with_keepers

    unknown_targets = [entry for entry in targets.values() if entry.extents is None]
    unknown_keepers = [entry for entry in keepers.values() if entry.extents is None]
    target_unknown_devices = {entry.device for entry in unknown_targets}
    keeper_unknown_devices = {entry.device for entry in unknown_keepers}
    partial = bool(target_issues or keeper_issues or unknown_targets or unknown_keepers)

    target_rows: list[dict[str, Any]] = []
    for path, entry in sorted(targets.items()):
        ranges = entry.extents or []
        row: dict[str, Any] = {
            "path": path,
            "device": entry.device,
            "size_bytes": entry.size_bytes,
            "status": "UNKNOWN" if entry.extents is None else "KNOWN",
            "unknown_reason": entry.unknown_reason,
            "extent_bytes": (None if entry.extents is None else _range_bytes(entry.extents)),
        }
        if entry.extents is None or entry.device in target_unknown_devices or target_issues:
            row["unique_bytes"] = None
        else:
            row["unique_bytes"] = target_unique_bytes.get(path, 0)
        if entry.extents is None or entry.device in keeper_unknown_devices or keeper_issues:
            row["shared_with_keep_bytes"] = None
        else:
            row["shared_with_keep_bytes"] = _intersection_bytes_with_range_index(
                ranges, keeper_range_indexes.get(entry.device)
            )
        target_rows.append(row)

    missing = sorted(set(target_missing))
    snapshot_count, snapshot_error = count_snapshots()
    snapshot_note = None
    if snapshot_count is not None and snapshot_count > 0:
        snapshot_note = "快照仍會釘住區塊，實收可能較少"  # noqa: RUF001
    result = {
        "status": "PARTIAL" if partial else "COMPLETE",
        "target_file_count": len(targets),
        "keeper_file_count": len(keepers),
        "missing_count": len(missing),
        "missing": missing,
        "skipped_symlink_count": target_symlinks + keeper_symlinks,
        "target_extent_union_bytes": total_target_union,
        "target_shared_with_keep_bytes": shared_with_keepers,
        "known_extent_reclaim_bytes": known_reclaim,
        "exact_reclaim_bytes": None if partial else known_reclaim,
        "unknown_target_count": len(unknown_targets),
        "unknown_keeper_count": len(unknown_keepers),
        "unknown_targets": [
            {"path": entry.path, "reason": entry.unknown_reason} for entry in unknown_targets
        ],
        "unknown_keepers": [
            {"path": entry.path, "reason": entry.unknown_reason} for entry in unknown_keepers
        ],
        "scan_issues": target_issues + keeper_issues,
        "keeper_roots_missing": keeper_roots_missing,
        "targets": target_rows,
        "local_snapshot_count": snapshot_count,
        "local_snapshot_error": snapshot_error,
        "snapshot_note": snapshot_note,
    }
    return cast(dict[str, Any], json.loads(json.dumps(result, sort_keys=True)))


def _format_set_reclaim(result: dict[str, Any]) -> str:
    status = result["status"]
    exact = result["exact_reclaim_bytes"]
    lines = [
        f"狀態: {status}",
        f"目標檔 {result['target_file_count']} | 缺漏 {result['missing_count']}",
        f"保留檔: {result['keeper_file_count']}",
        f"目標 extent 聯集: {_format_size(result['target_extent_union_bytes'])}",
        f"與保留檔共用: {_format_size(result['target_shared_with_keep_bytes'])}",
        f"精確可回收: {_format_size(exact) if exact is not None else 'UNKNOWN'}",
    ]
    if result["local_snapshot_count"] is not None:
        lines.append(f"本機快照: {result['local_snapshot_count']}")
    if result["snapshot_note"]:
        lines.append(str(result["snapshot_note"]))
    elif result["local_snapshot_error"]:
        lines.append(f"快照數量無法讀取: {result['local_snapshot_error']}")
    if result["unknown_target_count"] or result["unknown_keeper_count"]:
        lines.append(
            "未知檔案: "
            f"目標 {result['unknown_target_count']} | 保留 {result['unknown_keeper_count']}"
        )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    snapshot_parser = subparsers.add_parser("snapshot", help="append a space snapshot")
    snapshot_parser.add_argument(
        "--root", action="append", default=[], help="add a directory root to scan"
    )
    snapshot_parser.add_argument("--file", type=Path, default=SNAPSHOT_FILE, help=argparse.SUPPRESS)

    diff_parser = subparsers.add_parser("diff", help="compare two snapshots")
    diff_parser.add_argument("--file", type=Path, default=SNAPSHOT_FILE)
    diff_parser.add_argument("--before", type=int, help="zero-based snapshot index")
    diff_parser.add_argument("--after", type=int, help="zero-based snapshot index")
    diff_parser.add_argument("--limit", type=int, default=30)

    attribution_parser = subparsers.add_parser(
        "scratch-attribution",
        help="attribute an offline private-size delta to existing reclaim-plan reasons",
    )
    attribution_parser.add_argument("--file", type=Path, default=SNAPSHOT_FILE)
    attribution_parser.add_argument("--plan", type=Path, help="optional existing reclaim plan")
    attribution_parser.add_argument("--before-at", required=True)
    attribution_parser.add_argument("--after-at", required=True)
    attribution_parser.add_argument("--root", required=True)
    attribution_parser.add_argument(
        "--limit",
        type=int,
        default=30,
        help="maximum reason groups and positive-growth paths to display (default: 30)",
    )
    attribution_parser.add_argument("--json", action="store_true")

    reclaim_parser = subparsers.add_parser(
        "set-reclaim", help="estimate exact reclaimable APFS blocks for a target set"
    )
    reclaim_parser.add_argument(
        "--from-list", type=Path, required=True, help="absolute path list of targets"
    )
    reclaim_parser.add_argument(
        "--keep-root",
        type=Path,
        action="append",
        default=[],
        help="add a directory whose files should be retained",
    )
    reclaim_parser.add_argument(
        "--min-keeper-mib",
        type=int,
        default=512,
        help="minimum logical file size to count as a keeper (default: 512 MiB)",
    )
    reclaim_parser.add_argument("--json", action="store_true", help="emit JSON")

    volume_parser = subparsers.add_parser(
        "volume-snapshot", help="capture APFS container and volume counters without scanning"
    )
    volume_parser.add_argument("--json", action="store_true", help="emit JSON")

    volume_diff_parser = subparsers.add_parser(
        "volume-diff", help="compare two bounded APFS volume snapshots"
    )
    volume_diff_parser.add_argument("--before", type=Path, required=True)
    volume_diff_parser.add_argument("--after", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "volume-snapshot":
        result = capture_volume_snapshot()
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
        return 0 if result["status"] == "COMPLETE" else 2
    if args.command == "volume-diff":
        try:
            raw_before = json.loads(args.before.read_text(encoding="utf-8"))
            raw_after = json.loads(args.after.read_text(encoding="utf-8"))
            if not isinstance(raw_before, dict) or not isinstance(raw_after, dict):
                raise ValueError("snapshot roots must be JSON objects")
            before = cast(dict[str, object], raw_before)
            after = cast(dict[str, object], raw_after)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            print(json.dumps({"status": "UNKNOWN", "errors": [str(exc)]}, ensure_ascii=False))
            return 2
        result = compare_volume_snapshots(before, after)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
        return 0 if result["status"] == "COMPLETE" else 2
    if args.command == "scratch-attribution":
        if args.limit < 0:
            parser.error("--limit must be nonnegative")
        try:
            records = _read_snapshots(args.file)
            raw_plan = None
            if args.plan is not None:
                loaded_plan = json.loads(args.plan.read_text(encoding="utf-8"))
                if not isinstance(loaded_plan, dict):
                    raise ValueError("reclaim plan must be a JSON object")
                raw_plan = cast(dict[str, Any], loaded_plan)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            result = {"status": "UNKNOWN", "errors": [str(exc)]}
            print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
            return 2
        before_matches = [
            record for record in records if record.get("captured_at") == args.before_at
        ]
        after_matches = [record for record in records if record.get("captured_at") == args.after_at]
        if len(before_matches) != 1 or len(after_matches) != 1:
            result = {
                "status": "UNKNOWN",
                "errors": [
                    "snapshot match counts are "
                    f"before={len(before_matches)} after={len(after_matches)}"
                ],
            }
        else:
            result = attribute_scratch_delta(
                before_matches[0],
                after_matches[0],
                raw_plan,
                root_path=args.root,
            )
        if args.json:
            print(
                json.dumps(
                    limit_scratch_attribution(result, args.limit),
                    ensure_ascii=False,
                    sort_keys=True,
                    indent=2,
                )
            )
        else:
            print(format_scratch_attribution(result, limit=args.limit))
        return 0 if result.get("status") == "COMPLETE" else 2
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

    if args.command == "set-reclaim":
        if not _reclaim_supported():
            unsupported = {
                "status": "UNSUPPORTED",
                "reason": "exact extent lookup requires Darwin with fcntl support",
            }
            if args.json:
                print(json.dumps(unsupported, ensure_ascii=False, sort_keys=True))
            else:
                print("UNSUPPORTED: exact extent lookup requires Darwin fcntl support")
            return 2
        try:
            targets = _read_target_list(args.from_list)
            keep_roots = [str(path) for path in default_reclaim_keep_roots()]
            keep_roots.extend(str(path) for path in args.keep_root)
            result = calculate_set_reclaim(
                targets,
                keep_roots,
                min_keeper_mib=args.min_keeper_mib,
            )
        except (OSError, UnicodeError, ValueError) as exc:
            failure = {"status": "ERROR", "error": str(exc)}
            if args.json:
                print(json.dumps(failure, ensure_ascii=False, sort_keys=True))
            else:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 2

        if args.json:
            result = cast(dict[str, Any], json.loads(json.dumps(result, sort_keys=True)))
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        else:
            print(_format_set_reclaim(result))
        return 1 if result["status"] == "PARTIAL" else 0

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
