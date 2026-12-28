#!/usr/bin/env python3
"""Report physical APFS block unions for formal replay database clone groups.

The command uses existing read-only holder, preview, and backup classifiers and
reads physical extent mappings without querying SQLite data. It does not delete
files or write to data/. Reports and Owner delete-list previews are written below
the selected scratch directory.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import datetime as dt
import heapq
import json
import os
import shlex
import stat
import sys
import time
from array import array
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

if __package__:
    from . import (
        msa_backup_retention,
        msa_merge,
        msa_scratch_clone_guard,
        msa_space_snapshot,
        msa_task_owner,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools import (
        msa_backup_retention,
        msa_merge,
        msa_scratch_clone_guard,
        msa_space_snapshot,
        msa_task_owner,
    )

PROJECT_ROOT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
SCRATCH_RELATIVE = Path(".task-data/_scratch")
FORMAL_DATABASE_RELATIVE = Path("data/databases/replay-backfill.sqlite3")
MAX_WORKERS = 1
UNRECORDED_FULL_CLONE_MIN_BYTES = 5_000_000_000
_RECENT_ACTIVITY_NS = 48 * 60 * 60 * 1_000_000_000
_UINT64_LIMIT = 1 << 64

ExtentRanges = Sequence[tuple[int, int]] | array[int]


@dataclass(frozen=True, slots=True)
class Candidate:
    path: Path
    category: str
    disposition: str
    reason: str
    holder: str | None = None
    holder_status: str | None = None
    clone_key: str | None = None
    last_activity: str | None = None
    process_open: bool | None = None


@dataclass(frozen=True, slots=True)
class ExtentFile:
    path: str
    device: int | None
    logical_bytes: int | None
    extents: ExtentRanges | None
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "device": self.device,
            "logical_bytes": self.logical_bytes,
            "extent_bytes": None if self.extents is None else ranges_bytes(self.extents),
            "extent_count": None if self.extents is None else _extent_count(self.extents),
            "status": "KNOWN" if self.extents is not None else "UNKNOWN",
            "error": self.error,
        }


def merge_ranges(ranges: Iterable[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    """Return the union of half-open physical byte ranges."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if start < 0 or end <= start:
            raise ValueError("physical ranges must have a non-negative start and positive length")
        if merged and start <= merged[-1][1]:
            old_start, old_end = merged[-1]
            merged[-1] = old_start, max(old_end, end)
        else:
            merged.append((start, end))
    return tuple(merged)


def ranges_bytes(ranges: ExtentRanges | Iterable[tuple[int, int]]) -> int:
    pairs = _iter_ranges(cast(array[int], ranges)) if isinstance(ranges, array) else ranges
    return sum(end - start for start, end in pairs)


def _iter_ranges(ranges: ExtentRanges) -> Iterable[tuple[int, int]]:
    if isinstance(ranges, array):
        compact = cast(array[int], ranges)
        if compact.typecode != "Q" or compact.itemsize != 8 or len(compact) % 2:
            raise ValueError("compact extents must contain uint64 start/end pairs")
        return (
            (compact[index], compact[index + 1])
            for index in range(0, len(compact), 2)
        )
    return ranges


def _extent_count(ranges: ExtentRanges) -> int:
    return len(cast(array[int], ranges)) // 2 if isinstance(ranges, array) else len(ranges)


def _compact_sorted_ranges(ranges: Iterable[tuple[int, int]]) -> array[int]:
    """Sort and coalesce ranges into 16-byte uint64 pairs per interval."""
    packed: list[int] = []
    for start, end in ranges:
        if start < 0 or end <= start or start >= _UINT64_LIMIT or end >= _UINT64_LIMIT:
            raise ValueError("physical ranges must fit positive uint64 half-open bounds")
        packed.append((start << 64) | end)
    packed.sort()
    merged: array[int] = array("Q")
    current_start: int | None = None
    current_end: int | None = None
    for value in packed:
        start, end = value >> 64, value & (_UINT64_LIMIT - 1)
        if current_start is None or current_end is None:
            current_start, current_end = start, end
        elif start <= current_end:
            current_end = max(current_end, end)
        else:
            merged.extend((current_start, current_end))
            current_start, current_end = start, end
    if current_start is not None and current_end is not None:
        merged.extend((current_start, current_end))
    return merged


def _sorted_ranges(ranges: ExtentRanges) -> Iterable[tuple[int, int]]:
    if isinstance(ranges, array):
        return _iter_ranges(cast(array[int], ranges))
    previous_start = -1
    sorted_input = True
    for start, end in ranges:
        if start < 0 or end <= start:
            raise ValueError("physical ranges must have a non-negative start and positive length")
        if start < previous_start:
            sorted_input = False
        previous_start = start
    return ranges if sorted_input else merge_ranges(ranges)


def _union_range_stream(
    range_groups: Sequence[ExtentRanges],
) -> Iterable[tuple[int, int]]:
    """Merge already-sorted per-file ranges without flattening millions of extents."""
    sorted_groups = [_sorted_ranges(group) for group in range_groups if group]
    if not sorted_groups:
        return
    current_start: int | None = None
    current_end: int | None = None
    for start, end in heapq.merge(*sorted_groups):
        if current_start is None or current_end is None:
            current_start, current_end = start, end
        elif start <= current_end:
            current_end = max(current_end, end)
        else:
            yield current_start, current_end
            current_start, current_end = start, end
    if current_start is not None and current_end is not None:
        yield current_start, current_end


def exact_reclaim_bytes(files: Sequence[ExtentFile], target_paths: set[str]) -> int | None:
    """Return target blocks not shared with retained files, or None if uncertain."""
    if not target_paths:
        return 0
    by_path = {entry.path: entry for entry in files}
    if not target_paths.issubset(by_path):
        return None
    targets = [by_path[path] for path in sorted(target_paths)]
    if any(entry.extents is None or entry.device is None for entry in targets):
        return None
    target_devices = {entry.device for entry in targets}
    if any(
        entry.extents is None and (entry.device is None or entry.device in target_devices)
        for entry in files
        if entry.path not in target_paths
    ):
        return None

    target_ranges_by_device: dict[int, list[ExtentRanges]] = {}
    retained_ranges_by_device: dict[int, list[ExtentRanges]] = {}
    for entry in files:
        if entry.extents is None or entry.device is None:
            continue
        target = (
            target_ranges_by_device
            if entry.path in target_paths
            else retained_ranges_by_device
        )
        target.setdefault(entry.device, []).append(entry.extents)

    reclaim_bytes = 0
    for device, target_groups in target_ranges_by_device.items():
        target_ranges = iter(_union_range_stream(target_groups))
        retained_ranges = iter(_union_range_stream(retained_ranges_by_device.get(device, [])))
        retained: tuple[int, int] | None = next(retained_ranges, None)
        target_bytes = 0
        shared_bytes = 0
        for target_start, target_end in target_ranges:
            target_bytes += target_end - target_start
            while retained is not None and retained[1] <= target_start:
                retained = next(retained_ranges, None)
            while retained is not None and retained[0] < target_end:
                shared_bytes += max(
                    0,
                    min(target_end, retained[1]) - max(target_start, retained[0]),
                )
                if retained[1] <= target_end:
                    retained = next(retained_ranges, None)
                else:
                    break
        reclaim_bytes += target_bytes - shared_bytes
    return reclaim_bytes


def exact_reclaim_bytes_many(
    files: Sequence[ExtentFile], target_sets: Mapping[str, set[str]]
) -> dict[str, int | None]:
    """Measure many target sets in one sorted physical-range sweep."""
    result: dict[str, int | None] = {name: None for name in target_sets}
    by_path = {entry.path: entry for entry in files}
    valid_names: list[str] = []
    target_paths_by_name: dict[str, set[str]] = {}
    for name, target_paths in target_sets.items():
        if not target_paths:
            result[name] = 0
            continue
        if not target_paths.issubset(by_path):
            continue
        targets = [by_path[path] for path in target_paths]
        if any(entry.extents is None or entry.device is None for entry in targets):
            continue
        target_devices = {entry.device for entry in targets}
        if any(
            entry.extents is None and (entry.device is None or entry.device in target_devices)
            for entry in files
            if entry.path not in target_paths
        ):
            continue
        valid_names.append(name)
        target_paths_by_name[name] = target_paths
        result[name] = 0

    if not valid_names:
        return result

    query_index = {name: index for index, name in enumerate(valid_names)}
    queries_by_path: dict[str, list[int]] = {}
    for name, target_paths in target_paths_by_name.items():
        index = query_index[name]
        for path in target_paths:
            queries_by_path.setdefault(path, []).append(index)

    files_by_device: dict[int, list[ExtentFile]] = {}
    for entry in files:
        if entry.extents is not None and entry.device is not None:
            files_by_device.setdefault(entry.device, []).append(entry)

    for device_entries in files_by_device.values():
        streams: list[Iterable[tuple[int, int, int]]] = []
        query_indexes_by_file: list[list[int]] = []
        for file_index, entry in enumerate(device_entries):
            normalized = _normalized_ranges(cast(ExtentRanges, entry.extents))
            streams.append(_tagged_range_events(file_index, normalized))
            query_indexes_by_file.append(queries_by_path.get(entry.path, []))

        events = iter(heapq.merge(*streams, key=lambda event: event[0]))
        upcoming = next(events, None)
        endings: list[tuple[int, int]] = []
        active_files = 0
        active_query_counts = [0] * len(valid_names)
        queries_by_active_count: list[set[int]] = [
            set() for _ in range(len(device_entries) + 1)
        ]
        cursor: int | None = None

        while upcoming is not None or endings:
            next_start = upcoming[0] if upcoming is not None else None
            next_end = endings[0][0] if endings else None
            if next_start is None:
                coordinate = cast(int, next_end)
            elif next_end is None:
                coordinate = next_start
            else:
                coordinate = min(next_start, next_end)

            if cursor is not None and coordinate > cursor and active_files:
                length = coordinate - cursor
                for index in queries_by_active_count[active_files]:
                    name = valid_names[index]
                    result[name] = cast(int, result[name]) + length

            while endings and endings[0][0] == coordinate:
                _end, file_index = heapq.heappop(endings)
                active_files -= 1
                for index in query_indexes_by_file[file_index]:
                    previous_count = active_query_counts[index]
                    if previous_count:
                        queries_by_active_count[previous_count].remove(index)
                    active_query_counts[index] -= 1
                    if active_query_counts[index]:
                        queries_by_active_count[active_query_counts[index]].add(index)

            while upcoming is not None and upcoming[0] == coordinate:
                _start, end, file_index = upcoming
                active_files += 1
                for index in query_indexes_by_file[file_index]:
                    previous_count = active_query_counts[index]
                    if previous_count:
                        queries_by_active_count[previous_count].remove(index)
                    active_query_counts[index] += 1
                    queries_by_active_count[active_query_counts[index]].add(index)
                heapq.heappush(endings, (end, file_index))
                upcoming = next(events, None)
            cursor = coordinate

    return result


def _known_union_bytes(files: Sequence[ExtentFile]) -> int:
    ranges_by_device: dict[int, list[ExtentRanges]] = {}
    for entry in files:
        if entry.extents is not None and entry.device is not None:
            ranges_by_device.setdefault(entry.device, []).append(entry.extents)
    return sum(ranges_bytes(_union_range_stream(ranges)) for ranges in ranges_by_device.values())


def _normalized_ranges(ranges: ExtentRanges) -> ExtentRanges:
    """Keep already merged file extents, merging overlaps in synthetic inputs."""
    if isinstance(ranges, array):
        return cast(array[int], ranges)
    previous_end = -1
    for start, end in ranges:
        if start < 0 or end <= start:
            raise ValueError("physical ranges must have a non-negative start and positive length")
        if start < previous_end:
            return merge_ranges(ranges)
        previous_end = end
    return ranges


def _tagged_range_events(
    file_index: int, ranges: ExtentRanges
) -> Iterable[tuple[int, int, int]]:
    for start, end in _iter_ranges(ranges):
        yield start, end, file_index


def _known_group_metrics(
    candidates: Sequence[Candidate], files: Sequence[ExtentFile]
) -> dict[str, object] | None:
    """Compute all known unions and deletion deltas in one physical-range sweep."""
    if any(
        entry.extents is None or (entry.extents and entry.device is None) for entry in files
    ):
        return None

    candidate_by_path = {str(item.path): item for item in candidates}
    file_paths = {entry.path for entry in files}
    if any(str(item.path) not in file_paths for item in candidates):
        return None
    categories = sorted({item.category for item in candidates})
    formal_paths = _group_paths(candidates, "formal_database")
    immediate_paths = _group_paths(
        candidates, "expired_preview", "old_backup", "released_copy", "unrecorded_copy"
    )
    held_by_clone: dict[str, set[str]] = {}
    for item in candidates:
        if item.category == "held_copy" and item.clone_key is not None:
            held_by_clone.setdefault(item.clone_key, set()).add(str(item.path))

    total_union = 0
    formal_union = 0
    immediate_reclaim = 0
    category_reclaim = {category: 0 for category in categories}
    held_combined_reclaim = {clone_key: 0 for clone_key in held_by_clone}
    device_files: dict[int, list[ExtentFile]] = {}
    for entry in files:
        if entry.device is not None:
            device_files.setdefault(entry.device, []).append(entry)

    for device_entries in device_files.values():
        tags: list[tuple[str | None, bool, bool, tuple[str, ...]]] = []
        streams: list[Iterable[tuple[int, int, int]]] = []
        for index, entry in enumerate(device_entries):
            candidate = candidate_by_path.get(entry.path)
            category = candidate.category if candidate is not None else None
            held_groups = tuple(
                clone_key
                for clone_key, paths in held_by_clone.items()
                if entry.path in paths
            )
            tags.append(
                (
                    category,
                    entry.path in formal_paths,
                    entry.path in immediate_paths,
                    held_groups,
                )
            )
            normalized = _normalized_ranges(entry.extents or ())
            streams.append(_tagged_range_events(index, normalized))

        starts = iter(heapq.merge(*streams, key=lambda event: event[0]))
        upcoming = next(starts, None)
        endings: list[tuple[int, int]] = []
        active_files = 0
        active_formal = 0
        active_immediate = 0
        active_categories = {category: 0 for category in categories}
        active_category_keys: set[str] = set()
        active_held = {clone_key: 0 for clone_key in held_by_clone}
        active_held_keys: set[str] = set()
        active_held_total = 0
        cursor: int | None = None

        while upcoming is not None or endings:
            next_start = upcoming[0] if upcoming is not None else None
            next_end = endings[0][0] if endings else None
            if next_start is None:
                coordinate = cast(int, next_end)
            elif next_end is None:
                coordinate = next_start
            else:
                coordinate = min(next_start, next_end)

            if cursor is not None and coordinate > cursor and active_files:
                length = coordinate - cursor
                total_union += length
                if active_formal:
                    formal_union += length
                if active_immediate and active_immediate == active_files:
                    immediate_reclaim += length
                    for clone_key in held_by_clone:
                        held_combined_reclaim[clone_key] += length
                if len(active_category_keys) == 1:
                    category = next(iter(active_category_keys))
                    if active_categories[category] == active_files:
                        category_reclaim[category] += length
                if (
                    active_held_total
                    and active_immediate + active_held_total == active_files
                    and len(active_held_keys) == 1
                    and active_immediate != active_files
                ):
                    held_combined_reclaim[next(iter(active_held_keys))] += length

            while endings and endings[0][0] == coordinate:
                _end, index = heapq.heappop(endings)
                category, formal, immediate, held_groups = tags[index]
                active_files -= 1
                active_formal -= int(formal)
                active_immediate -= int(immediate)
                if category is not None:
                    active_categories[category] -= 1
                    if active_categories[category] == 0:
                        active_category_keys.remove(category)
                for clone_key in held_groups:
                    active_held[clone_key] -= 1
                    active_held_total -= 1
                    if active_held[clone_key] == 0:
                        active_held_keys.remove(clone_key)

            while upcoming is not None and upcoming[0] == coordinate:
                _start, end, index = upcoming
                category, formal, immediate, held_groups = tags[index]
                active_files += 1
                active_formal += int(formal)
                active_immediate += int(immediate)
                if category is not None:
                    if active_categories[category] == 0:
                        active_category_keys.add(category)
                    active_categories[category] += 1
                for clone_key in held_groups:
                    if active_held[clone_key] == 0:
                        active_held_keys.add(clone_key)
                    active_held[clone_key] += 1
                    active_held_total += 1
                heapq.heappush(endings, (end, index))
                upcoming = next(starts, None)
            cursor = coordinate

    return {
        "physical_extent_union_bytes": total_union,
        "formal_database_extent_union_bytes": formal_union,
        "immediately_reclaimable_group_bytes": immediate_reclaim,
        "category_reclaim_bytes": category_reclaim,
        "held_combined_reclaim_bytes": held_combined_reclaim,
    }


def measure_extent_file(raw_path: str) -> ExtentFile:
    path = Path(raw_path)
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return ExtentFile(raw_path, before.st_dev, before.st_size, None, "not a regular file")
        if int(getattr(before, "st_flags", 0)) & getattr(stat, "UF_COMPRESSED", 0x20):
            return ExtentFile(raw_path, before.st_dev, before.st_size, None, "compressed file")
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
    except OSError as exc:
        return ExtentFile(raw_path, None, None, None, f"open/stat failed: {exc}")

    try:
        opened = os.fstat(descriptor)
        before_identity = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        opened_identity = (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
        )
        if not stat.S_ISREG(opened.st_mode) or opened_identity != before_identity:
            return ExtentFile(
                raw_path,
                before.st_dev,
                before.st_size,
                None,
                "file changed before extent scan",
            )
        ranges = _compact_sorted_ranges(
            (
                (offset, offset + length)
                for offset, length in msa_space_snapshot.iter_file_physical_extents(
                    descriptor, opened.st_size
                )
            )
        )
        after = os.fstat(descriptor)
        path_after = path.lstat()
        identity = (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
        )
        if identity != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ) or identity != (
            path_after.st_dev,
            path_after.st_ino,
            path_after.st_size,
            path_after.st_mtime_ns,
            path_after.st_ctime_ns,
        ):
            return ExtentFile(
                raw_path,
                opened.st_dev,
                opened.st_size,
                None,
                "file changed during extent scan",
            )
        return ExtentFile(raw_path, opened.st_dev, opened.st_size, ranges)
    except (OSError, ValueError, OverflowError) as exc:
        return ExtentFile(
            raw_path,
            before.st_dev,
            before.st_size,
            None,
            f"extent lookup failed: {exc}",
        )
    finally:
        os.close(descriptor)


def measure_extent_files(paths: Iterable[Path], *, workers: int = MAX_WORKERS) -> list[ExtentFile]:
    """Measure files serially so a worker pool cannot retain several large maps."""
    del workers  # Kept for call compatibility; compact maps are scanned one file at a time.
    unique_paths = sorted({str(path) for path in paths})
    return [measure_extent_file(path) for path in unique_paths]


def _source_path_matches(value: object, formal_path: Path) -> bool:
    if not isinstance(value, str) or not Path(value).is_absolute():
        return False
    return os.path.normpath(value) == os.path.normpath(str(formal_path.resolve(strict=False)))


def _not_needed_private_size(_path: Path) -> int:
    """Retention action rules do not depend on the single-file size estimate."""
    return 0


def discover_candidates(root: Path, output_dir: Path) -> tuple[list[Candidate], dict[str, object]]:
    """Collect deletion categories using the existing tool classifications."""
    discovery_started = time.perf_counter()
    formal_path = root / FORMAL_DATABASE_RELATIVE
    database_dir = formal_path.parent
    scratch_root = root / SCRATCH_RELATIVE
    if not formal_path.is_file():
        raise FileNotFoundError(f"formal replay database is missing: {formal_path}")
    if not scratch_root.is_dir():
        raise FileNotFoundError(f"scratch directory is missing: {scratch_root}")

    candidates: dict[str, Candidate] = {}

    def add(candidate: Candidate) -> None:
        key = str(candidate.path)
        previous = candidates.get(key)
        if previous is None or (
            previous.disposition != "DELETE" and candidate.disposition == "DELETE"
        ):
            candidates[key] = candidate

    add(Candidate(formal_path, "formal_database", "KEEP", "official replay database"))

    backup_started = time.perf_counter()
    backup_runtime = replace(
        msa_backup_retention.default_runtime(),
        # Retention decisions do not use private_bytes; the full extent scan below does.
        private_size=_not_needed_private_size,
    )

    backup_plan = msa_backup_retention.build_plan(backup_runtime, keep=1)
    backup_seconds = time.perf_counter() - backup_started
    backup_count = {"DELETE": 0, "KEEP": 0, "SKIP": 0}
    missing_backup_rows = 0
    for row in backup_plan.rows:
        if not row.path.name.startswith(formal_path.name + "."):
            continue
        backup_count[row.action] += 1
        try:
            row.path.lstat()
        except FileNotFoundError:
            missing_backup_rows += 1
            continue
        except OSError:
            pass
        category = "old_backup" if row.action == "DELETE" else "kept_backup"
        add(
            Candidate(
                row.path,
                category,
                row.action,
                row.reason,
            )
        )

    preview_started = time.perf_counter()
    preview_rows = msa_merge._inspect_previews(database_dir)  # pyright: ignore[reportPrivateUsage]
    preview_seconds = time.perf_counter() - preview_started
    preview_count = {"expired": 0, "retained": 0}
    for preview in preview_rows:
        if preview.database != formal_path.name:
            continue
        stale = bool(preview.stale)
        category = "expired_preview" if stale else "retained_preview"
        disposition = "DELETE" if stale else "KEEP"
        preview_count["expired" if stale else "retained"] += 1
        add(Candidate(preview.path, category, disposition, preview.reason))

    holder_copy_paths: set[str] = set()
    other_source_clone_paths: set[str] = set()
    invalid_holder_clone_paths: set[str] = set()
    holder_sidecars: list[Path] = []
    clone_shaped_paths: set[Path] = set()
    clone_directory_count = 0
    scratch_scan_errors: list[str] = []
    held_copies: list[dict[str, object]] = []
    clone_counts = {"released_delete_candidate": 0, "held": 0, "unknown": 0}
    holder_started = time.perf_counter()
    scratch_walk_started = time.perf_counter()

    def record_walk_error(error: OSError) -> None:
        scratch_scan_errors.append(str(error))

    for current, _directories, files in os.walk(
        scratch_root, followlinks=False, onerror=record_walk_error
    ):
        current_path = Path(current)
        under_guard_clone = any(
            part.casefold().startswith(".msa-apfs-clone-")
            for part in current_path.relative_to(scratch_root).parts
        )
        if current_path.name.casefold().startswith(".msa-apfs-clone-"):
            clone_directory_count += 1
        # os.walk with followlinks=False does not descend into symlink directories.
        # Avoid one extra lstat per directory in the large scratch inventory.
        for name in files:
            path = current_path / name
            if name.endswith(".holder.json"):
                holder_sidecars.append(path)
            elif name.casefold().endswith(".sqlite3") and (
                "replay-backfill" in name.casefold() or under_guard_clone
            ):
                clone_shaped_paths.add(path)
    scratch_walk_seconds = time.perf_counter() - scratch_walk_started
    observed_holder_time = dt.datetime.now(dt.UTC)
    owner_snapshot = msa_task_owner.load_registration_snapshot(
        msa_task_owner.registration_roots(scratch_root, observed_holder_time, days=None)
    )

    for holder_sidecar in holder_sidecars:
        clone_path = Path(str(holder_sidecar)[: -len(".holder.json")])
        record, _record_error = msa_scratch_clone_guard._record_from_sidecar(  # pyright: ignore[reportPrivateUsage]
            holder_sidecar
        )
        if record is None:
            invalid_holder_clone_paths.add(str(clone_path))
            continue
        if not _source_path_matches(record.get("source_path"), formal_path):
            other_source_clone_paths.add(str(clone_path))
            continue

        liveness = msa_scratch_clone_guard.holder_liveness(
            holder_sidecar,
            now=observed_holder_time,
            owner_snapshot=owner_snapshot,
        )
        lifecycle = liveness.status
        can_delete = lifecycle == "RELEASED"
        category = "released_copy" if can_delete else "held_copy"
        disposition = "DELETE" if can_delete else "HELD"
        holder_value = liveness.holder
        paths = [holder_sidecar]
        holder_copy_paths.update((str(clone_path), str(holder_sidecar)))
        try:
            clone_metadata = clone_path.lstat()
        except FileNotFoundError:
            # Owner may already have removed the clone while leaving its released sidecar.
            pass
        except OSError as exc:
            add(
                Candidate(
                    clone_path,
                    "unknown_copy",
                    "UNKNOWN",
                    f"holder clone path cannot be checked: {exc}",
                    holder_value,
                    lifecycle,
                    str(clone_path),
                )
            )
            clone_counts["unknown"] += 1
        else:
            if stat.S_ISREG(clone_metadata.st_mode):
                paths.insert(0, clone_path)
            else:
                add(
                    Candidate(
                        clone_path,
                        "unknown_copy",
                        "UNKNOWN",
                        "holder clone path is not a regular file",
                        holder_value,
                        lifecycle,
                        str(clone_path),
                    )
                )
                clone_counts["unknown"] += 1
        clone_counts["released_delete_candidate" if can_delete else "held"] += 1
        reason = "; ".join(liveness.errors) or (
            f"holder lifecycle={lifecycle}; msa_delete preview required"
        )
        for path in paths:
            add(
                Candidate(
                    path,
                    category,
                    disposition,
                    reason,
                    holder_value,
                    lifecycle,
                    str(clone_path),
                )
            )
        if not can_delete:
            held_copies.append(
                {
                    "path": str(clone_path),
                    "holder_path": str(holder_sidecar),
                    "holder": holder_value,
                    "status": lifecycle,
                    "reason": list(liveness.errors),
                    "candidate_paths": [str(path) for path in paths],
                }
            )

    unrecorded_copies = 0
    for path in sorted(clone_shaped_paths):
        path_text = str(path)
        if path_text in holder_copy_paths or path_text in other_source_clone_paths:
            continue
        if path_text not in invalid_holder_clone_paths and Path(f"{path}.holder.json").exists():
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        under_guard_clone = any(
            part.casefold().startswith(".msa-apfs-clone-")
            for part in path.relative_to(scratch_root).parts[:-1]
        )
        if not stat.S_ISREG(info.st_mode) or (
            info.st_size < UNRECORDED_FULL_CLONE_MIN_BYTES and not under_guard_clone
        ):
            continue
        add(
            Candidate(
                path,
                "unknown_copy",
                "UNKNOWN",
                "replay database clone-shaped file has no valid holder classification",
                clone_key=path_text,
            )
        )
        clone_counts["unknown"] += 1
        unrecorded_copies += 1

    metadata: dict[str, object] = {
        "discovery_seconds": round(time.perf_counter() - discovery_started, 3),
        "backup_classification_seconds": round(backup_seconds, 3),
        "preview_classification_seconds": round(preview_seconds, 3),
        "holder_classification_seconds": round(time.perf_counter() - holder_started, 3),
        "scratch_walk_seconds": round(scratch_walk_seconds, 3),
        "holder_record_count": len(holder_sidecars),
        "clone_shaped_file_count": len(clone_shaped_paths),
        "msa_apfs_clone_directory_count": clone_directory_count,
        "backup_classification": backup_count,
        "missing_backup_rows_without_files": missing_backup_rows,
        "preview_classification": preview_count,
        "holder_classification": clone_counts,
        "unrecorded_clone_shaped_files": unrecorded_copies,
        "scratch_inventory_complete": not scratch_scan_errors,
        "scratch_inventory_errors": scratch_scan_errors,
        "holder_delete_candidate_count": clone_counts["released_delete_candidate"],
        "holder_scan_process_clear": "NOT_CHECKED; msa_delete preview is required for candidates",
        "holder_scan_errors": [],
    }
    return (
        sorted(candidates.values(), key=lambda item: (item.category, str(item.path))),
        metadata,
    )


def _same_physical_extents(left: ExtentFile, right: ExtentFile) -> bool:
    if (
        left.extents is None
        or right.extents is None
        or left.device is None
        or left.device != right.device
        or left.logical_bytes != right.logical_bytes
        or _extent_count(left.extents) != _extent_count(right.extents)
    ):
        return False
    return all(
        left_range == right_range
        for left_range, right_range in zip(
            _iter_ranges(left.extents), _iter_ranges(right.extents), strict=True
        )
    )


def classify_unrecorded_copies(
    candidates: Sequence[Candidate], files: Sequence[ExtentFile]
) -> list[Candidate]:
    """Mark unrecorded clones unchanged only when their complete extent map matches."""
    by_path = {entry.path: entry for entry in files}
    references = [
        entry
        for item in candidates
        if item.category in {"formal_database", "kept_backup", "old_backup"}
        and (entry := by_path.get(str(item.path))) is not None
    ]
    classified: list[Candidate] = []
    for item in candidates:
        if item.category != "unknown_copy" or item.clone_key is None:
            classified.append(item)
            continue
        file_entry = by_path.get(str(item.path))
        if file_entry is None or file_entry.extents is None:
            classified.append(item)
            continue
        unchanged_reference = next(
            (
                reference
                for reference in references
                if _same_physical_extents(file_entry, reference)
            ),
            None,
        )
        if unchanged_reference is None:
            classified.append(item)
            continue
        classified.append(
            replace(
                item,
                category="unrecorded_copy",
                disposition="DELETE",
                reason=(
                    "unrecorded APFS clone has a byte-for-byte identical physical extent map "
                    f"to {unchanged_reference.path}; msa_delete preview required"
                ),
            )
        )
    return classified


def classify_copy_safety(
    candidates: Sequence[Candidate],
    output_dir: Path,
    *,
    extent_files: Sequence[ExtentFile] | None = None,
    now: dt.datetime | None = None,
    open_status: Callable[
        [Sequence[Path], Path], dict[Path, tuple[bool | None, str | None]]
    ] = msa_scratch_clone_guard.lsof_status,
) -> list[Candidate]:
    """Keep recent or open clone files out of the delete list, failing closed."""
    extents_by_path = (
        {item.path: item for item in extent_files} if extent_files is not None else None
    )
    clone_groups: dict[str, list[Candidate]] = {}
    for item in candidates:
        if item.clone_key is not None and item.category in {
            "released_copy",
            "held_copy",
            "unknown_copy",
            "unrecorded_copy",
        }:
            clone_groups.setdefault(item.clone_key, []).append(item)
    if not clone_groups:
        return list(candidates)

    assets_by_clone: dict[str, list[Path]] = {}
    all_assets: set[Path] = set()
    for clone_key, items in clone_groups.items():
        assets = {item.path for item in items}
        clone_path = Path(clone_key)
        writer_lock = Path(f"{clone_path}.writer.lock")
        for optional in (writer_lock, Path(f"{clone_path}.holder.json")):
            if optional.exists():
                assets.add(optional)
        assets_by_clone[clone_key] = sorted(assets)
        all_assets.update(assets)

    try:
        observations = open_status(sorted(all_assets), output_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        observations = {path: (None, f"lsof status failed: {exc}") for path in all_assets}

    observed_now = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    now_ns = int(observed_now.timestamp() * 1_000_000_000)
    updates: dict[str, tuple[str, str, dt.datetime | None, bool | None, str]] = {}
    for clone_key, items in clone_groups.items():
        assets = assets_by_clone[clone_key]
        statuses = [observations.get(path, (None, "missing lsof result")) for path in assets]
        if any(status[0] is True for status in statuses):
            process_open: bool | None = True
        elif any(status[0] is None for status in statuses):
            process_open = None
        else:
            process_open = False

        activity_ns: list[int] = []
        activity_unknown = False
        for path in assets:
            try:
                info = path.lstat()
                parent_info = path.parent.stat()
            except OSError:
                activity_unknown = True
                continue
            activity_ns.extend((info.st_mtime_ns, info.st_ctime_ns, parent_info.st_mtime_ns))
        last_ns = max(activity_ns, default=None)
        last_activity = (
            None
            if last_ns is None or activity_unknown
            else dt.datetime.fromtimestamp(last_ns / 1_000_000_000, dt.UTC)
        )
        recent = (
            last_activity is None
            or now_ns - int(last_activity.timestamp() * 1_000_000_000) < _RECENT_ACTIVITY_NS
        )
        original = items[0]
        safe_lifecycle = (
            original.category == "unrecorded_copy"
            or (original.category == "released_copy" and original.holder_status == "RELEASED")
        )
        if original.category == "unknown_copy":
            reason = "extent map is UNKNOWN or does not match the formal database/backups"
            category, disposition = "unknown_copy", "UNKNOWN"
        elif not safe_lifecycle:
            reason = "holder is not released; Owner decision required"
            category, disposition = "held_copy", "HELD"
        elif process_open is True:
            reason = "a process has this clone asset open"
            category, disposition = "held_copy", "HELD"
        elif process_open is None:
            reason = "open-file status is UNKNOWN"
            category, disposition = "held_copy", "HELD"
        elif recent:
            reason = "clone assets or containing directory had activity within 48 hours"
            category, disposition = "held_copy", "HELD"
        elif extents_by_path is not None and any(
            (extent := extents_by_path.get(str(item.path))) is None
            or extent.extents is None
            for item in items
        ):
            reason = "physical extent map is UNKNOWN; clone cannot enter the delete list"
            category, disposition = "unknown_copy", "UNKNOWN"
        else:
            reason = "clone is unchanged or holder-released; msa_delete preview required"
            category, disposition = original.category, "DELETE"
        for status in statuses:
            if status[0] is None:
                reason += "; lsof could not confirm every asset is closed"
                break
        for path, (opened, detail) in zip(assets, statuses, strict=True):
            if opened is True:
                reason += f"; open: {path} ({detail or 'unknown PID'})"
                break
        updates[clone_key] = (category, disposition, last_activity, process_open, reason)

    result: list[Candidate] = []
    for item in candidates:
        update = updates.get(item.clone_key or "")
        if update is None:
            result.append(item)
            continue
        category, disposition, last_activity, process_open, group_reason = update
        reason = f"{item.reason}; {group_reason}"
        result.append(
            replace(
                item,
                category=category,
                disposition=disposition,
                reason=reason,
                last_activity=(last_activity.isoformat() if last_activity is not None else None),
                process_open=process_open,
            )
        )
    return result

def _group_paths(candidates: Sequence[Candidate], *categories: str) -> set[str]:
    allowed = set(categories)
    return {str(item.path) for item in candidates if item.category in allowed}


def _minimal_candidate_groups(
    candidates: Sequence[Candidate], files: Sequence[ExtentFile]
) -> list[dict[str, object]] | None:
    """Group candidate files that share physical blocks into indivisible sets."""
    candidate_categories = {
        "expired_preview",
        "old_backup",
        "released_copy",
        "unrecorded_copy",
        "held_copy",
    }
    candidates_by_path = {
        str(item.path): item for item in candidates if item.category in candidate_categories
    }
    if not candidates_by_path:
        return []
    file_by_path = {item.path: item for item in files}
    target_files = [
        file_by_path[path] for path in sorted(candidates_by_path) if path in file_by_path
    ]
    if len(target_files) != len(candidates_by_path) or any(
        item.extents is None or item.device is None for item in target_files
    ):
        return None

    paths = [item.path for item in target_files]
    index_by_path = {path: index for index, path in enumerate(paths)}
    parent = list(range(len(paths)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    clone_assets: dict[str, list[int]] = {}
    for item in candidates_by_path.values():
        if item.clone_key is not None:
            clone_assets.setdefault(item.clone_key, []).append(index_by_path[str(item.path)])
    for indexes in clone_assets.values():
        if indexes:
            for index in indexes[1:]:
                union(indexes[0], index)

    by_device: dict[int, list[ExtentFile]] = {}
    for item in target_files:
        by_device.setdefault(cast(int, item.device), []).append(item)

    for device_files in by_device.values():
        streams: list[Iterable[tuple[int, int, int]]] = []
        for item in device_files:
            file_index = index_by_path[item.path]
            normalized = _normalized_ranges(cast(ExtentRanges, item.extents))
            streams.append(_tagged_range_events(file_index, normalized))
        events = iter(heapq.merge(*streams, key=lambda event: event[0]))
        upcoming = next(events, None)
        endings: list[tuple[int, int]] = []
        active: set[int] = set()
        while upcoming is not None:
            start, end, file_index = upcoming
            while endings and endings[0][0] <= start:
                _end, ended_index = heapq.heappop(endings)
                active.discard(ended_index)
            if active:
                # Every active file covers this coordinate and is already in one
                # connected component: each later interval was unioned with an
                # overlapping active interval when it started. One union is enough.
                active_index = next(iter(active))
                if active_index != file_index:
                    union(file_index, active_index)
            active.add(file_index)
            heapq.heappush(endings, (end, file_index))
            upcoming = next(events, None)

    grouped: dict[int, list[str]] = {}
    for path, index in index_by_path.items():
        grouped.setdefault(find(index), []).append(path)

    results: list[dict[str, object]] = []
    for group_paths in grouped.values():
        target_paths = set(group_paths)
        group_candidates = [candidates_by_path[path] for path in sorted(target_paths)]
        blockers: list[dict[str, object]] = []
        held_by_clone: dict[str, list[Candidate]] = {}
        for item in group_candidates:
            if item.category == "held_copy" and item.clone_key is not None:
                held_by_clone.setdefault(item.clone_key, []).append(item)
        for clone_key, assets in sorted(held_by_clone.items()):
            blocker_paths = {str(item.path) for item in assets}
            blockers.append(
                {
                    "path": clone_key,
                    "holder": assets[0].holder,
                    "holder_status": assets[0].holder_status,
                    "last_activity": assets[0].last_activity,
                    "process_open": assets[0].process_open,
                    "reclaim_if_this_is_the_only_blocker_bytes": None,
                    "candidate_paths": sorted(blocker_paths),
                    "release_command": (
                        None
                        if assets[0].holder is None
                        else "cd "
                        + shlex.quote(str(PROJECT_ROOT))
                        + " && "
                        + shlex.quote(str(PROJECT_ROOT / ".venv/bin/python"))
                        + " -B tools/msa_scratch_clone_guard.py release --clone "
                        + shlex.quote(clone_key)
                        + " --holder "
                        + shlex.quote(assets[0].holder)
                    ),
                }
            )
        results.append(
            {
                "file_count": len(target_paths),
                "reclaim_bytes": None,
                "paths": sorted(target_paths),
                "blockers": blockers,
            }
        )
    return results


def _format_gib(value: object) -> str:
    return "未知" if not isinstance(value, int) else f"{value / 1024**3:.2f} GiB"


def build_report(
    candidates: Sequence[Candidate],
    files: Sequence[ExtentFile],
    *,
    observed_at: str | None = None,
    snapshot_temporary: bool = False,
    discovery: dict[str, object] | None = None,
    extra_reclaim_queries: Mapping[str, set[str]] | None = None,
) -> dict[str, object]:
    file_by_path = {item.path: item for item in files}
    formal_paths = _group_paths(candidates, "formal_database")
    immediate_paths = _group_paths(
        candidates, "expired_preview", "old_backup", "released_copy", "unrecorded_copy"
    )
    all_candidate_paths = _group_paths(
        candidates,
        "expired_preview",
        "old_backup",
        "released_copy",
        "unrecorded_copy",
        "held_copy",
    )
    uncertain_inventory = (
        any(item.extents is None for item in files)
        or (discovery is not None and discovery.get("scratch_inventory_complete") is False)
    )
    formal_records = [file_by_path[path] for path in sorted(formal_paths) if path in file_by_path]
    minimal_groups = None if uncertain_inventory else _minimal_candidate_groups(candidates, files)

    held_by_clone: dict[str, list[Candidate]] = {}
    for item in candidates:
        if item.category == "held_copy" and item.clone_key is not None:
            held_by_clone.setdefault(item.clone_key, []).append(item)

    reclaim_queries: dict[str, set[str]] = {}
    all_candidates_query = "all-candidates"
    held_query_keys: dict[str, str] = {}
    group_query_keys: list[str] = []
    blocker_query_keys: list[list[str]] = []
    if not uncertain_inventory:
        reclaim_queries[all_candidates_query] = all_candidate_paths
        if minimal_groups is not None:
            for group_index, group in enumerate(minimal_groups):
                group_paths = set(cast(list[str], group["paths"]))
                group_query_key = f"minimal-group:{group_index}"
                group_query_keys.append(group_query_key)
                reclaim_queries[group_query_key] = group_paths
                blockers = cast(list[dict[str, object]], group["blockers"])
                group_blocker_keys: list[str] = []
                for blocker_index, blocker in enumerate(blockers):
                    blocker_query_key = f"minimal-blocker:{group_index}:{blocker_index}"
                    group_blocker_keys.append(blocker_query_key)
                    blocker_paths = set(cast(list[str], blocker["candidate_paths"]))
                    reclaim_queries[blocker_query_key] = group_paths - blocker_paths
                blocker_query_keys.append(group_blocker_keys)
        for held_index, (clone_key, assets) in enumerate(sorted(held_by_clone.items())):
            held_query_key = f"held-only-blocker:{held_index}"
            held_query_keys[clone_key] = held_query_key
            held_paths = {str(item.path) for item in assets}
            reclaim_queries[held_query_key] = all_candidate_paths - held_paths
        if extra_reclaim_queries is not None:
            reclaim_queries.update(extra_reclaim_queries)

    reclaim_query_results = (
        exact_reclaim_bytes_many(files, reclaim_queries)
        if reclaim_queries
        else {}
    )
    if minimal_groups is not None:
        for group_index, group in enumerate(minimal_groups):
            group["reclaim_bytes"] = reclaim_query_results.get(group_query_keys[group_index])
            blockers = cast(list[dict[str, object]], group["blockers"])
            for blocker_index, blocker in enumerate(blockers):
                blocker["reclaim_if_this_is_the_only_blocker_bytes"] = reclaim_query_results.get(
                    blocker_query_keys[group_index][blocker_index]
                )
        minimal_groups.sort(
            key=lambda item: (
                -(
                    item["reclaim_bytes"]
                    if isinstance(item["reclaim_bytes"], int)
                    else -1
                ),
                cast(list[str], item["paths"])[0],
            )
        )

    exact_metrics = _known_group_metrics(candidates, files)
    known_union = (
        cast(int, exact_metrics["physical_extent_union_bytes"])
        if exact_metrics is not None
        else _known_union_bytes(files)
    )
    total_exact = (
        known_union
        if not uncertain_inventory and files and all(item.extents is not None for item in files)
        else None
    )
    formal_exact = (
        (
            cast(int, exact_metrics["formal_database_extent_union_bytes"])
            if exact_metrics is not None
            else _known_union_bytes(formal_records)
        )
        if len(formal_records) == len(formal_paths)
        and all(item.extents is not None for item in formal_records)
        else None
    )
    old_extra = (
        total_exact - formal_exact
        if total_exact is not None and formal_exact is not None
        else None
    )
    immediate_exact = (
        None
        if uncertain_inventory
        else (
            cast(int, exact_metrics["immediately_reclaimable_group_bytes"])
            if exact_metrics is not None
            else exact_reclaim_bytes(files, immediate_paths)
        )
    )
    all_candidates_reclaim = (
        None
        if uncertain_inventory
        else (
            reclaim_query_results.get(all_candidates_query)
            if reclaim_queries
            else exact_reclaim_bytes(files, all_candidate_paths)
        )
    )

    category_summaries: dict[str, object] = {}
    categories = sorted({item.category for item in candidates})
    category_reclaim_bytes = (
        cast(dict[str, int], exact_metrics["category_reclaim_bytes"])
        if exact_metrics is not None
        else {}
    )
    for category in categories:
        paths = _group_paths(candidates, category)
        category_summaries[category] = {
            "file_count": len(paths),
            "reclaim_if_this_group_alone_is_deleted_bytes": (
                None
                if uncertain_inventory
                else (
                    category_reclaim_bytes[category]
                    if exact_metrics is not None
                    else exact_reclaim_bytes(files, paths)
                )
            ),
            "paths": sorted(paths),
        }

    held_results: list[dict[str, object]] = []
    held_combined_reclaim = (
        cast(dict[str, int], exact_metrics["held_combined_reclaim_bytes"])
        if exact_metrics is not None
        else {}
    )
    for clone_key, assets in sorted(held_by_clone.items()):
        paths = {str(item.path) for item in assets}
        if exact_metrics is not None and immediate_exact is not None:
            extra: int | None = held_combined_reclaim[clone_key] - immediate_exact
        else:
            combined = exact_reclaim_bytes(files, immediate_paths | paths)
            extra = (
                combined - immediate_exact
                if combined is not None and immediate_exact is not None
                else None
            )
        held_results.append(
            {
                "path": clone_key,
                "holder": assets[0].holder,
                "holder_status": assets[0].holder_status,
                "last_activity": assets[0].last_activity,
                "process_open": assets[0].process_open,
                "additional_reclaim_if_released_bytes": extra,
                "reclaim_if_this_is_the_only_blocker_bytes": (
                    None
                    if uncertain_inventory
                    else (
                        reclaim_query_results.get(held_query_keys[clone_key])
                        if clone_key in held_query_keys
                        else exact_reclaim_bytes(files, all_candidate_paths - paths)
                    )
                ),
                "release_command": (
                    None
                    if assets[0].holder is None
                    else _official_command(
                        PROJECT_ROOT,
                        "tools/msa_scratch_clone_guard.py release --clone "
                        + shlex.quote(clone_key)
                        + " --holder "
                        + shlex.quote(assets[0].holder),
                    )
                ),
                "candidate_paths": sorted(paths),
            }
        )

    unknown_files = [item.as_dict() for item in files if item.extents is None]
    candidate_rows = [
        {
            "path": str(item.path),
            "category": item.category,
            "disposition": item.disposition,
            "reason": item.reason,
            "holder": item.holder,
            "holder_status": item.holder_status,
            "last_activity": item.last_activity,
            "process_open": item.process_open,
        }
        for item in candidates
    ]
    report = cast(
        dict[str, object],
        json.loads(
            json.dumps(
                {
                    "tool": "msa_clone_group_reclaim",
                    "observed_at": observed_at or dt.datetime.now().astimezone().isoformat(),
                    "snapshot_state": "TEMPORARY" if snapshot_temporary else "STABLE_AT_SCAN",
                    "snapshot_temporary": snapshot_temporary,
                    "read_mode": "filesystem metadata and F_LOG2PHYS_EXT physical extents only",
                    "deletion_performed": False,
                    "file_count": len(files),
                    "totals": {
                        "physical_extent_union_bytes": total_exact,
                        "known_extent_union_lower_bound_bytes": known_union,
                        "formal_database_extent_union_bytes": formal_exact,
                        "old_files_additional_occupancy_bytes": old_extra,
                        "immediately_reclaimable_group_bytes": immediate_exact,
                        "all_candidates_reclaimable_after_blockers_bytes": all_candidates_reclaim,
                        "unknown_file_count": len(unknown_files),
                    },
                    "groups": category_summaries,
                    "minimal_groups": minimal_groups,
                    "held_copies": held_results,
                    "files": [item.as_dict() for item in files],
                    "candidates": candidate_rows,
                    "unknown_files": unknown_files,
                    "discovery": discovery or {},
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        ),
    )
    if extra_reclaim_queries is not None:
        report["extra_reclaim_query_bytes"] = {
            name: reclaim_query_results.get(name) for name in extra_reclaim_queries
        }
    return report


def _write_outputs(
    output_dir: Path,
    report: dict[str, object],
    candidates: Sequence[Candidate],
    *,
    project_root: Path = PROJECT_ROOT,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    normalized = json.loads(json.dumps(report, ensure_ascii=False, sort_keys=True))
    (output_dir / "report.json").write_text(
        json.dumps(normalized, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    list_categories = {
        "expired-previews.list": {"expired_preview"},
        "old-backups.list": {"old_backup"},
        "reclaimable-clones.list": {"released_copy", "unrecorded_copy"},
    }
    for name, categories in list_categories.items():
        paths = sorted({str(item.path) for item in candidates if item.category in categories})
        (output_dir / name).write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")
    summary = cast(dict[str, object], normalized)
    totals = cast(dict[str, object], summary["totals"])
    groups = cast(dict[str, object], summary["groups"])
    held_copies = cast(list[dict[str, object]], summary["held_copies"])
    minimal_groups_value = summary.get("minimal_groups")
    minimal_groups = (
        cast(list[dict[str, object]], minimal_groups_value)
        if isinstance(minimal_groups_value, list)
        else None
    )
    lines = [
        "# 正式回放庫舊複本實體區塊報告",
        "",
        f"觀測時間：{summary['observed_at']}",
        f"狀態：{summary['snapshot_state']}",
        f"檔案數：{summary['file_count']}；未知：{totals['unknown_file_count']}",
        f"所有候選檔區塊聯集：{_format_gib(totals['physical_extent_union_bytes'])}",
        f"正式庫區塊聯集：{_format_gib(totals['formal_database_extent_union_bytes'])}",
        f"舊檔多占：{_format_gib(totals['old_files_additional_occupancy_bytes'])}",
        f"目前可回收 {_format_gib(totals['immediately_reclaimable_group_bytes'])}",
        f"解除擋路檔後整組可回收：{_format_gib(totals['all_candidates_reclaimable_after_blockers_bytes'])}",
        "",
        "## 各類單獨刪除可回收",
        "",
    ]
    for category, label in (
        ("expired_preview", "過期預覽"),
        ("old_backup", "舊備份"),
        ("released_copy", "已釋放複本"),
    ):
        group = groups.get(category)
        if isinstance(group, dict):
            group_summary = cast(dict[str, object], group)
            reclaim = group_summary.get("reclaim_if_this_group_alone_is_deleted_bytes")
            lines.append(f"- {label}：{_format_gib(reclaim)}")
        else:
            lines.append(f"- {label}：沒有候選檔")
    lines.extend(
        [
            "",
            "## 仍占用複本若釋放的增量",
            "",
        ]
    )
    if held_copies:
        for held in held_copies:
            process_open = (
                held.get("process_open") if held.get("process_open") is not None else "UNKNOWN"
            )
            lines.append(
                f"- {held.get('holder') or 'UNKNOWN'} — {held.get('path')}: "
                f"+{_format_gib(held.get('additional_reclaim_if_released_bytes'))}"
            )
            lines.append(
                f"  - 若只留這份仍可回收 "
                f"{_format_gib(held.get('reclaim_if_this_is_the_only_blocker_bytes'))}；"
                f"狀態 {held.get('holder_status') or 'UNKNOWN'}；"
                f"最後活動 {held.get('last_activity') or 'UNKNOWN'}；"
                f"程序開啟 {process_open}"
            )
    else:
        lines.append("- 目前沒有仍占用的正式庫複本。")
    lines.extend(["", "## 需要一起處理的實體區塊組", ""])
    if minimal_groups:
        for index, group in enumerate(minimal_groups, start=1):
            lines.append(
                f"- 組 {index}：{group['file_count']} 份；整組可回收 "
                f"{_format_gib(group['reclaim_bytes'])}。"
            )
            blockers_value = group.get("blockers")
            if isinstance(blockers_value, list):
                for blocker in cast(list[dict[str, object]], blockers_value):
                    process_open = (
                        blocker.get("process_open")
                        if blocker.get("process_open") is not None
                        else "UNKNOWN"
                    )
                    lines.append(
                        f"  - 擋路：{blocker.get('holder') or 'UNKNOWN'} — "
                        f"{blocker.get('path')}；若只留它，仍可回收 "
                        f"{_format_gib(blocker.get('reclaim_if_this_is_the_only_blocker_bytes'))}；"
                        f"最後活動 {blocker.get('last_activity') or 'UNKNOWN'}；"
                        f"程序開啟 {process_open}"
                    )
    elif minimal_groups is None:
        lines.append("- UNKNOWN：有檔案或 scratch 清單的區塊資訊讀不到。")
    else:
        lines.append("- 沒有已證明會釋出空間的實體區塊組。")
    lines.extend(
        [
            "",
        "## 可刪除清單",
        "",
        f"- 過期預覽：{output_dir / 'expired-previews.list'}",
        f"- 舊備份：{output_dir / 'old-backups.list'}",
        f"- 已釋放複本：{output_dir / 'reclaimable-clones.list'}",
        "",
        "所有回收值都是該組與所有保留檔的 extent 聯集差；不同單組估值可能重疊，不可直接相加。",
        ]
    )
    (output_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (output_dir / "owner.md").write_text(
        render_owner_md(output_dir, summary, candidates, project_root=project_root),
        encoding="utf-8",
    )


def _official_command(project_root: Path, arguments: str) -> str:
    python = shlex.quote(str(project_root / ".venv/bin/python"))
    return f"cd {shlex.quote(str(project_root))} && {python} -B {arguments}"


def render_owner_md(
    output_dir: Path,
    report: dict[str, object],
    candidates: Sequence[Candidate],
    *,
    project_root: Path = PROJECT_ROOT,
) -> str:
    """Render the three safe Owner action stages in dependency order."""
    totals = cast(dict[str, object], report["totals"])
    lines = [
        "# Owner 執行順序",
        "",
        "解除擋路檔後，整組預計釋出 "
        f"{_format_gib(totals.get('all_candidates_reclaimable_after_blockers_bytes'))}。",
        "只做其中一段幾乎不會釋出；每段都先由官方工具重新檢查，`--execute` 會要求 Owner 輸入 `y`。",
        "",
    ]
    groups_value = report.get("minimal_groups")
    release_commands: list[str] = []
    if isinstance(groups_value, list):
        for group in cast(list[dict[str, object]], groups_value):
            blockers_value = group.get("blockers")
            if not isinstance(blockers_value, list):
                continue
            for blocker in cast(list[dict[str, object]], blockers_value):
                command = blocker.get("release_command")
                if isinstance(command, str) and command not in release_commands:
                    release_commands.append(command)
    release_commands.sort()

    stage = 1
    if release_commands:
        lines.extend(
            [
                f"## {stage}. 釋出擋路複本",
                "",
                "先由該任務 Owner 確認可釋出；此指令只會移除未修改且無程序開啟的 clone。",
                "",
                "```sh",
                " && \\\n".join(release_commands),
                "```",
                "",
            ]
        )
        stage += 1

    clone_list = output_dir / "reclaimable-clones.list"
    if clone_list.is_file() and clone_list.stat().st_size > 0:
        command = _official_command(
            project_root,
            "tools/msa_delete.py --execute --from-list " + shlex.quote(str(clone_list)),
        )
        lines.extend(
            [
                f"## {stage}. 刪除複本",
                "",
                "先確認預覽逐項允許；只會處理清單內的 clone。",
                "",
                "```sh",
                command,
                "```",
                "",
            ]
        )
        stage += 1

    if any(item.category == "old_backup" for item in candidates):
        lines.extend(
            [
                f"## {stage}. 清舊備份",
                "",
                "保留最新一份備份；先確認預覽列出的舊備份。",
                "",
                "```sh",
                _official_command(project_root, "tools/msa_backup_retention.py --execute"),
                "```",
                "",
            ]
        )
    if stage == 1:
        lines.extend(
            [
                "## 沒有可執行的清理步驟",
                "",
                "目前沒有已證明安全的擋路複本、複本或舊備份。",
                "",
            ]
        )
    return "\n".join(lines)


def run(root: Path, output_dir: Path) -> dict[str, object]:
    scratch_root = root / SCRATCH_RELATIVE
    formal_path = root / FORMAL_DATABASE_RELATIVE
    output_dir.mkdir(parents=True, exist_ok=True)
    before_issue = (
        msa_scratch_clone_guard._active_merge_write_issue(formal_path)  # pyright: ignore[reportPrivateUsage]
        or msa_scratch_clone_guard._active_wal_issue(formal_path)  # pyright: ignore[reportPrivateUsage]
        or msa_scratch_clone_guard._active_journal_issue(formal_path)  # pyright: ignore[reportPrivateUsage]
    )
    if before_issue is not None:
        report = build_report(
            [],
            [],
            snapshot_temporary=True,
            discovery={
                "scratch_root": str(scratch_root),
                "merge_state_before": before_issue,
                "merge_state_after": before_issue,
                "inventory_skipped": "formal merge is active; retry after its lease clears",
            },
        )
        totals = cast(dict[str, object], report["totals"])
        totals.update(
            {
                "physical_extent_union_bytes": None,
                "formal_database_extent_union_bytes": None,
                "old_files_additional_occupancy_bytes": None,
                "immediately_reclaimable_group_bytes": None,
            }
        )
        _write_outputs(output_dir, report, [], project_root=root)
        return report

    candidates, discovery = discover_candidates(root, output_dir)
    mid_issue = (
        msa_scratch_clone_guard._active_merge_write_issue(formal_path)  # pyright: ignore[reportPrivateUsage]
        or msa_scratch_clone_guard._active_wal_issue(formal_path)  # pyright: ignore[reportPrivateUsage]
        or msa_scratch_clone_guard._active_journal_issue(formal_path)  # pyright: ignore[reportPrivateUsage]
    )
    if mid_issue is not None:
        report = build_report(
            candidates,
            [],
            snapshot_temporary=True,
            discovery={
                **discovery,
                "scratch_root": str(scratch_root),
                "merge_state_before": before_issue,
                "merge_state_after_inventory": mid_issue,
                "extent_scan_skipped": "formal merge became active during inventory",
            },
        )
        totals = cast(dict[str, object], report["totals"])
        totals.update(
            {
                "physical_extent_union_bytes": None,
                "formal_database_extent_union_bytes": None,
                "old_files_additional_occupancy_bytes": None,
                "immediately_reclaimable_group_bytes": None,
            }
        )
        _write_outputs(output_dir, report, candidates, project_root=root)
        return report

    if discovery.get("scratch_inventory_complete") is not True:
        report = build_report(
            candidates,
            [],
            snapshot_temporary=True,
            discovery={
                **discovery,
                "scratch_root": str(scratch_root),
                "extent_scan_skipped": "scratch inventory is incomplete",
            },
        )
        totals = cast(dict[str, object], report["totals"])
        totals.update(
            {
                "physical_extent_union_bytes": None,
                "formal_database_extent_union_bytes": None,
                "old_files_additional_occupancy_bytes": None,
                "immediately_reclaimable_group_bytes": None,
            }
        )
        _write_outputs(output_dir, report, candidates, project_root=root)
        return report

    paths = [item.path for item in candidates]
    started = time.perf_counter()
    files = measure_extent_files(paths)
    candidates = classify_unrecorded_copies(candidates, files)
    candidates = classify_copy_safety(candidates, output_dir, extent_files=files)
    after_issue = (
        msa_scratch_clone_guard._active_merge_write_issue(formal_path)  # pyright: ignore[reportPrivateUsage]
        or msa_scratch_clone_guard._active_wal_issue(formal_path)  # pyright: ignore[reportPrivateUsage]
        or msa_scratch_clone_guard._active_journal_issue(formal_path)  # pyright: ignore[reportPrivateUsage]
    )
    calculation_started = time.perf_counter()
    report = build_report(
        candidates,
        files,
        snapshot_temporary=before_issue is not None or after_issue is not None,
        discovery={
            **discovery,
            "extent_scan_seconds": round(time.perf_counter() - started, 3),
            "merge_state_before": before_issue,
            "merge_state_after": after_issue,
            "scratch_root": str(scratch_root),
        },
    )
    report_discovery = cast(dict[str, object], report["discovery"])
    report_discovery["report_calculation_seconds"] = round(
        time.perf_counter() - calculation_started, 3
    )
    _write_outputs(output_dir, report, candidates, project_root=root)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=PROJECT_ROOT / SCRATCH_RELATIVE / "clone-group-reclaim",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = args.root.resolve(strict=True)
    scratch_root = (root / SCRATCH_RELATIVE).resolve(strict=True)
    output_dir = args.output_dir.absolute()
    if not output_dir.is_relative_to(scratch_root):
        parser.error("--output-dir must be below the project .task-data/_scratch directory")
    current = scratch_root
    for component in output_dir.relative_to(scratch_root).parts:
        current = current / component
        if current.is_symlink():
            parser.error("--output-dir must not contain symlink components")
    try:
        report = run(root, output_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"msa_clone_group_reclaim: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    totals = cast(dict[str, object], report["totals"])
    print(
        "\n".join(
            [
                f"狀態：{report['snapshot_state']}",
                f"所有檔案區塊聯集：{_format_gib(totals['physical_extent_union_bytes'])}",
                f"正式庫占用：{_format_gib(totals['formal_database_extent_union_bytes'])}",
                f"舊檔多占：{_format_gib(totals['old_files_additional_occupancy_bytes'])}",
                f"目前可回收 {_format_gib(totals['immediately_reclaimable_group_bytes'])}",
                f"未知檔案：{totals['unknown_file_count']}",
                f"輸出：{output_dir}",
            ]
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
