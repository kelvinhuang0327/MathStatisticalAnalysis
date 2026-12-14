#!/usr/bin/env python3
"""Estimate historical private-size minus gzip-size from metadata only.

The path values in the CSV and JSONL are identifiers. They are never opened,
resolved, normalized, or otherwise accessed by this program.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import TextIO, cast

CSV_FIELDS = (
    "ordinal",
    "path",
    "status",
    "exclusion_reasons",
    "logical_bytes",
    "private_bytes",
)
SUCCESS_RESULTS = {"SUCCESS", "SUCCEEDED", "GZIPPED", "COMPRESSED"}
FAILED_RESULT = "FAILED"
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass
class SummaryEntry:
    status: str
    exclusion_reasons: set[str]
    logical_bytes: int | None
    private_bytes: int | None
    invalid_logical_bytes: bool = False
    invalid_private_bytes: bool = False
    conflicting_rows: bool = False

    def signature(self) -> tuple[object, ...]:
        return (
            self.status,
            tuple(sorted(self.exclusion_reasons)),
            self.logical_bytes,
            self.private_bytes,
            self.invalid_logical_bytes,
            self.invalid_private_bytes,
        )


@dataclass
class LogEntry:
    row_count: int = 0
    failed_rows: int = 0
    success_rows: int = 0
    unknown_result_rows: int = 0
    valid_measurement: bool = False
    invalid: bool = False
    conflict: bool = False
    original_size_bytes: int | None = None
    original_sha256: str | None = None
    successful_signature: tuple[int, str, int, str] | None = None
    duplicate_success_rows: int = 0


@dataclass
class CsvRead:
    entries: dict[str, SummaryEntry] = field(
        default_factory=lambda: dict[str, SummaryEntry]()
    )
    row_count: int = 0
    duplicate_rows: int = 0
    invalid_rows: int = 0
    row_status_counts: Counter[str] = field(default_factory=lambda: Counter[str]())
    unique_status_counts: Counter[str] = field(default_factory=lambda: Counter[str]())


@dataclass
class LogRead:
    entries: dict[str, LogEntry] = field(default_factory=lambda: dict[str, LogEntry]())
    row_count: int = 0
    matching_row_count: int = 0
    failed_row_count: int = 0
    success_row_count: int = 0
    unknown_result_row_count: int = 0
    duplicate_success_row_count: int = 0
    malformed_row_count: int = 0
    blank_row_count: int = 0


def _parse_bytes(value: str | None) -> tuple[int | None, bool]:
    if value is None or not value.strip() or value.strip().upper() in {"UNKNOWN", "NULL", "NA"}:
        return None, False
    text = value.strip()
    if not text.isascii() or not text.isdecimal():
        return None, True
    return int(text), False


def _parse_json_bytes(value: object) -> int | None:
    if type(value) is not int or value < 0:
        return None
    return value


def _parse_sha256(value: object) -> str | None:
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        return None
    return value.lower()


def _split_reasons(value: str | None) -> set[str]:
    if value is None or not value.strip():
        return set()
    raw = value.strip()
    try:
        decoded: object = json.loads(raw)
    except json.JSONDecodeError:
        decoded = raw
    if isinstance(decoded, list):
        items = cast(list[object], decoded)
        return {item.strip() for item in items if isinstance(item, str) and item.strip()}
    if isinstance(decoded, str):
        pieces = re.split(r"[;|]", decoded)
        return {piece.strip() for piece in pieces if piece.strip()}
    return {raw}


def _read_summary(stream: TextIO) -> CsvRead:
    result = CsvRead()
    reader = csv.DictReader(stream)
    if reader.fieldnames is None or not set(CSV_FIELDS).issubset(reader.fieldnames):
        raise ValueError("summary CSV is missing required columns")

    for row in reader:
        result.row_count += 1
        status_value = row.get("status")
        status = status_value.strip() if status_value else "UNKNOWN"
        if not status:
            status = "UNKNOWN"
        result.row_status_counts[status] += 1

        path = row.get("path")
        if not isinstance(path, str) or not path:
            result.invalid_rows += 1
            continue

        logical_bytes, invalid_logical = _parse_bytes(row.get("logical_bytes"))
        private_bytes, invalid_private = _parse_bytes(row.get("private_bytes"))
        reasons = _split_reasons(row.get("exclusion_reasons"))
        candidate = SummaryEntry(
            status=status,
            exclusion_reasons=reasons,
            logical_bytes=logical_bytes,
            private_bytes=private_bytes,
            invalid_logical_bytes=invalid_logical,
            invalid_private_bytes=invalid_private,
        )

        previous = result.entries.get(path)
        if previous is None:
            result.entries[path] = candidate
            result.unique_status_counts[status] += 1
            continue

        result.duplicate_rows += 1
        if previous.signature() != candidate.signature():
            previous.conflicting_rows = True
            previous.exclusion_reasons.update(candidate.exclusion_reasons)

    return result


def _has_required_log_fields(record: dict[str, object]) -> bool:
    return all(
        field_name in record
        for field_name in (
            "path",
            "original_size_bytes",
            "original_sha256",
            "gz_size_bytes",
            "gz_sha256",
            "result",
            "timestamp",
        )
    )


def _read_log(stream: TextIO, requested_paths: set[str]) -> LogRead:
    result = LogRead()
    for line in stream:
        if not line.strip():
            result.blank_row_count += 1
            continue

        result.row_count += 1
        try:
            decoded: object = json.loads(line)
        except json.JSONDecodeError:
            result.malformed_row_count += 1
            continue
        if not isinstance(decoded, dict):
            result.malformed_row_count += 1
            continue
        record = cast(dict[str, object], decoded)

        path_value = record.get("path")
        if not isinstance(path_value, str):
            result.malformed_row_count += 1
            continue
        if path_value not in requested_paths:
            continue

        result.matching_row_count += 1
        state = result.entries.setdefault(path_value, LogEntry())
        state.row_count += 1
        if not _has_required_log_fields(record):
            state.invalid = True

        original_size = _parse_json_bytes(record.get("original_size_bytes"))
        original_sha = _parse_sha256(record.get("original_sha256"))
        timestamp = record.get("timestamp")
        original_valid = original_size is not None and original_sha is not None
        if not isinstance(timestamp, str) or not timestamp.strip():
            state.invalid = True

        if original_size is None or original_sha is None:
            state.invalid = True
        else:
            if state.original_size_bytes is None:
                state.original_size_bytes = original_size
                state.original_sha256 = original_sha
            elif (
                state.original_size_bytes != original_size
                or state.original_sha256 != original_sha
            ):
                state.conflict = True

        result_value = record.get("result")
        result_name = result_value.strip().upper() if isinstance(result_value, str) else ""
        if result_name == FAILED_RESULT:
            state.failed_rows += 1
            result.failed_row_count += 1
            # Failed attempts count as one historical measurement per path,
            # but never provide an estimated gzip size.
            state.valid_measurement = state.valid_measurement or original_valid
            gz_size_value = record.get("gz_size_bytes")
            gz_sha_value = record.get("gz_sha256")
            if gz_size_value is not None and _parse_json_bytes(gz_size_value) is None:
                state.invalid = True
            if gz_sha_value is not None and _parse_sha256(gz_sha_value) is None:
                state.invalid = True
            continue

        if result_name not in SUCCESS_RESULTS:
            state.unknown_result_rows += 1
            state.invalid = True
            result.unknown_result_row_count += 1
            continue

        state.success_rows += 1
        result.success_row_count += 1
        gz_size = _parse_json_bytes(record.get("gz_size_bytes"))
        gz_sha = _parse_sha256(record.get("gz_sha256"))
        if (
            original_size is None
            or original_sha is None
            or gz_size is None
            or gz_sha is None
        ):
            state.invalid = True
            continue

        state.valid_measurement = True
        signature = (original_size, original_sha, gz_size, gz_sha)
        if state.successful_signature is None:
            state.successful_signature = signature
        elif state.successful_signature == signature:
            state.duplicate_success_rows += 1
            result.duplicate_success_row_count += 1
        else:
            state.conflict = True

    return result


def _estimate(csv_data: CsvRead, log_data: LogRead) -> dict[str, object]:
    reason_counts: Counter[str] = Counter()
    estimated_paths = 0
    private_bytes_total = 0
    gzip_bytes_total = 0
    net_bytes_total = 0
    measured_paths = 0
    successful_paths = 0
    failed_only_paths = 0

    log_incomplete = log_data.malformed_row_count > 0
    for path, summary in csv_data.entries.items():
        state = log_data.entries.get(path)
        if state is not None and state.valid_measurement:
            measured_paths += 1
        if state is not None and state.success_rows:
            successful_paths += 1
        if state is not None and state.failed_rows and not state.success_rows:
            failed_only_paths += 1

        unknown_reasons: set[str] = set()
        if summary.conflicting_rows:
            unknown_reasons.add("conflicting_summary_rows")
        if summary.invalid_logical_bytes:
            unknown_reasons.add("invalid_logical_bytes")
        elif summary.logical_bytes is None:
            unknown_reasons.add("unknown_logical_bytes")
        if summary.invalid_private_bytes:
            unknown_reasons.add("invalid_private_bytes")
        elif summary.private_bytes is None:
            unknown_reasons.add("unknown_private_bytes")
        if log_incomplete:
            unknown_reasons.add("incomplete_jsonl_log")
        if state is None or state.row_count == 0:
            unknown_reasons.add("missing_history_record")
        else:
            if state.invalid:
                unknown_reasons.add("invalid_history_record")
            if state.conflict:
                unknown_reasons.add("conflicting_history_records")
            if state.success_rows == 0:
                unknown_reasons.add("no_successful_history_record")
            if (
                summary.logical_bytes is not None
                and state.original_size_bytes is not None
                and summary.logical_bytes != state.original_size_bytes
            ):
                unknown_reasons.add("original_size_mismatch")

        for reason in unknown_reasons:
            reason_counts[reason] += 1

        if unknown_reasons or state is None or state.successful_signature is None:
            continue
        if state.invalid or state.conflict:
            continue
        gzip_size = state.successful_signature[2]
        assert summary.private_bytes is not None
        estimated_paths += 1
        private_bytes_total += summary.private_bytes
        gzip_bytes_total += gzip_size
        net_bytes_total += summary.private_bytes - gzip_size

    return {
        "historical_measurement_paths": measured_paths,
        "successful_history_paths": successful_paths,
        "failed_only_history_paths": failed_only_paths,
        "estimated_paths": estimated_paths,
        "unknown_paths": len(csv_data.entries) - estimated_paths,
        "private_bytes_for_estimated_paths": private_bytes_total,
        "historical_gzip_bytes_for_estimated_paths": gzip_bytes_total,
        "estimated_net_bytes": net_bytes_total,
        "unknown_reason_counts": dict(sorted(reason_counts.items())),
    }


def _build_output(csv_data: CsvRead, log_data: LogRead) -> dict[str, object]:
    exclusion_counts: Counter[str] = Counter()
    for entry in csv_data.entries.values():
        exclusion_counts.update(entry.exclusion_reasons)

    return {
        "schema_version": 1,
        "csv": {
            "rows": csv_data.row_count,
            "unique_paths": len(csv_data.entries),
            "duplicate_rows_not_double_counted": csv_data.duplicate_rows,
            "invalid_rows": csv_data.invalid_rows,
            "status_row_counts": dict(sorted(csv_data.row_status_counts.items())),
            "unique_path_status_counts": dict(sorted(csv_data.unique_status_counts.items())),
        },
        "history": {
            "jsonl_rows": log_data.row_count,
            "matching_rows": log_data.matching_row_count,
            "failed_rows": log_data.failed_row_count,
            "successful_rows": log_data.success_row_count,
            "unknown_result_rows": log_data.unknown_result_row_count,
            "duplicate_success_rows_not_double_counted": log_data.duplicate_success_row_count,
            "malformed_rows": log_data.malformed_row_count,
            "blank_rows": log_data.blank_row_count,
        },
        "estimate": _estimate(csv_data, log_data),
        "exclusion_reason_counts": dict(sorted(exclusion_counts.items())),
        "limits": {
            "historical_estimate_only": True,
            "current_contents_verified": False,
            "disk_space_reclaimed_verified": False,
            "actionable_path_list_emitted": False,
        },
    }


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Estimate historical private-size minus gzip-size from CSV/JSONL metadata. "
            "Path values are identifiers only and are never accessed."
        )
    )
    parser.add_argument("--summary", required=True, help="metadata summary CSV")
    parser.add_argument("--log", required=True, help="historical metadata JSONL")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _argument_parser().parse_args(argv)
    try:
        with open(args.summary, encoding="utf-8-sig", newline="") as csv_stream:
            csv_data = _read_summary(csv_stream)
        with open(args.log, encoding="utf-8", newline="") as log_stream:
            log_data = _read_log(log_stream, set(csv_data.entries))
    except (OSError, UnicodeError, csv.Error, ValueError):
        print("error: invalid or unreadable metadata input", file=sys.stderr)
        return 2

    print(json.dumps(_build_output(csv_data, log_data), sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
