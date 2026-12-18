#!/usr/bin/env python3
"""Reconcile a package manifest with an explicit, offline observation file."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

HASH_RE = re.compile(r"[0-9a-f]{64}\Z")
MAX_INPUT_BYTES = 100 * 1024 * 1024
MAX_PACKAGES = 1_000_000
MAX_COUNT = (1 << 63) - 1
EXPECTED_COLUMNS = {
    "package_number",
    "archive_name_sha256",
    "member_set_sha256",
    "member_count",
    "historical_archive_bytes",
    "historical_archive_content_sha256",
    "historical_archive_name_sha256",
}
OBSERVATION_KEYS = {
    "schema_version",
    "expected_csv_sha256",
    "destination_sha256",
    "observed_at",
    "batch_sha256",
    "scope",
    "source",
    "objects",
}
SCOPE_KEYS = {
    "kind",
    "complete",
    "destination_sha256",
    "expected_csv_sha256",
}
SOURCE_KEYS = {"kind", "evidence_sha256", "independent_of_uploader"}
OBJECT_KEYS = {
    "package_number",
    "archive_name_sha256",
    "batch_sha256",
    "physical_object_sha256",
    "presence",
    "size_bytes",
    "stream_sha256",
    "member_count",
    "member_set_sha256",
    "evidence_sources",
    "member_witnesses",
}
MEMBER_WITNESS_KEYS = {"member_name_sha256", "size_bytes", "content_sha256"}
KNOWN_EVIDENCE_SOURCES = {
    "independent_inventory",
    "independent_stream_readback",
    "independent_member_manifest",
}


class InputError(ValueError):
    """An input is malformed, unstable, or outside the declared schema."""


@dataclass(frozen=True)
class Snapshot:
    data: bytes
    digest: str
    signature: tuple[int, int, int, int, int, int]


@dataclass(frozen=True)
class ExpectedPackage:
    package_number: int
    archive_name_sha256: str
    member_set_sha256: str
    member_count: int
    historical_archive_bytes: int | None
    historical_archive_content_sha256: str | None
    historical_archive_name_sha256: str | None

    @property
    def has_history_baseline(self) -> bool:
        return (
            self.historical_archive_bytes is not None
            and self.historical_archive_content_sha256 is not None
        )


@dataclass(frozen=True)
class MemberWitness:
    member_name_sha256: str
    size_bytes: int
    content_sha256: str


@dataclass(frozen=True)
class Observation:
    package_number: int
    archive_name_sha256: str
    batch_sha256: str
    physical_object_sha256: str | None
    presence: str
    size_bytes: int | None
    stream_sha256: str | None
    member_count: int | None
    member_set_sha256: str | None
    evidence_sources: tuple[str, ...]
    member_witnesses: tuple[MemberWitness, ...] | None
    contradictory_shape: bool


def _stat_signature(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
        stat.S_IFMT(value.st_mode),
    )


def _open_parent_nofollow(path: Path) -> tuple[int, str]:
    if not path.is_absolute() or any(part in {".", ".."} for part in path.parts):
        raise InputError("paths must be absolute and normalized")
    if len(path.parts) < 2 or path.name in {"", ".", ".."}:
        raise InputError("path must name a file")
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow or not getattr(os, "O_DIRECTORY", 0):
        raise InputError("platform lacks no-follow directory support")
    fd = os.open("/", directory_flags)
    try:
        for part in path.parts[1:-1]:
            next_fd = os.open(
                part,
                directory_flags | nofollow,
                dir_fd=fd,
            )
            os.close(fd)
            fd = next_fd
        return fd, path.name
    except BaseException:
        os.close(fd)
        raise


def _read_regular_file(path: Path) -> Snapshot:
    parent_fd, leaf = _open_parent_nofollow(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(leaf, os.O_RDONLY | nofollow, dir_fd=parent_fd)
    except BaseException:
        os.close(parent_fd)
        raise
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise InputError("input must be a regular file")
        if before.st_size > MAX_INPUT_BYTES:
            raise InputError("input exceeds the size limit")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_INPUT_BYTES:
                raise InputError("input exceeds the size limit")
            chunks.append(chunk)
        after = os.fstat(fd)
        if _stat_signature(before) != _stat_signature(after):
            raise InputError("input changed while being read")
        data = b"".join(chunks)
        if len(data) != after.st_size:
            raise InputError("input length changed while being read")
        return Snapshot(
            data=data,
            digest=hashlib.sha256(data).hexdigest(),
            signature=_stat_signature(after),
        )
    finally:
        os.close(fd)
        os.close(parent_fd)


def _reconfirm(path: Path, original: Snapshot) -> None:
    current = _read_regular_file(path)
    if current.digest != original.digest or current.signature != original.signature:
        raise InputError("input changed before output creation")


def _require_hash(value: Any, field: str, allow_none: bool = False) -> str | None:
    if allow_none and value is None:
        return None
    if type(value) is not str or HASH_RE.fullmatch(value) is None:
        raise InputError(f"{field} must be a lowercase SHA-256 hex string")
    return value


def _parse_csv_integer(value: str, field: str, minimum: int = 0) -> int:
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)", value):
        raise InputError(f"invalid integer in CSV field {field}")
    parsed = int(value)
    if parsed < minimum or parsed > MAX_COUNT:
        raise InputError(f"CSV integer out of range in field {field}")
    return parsed


def parse_expected(
    data: bytes, expected_count: int, expected_members: int
) -> list[ExpectedPackage]:
    try:
        text = data.decode("utf-8-sig")
        table = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error) as exc:
        raise InputError("expected CSV is not valid UTF-8 CSV") from exc
    if not table or not table[0]:
        raise InputError("expected CSV has no header")
    header = table[0]
    if len(header) != len(set(header)):
        raise InputError("expected CSV contains duplicate header names")
    if not EXPECTED_COLUMNS.issubset(header):
        raise InputError("expected CSV is missing required columns")
    index = {name: header.index(name) for name in EXPECTED_COLUMNS}
    packages: list[ExpectedPackage] = []
    numbers: set[int] = set()
    names: set[str] = set()
    for row_number, row in enumerate(table[1:], start=2):
        if len(row) != len(header):
            raise InputError(f"expected CSV row {row_number} has the wrong field count")
        package_number = _parse_csv_integer(row[index["package_number"]], "package_number", 1)
        if package_number > 2_147_483_647:
            raise InputError("package_number is out of range")
        archive_name = _require_hash(row[index["archive_name_sha256"]], "archive_name_sha256")
        member_hash = _require_hash(row[index["member_set_sha256"]], "member_set_sha256")
        member_count = _parse_csv_integer(row[index["member_count"]], "member_count")
        size_text = row[index["historical_archive_bytes"]]
        history_size = (
            None if size_text == "" else _parse_csv_integer(size_text, "historical_archive_bytes")
        )
        history_hash_text = row[index["historical_archive_content_sha256"]]
        history_hash = (
            None
            if history_hash_text == ""
            else _require_hash(history_hash_text, "historical_archive_content_sha256")
        )
        old_name_text = row[index["historical_archive_name_sha256"]]
        old_name = (
            None
            if old_name_text == ""
            else _require_hash(old_name_text, "historical_archive_name_sha256")
        )
        assert isinstance(archive_name, str)
        assert isinstance(member_hash, str)
        if package_number in numbers:
            raise InputError("expected CSV has duplicate package_number identities")
        if archive_name in names:
            raise InputError("expected CSV has duplicate archive-name identities")
        numbers.add(package_number)
        names.add(archive_name)
        packages.append(
            ExpectedPackage(
                package_number=package_number,
                archive_name_sha256=archive_name,
                member_set_sha256=member_hash,
                member_count=member_count,
                historical_archive_bytes=history_size,
                historical_archive_content_sha256=history_hash,
                historical_archive_name_sha256=old_name,
            )
        )
    if len(packages) != expected_count:
        raise InputError("expected CSV package count does not match the supplied count")
    if sum(package.member_count for package in packages) != expected_members:
        raise InputError("expected CSV member total does not match the supplied total")
    if not packages:
        raise InputError("expected CSV must contain at least one package")
    return sorted(packages, key=lambda package: package.package_number)


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InputError("observation JSON contains a duplicate key")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise InputError("observation JSON contains a non-standard numeric constant")


def _exact_keys(value: Any, required: set[str], field: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise InputError(f"{field} has missing or unexpected fields")
    typed_value = cast(dict[str, Any], value)
    if set(typed_value) != required:
        raise InputError(f"{field} has missing or unexpected fields")
    return typed_value


def _nonnegative_json_int(value: Any, field: str) -> int:
    if type(value) is not int or value < 0 or value > MAX_COUNT:
        raise InputError(f"{field} must be a nonnegative integer")
    return value


def _parse_observation(data: bytes) -> dict[str, Any]:
    try:
        decoded = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_pairs,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InputError("observation JSON is invalid") from exc
    return _exact_keys(decoded, OBSERVATION_KEYS, "observation")


def parse_observations(data: bytes) -> tuple[dict[str, Any], list[Observation]]:
    raw = _parse_observation(data)
    if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
        raise InputError("unsupported observation schema_version")
    _require_hash(raw["expected_csv_sha256"], "expected_csv_sha256")
    _require_hash(raw["destination_sha256"], "destination_sha256")
    _require_hash(raw["batch_sha256"], "batch_sha256")
    observed_at = raw["observed_at"]
    if type(observed_at) is not str:
        raise InputError("observed_at must be an ISO-8601 timestamp")
    try:
        parsed_time = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InputError("observed_at must be an ISO-8601 timestamp") from exc
    if parsed_time.tzinfo is None or parsed_time.utcoffset() is None:
        raise InputError("observed_at must include a timezone")

    scope = _exact_keys(raw["scope"], SCOPE_KEYS, "scope")
    if type(scope["kind"]) is not str or type(scope["complete"]) is not bool:
        raise InputError("scope fields have incorrect types")
    _require_hash(scope["destination_sha256"], "scope.destination_sha256")
    _require_hash(scope["expected_csv_sha256"], "scope.expected_csv_sha256")
    source = _exact_keys(raw["source"], SOURCE_KEYS, "source")
    if type(source["kind"]) is not str or type(source["independent_of_uploader"]) is not bool:
        raise InputError("source fields have incorrect types")
    if source["evidence_sha256"] is not None:
        _require_hash(source["evidence_sha256"], "source.evidence_sha256")

    objects_raw = raw["objects"]
    if type(objects_raw) is not list:
        raise InputError("objects must be an array")
    object_items = cast(list[Any], objects_raw)
    observations: list[Observation] = []
    for index, item in enumerate(object_items):
        obj = _exact_keys(item, OBJECT_KEYS, f"objects[{index}]")
        package_number = _nonnegative_json_int(obj["package_number"], "package_number")
        if package_number == 0 or package_number > 2_147_483_647:
            raise InputError("package_number is out of range")
        archive_name = _require_hash(obj["archive_name_sha256"], "archive_name_sha256")
        batch = _require_hash(obj["batch_sha256"], "object.batch_sha256")
        physical_id = _require_hash(
            obj["physical_object_sha256"], "physical_object_sha256", allow_none=True
        )
        presence = obj["presence"]
        if type(presence) is not str or presence not in {"PRESENT", "ABSENT"}:
            raise InputError("presence must be PRESENT or ABSENT")
        size = (
            None
            if obj["size_bytes"] is None
            else _nonnegative_json_int(obj["size_bytes"], "size_bytes")
        )
        stream_hash = _require_hash(obj["stream_sha256"], "stream_sha256", allow_none=True)
        member_count = (
            None
            if obj["member_count"] is None
            else _nonnegative_json_int(obj["member_count"], "member_count")
        )
        member_hash = _require_hash(obj["member_set_sha256"], "member_set_sha256", allow_none=True)
        sources = obj["evidence_sources"]
        if type(sources) is not list:
            raise InputError("evidence_sources must be an array of strings")
        source_values = cast(list[Any], sources)
        if any(type(value) is not str for value in source_values):
            raise InputError("evidence_sources must be an array of strings")
        source_items = cast(list[str], source_values)
        if len(source_items) != len(set(source_items)):
            raise InputError("evidence_sources contains duplicate entries")
        witness_value = obj["member_witnesses"]
        if witness_value is not None and type(witness_value) is not list:
            raise InputError("member_witnesses must be an array or null")
        witnesses: list[MemberWitness] | None = None
        if witness_value is not None:
            witnesses = []
            witness_items = cast(list[Any], witness_value)
            for witness_index, raw_witness in enumerate(witness_items):
                witness = _exact_keys(
                    raw_witness,
                    MEMBER_WITNESS_KEYS,
                    f"objects[{index}].member_witnesses[{witness_index}]",
                )
                name_hash = _require_hash(witness["member_name_sha256"], "member_name_sha256")
                content_hash = _require_hash(witness["content_sha256"], "content_sha256")
                witness_size = _nonnegative_json_int(witness["size_bytes"], "member.size_bytes")
                assert isinstance(name_hash, str)
                assert isinstance(content_hash, str)
                witnesses.append(MemberWitness(name_hash, witness_size, content_hash))
        assert isinstance(archive_name, str)
        assert isinstance(batch, str)
        contradictory_shape = (
            (
                presence == "ABSENT"
                and any(
                    value is not None
                    for value in (physical_id, size, stream_hash, member_count, member_hash)
                )
            )
            or (presence == "PRESENT" and physical_id is None)
            or (presence == "PRESENT" and size is None)
        )
        observations.append(
            Observation(
                package_number=package_number,
                archive_name_sha256=archive_name,
                batch_sha256=batch,
                physical_object_sha256=physical_id,
                presence=presence,
                size_bytes=size,
                stream_sha256=stream_hash,
                member_count=member_count,
                member_set_sha256=member_hash,
                evidence_sources=tuple(source_items),
                member_witnesses=None if witnesses is None else tuple(witnesses),
                contradictory_shape=contradictory_shape,
            )
        )
    return raw, observations


def _json_roundtrip(value: Any) -> Any:
    return json.loads(json.dumps(value, sort_keys=True, ensure_ascii=False))


def _timestamp_valid(value: Any) -> bool:
    if type(value) is not str:
        return False
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return stamp.tzinfo is not None and stamp.utcoffset() is not None


def _source_summary(observation: Observation | None) -> dict[str, str]:
    if observation is None:
        return {
            "inventory": "NOT_PROVIDED",
            "stream": "NOT_PROVIDED",
            "member_manifest": "NOT_PROVIDED",
        }
    values = set(observation.evidence_sources)
    return {
        "inventory": "SUPPORTED" if "independent_inventory" in values else "NOT_SUPPORTED",
        "stream": "SUPPORTED"
        if "independent_stream_readback" in values and observation.stream_sha256 is not None
        else "NOT_SUPPORTED",
        "member_manifest": "SUPPORTED"
        if "independent_member_manifest" in values
        and observation.member_set_sha256 is not None
        and observation.member_count is not None
        else "NOT_SUPPORTED",
    }


def _member_witness_conflict(observation: Observation) -> bool:
    if observation.member_witnesses is None:
        return False
    by_name: dict[str, tuple[int, str]] = {}
    for witness in observation.member_witnesses:
        identity = (witness.size_bytes, witness.content_sha256)
        if witness.member_name_sha256 in by_name:
            return True
        by_name[witness.member_name_sha256] = identity
    return (
        observation.member_count is not None
        and len(observation.member_witnesses) != observation.member_count
    )


def build_report(
    expected: list[ExpectedPackage],
    expected_sha256: str,
    observed_raw: dict[str, Any] | None,
    observations: list[Observation] | None,
    expected_destination_sha256: str | None,
    expected_batch_sha256: str | None,
    expected_source_evidence_sha256: str | None,
    observation_sha256: str | None,
) -> dict[str, Any]:
    total_members = sum(package.member_count for package in expected)
    history_count = sum(package.has_history_baseline for package in expected)
    pending_history = len(expected) - history_count
    expected_by_number = {package.package_number: package for package in expected}
    by_number: dict[int, list[Observation]] = {}
    physical_records: dict[str, list[Observation]] = {}
    for item in observations or []:
        by_number.setdefault(item.package_number, []).append(item)
        if item.physical_object_sha256 is not None:
            physical_records.setdefault(item.physical_object_sha256, []).append(item)
    expected_numbers = set(expected_by_number)
    unrecognized_records = sum(
        1 for item in observations or [] if item.package_number not in expected_numbers
    )
    structural_conflict_numbers: set[int] = set()
    enumeration_conflict_reasons: set[str] = set()
    for package_number, rows in by_number.items():
        if len(rows) > 1:
            structural_conflict_numbers.add(package_number)
            enumeration_conflict_reasons.add("DUPLICATE_PACKAGE_NUMBER")
    for item in observations or []:
        package = expected_by_number.get(item.package_number)
        if package is None:
            enumeration_conflict_reasons.add("UNRECOGNIZED_PACKAGE_RECORD")
        elif item.archive_name_sha256 != package.archive_name_sha256:
            structural_conflict_numbers.add(item.package_number)
            enumeration_conflict_reasons.add("ARCHIVE_NAME_MISMATCH")
        if observed_raw is not None and item.batch_sha256 != observed_raw["batch_sha256"]:
            if package is not None:
                structural_conflict_numbers.add(item.package_number)
            enumeration_conflict_reasons.add("CROSS_BATCH_RECORD")
        if item.contradictory_shape or (
            item.presence == "ABSENT"
            and any(
                value is not None
                for value in (
                    item.physical_object_sha256,
                    item.size_bytes,
                    item.stream_sha256,
                    item.member_count,
                    item.member_set_sha256,
                )
            )
        ):
            if package is not None:
                structural_conflict_numbers.add(item.package_number)
            enumeration_conflict_reasons.add("CONTRADICTORY_RECORD_SHAPE")
        if _member_witness_conflict(item):
            if package is not None:
                structural_conflict_numbers.add(item.package_number)
            enumeration_conflict_reasons.add("MEMBER_WITNESS_CONFLICT")
    for records in physical_records.values():
        package_numbers = {item.package_number for item in records}
        if len(package_numbers) > 1:
            enumeration_conflict_reasons.add("SHARED_PHYSICAL_OBJECT")
            structural_conflict_numbers.update(package_numbers & expected_numbers)
        elif len(records) > 1:
            enumeration_conflict_reasons.add("REPEATED_PHYSICAL_OBJECT")
            structural_conflict_numbers.update(package_numbers & expected_numbers)

    global_trusted = False
    trust_reasons: set[str] = set()
    observed_at: str | None = None
    destination_binding = "NOT_PROVIDED"
    expected_csv_binding = "NOT_PROVIDED"
    batch_binding = "NOT_PROVIDED"
    batch_rows_internal_consistency = "NOT_PROVIDED"
    enumeration_status = "NOT_PROVIDED"
    source_status = "NOT_PROVIDED"
    source_evidence_binding = "NOT_PROVIDED"
    if observed_raw is not None:
        scope = observed_raw["scope"]
        source = observed_raw["source"]
        observed_at = observed_raw["observed_at"]
        destination_binding = "NOT_PROVIDED"
        if expected_destination_sha256 is not None:
            destination_binding = (
                "MATCHED_TO_EXPECTED"
                if observed_raw["destination_sha256"] == expected_destination_sha256
                and scope["destination_sha256"] == expected_destination_sha256
                else "MISMATCH"
            )
        expected_csv_binding = (
            "MATCH"
            if observed_raw["expected_csv_sha256"] == expected_sha256
            and scope["expected_csv_sha256"] == expected_sha256
            else "MISMATCH"
        )
        batch_rows_internal_consistency = (
            "MATCH"
            if all(item.batch_sha256 == observed_raw["batch_sha256"] for item in observations or [])
            else "MISMATCH"
        )
        if expected_batch_sha256 is not None:
            batch_binding = (
                "MATCHED_TO_EXPECTED"
                if observed_raw["batch_sha256"] == expected_batch_sha256
                and batch_rows_internal_consistency == "MATCH"
                else "MISMATCH"
            )
        enumeration_status = "COMPLETE" if scope["complete"] else "INCOMPLETE"
        source_known = (
            source["kind"] == "independent_readonly_observation"
            and source["independent_of_uploader"] is True
            and source["evidence_sha256"] is not None
        )
        source_status = "STRUCTURALLY_BOUND" if source_known else "UNKNOWN_OR_UNBOUND"
        if expected_source_evidence_sha256 is not None:
            source_evidence_binding = (
                "MATCHED_TO_EXPECTED"
                if source["evidence_sha256"] == expected_source_evidence_sha256
                else "MISMATCH"
            )
        global_trusted = (
            expected_csv_binding == "MATCH"
            and destination_binding == "MATCHED_TO_EXPECTED"
            and batch_binding == "MATCHED_TO_EXPECTED"
            and batch_rows_internal_consistency == "MATCH"
            and scope["kind"] == "single_destination_expected_package_inventory"
            and scope["complete"] is True
            and source_known
            and source_evidence_binding == "MATCHED_TO_EXPECTED"
            and _timestamp_valid(observed_at)
            and unrecognized_records == 0
            and not enumeration_conflict_reasons
        )
        if expected_csv_binding != "MATCH":
            trust_reasons.add("EXPECTED_CSV_BINDING_MISMATCH")
        if destination_binding != "MATCHED_TO_EXPECTED":
            trust_reasons.add("DESTINATION_BINDING_UNAVAILABLE_OR_MISMATCHED")
        if batch_binding != "MATCHED_TO_EXPECTED":
            trust_reasons.add("EXPECTED_BATCH_BINDING_UNAVAILABLE_OR_MISMATCHED")
        if batch_rows_internal_consistency != "MATCH":
            trust_reasons.add("BATCH_ROWS_INCONSISTENT")
        if scope["kind"] != "single_destination_expected_package_inventory":
            trust_reasons.add("UNSUPPORTED_ENUMERATION_SCOPE")
        if scope["complete"] is not True:
            trust_reasons.add("SCOPE_DECLARED_INCOMPLETE")
        if not source_known:
            trust_reasons.add("SOURCE_NOT_STRUCTURALLY_BOUND")
        if source_evidence_binding != "MATCHED_TO_EXPECTED":
            trust_reasons.add("SOURCE_EVIDENCE_BINDING_UNAVAILABLE_OR_MISMATCHED")
        if not _timestamp_valid(observed_at):
            trust_reasons.add("OBSERVATION_TIMESTAMP_INVALID")
        if enumeration_conflict_reasons:
            trust_reasons.add("PACKAGE_INVENTORY_CONFLICT")

    package_reports: list[dict[str, Any]] = []
    stream_verified = 0
    content_matches = 0
    absence_confirmed = 0
    state_counts: dict[str, int] = {}
    for package in expected:
        rows = by_number.get(package.package_number, [])
        classification = ""
        presence = "NOT_PROVIDED" if observed_raw is None else "UNKNOWN"
        name_status = "NOT_OBSERVED"
        history_name_status = (
            "NO_HISTORICAL_NAME_BASELINE"
            if package.historical_archive_name_sha256 is None
            else (
                "MATCH"
                if package.historical_archive_name_sha256 == package.archive_name_sha256
                else "MISMATCH"
            )
        )
        history_size_status = "NOT_OBSERVED"
        history_content_status = "NOT_OBSERVED"
        member_status = "NOT_OBSERVED"
        member_count_status = "NOT_OBSERVED"
        evidence_status = _source_summary(None)
        current_observation: Observation | None = None
        structural_conflict = package.package_number in structural_conflict_numbers
        row_batch_binding = "NOT_OBSERVED" if observed_raw is None else "UNPINNED"

        if observed_raw is None:
            classification = (
                "NO_OBSERVATION_HISTORY_RECORDED"
                if package.has_history_baseline
                else "NO_OBSERVATION_NO_HISTORICAL_BASELINE"
            )
        else:
            if rows:
                current_observation = rows[0]
                if expected_batch_sha256 is not None:
                    row_batch_binding = (
                        "MATCH"
                        if current_observation.batch_sha256 == expected_batch_sha256
                        else "MISMATCH"
                    )
                else:
                    row_batch_binding = "NOT_PROVIDED"
                name_status = (
                    "MATCH"
                    if current_observation.archive_name_sha256 == package.archive_name_sha256
                    else "MISMATCH"
                )
                presence = current_observation.presence
                evidence_status = _source_summary(current_observation)
            elif global_trusted:
                presence = "ABSENT_BY_COMPLETE_SCOPE"
            else:
                presence = "UNKNOWN_INCOMPLETE_SCOPE"

            if structural_conflict:
                classification = "CONFLICT"
            elif not global_trusted:
                classification = "OBSERVATION_UNTRUSTED"
            elif current_observation is None:
                classification = "ABSENT_CONFIRMED"
                absence_confirmed += 1
            elif current_observation.presence == "ABSENT":
                if "independent_inventory" in current_observation.evidence_sources:
                    classification = "ABSENT_CONFIRMED"
                    absence_confirmed += 1
                else:
                    classification = "OBSERVATION_UNTRUSTED"
            elif current_observation.presence == "PRESENT":
                evidence = set(current_observation.evidence_sources)
                presence_supported = (
                    "independent_inventory" in evidence or "independent_stream_readback" in evidence
                )
                stream_supported = (
                    "independent_stream_readback" in evidence
                    and current_observation.stream_sha256 is not None
                    and current_observation.size_bytes is not None
                )
                member_supported = (
                    "independent_member_manifest" in evidence
                    and current_observation.member_set_sha256 is not None
                    and current_observation.member_count is not None
                )
                if not presence_supported:
                    classification = "OBSERVATION_UNTRUSTED"
                else:
                    if current_observation.size_bytes is not None:
                        if package.historical_archive_bytes is None:
                            history_size_status = "NO_HISTORICAL_SIZE_BASELINE"
                        else:
                            history_size_status = (
                                "MATCH"
                                if current_observation.size_bytes
                                == package.historical_archive_bytes
                                else "MISMATCH"
                            )
                    elif package.historical_archive_bytes is None:
                        history_size_status = "NO_HISTORICAL_SIZE_BASELINE"
                    if stream_supported:
                        stream_verified += 1
                        if package.historical_archive_content_sha256 is None:
                            history_content_status = "NO_HISTORICAL_CONTENT_BASELINE"
                        else:
                            history_content_status = (
                                "MATCH"
                                if current_observation.stream_sha256
                                == package.historical_archive_content_sha256
                                else "MISMATCH"
                            )
                    elif package.historical_archive_content_sha256 is None:
                        history_content_status = "NO_HISTORICAL_CONTENT_BASELINE"
                    else:
                        history_content_status = "NOT_TRUSTED_OR_NOT_OBSERVED"
                    if member_supported:
                        member_status = (
                            "MATCH"
                            if current_observation.member_set_sha256 == package.member_set_sha256
                            else "MISMATCH"
                        )
                        member_count_status = (
                            "MATCH"
                            if current_observation.member_count == package.member_count
                            else "MISMATCH"
                        )
                    else:
                        member_status = "NOT_TRUSTED_OR_NOT_OBSERVED"
                        member_count_status = "NOT_TRUSTED_OR_NOT_OBSERVED"
                    if (
                        history_size_status == "MISMATCH"
                        or history_content_status == "MISMATCH"
                        or member_status == "MISMATCH"
                        or member_count_status == "MISMATCH"
                    ):
                        classification = "CONFLICT"
                    elif (
                        stream_supported
                        and history_size_status == "MATCH"
                        and history_content_status == "MATCH"
                    ):
                        classification = "CONTENT_MATCH_HISTORY"
                        content_matches += 1
                    elif stream_supported:
                        classification = (
                            "OBSERVED_CONTENT_NO_HISTORICAL_BASELINE"
                            if history_content_status == "NO_HISTORICAL_CONTENT_BASELINE"
                            else "OBSERVED_CONTENT_NO_COMPLETE_BASELINE"
                        )
                    elif current_observation.size_bytes is not None:
                        classification = "PRESENT_SIZE_ONLY"
                    else:
                        classification = "PRESENCE_ONLY"
            else:
                classification = "OBSERVATION_UNTRUSTED"

        state_counts[classification] = state_counts.get(classification, 0) + 1
        package_reports.append(
            {
                "classification": classification,
                "object_presence": presence,
                "expected_name_identity": name_status,
                "historical_name_identity": history_name_status,
                "historical_size_comparison": history_size_status,
                "historical_content_sha256_comparison": history_content_status,
                "member_fingerprint_comparison": member_status,
                "member_count_comparison": member_count_status,
                "evidence_source_support": evidence_status,
                "batch_comparison_to_expected": row_batch_binding,
            }
        )

    if sum(state_counts.values()) != len(expected):
        raise InputError("internal status partition does not match the expected package count")
    if observations is None:
        observation_status = "NOT_PROVIDED"
        remote_presence_unknown = len(expected)
    else:
        observation_status = "STRUCTURALLY_TRUSTED" if global_trusted else "UNTRUSTED"
        remote_presence_unknown = sum(
            1
            for item in package_reports
            if item["classification"] in {"OBSERVATION_UNTRUSTED", "CONFLICT"}
        )
        if not global_trusted:
            remote_presence_unknown = len(expected)
    report = {
        "schema_version": 1,
        "status": "RECONCILED" if observations is not None else "OBSERVATION_NOT_PROVIDED",
        "expected_csv_sha256": expected_sha256,
        "observation": {
            "sha256": observation_sha256,
            "expected_destination_sha256": expected_destination_sha256,
            "status": observation_status,
            "observed_at": observed_at,
            "expected_csv_binding": expected_csv_binding,
            "destination_binding": destination_binding,
            "batch_binding": batch_binding,
            "batch_rows_internal_consistency": batch_rows_internal_consistency,
            "enumeration": enumeration_status,
            "source_binding": source_status,
            "source_evidence_binding": source_evidence_binding,
            "independence_authenticated": False,
            "enumeration_integrity": {
                "declared_scope": enumeration_status,
                "trust": (
                    "NOT_PROVIDED"
                    if observed_raw is None
                    else "TRUSTED"
                    if global_trusted
                    else "WITHHELD"
                ),
                "conflict_reasons": sorted(enumeration_conflict_reasons),
                "trust_reasons": sorted(trust_reasons),
                "inferred_absence_impact": {
                    "decision": (
                        "NOT_APPLICABLE"
                        if observations is None
                        else "ALLOWED"
                        if global_trusted
                        else "WITHHELD"
                    ),
                    "unobserved_expected_package_count": sum(
                        1 for package in expected if not by_number.get(package.package_number)
                    ),
                    "scope": (
                        "ALL_UNOBSERVED_EXPECTED_PACKAGES"
                        if observations is not None
                        and any(not by_number.get(package.package_number) for package in expected)
                        else "NONE"
                    ),
                },
            },
        },
        "counts": {
            "expected_packages": len(expected),
            "expected_member_associations": total_members,
            "historical_artifact_baseline_available": history_count,
            "pending_historical_lookup": pending_history,
            "remote_stream_readbacks": stream_verified,
            "historical_content_matches": content_matches,
            "confirmed_absent": absence_confirmed,
            "remote_presence_unknown": remote_presence_unknown,
            "conflicting_packages": state_counts.get("CONFLICT", 0),
            "unexpected_observation_records": unrecognized_records,
            "state_partition_total": sum(state_counts.values()),
            "state_counts": state_counts,
        },
        "network": "NOT_RUN",
        "remote_write": "NOT_RUN",
        "packages": package_reports,
    }
    return _json_roundtrip(report)


def _open_output_exclusive(path: Path, payload: bytes) -> None:
    parent_fd, leaf = _open_parent_nofollow(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow
    try:
        fd = os.open(leaf, flags, 0o600, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        view = memoryview(payload)
        written = 0
        while written < len(view):
            count = os.write(fd, view[written:])
            if count <= 0:
                raise OSError("short output write")
            written += count
        os.fsync(fd)
    finally:
        os.close(fd)


def _positive_cli_int(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise argparse.ArgumentTypeError("must be a positive integer")
    parsed = int(value)
    if parsed > MAX_PACKAGES:
        raise argparse.ArgumentTypeError("exceeds the supported range")
    return parsed


def _nonnegative_cli_int(value: str) -> int:
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)", value):
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    parsed = int(value)
    if parsed > MAX_COUNT:
        raise argparse.ArgumentTypeError("exceeds the supported range")
    return parsed


def _sha256_argument(value: str) -> str:
    if HASH_RE.fullmatch(value) is None:
        raise argparse.ArgumentTypeError("must be lowercase SHA-256 hex")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline-only comparison of an expected package CSV with an explicit "
            "de-identified observation JSON. It never contacts a remote service "
            "or launches another program."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Observation JSON binds the expected CSV, one destination, timestamp, "
            "batch, complete enumeration scope, and source. Object size, stream "
            "SHA-256, member count/fingerprint, identity, and evidence sources "
            "are separate fields. Replace placeholders in this masked example:\n\n"
            "{\n"
            '  "schema_version": 1,\n'
            '  "expected_csv_sha256": "<64 hex>",\n'
            '  "destination_sha256": "<64 hex>",\n'
            '  "observed_at": "2026-12-16T12:00:00Z",\n'
            '  "batch_sha256": "<64 hex>",\n'
            '  "scope": {\n'
            '    "kind": "single_destination_expected_package_inventory",\n'
            '    "complete": true,\n'
            '    "destination_sha256": "<same 64 hex>",\n'
            '    "expected_csv_sha256": "<same expected CSV hash>"\n'
            "  },\n"
            '  "source": {\n'
            '    "kind": "independent_readonly_observation",\n'
            '    "evidence_sha256": "<64 hex>",\n'
            '    "independent_of_uploader": true\n'
            "  },\n"
            '  "objects": [{\n'
            '    "package_number": 1,\n'
            '    "archive_name_sha256": "<64 hex>",\n'
            '    "batch_sha256": "<same 64 hex>",\n'
            '    "physical_object_sha256": "<64 hex>",\n'
            '    "presence": "PRESENT",\n'
            '    "size_bytes": 123,\n'
            '    "stream_sha256": "<64 hex>",\n'
            '    "member_count": 2,\n'
            '    "member_set_sha256": "<64 hex>",\n'
            '    "evidence_sources": ["independent_inventory", '
            '"independent_stream_readback", "independent_member_manifest"],\n'
            '    "member_witnesses": null\n'
            "  }]\n"
            "}\n\n"
            "Synthetic CLI shape: msa_package_evidence.py --expected /tmp/expected.csv "
            "--expected-sha256 <sha> --expected-package-count 1 --expected-member-count 2 "
            "--output /tmp/report.json --observations /tmp/observation.json "
            "--observations-sha256 <sha> --expected-destination-sha256 <sha> "
            "--expected-batch-sha256 <sha> --expected-source-evidence-sha256 <sha>. "
            "Without the last two independent pins, observations are accepted as UNTRUSTED."
        ),
    )
    parser.add_argument("--expected", required=True, help="absolute expected CSV path")
    parser.add_argument(
        "--expected-sha256", required=True, type=_sha256_argument, help="expected CSV SHA-256"
    )
    parser.add_argument("--expected-package-count", required=True, type=_positive_cli_int)
    parser.add_argument("--expected-member-count", required=True, type=_nonnegative_cli_int)
    parser.add_argument("--output", required=True, help="new absolute JSON output path")
    parser.add_argument("--observations", help="optional absolute observation JSON path")
    parser.add_argument(
        "--observations-sha256", type=_sha256_argument, help="observation JSON SHA-256"
    )
    parser.add_argument(
        "--expected-destination-sha256",
        type=_sha256_argument,
        help="independently pinned destination SHA-256 required with observations",
    )
    parser.add_argument(
        "--expected-batch-sha256",
        type=_sha256_argument,
        help="independently pinned batch SHA-256; without it observations are untrusted",
    )
    parser.add_argument(
        "--expected-source-evidence-sha256",
        type=_sha256_argument,
        help="independently pinned source-evidence SHA-256; without it observations are untrusted",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if (args.observations is None) != (args.observations_sha256 is None):
        parser.error("--observations and --observations-sha256 must be provided together")
    if args.observations is not None and args.expected_destination_sha256 is None:
        parser.error("--expected-destination-sha256 is required with --observations")
    if args.observations is None and args.expected_destination_sha256 is not None:
        parser.error("--expected-destination-sha256 requires --observations")
    if args.observations is None and (
        args.expected_batch_sha256 is not None or args.expected_source_evidence_sha256 is not None
    ):
        parser.error("expected batch/source pins require --observations")
    try:
        expected_path = Path(args.expected)
        output_path = Path(args.output)
        if not expected_path.is_absolute() or not output_path.is_absolute():
            raise InputError("input and output paths must be absolute")
        normalized_inputs = {os.path.normpath(str(expected_path))}
        if args.observations is not None:
            observations_path = Path(args.observations)
            if not observations_path.is_absolute():
                raise InputError("input and output paths must be absolute")
            normalized_inputs.add(os.path.normpath(str(observations_path)))
        if os.path.normpath(str(output_path)) in normalized_inputs:
            raise InputError("output path must differ from every input path")

        expected_snapshot = _read_regular_file(expected_path)
        if expected_snapshot.digest != args.expected_sha256:
            raise InputError("expected CSV SHA-256 does not match")
        expected = parse_expected(
            expected_snapshot.data,
            args.expected_package_count,
            args.expected_member_count,
        )
        observation_snapshot: Snapshot | None = None
        observation_raw: dict[str, Any] | None = None
        observations: list[Observation] | None = None
        if args.observations is not None:
            observation_snapshot = _read_regular_file(Path(args.observations))
            if observation_snapshot.digest != args.observations_sha256:
                raise InputError("observation JSON SHA-256 does not match")
            observation_raw, observations = parse_observations(observation_snapshot.data)
        report = build_report(
            expected,
            expected_snapshot.digest,
            observation_raw,
            observations,
            args.expected_destination_sha256,
            args.expected_batch_sha256,
            args.expected_source_evidence_sha256,
            None if observation_snapshot is None else observation_snapshot.digest,
        )
        _reconfirm(expected_path, expected_snapshot)
        if observation_snapshot is not None and args.observations is not None:
            _reconfirm(Path(args.observations), observation_snapshot)
        payload = (json.dumps(report, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode(
            "utf-8"
        )
        _open_output_exclusive(output_path, payload)
    except (InputError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    counts = report["counts"]
    print(
        "STATUS={status} PACKAGES={packages} MEMBERS={members} "
        "HISTORY={history} PENDING={pending} REMOTE_STREAM={remote} "
        "ABSENT={absent} UNKNOWN={unknown}".format(
            status=report["status"],
            packages=counts["expected_packages"],
            members=counts["expected_member_associations"],
            history=counts["historical_artifact_baseline_available"],
            pending=counts["pending_historical_lookup"],
            remote=counts["remote_stream_readbacks"],
            absent=counts["confirmed_absent"],
            unknown=counts["remote_presence_unknown"],
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
