"""Summarize recorded cleanup actions without inspecting or changing targets."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

SUCCESS_RESULTS = frozenset({"MOVED_TO_TRASH", "WORKTREE_REMOVED"})
KNOWN_RESULTS = frozenset(
    {
        "PREVIEW_ONLY",
        "BLOCKED",
        "BLOCKED_ON_RECHECK",
        "CONFIRMATION_DECLINED",
        "CONFIRMATION_TIMED_OUT",
        "INTERRUPTED",
        "EXECUTION_FAILED",
        *SUCCESS_RESULTS,
    }
)
KNOWN_ACTIONS = frozenset({"none", "trash_file", "trash_directory", "worktree_remove"})


@dataclass(frozen=True)
class Event:
    timestamp: datetime
    target: str
    action: str
    result: str
    size_bytes: int | None
    private_size_bytes: int | None
    line_number: int


@dataclass(frozen=True)
class CompressionEvent:
    timestamp: datetime
    target: str
    status: str
    before_sha256: str | None
    after_sha256: str | None
    size_bytes: int | None
    private_size_bytes: int | None
    line_number: int


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _size(value: object, *, optional: bool) -> int | None:
    if value is None and optional:
        return None
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate keys instead of silently accepting the last value."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _read_targets(paths: list[Path]) -> tuple[list[str], dict[str, list[int]], int, list[str]]:
    ordered: list[str] = []
    memberships: dict[str, list[int]] = {}
    input_rows = 0
    errors: list[str] = []
    for batch_number, path in enumerate(paths, start=1):
        try:
            with path.open("r", encoding="utf-8") as source:
                for raw_line in source:
                    target = raw_line.rstrip("\r\n")
                    if not target:
                        continue
                    input_rows += 1
                    if target not in memberships:
                        memberships[target] = []
                        ordered.append(target)
                    if batch_number not in memberships[target]:
                        memberships[target].append(batch_number)
        except (OSError, UnicodeError) as exc:
            errors.append(f"target list {batch_number}: {type(exc).__name__}")
    return ordered, memberships, input_rows, errors


def _read_events(
    log_path: Path,
    targets: set[str],
    start: datetime,
    until: datetime,
) -> tuple[dict[str, list[Event]], int, int, list[str]]:
    events: dict[str, list[Event]] = {target: [] for target in targets}
    invalid_rows = 0
    duplicate_rows = 0
    errors: list[str] = []
    seen: set[tuple[object, ...]] = set()
    try:
        source = log_path.open("r", encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return events, 0, 0, [f"log: {type(exc).__name__}"]

    try:
        with source:
            for line_number, raw_line in enumerate(source, start=1):
                if not raw_line.strip():
                    continue
                try:
                    payload: Any = json.loads(raw_line, object_pairs_hook=_unique_json_object)
                except (json.JSONDecodeError, ValueError):
                    invalid_rows += 1
                    continue
                if not isinstance(payload, dict):
                    invalid_rows += 1
                    continue
                payload = cast(dict[str, object], payload)
                timestamp = _timestamp(payload.get("timestamp"))
                target = payload.get("target")
                if timestamp is None or not isinstance(target, str) or not target:
                    invalid_rows += 1
                    continue
                if target not in targets or timestamp < start or timestamp >= until:
                    continue

                action = payload.get("action")
                result = payload.get("result")
                logical_size = _size(payload.get("size_bytes"), optional=False)
                private_size = _size(payload.get("private_size_bytes"), optional=True)
                if (
                    not isinstance(action, str)
                    or action not in KNOWN_ACTIONS
                    or not isinstance(result, str)
                    or result not in KNOWN_RESULTS
                    or "size_bytes" not in payload
                    or (payload.get("size_bytes") is not None and logical_size is None)
                    or (payload.get("private_size_bytes") is not None and private_size is None)
                ):
                    invalid_rows += 1
                    continue

                identity = (
                    timestamp,
                    target,
                    action,
                    result,
                    logical_size,
                    private_size,
                )
                if identity in seen:
                    duplicate_rows += 1
                    continue
                seen.add(identity)
                events[target].append(
                    Event(
                        timestamp=timestamp,
                        target=target,
                        action=action,
                        result=result,
                        size_bytes=logical_size,
                        private_size_bytes=private_size,
                        line_number=line_number,
                    )
                )
    except UnicodeError:
        errors.append("log: UnicodeDecodeError")
    return events, invalid_rows, duplicate_rows, errors


def _read_compression_events(
    log_path: Path | None,
    targets: set[str],
    start: datetime,
    until: datetime,
) -> tuple[dict[str, list[CompressionEvent]], int, int, list[str]]:
    events: dict[str, list[CompressionEvent]] = {target: [] for target in targets}
    if log_path is None:
        return events, 0, 0, []

    invalid_rows = 0
    duplicate_rows = 0
    errors: list[str] = []
    seen: set[tuple[object, ...]] = set()
    try:
        source = log_path.open("r", encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return events, 0, 0, [f"compression log: {type(exc).__name__}"]

    try:
        with source:
            for line_number, raw_line in enumerate(source, start=1):
                if not raw_line.strip():
                    continue
                try:
                    payload: Any = json.loads(raw_line, object_pairs_hook=_unique_json_object)
                except (json.JSONDecodeError, ValueError):
                    invalid_rows += 1
                    continue
                if not isinstance(payload, dict):
                    invalid_rows += 1
                    continue
                payload = cast(dict[str, object], payload)
                if payload.get("event") != "execution_summary":
                    continue
                timestamp = _timestamp(payload.get("time_utc"))
                rows = payload.get("results")
                if timestamp is None or not isinstance(rows, list):
                    invalid_rows += 1
                    continue
                if timestamp < start or timestamp >= until:
                    continue
                rows_typed = cast(list[object], rows)
                for row in rows_typed:
                    if not isinstance(row, dict):
                        invalid_rows += 1
                        continue
                    row = cast(dict[str, object], row)
                    target = row.get("path")
                    if not isinstance(target, str) or not target:
                        invalid_rows += 1
                        continue
                    if target not in targets:
                        continue
                    status = row.get("status")
                    before_sha256 = row.get("before_sha256")
                    after_sha256 = row.get("after_sha256")
                    size_bytes = _size(row.get("before_size_bytes"), optional=True)
                    private_size_bytes = _size(row.get("before_private_bytes"), optional=True)
                    valid_hashes = all(
                        value is None
                        or (
                            isinstance(value, str)
                            and len(value) == 64
                            and all(character in "0123456789abcdefABCDEF" for character in value)
                        )
                        for value in (before_sha256, after_sha256)
                    )
                    if (
                        not isinstance(status, str)
                        or status not in {"COMPRESSED", "SKIP"}
                        or (row.get("before_size_bytes") is not None and size_bytes is None)
                        or (
                            row.get("before_private_bytes") is not None
                            and private_size_bytes is None
                        )
                        or not valid_hashes
                    ):
                        invalid_rows += 1
                        continue
                    event = CompressionEvent(
                        timestamp=timestamp,
                        target=target,
                        status=status,
                        before_sha256=cast(str | None, before_sha256),
                        after_sha256=cast(str | None, after_sha256),
                        size_bytes=size_bytes,
                        private_size_bytes=private_size_bytes,
                        line_number=line_number,
                    )
                    identity = (
                        event.timestamp,
                        event.target,
                        event.status,
                        event.before_sha256,
                        event.after_sha256,
                        event.size_bytes,
                        event.private_size_bytes,
                    )
                    if identity in seen:
                        duplicate_rows += 1
                        continue
                    seen.add(identity)
                    events[target].append(event)
    except UnicodeError:
        errors.append("compression log: UnicodeDecodeError")
    return events, invalid_rows, duplicate_rows, errors


def _compression_target_summary(target_events: list[CompressionEvent]) -> dict[str, object]:
    ordered = sorted(target_events, key=lambda item: (item.timestamp, item.line_number))
    counts = Counter(event.status for event in ordered)
    verified = [
        event
        for event in ordered
        if event.status == "COMPRESSED"
        and event.before_sha256 is not None
        and event.before_sha256 == event.after_sha256
    ]
    unverified_successes = [
        event for event in ordered if event.status == "COMPRESSED" and event not in verified
    ]
    first_verified = verified[0] if verified else None
    verified_identities = {event.after_sha256 for event in verified}
    first_compression = next((event for event in ordered if event.status == "COMPRESSED"), None)
    last = ordered[-1] if ordered else None
    return {
        "compression_event_count": len(ordered),
        "compression_status_counts": dict(sorted(counts.items())),
        "verified_compression_success_count": len(verified),
        "unverified_compression_success_count": len(unverified_successes),
        "compression_immutable_identity_count": len(verified_identities),
        "compression_immutable_identity_conflict": len(verified_identities) > 1,
        "first_compression_success_verified": first_compression in verified,
        "first_verified_compression_private_bytes": (
            first_verified.private_size_bytes if first_verified else None
        ),
        "compression_last_event_status": last.status if last else None,
        "compression_skip_after_success_count": sum(
            1
            for event in ordered
            if event.status == "SKIP"
            and first_verified is not None
            and (event.timestamp, event.line_number)
            > (first_verified.timestamp, first_verified.line_number)
        ),
    }


def _target_summary(
    index: int, target_events: list[Event], memberships: list[int]
) -> dict[str, object]:
    ordered = sorted(target_events, key=lambda item: (item.timestamp, item.line_number))
    counts = Counter(event.result for event in ordered)
    successes = [event for event in ordered if event.result in SUCCESS_RESULTS]
    ambiguous = len(successes) > 1
    by_timestamp: dict[datetime, set[tuple[str, str, int | None, int | None]]] = {}
    for event in ordered:
        by_timestamp.setdefault(event.timestamp, set()).add(
            (event.action, event.result, event.size_bytes, event.private_size_bytes)
        )
    if any(len(signatures) > 1 for signatures in by_timestamp.values()):
        ambiguous = True
    if successes:
        first_success = successes[0]
        if any(event.timestamp > first_success.timestamp for event in ordered):
            ambiguous = True
        if any(
            (
                event.result == "MOVED_TO_TRASH"
                and event.action not in {"trash_file", "trash_directory"}
            )
            or (event.result == "WORKTREE_REMOVED" and event.action != "worktree_remove")
            for event in successes
        ):
            ambiguous = True
    if ambiguous:
        disposition = "AMBIGUOUS_AFTER_OR_MULTIPLE_SUCCESS"
    elif successes:
        disposition = successes[0].result
    elif not ordered:
        disposition = "NOT_OBSERVED"
    else:
        disposition = ordered[-1].result

    previews = [event for event in ordered if event.result == "PREVIEW_ONLY"]
    last = ordered[-1] if ordered else None
    first_success = successes[0] if successes else None
    eligible_success = first_success if len(successes) == 1 and not ambiguous else None
    follow_up_events = []
    if first_success is not None:
        success_position = (first_success.timestamp, first_success.line_number)
        follow_up_events = [
            event for event in ordered if (event.timestamp, event.line_number) > success_position
        ]
    return {
        "target_index": index,
        "batch_memberships": memberships,
        "event_count": len(ordered),
        "result_counts": dict(sorted(counts.items())),
        "last_preview_result": previews[-1].result if previews else None,
        "last_event_result": last.result if last else None,
        "last_event_action": last.action if last else None,
        "historical_success_count": len(successes),
        "success_follow_up_event_count": len(follow_up_events),
        "success_follow_up_result_counts": dict(
            sorted(Counter(event.result for event in follow_up_events).items())
        ),
        "unambiguous_success_result": eligible_success.result if eligible_success else None,
        "unambiguous_success_action": eligible_success.action if eligible_success else None,
        "unambiguous_success_size_bytes": eligible_success.size_bytes if eligible_success else None,
        "unambiguous_success_private_size_bytes": (
            eligible_success.private_size_bytes if eligible_success else None
        ),
        "disposition": disposition,
        "counts_as_unambiguous_success": bool(successes) and not ambiguous,
        "ambiguous": ambiguous,
    }


def summarize(
    targets: list[str],
    memberships: dict[str, list[int]],
    events: dict[str, list[Event]],
    *,
    invalid_rows: int,
    duplicate_rows: int,
    input_errors: list[str],
    duplicate_target_rows: int,
    input_target_rows: int,
    compression_events: dict[str, list[CompressionEvent]] | None = None,
    compression_invalid_rows: int = 0,
    compression_duplicate_rows: int = 0,
    compression_input_errors: list[str] | None = None,
    compression_log_provided: bool = False,
) -> dict[str, object]:
    target_rows = [
        _target_summary(index, events[target], memberships[target])
        for index, target in enumerate(targets, start=1)
    ]
    compression_events = compression_events or {target: [] for target in targets}
    compression_input_errors = compression_input_errors or []
    for target, row in zip(targets, target_rows, strict=True):
        row.update(_compression_target_summary(compression_events[target]))
        if row["event_count"] == 0 and row["compression_event_count"]:
            row["disposition"] = "COMPRESSION_ONLY"
    dispositions = Counter(str(row["disposition"]) for row in target_rows)

    logical_values: list[int] = []
    private_values: list[int] = []
    successful_logical_values: list[int] = []
    successful_private_values: list[int] = []
    successful_dispositions: Counter[str] = Counter()
    compression_statuses: Counter[str] = Counter()
    compression_success_private_values: list[int] = []
    compression_success_targets = 0
    compression_success_skip_targets = 0
    cross_phase_path_overlaps = 0
    compression_identity_conflicts = 0
    unverified_compression_successes = 0
    event_count = 0
    historical_success_event_count = 0
    historical_success_target_count = 0
    success_follow_up_event_count = 0
    success_follow_up_target_count = 0
    for index, target in enumerate(targets):
        ordered = sorted(events[target], key=lambda item: (item.timestamp, item.line_number))
        event_count += len(ordered)
        target_successes = [event for event in ordered if event.result in SUCCESS_RESULTS]
        historical_success_event_count += len(target_successes)
        if target_successes:
            historical_success_target_count += 1
            first_success = target_successes[0]
            success_position = (first_success.timestamp, first_success.line_number)
            later_events = [
                event
                for event in ordered
                if (event.timestamp, event.line_number) > success_position
            ]
            success_follow_up_event_count += len(later_events)
            if later_events:
                success_follow_up_target_count += 1
        for field_name, values in (
            ("size_bytes", logical_values),
            ("private_size_bytes", private_values),
        ):
            known = [getattr(event, field_name) for event in ordered]
            known = [value for value in known if value is not None]
            if known:
                values.append(known[-1])
        row = target_rows[index]
        result = row["unambiguous_success_result"]
        if isinstance(result, str):
            successful_dispositions[result] += 1
            logical_size = row["unambiguous_success_size_bytes"]
            private_size = row["unambiguous_success_private_size_bytes"]
            if isinstance(logical_size, int) and not isinstance(logical_size, bool):
                successful_logical_values.append(logical_size)
            if isinstance(private_size, int) and not isinstance(private_size, bool):
                successful_private_values.append(private_size)
        compression_status_counts = cast(dict[str, int], row["compression_status_counts"])
        compression_statuses.update(compression_status_counts)
        if row["compression_immutable_identity_conflict"]:
            compression_identity_conflicts += 1
        unverified_compression_successes += cast(
            int, row["unverified_compression_success_count"]
        )
        if row["first_compression_success_verified"]:
            compression_success_targets += 1
            private_size = row["first_verified_compression_private_bytes"]
            if isinstance(private_size, int) and not isinstance(private_size, bool):
                compression_success_private_values.append(private_size)
            if row["compression_skip_after_success_count"]:
                compression_success_skip_targets += 1
        if row["historical_success_count"] and row["verified_compression_success_count"]:
            cross_phase_path_overlaps += 1

    reconciliation_inputs_complete = (
        bool(targets)
        and not (
            invalid_rows
            or duplicate_rows
            or input_errors
            or compression_invalid_rows
            or compression_duplicate_rows
            or compression_input_errors
        )
        and not any(row["ambiguous"] for row in target_rows)
        and not any(
            row["event_count"] == 0 and row["compression_event_count"] == 0 for row in target_rows
        )
    )
    complete = (
        reconciliation_inputs_complete
        and not compression_identity_conflicts
        and not unverified_compression_successes
    )
    summary: dict[str, object] = {
        "status": "COMPLETE" if complete else "INCOMPLETE",
        "batch_count": max((max(ids) for ids in memberships.values()), default=0),
        "unique_target_count": len(targets),
        "input_target_rows": input_target_rows,
        "duplicate_target_rows": duplicate_target_rows,
        "observed_action_count": event_count,
        "observed_target_count": sum(
            1 for row in target_rows if row["event_count"] or row["compression_event_count"]
        ),
        "invalid_log_rows": invalid_rows,
        "duplicate_log_rows": duplicate_rows,
        "input_errors": input_errors,
        "compression_input_errors": compression_input_errors,
        "compression_invalid_rows": compression_invalid_rows,
        "compression_duplicate_rows": compression_duplicate_rows,
        "compression_event_count": sum(compression_statuses.values()),
        "compression_status_counts": dict(sorted(compression_statuses.items())),
        "compression_verified_success_target_count": compression_success_targets,
        "compression_success_targets_with_later_skip_count": compression_success_skip_targets,
        "compression_immutable_identity_conflict_target_count": compression_identity_conflicts,
        "unverified_compression_success_event_count": unverified_compression_successes,
        "compression_success_private_size_bytes_known_sum": sum(compression_success_private_values),
        "compression_success_private_size_known_target_count": len(
            compression_success_private_values
        ),
        "cross_phase_path_overlap_count": cross_phase_path_overlaps,
        "cross_phase_immutable_identity_linked_count": 0,
        "cross_phase_identity_unknown_count": cross_phase_path_overlaps,
        "cross_phase_reconciliation_status": (
            "INCOMPLETE_INPUT"
            if not reconciliation_inputs_complete
            else "UNKNOWN_MULTIPLE_COMPRESSION_IDENTITIES"
            if compression_identity_conflicts
            else "UNKNOWN_UNVERIFIED_COMPRESSION_SUCCESS"
            if unverified_compression_successes
            else "UNKNOWN_PATH_MATCH_WITHOUT_IMMUTABLE_IDENTITY"
            if cross_phase_path_overlaps
            else "COMPLETE"
            if compression_log_provided
            else "NOT_RUN"
        ),
        "disposition_counts": dict(sorted(dispositions.items())),
        "logical_size_bytes_known_sum": sum(logical_values),
        "logical_size_known_target_count": len(logical_values),
        "logical_size_unknown_target_count": len(targets) - len(logical_values),
        "private_size_bytes_known_sum": sum(private_values),
        "private_size_known_target_count": len(private_values),
        "private_size_unknown_target_count": len(targets) - len(private_values),
        "historical_success_event_count": historical_success_event_count,
        "historical_success_target_count": historical_success_target_count,
        "success_follow_up_event_count": success_follow_up_event_count,
        "success_follow_up_target_count": success_follow_up_target_count,
        "unambiguous_success_target_count": sum(successful_dispositions.values()),
        "unambiguous_success_disposition_counts": dict(sorted(successful_dispositions.items())),
        "successful_logical_size_bytes_known_sum": sum(successful_logical_values),
        "successful_logical_size_known_target_count": len(successful_logical_values),
        "successful_logical_size_unknown_target_count": (
            sum(successful_dispositions.values()) - len(successful_logical_values)
        ),
        "successful_private_size_bytes_known_sum": sum(successful_private_values),
        "successful_private_size_known_target_count": len(successful_private_values),
        "successful_private_size_unknown_target_count": (
            sum(successful_dispositions.values()) - len(successful_private_values)
        ),
        "physical_reclaimed_bytes": None,
        "physical_reclaimed_status": "UNKNOWN",
        "estimated_compression_private_bytes_is_reclaimed": False,
        "targets": target_rows,
    }
    return json.loads(json.dumps(summary, sort_keys=True))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", action="append", required=True, type=Path)
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument(
        "--compression-log", type=Path, help="optional append-only compression event log"
    )
    parser.add_argument("--from", dest="start", required=True)
    parser.add_argument("--until", required=True)
    parser.add_argument("--json", action="store_true", help="emit sanitized JSON")
    return parser


def _format_bytes(value: int) -> str:
    return f"{value} B"


def _int_field(summary: dict[str, object], key: str) -> int:
    value = summary[key]
    if not isinstance(value, int):
        raise TypeError(f"summary field {key} is not an integer")
    return value


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    start = _timestamp(args.start)
    until = _timestamp(args.until)
    if start is None or until is None or start >= until:
        print(
            "--from and --until must be timezone-aware ISO timestamps, with from < until",
            file=sys.stderr,
        )
        return 2

    target_list, memberships, input_rows, target_errors = _read_targets(args.targets)
    duplicate_target_rows = input_rows - len(target_list)
    events, invalid_rows, duplicate_rows, log_errors = _read_events(
        args.log, set(target_list), start, until
    )
    compression_events, compression_invalid_rows, compression_duplicate_rows, compression_errors = (
        _read_compression_events(args.compression_log, set(target_list), start, until)
    )
    input_errors = [*target_errors, *log_errors]
    summary = summarize(
        target_list,
        memberships,
        events,
        invalid_rows=invalid_rows,
        duplicate_rows=duplicate_rows,
        input_errors=input_errors,
        duplicate_target_rows=duplicate_target_rows,
        input_target_rows=input_rows,
        compression_events=compression_events,
        compression_invalid_rows=compression_invalid_rows,
        compression_duplicate_rows=compression_duplicate_rows,
        compression_input_errors=compression_errors,
        compression_log_provided=args.compression_log is not None,
    )
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    else:
        print(f"狀態: {summary['status']}")
        print(
            f"目標數: {summary['unique_target_count']} 唯一; "
            f"{summary['duplicate_target_rows']} 重複列"
        )
        print(f"觀察動作數: {summary['observed_action_count']}")
        print(f"壓縮事件數 {summary['compression_event_count']}")
        print(f"歷史壓縮成功目標 {summary['compression_verified_success_target_count']}")
        print(f"成功後再跳過目標 {summary['compression_success_targets_with_later_skip_count']}")
        print(
            "壓縮歷史私有大小並非實際回收量: "
            f"{summary['compression_success_private_size_bytes_known_sum']} B"
        )
        print(f"壓縮與移至垃圾桶路徑重疊 {summary['cross_phase_path_overlap_count']}")
        print(f"檔案身分連結 UNKNOWN {summary['cross_phase_identity_unknown_count']}")
        print(f"結果分類: {summary['disposition_counts']}")
        print(
            "邏輯量已知分母: "
            f"{summary['logical_size_known_target_count']}/{summary['unique_target_count']}; "
            f"加總 {_format_bytes(_int_field(summary, 'logical_size_bytes_known_sum'))}"
        )
        print(f"邏輯量未知目標: {summary['logical_size_unknown_target_count']}")
        print(
            "APFS 私有量已知分母: "
            f"{summary['private_size_known_target_count']}/{summary['unique_target_count']}; "
            f"加總 {_format_bytes(_int_field(summary, 'private_size_bytes_known_sum'))}"
        )
        print(f"APFS 私有量未知目標: {summary['private_size_unknown_target_count']}")
        print("實際回收: UNKNOWN (需獨立的 df 證據)")
        print(
            "歷史成功: "
            f"{summary['historical_success_event_count']} 次動作 / "
            f"{summary['historical_success_target_count']} 個目標; "
            f"後續事件 {summary['success_follow_up_event_count']} 次 / "
            f"{summary['success_follow_up_target_count']} 個目標"
        )
        print(
            "無歧義成功目標: "
            f"{summary['unambiguous_success_target_count']} "
            f"{summary['unambiguous_success_disposition_counts']}"
        )
        print(
            "成功動作邏輯量已知分母: "
            f"{summary['successful_logical_size_known_target_count']}/"
            f"{summary['unambiguous_success_target_count']}; "
            f"加總 {_format_bytes(_int_field(summary, 'successful_logical_size_bytes_known_sum'))}"
        )
        print(f"成功動作邏輯量未知目標: {summary['successful_logical_size_unknown_target_count']}")
        print(
            "成功動作 APFS 私有量已知分母: "
            f"{summary['successful_private_size_known_target_count']}/"
            f"{summary['unambiguous_success_target_count']}; "
            f"加總 {_format_bytes(_int_field(summary, 'successful_private_size_bytes_known_sum'))}"
        )
        print(
            "成功動作 APFS 私有量未知目標: "
            f"{summary['successful_private_size_unknown_target_count']}"
        )
        print(
            "記錄品質: "
            f"無效列 {summary['invalid_log_rows']}; "
            f"重複日誌列 {summary['duplicate_log_rows']}; "
            f"輸入錯誤 {len(input_errors)}"
        )
    if summary["status"] == "COMPLETE":
        return 0
    if (
        invalid_rows
        or duplicate_rows
        or input_errors
        or compression_invalid_rows
        or compression_duplicate_rows
        or compression_errors
    ):
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
