#!/usr/bin/env python3
"""Compare replay-delivery coverage using explicit, offline identity summaries."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

STAGES = ("draw_source", "stage", "formal_db", "ranking", "ui")
PIPELINE = STAGES
IDENTITY_FIELDS = (
    "lottery_type",
    "strategy_id",
    "strategy_version",
    "execution_version",
    "data_identity",
    "run_id",
    "window",
    "ticket_count",
)
BASE_FIELDS = ("lottery_type", "strategy_id", "strategy_version")
DRAW_ID_PATTERN = re.compile(r"^(?:0|[1-9][0-9]*)$")
MAX_STRATEGIES = 50

Identity = tuple[str | int | None, ...]
BaseIdentity = tuple[str | None, ...]
JsonObject = dict[str, Any]


@dataclass(frozen=True)
class Source:
    label: str
    path: str
    sha256: str
    observed_at: str | None


@dataclass(frozen=True)
class EvidenceRecord:
    stage: str
    identity: Identity
    draw_id: str
    observed_at: str | None
    source: str


@dataclass(frozen=True)
class Aggregate:
    stage: str
    base_identity: BaseIdentity
    identity: Identity
    values: JsonObject
    source: str
    observed_at: str | None


@dataclass(frozen=True)
class Roster:
    lottery_type: str
    draw_ids: tuple[str, ...]
    selection_end_draw_id: str
    latest_available_draw_id: str | None
    latest_result_draw_id: str | None


class InputError(ValueError):
    """Raised when an explicitly supplied input is not a supported summary."""


def _round_trip(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InputError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_json(path: Path, label: str) -> tuple[Any, Source]:
    resolved = path.resolve(strict=True)
    raw = resolved.read_bytes()
    value = _round_trip(json.loads(raw, object_pairs_hook=_unique_pairs))
    source = Source(
        label=label,
        path=str(resolved),
        sha256=hashlib.sha256(raw).hexdigest(),
        observed_at=None,
    )
    return value, source


def _object(value: Any, where: str) -> JsonObject:
    if not isinstance(value, dict):
        raise InputError(f"{where} must be a JSON object")
    return cast(JsonObject, value)


def _string(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _nonnegative_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _draw_id(value: Any, where: str) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or DRAW_ID_PATTERN.fullmatch(value) is None:
        raise InputError(f"{where} must be a canonical, non-negative numeric draw ID")
    return value


def _draw_sort_key(draw_id: str) -> tuple[int, int, str]:
    return (int(draw_id), len(draw_id), draw_id)


def _sorted_draw_ids(draw_ids: set[str] | list[str] | tuple[str, ...]) -> list[str]:
    return sorted(draw_ids, key=_draw_sort_key)


def _timestamp(value: Any) -> str | None:
    raw = _string(value)
    if raw is None:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.isoformat()


def _identity(raw: JsonObject, *, lottery_fallback: str | None = None) -> Identity:
    lottery_type = _string(raw.get("lottery_type")) or lottery_fallback
    strategy_id = _string(raw.get("strategy_id"))
    strategy_version = _string(raw.get("strategy_version"))
    execution_version = _string(raw.get("execution_version"))
    data_identity = _string(raw.get("data_identity")) or _string(raw.get("dataset_identity"))
    run_id = _string(raw.get("run_id"))
    window = _string(raw.get("window"))
    ticket_count = _nonnegative_int(raw.get("ticket_count"))
    return (
        lottery_type,
        strategy_id,
        strategy_version,
        execution_version,
        data_identity,
        run_id,
        window,
        ticket_count,
    )


def _base(identity: Identity) -> BaseIdentity:
    return cast(BaseIdentity, identity[: len(BASE_FIELDS)])


def _identity_dict(identity: Identity) -> JsonObject:
    return {field: value for field, value in zip(IDENTITY_FIELDS, identity, strict=True)}


def _source_dict(source: Source) -> JsonObject:
    return {
        "label": source.label,
        "path": source.path,
        "sha256": source.sha256,
        "observed_at": source.observed_at,
    }


def _set_source_time(source: Source, observed_at: str | None) -> Source:
    return Source(source.label, source.path, source.sha256, observed_at)


def _parse_delivery_status(
    document: Any, source: Source
) -> tuple[list[Aggregate], set[BaseIdentity], Source]:
    root = _object(document, "delivery-status")
    rows = root.get("strategies")
    if not isinstance(rows, list):
        raise InputError("delivery-status must contain a strategies array")
    generated_at = _timestamp(root.get("generated_at"))
    source = _set_source_time(source, generated_at)
    aggregates: list[Aggregate] = []
    bases: set[BaseIdentity] = set()
    for index, raw_row in enumerate(cast(list[Any], rows)):
        row = _object(raw_row, f"delivery-status.strategies[{index}]")
        identity = _identity(
            {
                **row,
                "execution_version": row.get("execution_version")
                or row.get("active_execution_version"),
            }
        )
        base = _base(identity)
        if not all(isinstance(part, str) for part in base):
            continue
        bases.add(base)
        values: JsonObject = {
            "formal_cell_count": _nonnegative_int(row.get("formal_cell_count")),
            "active_complete_cell_count": _nonnegative_int(row.get("active_complete_cell_count")),
            "execution_version_count": _nonnegative_int(row.get("execution_version_count")),
            "active_execution_version": _string(row.get("active_execution_version")),
            "rankable_windows": [
                value for value in row.get("rankable_windows", []) if isinstance(value, str)
            ]
            if isinstance(row.get("rankable_windows"), list)
            else None,
            "ranking_row_count": _nonnegative_int(row.get("ranking_row_count")),
        }
        aggregates.append(Aggregate("formal_db", base, identity, values, source.path, generated_at))
    return aggregates, bases, source


def _parse_rank_snapshot(
    document: Any, source: Source, ranking_key: str | None = None
) -> tuple[list[EvidenceRecord], list[Aggregate], set[BaseIdentity], Source]:
    root = _object(document, "ranking snapshot")
    if "rankings" in root:
        if any(k in root for k in ("lottery_type", "window", "items")):
            raise InputError("ranking snapshot mixes single and multi-window formats")
        rankings = _object(root["rankings"], "rankings")
        if ranking_key is None or ranking_key not in rankings:
            raise InputError("multi-window snapshot requires an exact --ranking-key")
        lottery, separator, selected_window = ranking_key.partition("/")
        if not separator or not lottery or not selected_window or "/" in selected_window:
            raise InputError("ranking key must be LOTTERY/WINDOW")
        provenance = root.get("provenance")
        if provenance is not None:
            prov = _object(provenance, "provenance")
            bounds = _object(prov.get("bounds"), "provenance.bounds")
            fingerprints = _object(prov.get("fingerprints"), "provenance.fingerprints")
            revision = prov.get("revision")
            names = set(rankings)
            if (
                type(prov.get("version")) is not int
                or prov["version"] != 1
                or prov.get("mode") != "experiment"
                or not isinstance(revision, str)
                or re.fullmatch(r"[0-9a-f]{40}", revision) is None
                or set(fingerprints) != names
                or any(
                    not isinstance(v, str) or re.fullmatch(r"[0-9a-f]{64}", v) is None
                    for v in fingerprints.values()
                )
                or set(bounds) != {name.partition("/")[0] for name in names}
                or any(type(v) is not int or v <= 0 for v in bounds.values())
            ):
                raise InputError("invalid ranking provenance")
        root = {
            "lottery_type": lottery,
            "window": selected_window,
            "items": rankings[ranking_key],
            "observed_at": root.get("observed_at"),
            "generated_at": root.get("generated_at"),
        }
    elif ranking_key is not None:
        raise InputError("--ranking-key requires a multi-window snapshot")
    lottery_type = _string(root.get("lottery_type"))
    window = _string(root.get("window"))
    items = root.get("items")
    if lottery_type is None or window is None or not isinstance(items, list):
        raise InputError("ranking snapshot must have lottery_type, window, and an items array")
    observed_at = _timestamp(root.get("observed_at")) or _timestamp(root.get("generated_at"))
    source = _set_source_time(source, observed_at)
    records: list[EvidenceRecord] = []
    aggregates: list[Aggregate] = []
    bases: set[BaseIdentity] = set()
    seen: set[Identity] = set()
    for index, raw_item in enumerate(cast(list[Any], items)):
        item = _object(raw_item, f"ranking snapshot.items[{index}]")
        if ("lottery_type" in item and item["lottery_type"] != lottery_type) or (
            "window" in item and item["window"] != window
        ):
            raise InputError("ranking item conflicts with its selected window")
        fallback: JsonObject = {"lottery_type": lottery_type, "window": window}
        identity = _identity({**fallback, **item})
        if ranking_key is not None:
            if identity in seen:
                raise InputError("duplicate ranking identity in selected window")
            seen.add(identity)
        base = _base(identity)
        if not all(isinstance(part, str) for part in base):
            continue
        bases.add(base)
        item_observed = _timestamp(item.get("observed_at")) or observed_at
        target_ids = item.get("target_ids")
        target_count: int | None = None
        if isinstance(target_ids, list):
            target_list = cast(list[Any], target_ids)
            target_count = len(target_list)
            for draw_index, raw_draw_id in enumerate(target_list):
                draw_id = _draw_id(
                    raw_draw_id,
                    f"ranking snapshot.items[{index}].target_ids[{draw_index}]",
                )
                records.append(
                    EvidenceRecord("ranking", identity, draw_id, item_observed, source.path)
                )
        values: JsonObject = {
            "source_window": window,
            "source_start_date": _string(item.get("start_date")),
            "source_end_date": _string(item.get("end_date")),
            "source_scope_status": _string(item.get("scope_status")),
            "target_id_list_present": isinstance(target_ids, list),
            "target_id_count": target_count,
        }
        aggregates.append(Aggregate("ranking", base, identity, values, source.path, item_observed))
    return records, aggregates, bases, source


def _parse_stage_evidence(
    stage: str, document: Any, source: Source
) -> tuple[list[EvidenceRecord], list[Aggregate], set[BaseIdentity], Source, bool]:
    if stage not in STAGES:
        raise InputError(f"unsupported stage {stage!r}; choose one of {', '.join(STAGES)}")
    root = _object(document, f"{stage} evidence")
    declared_stage = _string(root.get("stage"))
    if declared_stage is not None and declared_stage != stage:
        raise InputError(
            f"stage evidence declared {declared_stage!r} but was supplied as {stage!r}"
        )
    if _string(root.get("status")) == "NOT_APPLICABLE":
        return [], [], set(), source, True
    rows = root.get("records")
    if not isinstance(rows, list):
        raise InputError(f"{stage} evidence must contain a records array")
    root_lottery = _string(root.get("lottery_type"))
    root_observed = _timestamp(root.get("observed_at"))
    source = _set_source_time(source, root_observed)
    records: list[EvidenceRecord] = []
    aggregates: list[Aggregate] = []
    bases: set[BaseIdentity] = set()
    for index, raw_row in enumerate(cast(list[Any], rows)):
        row = _object(raw_row, f"{stage} evidence.records[{index}]")
        identity = _identity(row, lottery_fallback=root_lottery)
        base = _base(identity)
        if all(isinstance(part, str) for part in base):
            bases.add(base)
        observed_at = _timestamp(row.get("observed_at")) or root_observed
        draw_ids: list[Any] = []
        if isinstance(row.get("draw_ids"), list):
            draw_ids = cast(list[Any], row["draw_ids"])
        elif row.get("draw_id") is not None:
            draw_ids = [row.get("draw_id")]
        for draw_index, raw_draw_id in enumerate(draw_ids):
            draw_id = _draw_id(
                raw_draw_id,
                f"{stage} evidence.records[{index}].draw_ids[{draw_index}]",
            )
            records.append(EvidenceRecord(stage, identity, draw_id, observed_at, source.path))
        aggregate_fields = {
            key: _nonnegative_int(row.get(key))
            for key in ("count", "record_count", "covered_draw_count")
            if row.get(key) is not None
        }
        if not draw_ids and aggregate_fields:
            aggregates.append(
                Aggregate(stage, base, identity, aggregate_fields, source.path, observed_at)
            )
    return records, aggregates, bases, source, False


def _parse_roster(document: Any) -> Roster:
    root = _object(document, "roster")
    lottery_type = _string(root.get("lottery_type"))
    draw_ids_raw = root.get("draw_ids")
    scope = root.get("scope")
    if lottery_type is None or not isinstance(draw_ids_raw, list):
        raise InputError("roster must include lottery_type and draw_ids")
    scope_object = _object(scope, "roster.scope")
    if (
        _string(scope_object.get("type")) != "EXPERIMENT"
        or _string(scope_object.get("boundary_status")) != "LEGAL"
    ):
        raise InputError(
            "roster scope must explicitly declare type EXPERIMENT and boundary_status LEGAL"
        )
    ids = tuple(
        _draw_id(value, f"roster.draw_ids[{index}]")
        for index, value in enumerate(cast(list[Any], draw_ids_raw))
    )
    if not ids:
        raise InputError("roster.draw_ids must not be empty")
    if len(set(ids)) != len(ids):
        raise InputError("roster.draw_ids contains duplicate draw IDs")
    ordered = tuple(_sorted_draw_ids(list(ids)))
    selection_end = _draw_id(
        scope_object.get("selection_end_draw_id"), "roster.scope.selection_end_draw_id"
    )
    if selection_end != ordered[-1]:
        raise InputError("selection_end_draw_id must equal the latest ID in the roster")
    latest_available_raw = scope_object.get("latest_available_draw_id")
    latest_result_raw = scope_object.get("latest_result_draw_id")
    latest_available = (
        _draw_id(latest_available_raw, "roster.scope.latest_available_draw_id")
        if latest_available_raw is not None
        else None
    )
    latest_result = (
        _draw_id(latest_result_raw, "roster.scope.latest_result_draw_id")
        if latest_result_raw is not None
        else None
    )
    return Roster(lottery_type, ordered, selection_end, latest_available, latest_result)


def _format_roster(roster: Roster | None, error: str | None) -> JsonObject:
    if roster is None:
        return {
            "status": "UNKNOWN_NO_LEGAL_ROSTER" if error is None else "UNKNOWN_INVALID_ROSTER",
            "reason": error,
            "expected_draw_count": None,
            "first_expected_draw_id": None,
            "selection_end_draw_id": None,
            "latest_available_draw_id": None,
            "latest_result_draw_id": None,
            "post_cutoff_status": "UNKNOWN",
            "newest_result_status": "UNKNOWN",
        }
    post_cutoff_status = "UNKNOWN"
    if roster.latest_available_draw_id is not None:
        post_cutoff_status = (
            "EXPECTED_TRUNCATION"
            if int(roster.latest_available_draw_id) > int(roster.selection_end_draw_id)
            else "NO_POST_CUTOFF_PERIOD_REPORTED"
        )
    newest_result_status = "UNKNOWN"
    if roster.latest_available_draw_id is not None and roster.latest_result_draw_id is not None:
        newest_result_status = (
            "UNVERIFIED_NEW_DRAW"
            if int(roster.latest_result_draw_id) < int(roster.latest_available_draw_id)
            else "RESULT_IDENTITY_REPORTED_THROUGH_LATEST_AVAILABLE"
        )
    return {
        "status": "LEGAL_EXPERIMENT_ROSTER",
        "lottery_type": roster.lottery_type,
        "expected_draw_count": len(roster.draw_ids),
        "first_expected_draw_id": roster.draw_ids[0],
        "selection_end_draw_id": roster.selection_end_draw_id,
        "latest_available_draw_id": roster.latest_available_draw_id,
        "latest_result_draw_id": roster.latest_result_draw_id,
        "post_cutoff_status": post_cutoff_status,
        "newest_result_status": newest_result_status,
    }


def _coverage(
    stage: str,
    records: list[EvidenceRecord],
    roster: Roster | None,
    *,
    aggregate_only: bool = False,
    not_applicable: bool = False,
    aggregate_values: list[JsonObject] | None = None,
    source_paths: list[str] | None = None,
    source_records: list[EvidenceRecord] | None = None,
) -> JsonObject:
    if not_applicable:
        return {
            "status": "NOT_APPLICABLE",
            "latest_observed_draw_id": None,
            "continuous_through_draw_id": None,
            "missing_draw_count": None,
            "first_missing_draw_id": None,
            "duplicate_key_count": 0,
            "outside_roster_record_count": 0,
            "evidence_sources": source_paths or [],
            "minimum_input_needed": [],
        }
    roster_ids = set(roster.draw_ids) if roster is not None else None
    outside_count = 0
    considered: list[EvidenceRecord] = []
    for record in records:
        if roster_ids is not None and record.draw_id not in roster_ids:
            outside_count += 1
            continue
        considered.append(record)
    duplicate_keys = Counter((record.identity, record.draw_id) for record in considered)
    duplicate_count = sum(count - 1 for count in duplicate_keys.values() if count > 1)
    seen = {record.draw_id for record in considered}
    latest_seen = _sorted_draw_ids(seen)[-1] if seen else None
    sources = sorted({record.source for record in considered} | set(source_paths or []))
    base: JsonObject = {
        "latest_observed_draw_id": latest_seen,
        "continuous_through_draw_id": None,
        "missing_draw_count": None,
        "first_missing_draw_id": None,
        "duplicate_key_count": duplicate_count,
        "outside_roster_record_count": outside_count,
        "evidence_sources": sources,
        "minimum_input_needed": [],
    }
    if not considered and aggregate_only:
        base.update(
            {
                "status": "UNKNOWN_AGGREGATE_ONLY",
                "aggregate_evidence": aggregate_values or [],
                "minimum_input_needed": [
                    "saved per-draw identity list matching this exact strategy execution"
                ],
            }
        )
        return base
    if not considered:
        if source_paths:
            base.update(
                {
                    "status": "UNKNOWN_NO_PERIOD_IDENTITIES",
                    "aggregate_evidence": aggregate_values or [],
                    "minimum_input_needed": [
                        "per-draw identity list with draw IDs and the full cohort identity"
                    ],
                }
            )
        else:
            minimum = [f"{stage} per-draw identity list for this strategy cohort"]
            if roster is None:
                minimum.append("explicit legal experiment roster for this lottery and window")
            base.update(
                {
                    "status": "UNKNOWN_NO_UI_EVIDENCE" if stage == "ui" else "UNKNOWN_NO_EVIDENCE",
                    "minimum_input_needed": minimum,
                }
            )
        return base
    if roster is None:
        base.update(
            {
                "status": "OBSERVED_ONLY_NO_ROSTER",
                "minimum_input_needed": [
                    "explicit legal experiment roster for this lottery and window"
                ],
            }
        )
        return base
    missing_ids = [draw_id for draw_id in roster.draw_ids if draw_id not in seen]
    first_missing = missing_ids[0] if missing_ids else None
    continuous: str | None = None
    for draw_id in roster.draw_ids:
        if draw_id not in seen:
            break
        continuous = draw_id
    base.update(
        {
            "status": "OBSERVED_WITH_DUPLICATE_KEYS" if duplicate_count else "COVERAGE_KNOWN",
            "latest_expected_draw_id": roster.selection_end_draw_id,
            "continuous_through_draw_id": continuous,
            "missing_draw_count": len(missing_ids),
            "first_missing_draw_id": first_missing,
            "missing_classification": _missing_classification(
                missing_ids, source_records if source_records is not None else considered, roster
            ),
        }
    )
    return base


def _missing_classification(
    missing_ids: list[str], records: list[EvidenceRecord], roster: Roster
) -> JsonObject:
    source_seen = {record.draw_id for record in records if record.stage == "draw_source"}
    upstream_known = sorted(set(missing_ids) & source_seen, key=_draw_sort_key)
    unverified_ids = [draw_id for draw_id in missing_ids if draw_id not in source_seen]
    latest_result = roster.latest_result_draw_id
    after_latest_result = (
        sum(int(draw_id) > int(latest_result) for draw_id in unverified_ids)
        if latest_result is not None
        else None
    )
    return {
        "upstream_present_downstream_missing_count": len(upstream_known),
        # The maximum result ID does not establish the identity of an earlier
        # draw. Missing source evidence remains unverified on either side of it.
        "result_identity_unverified_count": len(unverified_ids),
        "unverified_after_latest_result_count": after_latest_result,
        "unverified_at_or_before_latest_result_count": (
            len(unverified_ids) - after_latest_result
            if after_latest_result is not None
            else None
        ),
        "potential_pipeline_delay_count": len(upstream_known),
    }


def _identity_comparison(
    left: Identity | None, right: Identity | None, *, draw_source: bool = False
) -> JsonObject:
    if left is None or right is None:
        return {"status": "UNKNOWN_MISSING_LAYER_EVIDENCE", "mismatched_fields": []}
    fields = ("lottery_type", "data_identity") if draw_source else IDENTITY_FIELDS
    mismatched = [
        field
        for field in fields
        if left[IDENTITY_FIELDS.index(field)] is not None
        and right[IDENTITY_FIELDS.index(field)] is not None
        and left[IDENTITY_FIELDS.index(field)] != right[IDENTITY_FIELDS.index(field)]
    ]
    missing = [
        field
        for field in fields
        if left[IDENTITY_FIELDS.index(field)] is None or right[IDENTITY_FIELDS.index(field)] is None
    ]
    if mismatched:
        return {
            "status": "INCOMPARABLE",
            "reason": "IDENTITY_VALUES_DIFFER",
            "mismatched_fields": mismatched,
            "missing_fields": [],
        }
    if missing:
        return {
            "status": "INCOMPARABLE",
            "reason": "REQUIRED_IDENTITY_FIELDS_UNKNOWN",
            "mismatched_fields": [],
            "missing_fields": missing,
        }
    return {
        "status": "COMPARABLE",
        "reason": None,
        "mismatched_fields": [],
        "missing_fields": [],
    }


def _observation_lag(
    upstream: list[EvidenceRecord], downstream: list[EvidenceRecord]
) -> JsonObject:
    def unique_by_draw(records: list[EvidenceRecord]) -> dict[str, EvidenceRecord]:
        counts = Counter(record.draw_id for record in records)
        return {record.draw_id: record for record in records if counts[record.draw_id] == 1}

    up = unique_by_draw(upstream)
    down = unique_by_draw(downstream)
    shared = sorted(set(up) & set(down), key=_draw_sort_key)
    if shared:
        draw_id = shared[-1]
        up_time = up[draw_id].observed_at
        down_time = down[draw_id].observed_at
        if up_time is not None and down_time is not None:
            up_dt = datetime.fromisoformat(up_time)
            down_dt = datetime.fromisoformat(down_time)
            return {
                "status": "MEASURED" if down_dt >= up_dt else "TIMESTAMP_ORDER_INCONSISTENT",
                "draw_id": draw_id,
                "upstream_observed_at": up_time,
                "downstream_observed_at": down_time,
                "delay_seconds": (down_dt - up_dt).total_seconds(),
            }
        return {
            "status": "UNKNOWN_LATEST_SHARED_DRAW_TIME",
            "draw_id": draw_id,
            "upstream_observed_at": up_time,
            "downstream_observed_at": down_time,
            "delay_seconds": None,
        }
    return {
        "status": "UNKNOWN_NO_SHARED_TIMED_DRAW",
        "draw_id": None,
        "upstream_observed_at": None,
        "downstream_observed_at": None,
        "delay_seconds": None,
    }


def _layer_identity_status(
    stage: str,
    records: list[EvidenceRecord],
    identity: Identity,
    alternatives: list[Identity],
) -> JsonObject:
    if records:
        return _identity_comparison(
            identity,
            records[0].identity,
            draw_source=stage == "draw_source",
        )
    if alternatives:
        comparisons = [
            _identity_comparison(identity, candidate, draw_source=stage == "draw_source")
            for candidate in alternatives[:3]
        ]
        if any(item["status"] == "COMPARABLE" for item in comparisons):
            return {"status": "COMPARABLE", "mismatched_fields": []}
        if any(item["status"] == "INCOMPARABLE" for item in comparisons):
            best = next(item for item in comparisons if item["status"] == "INCOMPARABLE")
            return best
        return {"status": "UNKNOWN_IDENTITY_FIELDS", "mismatched_fields": []}
    return {"status": "UNKNOWN_MISSING_LAYER_EVIDENCE", "mismatched_fields": []}


def _format_layer(
    stage: str,
    identity: Identity,
    records: list[EvidenceRecord],
    all_records: list[EvidenceRecord],
    aggregates: list[Aggregate],
    roster: Roster | None,
    *,
    not_applicable: bool,
) -> JsonObject:
    base = _base(identity)
    stage_aggregates = [
        aggregate
        for aggregate in aggregates
        if aggregate.stage == stage and aggregate.base_identity == base
    ]
    source_paths = sorted({aggregate.source for aggregate in stage_aggregates})
    exact_aggregates = [
        aggregate for aggregate in stage_aggregates if aggregate.identity == identity
    ]
    if stage == "draw_source":
        data_identity = identity[IDENTITY_FIELDS.index("data_identity")]
        records = [
            record
            for record in all_records
            if record.stage == stage
            and record.identity[0] == base[0]
            and data_identity is not None
            and record.identity[IDENTITY_FIELDS.index("data_identity")] == data_identity
        ]
    else:
        records = [
            record for record in records if record.stage == stage and record.identity == identity
        ]
    same_base_alternatives = [
        record.identity
        for record in all_records
        if record.stage == stage
        and record.identity[1] == identity[1]
        and record.identity != identity
    ]
    layer = _coverage(
        stage,
        records,
        roster,
        aggregate_only=bool(exact_aggregates or stage_aggregates),
        not_applicable=not_applicable,
        aggregate_values=[aggregate.values for aggregate in exact_aggregates or stage_aggregates],
        source_paths=source_paths,
        source_records=[
            record
            for record in all_records
            if record.stage == "draw_source"
            and record.identity[0] == base[0]
            and identity[IDENTITY_FIELDS.index("data_identity")] is not None
            and record.identity[IDENTITY_FIELDS.index("data_identity")]
            == identity[IDENTITY_FIELDS.index("data_identity")]
        ],
    )
    if records:
        layer["identity_status"] = _identity_comparison(
            identity,
            records[0].identity,
            draw_source=stage == "draw_source",
        )
    else:
        aggregate_candidates = [
            aggregate.identity
            for aggregate in stage_aggregates
            if aggregate.base_identity[1] == base[1]
        ]
        candidate_identities = same_base_alternatives or aggregate_candidates
        layer["identity_status"] = _layer_identity_status(
            stage, records, identity, candidate_identities
        )
        if exact_aggregates or stage_aggregates:
            layer["identity_status"] = _identity_comparison(
                identity,
                (exact_aggregates or stage_aggregates)[0].identity,
                draw_source=stage == "draw_source",
            )
    if stage_aggregates:
        layer["aggregate_evidence"] = [
            aggregate.values for aggregate in exact_aggregates or stage_aggregates
        ]
    latest_id = layer.get("latest_observed_draw_id")
    latest_records = [record for record in records if record.draw_id == latest_id]
    observed_values = sorted(
        {record.observed_at for record in latest_records if record.observed_at is not None}
    )
    observations = [
        {"source": aggregate.source, "observed_at": aggregate.observed_at}
        for aggregate in (exact_aggregates or stage_aggregates)
    ]
    layer["source_observations"] = observations
    layer["latest_period_observed_at"] = observed_values[0] if len(observed_values) == 1 else None
    layer["observation_time_status"] = (
        "KNOWN"
        if layer["latest_period_observed_at"] is not None
        or any(item["observed_at"] is not None for item in observations)
        else "UNKNOWN"
    )
    return layer


def _snapshot_alignment(left: Aggregate, right: Aggregate) -> JsonObject:
    comparison = _identity_comparison(left.identity, right.identity)
    missing = list(comparison.get("missing_fields", []))
    mismatched = list(comparison.get("mismatched_fields", []))
    left_windows = left.values.get("rankable_windows")
    right_window = (
        right.values.get("source_window") or right.identity[IDENTITY_FIELDS.index("window")]
    )
    if isinstance(left_windows, list) and isinstance(right_window, str):
        if right_window not in left_windows:
            mismatched.append("window")
        missing = [field for field in missing if field != "window"]
    elif "window" not in missing:
        missing.append("window_scope")
    if left.observed_at is None or right.observed_at is None:
        missing.append("observed_at")
    elif left.observed_at != right.observed_at:
        mismatched.append("observed_at")
    status = "COMPARABLE" if not missing and not mismatched else "INCOMPARABLE"
    reason = "IDENTITY_OR_OBSERVATION_TIME_DIFFERENCE" if mismatched else None
    if missing and not mismatched:
        reason = "REQUIRED_IDENTITY_OR_OBSERVATION_TIME_UNKNOWN"
    return {
        "left_source": left.source,
        "left_stage": left.stage,
        "left_identity": _identity_dict(left.identity),
        "left_observed_at": left.observed_at,
        "right_source": right.source,
        "right_stage": right.stage,
        "right_identity": _identity_dict(right.identity),
        "right_observed_at": right.observed_at,
        "status": status,
        "reason": reason,
        "mismatched_fields": sorted(set(mismatched)),
        "missing_fields": sorted(set(missing)),
    }


def _consecutive_comparisons(
    identity: Identity,
    layer_records: dict[str, list[EvidenceRecord]],
    roster: Roster | None,
    all_records: list[EvidenceRecord],
    aggregates: list[Aggregate],
) -> JsonObject:
    comparisons: JsonObject = {}
    previous_stage: str | None = None
    previous_identity: Identity | None = None
    for stage in PIPELINE:
        current = layer_records.get(stage, [])
        if stage == "draw_source":
            data_identity = identity[IDENTITY_FIELDS.index("data_identity")]
            candidates = [
                record.identity
                for record in all_records
                if record.stage == stage
                and record.identity[0] == identity[0]
                and data_identity is not None
                and record.identity[IDENTITY_FIELDS.index("data_identity")] == data_identity
            ]
        else:
            candidates = [
                record.identity
                for record in all_records
                if record.stage == stage and record.identity[1] == identity[1]
            ]
        aggregate_candidates = [
            aggregate.identity
            for aggregate in aggregates
            if aggregate.stage == stage and aggregate.identity[1] == identity[1]
        ]
        current_identity = (
            current[0].identity
            if current
            else candidates[0]
            if candidates
            else aggregate_candidates[0]
            if aggregate_candidates
            else None
        )
        if previous_stage is None:
            previous_stage = stage
            previous_identity = current_identity
            continue
        comparison = _identity_comparison(
            previous_identity,
            current_identity,
            draw_source=previous_stage == "draw_source",
        )
        allowed_ids = set(roster.draw_ids) if roster is not None else None
        upstream = [
            record
            for record in layer_records.get(previous_stage, [])
            if allowed_ids is None or record.draw_id in allowed_ids
        ]
        downstream = [
            record for record in current if allowed_ids is None or record.draw_id in allowed_ids
        ]
        if comparison["status"] == "COMPARABLE" and upstream and downstream:
            up_ids = {record.draw_id for record in upstream}
            down_ids = {record.draw_id for record in downstream}
            compared = sorted(up_ids & down_ids, key=_draw_sort_key)
            lag = _observation_lag(upstream, downstream)
            if roster is not None:
                positions = {draw_id: idx for idx, draw_id in enumerate(roster.draw_ids)}
                up_latest = max(up_ids & set(positions), key=positions.__getitem__, default=None)
                down_latest = max(
                    down_ids & set(positions), key=positions.__getitem__, default=None
                )
                period_lag = (
                    max(0, positions[up_latest] - positions[down_latest])
                    if up_latest is not None and down_latest is not None
                    else None
                )
            else:
                period_lag = None
            upstream_missing_downstream = len(up_ids - down_ids)
            comparison.update(
                {
                    "shared_draw_count": len(compared),
                    "potential_pipeline_delay_draw_count": upstream_missing_downstream,
                    "period_lag_count": period_lag,
                    "observation_lag": lag,
                }
            )
        else:
            comparison.update(
                {
                    "shared_draw_count": None,
                    "potential_pipeline_delay_draw_count": None,
                    "period_lag_count": None,
                    "observation_lag": {
                        "status": "UNKNOWN_NOT_COMPARABLE",
                        "draw_id": None,
                        "upstream_observed_at": None,
                        "downstream_observed_at": None,
                        "delay_seconds": None,
                    },
                }
            )
        comparisons[f"{previous_stage}->{stage}"] = comparison
        previous_stage = stage
        previous_identity = current_identity
    return comparisons


def _minimum_strategy_input(
    identity: Identity, stages_present: set[str], roster: Roster | None
) -> list[str]:
    needed: list[str] = []
    if roster is None:
        needed.append("explicit legal experiment roster for the lottery and window")
    missing_fields = [
        field for field, value in zip(IDENTITY_FIELDS, identity, strict=True) if value is None
    ]
    if missing_fields:
        needed.append("missing identity fields: " + ", ".join(missing_fields))
    for stage in STAGES:
        if stage not in stages_present:
            needed.append(f"{stage} per-draw identity list for this exact cohort")
    return needed


def build_report(
    *,
    delivery_status_path: Path | None = None,
    ranking_snapshot_path: Path | None = None,
    ranking_key: str | None = None,
    roster_path: Path | None = None,
    stage_evidence_paths: tuple[tuple[str, Path], ...] = (),
    strategy_ids: tuple[str, ...] = (),
) -> JsonObject:
    sources: list[Source] = []
    records: list[EvidenceRecord] = []
    aggregates: list[Aggregate] = []
    bases: set[BaseIdentity] = set()
    delivery_path_by_base: defaultdict[BaseIdentity, list[Aggregate]] = defaultdict(list)
    not_applicable: set[str] = set()
    if delivery_status_path is not None:
        document, source = _read_json(delivery_status_path, "delivery_status")
        parsed, found_bases, source = _parse_delivery_status(document, source)
        sources.append(source)
        aggregates.extend(parsed)
        bases.update(found_bases)
        for item in parsed:
            delivery_path_by_base[item.base_identity].append(item)
    if ranking_snapshot_path is not None:
        document, source = _read_json(ranking_snapshot_path, "ranking_snapshot")
        found_records, found_aggregates, found_bases, source = _parse_rank_snapshot(
            document, source, ranking_key
        )
        sources.append(source)
        records.extend(found_records)
        aggregates.extend(found_aggregates)
        bases.update(found_bases)
    for stage, path in stage_evidence_paths:
        document, source = _read_json(path, f"{stage}_evidence")
        found_records, found_aggregates, found_bases, source, is_na = _parse_stage_evidence(
            stage, document, source
        )
        sources.append(source)
        records.extend(found_records)
        aggregates.extend(found_aggregates)
        bases.update(found_bases)
        if is_na:
            not_applicable.add(stage)
    roster: Roster | None = None
    roster_error: str | None = None
    roster_source: Source | None = None
    if roster_path is not None:
        try:
            document, roster_source = _read_json(roster_path, "legal_roster")
            sources.append(roster_source)
            roster = _parse_roster(document)
        except InputError as exc:
            roster_error = str(exc)
    if roster is not None:
        records = [
            record
            for record in records
            if record.identity[0] == roster.lottery_type or record.stage == "draw_source"
        ]
    delivery_paths = {source.path for source in sources if source.label == "delivery_status"}
    ranking_paths = {source.path for source in sources if source.label == "ranking_snapshot"}
    non_aggregate_bases = {
        _base(record.identity) for record in records if record.stage != "draw_source"
    }
    selected = non_aggregate_bases or bases
    if strategy_ids:
        requested = set(strategy_ids)
        selected = {base for base in bases | non_aggregate_bases if base[1] in requested}
    elif roster is not None:
        selected = {base for base in selected if base[0] == roster.lottery_type}
    selected = {base for base in selected if all(isinstance(part, str) for part in base)}
    if len(selected) > MAX_STRATEGIES:
        raise InputError(
            f"{len(selected)} strategy identities exceed the {MAX_STRATEGIES}-row output limit; "
            "pass --strategy-id to select specific identities"
        )
    strategies: list[JsonObject] = []
    for base in sorted(cast(set[tuple[str, str, str]], selected)):
        cohort_identities = {
            record.identity
            for record in records
            if record.stage != "draw_source" and _base(record.identity) == base
        }
        if not cohort_identities:
            cohort_identities = {cast(Identity, (*base, None, None, None, None, None))}
        for identity in sorted(cohort_identities, key=lambda values: tuple(str(v) for v in values)):
            layer_records: dict[str, list[EvidenceRecord]] = {}
            layers: JsonObject = {}
            for stage in STAGES:
                if stage == "draw_source":
                    data_identity = identity[IDENTITY_FIELDS.index("data_identity")]
                    layer_records[stage] = [
                        record
                        for record in records
                        if record.stage == stage
                        and record.identity[0] == base[0]
                        and data_identity is not None
                        and record.identity[IDENTITY_FIELDS.index("data_identity")] == data_identity
                    ]
                else:
                    layer_records[stage] = [
                        record
                        for record in records
                        if record.stage == stage and record.identity == identity
                    ]
                stage_aggregates = [
                    aggregate
                    for aggregate in aggregates
                    if aggregate.stage == stage and aggregate.base_identity == base
                ]
                layers[stage] = _format_layer(
                    stage,
                    identity,
                    layer_records[stage],
                    records,
                    aggregates,
                    roster,
                    not_applicable=stage in not_applicable,
                )
                if stage_aggregates and not layer_records[stage]:
                    layers[stage]["aggregate_evidence"] = [
                        aggregate.values
                        for aggregate in stage_aggregates
                        if aggregate.identity == identity or stage == "formal_db"
                    ]
                    layers[stage]["evidence_sources"] = sorted(
                        set(layers[stage].get("evidence_sources", []))
                        | {aggregate.source for aggregate in stage_aggregates}
                    )
            present = {stage for stage, rows in layer_records.items() if rows}
            comparisons = _consecutive_comparisons(
                identity, layer_records, roster, records, aggregates
            )
            ds1_aggregates = delivery_path_by_base.get(base, [])
            if ds1_aggregates:
                layers["formal_db"]["aggregate_evidence"] = [item.values for item in ds1_aggregates]
                layers["formal_db"]["evidence_sources"] = sorted(
                    set(layers["formal_db"].get("evidence_sources", []))
                    | {item.source for item in ds1_aggregates}
                )
            ds1_candidates = [
                item
                for item in aggregates
                if item.source in delivery_paths and item.identity[1] == base[1]
            ]
            ranking_candidates = [
                item
                for item in aggregates
                if item.source in ranking_paths and item.identity[1] == base[1]
            ]
            snapshot_alignment = [
                _snapshot_alignment(left, right)
                for left in ds1_candidates[:5]
                for right in ranking_candidates[:5]
            ]
            strategies.append(
                {
                    "identity": _identity_dict(identity),
                    "layers": layers,
                    "consecutive_comparisons": comparisons,
                    "snapshot_alignment": snapshot_alignment,
                    "minimum_input_needed": _minimum_strategy_input(identity, present, roster),
                }
            )
    report: JsonObject = {
        "schema_version": 1,
        "task": "replay_freshness_identity_and_coverage",
        "policy": "identity and coverage only; no score, outcome, or success-rate fields",
        "roster": _format_roster(roster, roster_error),
        "sources": [_source_dict(source) for source in sources],
        "strategy_count": len(strategies),
        "strategies": strategies,
    }
    if ranking_key is not None:
        report["ranking_key"] = ranking_key
    return cast(JsonObject, _round_trip(report))


def render_markdown(report: JsonObject) -> str:
    lines = [
        "# Replay freshness",
        "",
        f"Roster: `{report['roster']['status']}`; strategies: {report['strategy_count']}.",
        "",
        "| Strategy / version | Layer | Latest seen | Continuous through | Missing | "
        "First missing | Status |",
        "| --- | --- | --- | --- | ---: | --- | --- |",
    ]
    for strategy in report["strategies"]:
        identity = cast(JsonObject, strategy["identity"])
        label = f"{identity['strategy_id']} / {identity['strategy_version']}"
        for stage in STAGES:
            layer = cast(JsonObject, strategy["layers"][stage])
            lines.append(
                f"| `{label}` | {stage} | {layer.get('latest_observed_draw_id') or 'UNKNOWN'} | "
                f"{layer.get('continuous_through_draw_id') or 'UNKNOWN'} | "
                f"{_markdown_missing_count(layer)} "
                "| "
                f"{layer.get('first_missing_draw_id') or 'UNKNOWN'} | {layer['status']} |"
            )
        lines.append("")
    lines.extend(
        [
            "Missing identity fields, nonmatching snapshots, absent UI evidence, "
            "and missing rosters "
            "remain UNKNOWN; no results or performance values are emitted.",
            "",
        ]
    )
    return "\n".join(lines)


def _markdown_missing_count(layer: JsonObject) -> int | str:
    count = layer.get("missing_draw_count")
    return count if isinstance(count, int) else "UNKNOWN"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delivery-status", type=Path)
    parser.add_argument("--ranking-snapshot", type=Path)
    parser.add_argument("--ranking-key")
    parser.add_argument("--roster", type=Path)
    parser.add_argument(
        "--stage-evidence",
        action="append",
        default=[],
        metavar="STAGE=PATH",
        help="explicit per-draw JSON identity list; stage is one of " + ", ".join(STAGES),
    )
    parser.add_argument("--strategy-id", action="append", default=[])
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    args = parser.parse_args(argv)
    if args.ranking_key is not None and args.ranking_snapshot is None:
        parser.error("--ranking-key requires --ranking-snapshot")
    stage_paths: list[tuple[str, Path]] = []
    for value in args.stage_evidence:
        stage, separator, raw_path = value.partition("=")
        if not separator or not stage or not raw_path:
            parser.error("--stage-evidence must use STAGE=PATH")
        stage_paths.append((stage, Path(raw_path)))
    if not any((args.delivery_status, args.ranking_snapshot, args.roster, stage_paths)):
        parser.error("provide at least one explicit input file")
    try:
        report = build_report(
            delivery_status_path=args.delivery_status,
            ranking_snapshot_path=args.ranking_snapshot,
            ranking_key=args.ranking_key,
            roster_path=args.roster,
            stage_evidence_paths=tuple(stage_paths),
            strategy_ids=tuple(args.strategy_id),
        )
    except (OSError, json.JSONDecodeError, InputError) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if args.format == "markdown":
        print(render_markdown(report))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
