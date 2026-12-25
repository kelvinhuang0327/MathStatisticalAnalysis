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
import stat
import sys
import time
from collections.abc import Iterable, Sequence
from concurrent.futures import ProcessPoolExecutor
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
MAX_WORKERS = 6
UNRECORDED_FULL_CLONE_MIN_BYTES = 5_000_000_000


@dataclass(frozen=True, slots=True)
class Candidate:
    path: Path
    category: str
    disposition: str
    reason: str
    holder: str | None = None
    holder_status: str | None = None
    clone_key: str | None = None


@dataclass(frozen=True, slots=True)
class ExtentFile:
    path: str
    device: int | None
    logical_bytes: int | None
    extents: tuple[tuple[int, int], ...] | None
    error: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "device": self.device,
            "logical_bytes": self.logical_bytes,
            "extent_bytes": None if self.extents is None else ranges_bytes(self.extents),
            "extent_count": None if self.extents is None else len(self.extents),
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


def ranges_bytes(ranges: Iterable[tuple[int, int]]) -> int:
    return sum(end - start for start, end in ranges)


def _sorted_ranges(ranges: Sequence[tuple[int, int]]) -> Sequence[tuple[int, int]]:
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
    range_groups: Sequence[Sequence[tuple[int, int]]],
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

    target_ranges_by_device: dict[int, list[Sequence[tuple[int, int]]]] = {}
    retained_ranges_by_device: dict[int, list[Sequence[tuple[int, int]]]] = {}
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


def _known_union_bytes(files: Sequence[ExtentFile]) -> int:
    ranges_by_device: dict[int, list[Sequence[tuple[int, int]]]] = {}
    for entry in files:
        if entry.extents is not None and entry.device is not None:
            ranges_by_device.setdefault(entry.device, []).append(entry.extents)
    return sum(ranges_bytes(_union_range_stream(ranges)) for ranges in ranges_by_device.values())


def _normalized_ranges(ranges: Sequence[tuple[int, int]]) -> Sequence[tuple[int, int]]:
    """Keep already merged file extents, merging overlaps in synthetic inputs."""
    previous_end = -1
    for start, end in ranges:
        if start < 0 or end <= start:
            raise ValueError("physical ranges must have a non-negative start and positive length")
        if start < previous_end:
            return merge_ranges(ranges)
        previous_end = end
    return ranges


def _tagged_range_events(
    file_index: int, ranges: Sequence[tuple[int, int]]
) -> Iterable[tuple[int, int, int]]:
    for start, end in ranges:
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
        candidates, "expired_preview", "old_backup", "released_copy"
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
        active_held = {clone_key: 0 for clone_key in held_by_clone}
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
                for category, count in active_categories.items():
                    if count and count == active_files:
                        category_reclaim[category] += length
                for clone_key, count in active_held.items():
                    combined = active_immediate + count
                    if combined and combined == active_files:
                        held_combined_reclaim[clone_key] += length

            while endings and endings[0][0] == coordinate:
                _end, index = heapq.heappop(endings)
                category, formal, immediate, held_groups = tags[index]
                active_files -= 1
                active_formal -= int(formal)
                active_immediate -= int(immediate)
                if category is not None:
                    active_categories[category] -= 1
                for clone_key in held_groups:
                    active_held[clone_key] -= 1

            while upcoming is not None and upcoming[0] == coordinate:
                _start, end, index = upcoming
                category, formal, immediate, held_groups = tags[index]
                active_files += 1
                active_formal += int(formal)
                active_immediate += int(immediate)
                if category is not None:
                    active_categories[category] += 1
                for clone_key in held_groups:
                    active_held[clone_key] += 1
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
        raw_extents = msa_space_snapshot.read_file_physical_extents(descriptor, opened.st_size)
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
        ranges = merge_ranges((offset, offset + length) for offset, length in raw_extents)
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
    unique_paths = sorted({str(path) for path in paths})
    if not unique_paths:
        return []
    with ProcessPoolExecutor(max_workers=max(1, workers)) as executor:
        return list(executor.map(measure_extent_file, unique_paths))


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
        # os.walk with followlinks=False does not descend into symlink directories.
        # Avoid one extra lstat per directory in the large scratch inventory.
        for name in files:
            path = current_path / name
            if name.endswith(".holder.json"):
                holder_sidecars.append(path)
            elif "replay-backfill" in name.casefold() and name.casefold().endswith(".sqlite3"):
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
        if not stat.S_ISREG(info.st_mode) or info.st_size < UNRECORDED_FULL_CLONE_MIN_BYTES:
            continue
        add(
            Candidate(
                path,
                "unknown_copy",
                "UNKNOWN",
                "replay database clone-shaped file has no valid holder classification",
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


def _group_paths(candidates: Sequence[Candidate], *categories: str) -> set[str]:
    allowed = set(categories)
    return {str(item.path) for item in candidates if item.category in allowed}


def _format_gib(value: object) -> str:
    return "未知" if not isinstance(value, int) else f"{value / 1024**3:.2f} GiB"


def build_report(
    candidates: Sequence[Candidate],
    files: Sequence[ExtentFile],
    *,
    observed_at: str | None = None,
    snapshot_temporary: bool = False,
    discovery: dict[str, object] | None = None,
) -> dict[str, object]:
    file_by_path = {item.path: item for item in files}
    formal_paths = _group_paths(candidates, "formal_database")
    immediate_paths = _group_paths(candidates, "expired_preview", "old_backup", "released_copy")
    formal_records = [file_by_path[path] for path in sorted(formal_paths) if path in file_by_path]
    exact_metrics = _known_group_metrics(candidates, files)
    known_union = (
        cast(int, exact_metrics["physical_extent_union_bytes"])
        if exact_metrics is not None
        else _known_union_bytes(files)
    )
    total_exact = (
        known_union
        if files and all(item.extents is not None for item in files)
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
        cast(int, exact_metrics["immediately_reclaimable_group_bytes"])
        if exact_metrics is not None
        else exact_reclaim_bytes(files, immediate_paths)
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
                category_reclaim_bytes[category]
                if exact_metrics is not None
                else exact_reclaim_bytes(files, paths)
            ),
            "paths": sorted(paths),
        }

    held_by_clone: dict[str, list[Candidate]] = {}
    for item in candidates:
        if item.category == "held_copy" and item.clone_key is not None:
            held_by_clone.setdefault(item.clone_key, []).append(item)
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
                "additional_reclaim_if_released_bytes": extra,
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
        }
        for item in candidates
    ]
    return cast(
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
                        "unknown_file_count": len(unknown_files),
                    },
                    "groups": category_summaries,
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


def _write_outputs(
    output_dir: Path, report: dict[str, object], candidates: Sequence[Candidate]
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
        "reclaimable-clones.list": {"released_copy"},
    }
    for name, categories in list_categories.items():
        paths = sorted({str(item.path) for item in candidates if item.category in categories})
        (output_dir / name).write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")
    summary = cast(dict[str, object], normalized)
    totals = cast(dict[str, object], summary["totals"])
    groups = cast(dict[str, object], summary["groups"])
    held_copies = cast(list[dict[str, object]], summary["held_copies"])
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
            lines.append(
                f"- {held.get('holder') or 'UNKNOWN'} — {held.get('path')}: "
                f"+{_format_gib(held.get('additional_reclaim_if_released_bytes'))}"
            )
    else:
        lines.append("- 目前沒有仍占用的正式庫複本。")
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
        _write_outputs(output_dir, report, [])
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
        _write_outputs(output_dir, report, candidates)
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
        _write_outputs(output_dir, report, candidates)
        return report

    paths = [item.path for item in candidates]
    started = time.perf_counter()
    files = measure_extent_files(paths)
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
    _write_outputs(output_dir, report, candidates)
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
