#!/usr/bin/env python3
"""Explain coarse ranking conflicts without changing rank or coverage."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

REQUIRED_FIELDS = (
    "strategy_id",
    "strategy_version",
    "registered",
    "rank",
    "rate",
    "evaluated",
    "successes",
    "ranking_exclusion_reason",
)
GROUP_FIELDS = ("execution_version", "dataset_identity", "run_id")
BASELINE_FIELDS = (*REQUIRED_FIELDS, *GROUP_FIELDS)
RESULT_FIELDS = (
    "rank",
    "successes",
    "evaluated",
    "rate",
    "baseline",
    "delta",
    "missing",
    "unknown",
    "failed_count",
    "not_eligible_count",
    "ranking_exclusion_reason",
    "unknown_reason",
)
SAMPLE_LIMIT = 10


def _json_value(value: Any) -> str:
    """Stable JSON spelling for values that came from a parsed snapshot."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_json_value(value).encode("utf-8")).hexdigest()


def _ticket_state(row: dict[str, object]) -> tuple[str, int | None]:
    if "ticket_count" not in row:
        return "MISSING", None
    value = row["ticket_count"]
    if value is None:
        return "EXPLICIT_NULL", None
    if type(value) is int and value > 0:
        return "POSITIVE", value
    if type(value) is int:
        return "NONPOSITIVE_INTEGER", value
    return "INVALID_TYPE", None


def target_evidence(row: dict[str, Any]) -> dict[str, Any]:
    raw_ids = row.get("target_ids")
    warmup = row.get("warmup_excluded_count", 0)
    result: dict[str, object] = {
        "target_ids_present": "target_ids" in row,
        "target_count": None,
        "unique_target_count": None,
        "ordered_target_sha256": None,
        "target_set_sha256": None,
        "evaluated_target_sha256": None,
        "warmup_excluded_count": warmup if type(warmup) is int else None,
        "duplicate_target_ids": 0,
        "target_evidence_issue": None,
    }
    if not isinstance(raw_ids, list):
        result["target_evidence_issue"] = "MISSING_OR_INVALID_TARGET_IDS"
        return result
    raw_items = cast(list[Any], raw_ids)
    if any(not isinstance(item, str) or not item.strip() for item in raw_items):
        result["target_evidence_issue"] = "MISSING_OR_INVALID_TARGET_IDS"
        return result
    ids = cast(list[str], raw_items)
    unique_ids = set(ids)
    result["target_count"] = len(ids)
    result["unique_target_count"] = len(unique_ids)
    result["ordered_target_sha256"] = _digest(ids)
    result["target_set_sha256"] = _digest(sorted(unique_ids))
    result["duplicate_target_ids"] = len(ids) - len(unique_ids)
    if type(warmup) is not int or warmup < 0 or warmup > len(ids):
        result["target_evidence_issue"] = "INVALID_WARMUP_BOUNDARY"
        return result
    evaluated_ids = ids[warmup:]
    result["evaluated_target_sha256"] = _digest(evaluated_ids)
    return result


def _signature(row: dict[str, Any], fields: Sequence[str]) -> tuple[tuple[str, bool, str], ...]:
    return tuple(
        (field, field in row, _json_value(row[field]) if field in row else "") for field in fields
    )


def _core_key(row: dict[str, Any]) -> tuple[str, ...] | None:
    values: list[str] = []
    for field in ("strategy_id", "strategy_version", *GROUP_FIELDS):
        value = row.get(field)
        if not isinstance(value, str) or not value.strip() or value == "UNKNOWN":
            return None
        values.append(value)
    return tuple(values)


def _scope_state(row: dict[str, Any]) -> tuple[str, str]:
    if "scope_status" not in row:
        # The pinned materialized ranking contract defaults missing scope to MANIFEST.
        return "MANIFEST_INFERRED", "MANIFEST"
    value = row["scope_status"]
    if isinstance(value, str) and value.strip():
        return "EXPLICIT", value
    if value is None:
        return "EXPLICIT_NULL", "NULL"
    return "INVALID_TYPE", type(value).__name__


def _row_analysis(row: Any, index: int) -> dict[str, Any]:
    if not isinstance(row, dict):
        return {
            "index": index,
            "row": None,
            "core_key": None,
            "baseline_signature": ("MALFORMED", type(row).__name__),
            "full_signature": ("MALFORMED", type(row).__name__),
            "result_signature": ("MALFORMED", type(row).__name__),
            "scope_state": ("INVALID", "MALFORMED"),
            "ticket_state": ("INVALID_ROW", None),
            "target": target_evidence({}),
            "missing_identity_key": True,
        }
    row_mapping = cast(dict[Any, Any], row)
    typed: dict[str, Any] = {str(key): value for key, value in row_mapping.items()}
    core = _core_key(typed)
    ticket = _ticket_state(typed)
    scope = _scope_state(typed)
    target = target_evidence(typed)
    return {
        "index": index,
        "row": typed,
        "core_key": core,
        "baseline_signature": _signature(typed, BASELINE_FIELDS),
        "full_signature": _signature(typed, tuple(sorted(typed))),
        "result_signature": _signature(typed, RESULT_FIELDS),
        "scope_state": scope,
        "ticket_state": ticket,
        "target": target,
        "missing_identity_key": core is None,
    }


def audit_rows(
    rows: Sequence[Any], *, lottery: str, window: str, snapshot_sha256: str
) -> dict[str, Any]:
    """Classify same-identity rows while keeping the original coarse baseline."""
    analyzed = [_row_analysis(row, index) for index, row in enumerate(rows)]
    coarse: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for item in analyzed:
        key = item["core_key"]
        if key is None:
            # Missing identity material never joins unrelated rows.
            key = ("UNIDENTIFIED_ROW", item["index"])
        coarse[key].append(item)

    baseline_conflicts: list[tuple[tuple[Any, ...], list[dict[str, Any]]]] = []
    ticket_partition_groups = 0
    null_positive_partition_groups = 0
    scope_partition_groups = 0
    target_partition_groups = 0
    same_complete_conflicts: list[
        tuple[tuple[Any, ...], tuple[Any, ...], list[dict[str, Any]]]
    ] = []
    duplicate_rows = 0
    missing_key_rows = 0
    missing_target_rows = 0
    duplicate_target_rows = 0
    invalid_warmup_rows = 0
    null_ticket_rows = 0
    missing_ticket_rows = 0
    invalid_ticket_rows = 0
    partition_samples: list[dict[str, Any]] = []
    baseline_signature_counts: Counter[str] = Counter()
    baseline_row_count = 0

    for coarse_key, group_rows in coarse.items():
        baseline_row_count += len(group_rows)
        missing_key_rows += sum(bool(item["missing_identity_key"]) for item in group_rows)
        baseline_signatures = {item["baseline_signature"] for item in group_rows}
        if len(baseline_signatures) > 1:
            baseline_conflicts.append((coarse_key, group_rows))
            baseline_signature_counts[str(len(baseline_signatures))] += 1

        ticket_states: Counter[tuple[str, int | None]] = Counter(
            item["ticket_state"] for item in group_rows
        )
        null_ticket_rows += ticket_states[("EXPLICIT_NULL", None)]
        missing_ticket_rows += ticket_states[("MISSING", None)]
        invalid_ticket_rows += sum(
            count
            for (state, _value), count in ticket_states.items()
            if state not in ("EXPLICIT_NULL", "MISSING", "POSITIVE")
        )

        scopes = {item["scope_state"] for item in group_rows}
        targets = {
            (
                item["target"].get("target_set_sha256"),
                item["target"].get("ordered_target_sha256"),
                item["target"].get("evaluated_target_sha256"),
                item["target"].get("warmup_excluded_count"),
                item["target"].get("target_evidence_issue"),
            )
            for item in group_rows
        }
        ticket_partition_count = len(ticket_states)
        if ticket_partition_count > 1:
            ticket_partition_groups += 1
        positive_present = any(state == "POSITIVE" for state, _ in ticket_states)
        null_present = ticket_states[("EXPLICIT_NULL", None)] > 0
        if positive_present and null_present:
            null_positive_partition_groups += 1
        if len(scopes) > 1:
            scope_partition_groups += 1
        if len(targets) > 1:
            target_partition_groups += 1

        fine: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
        for item in group_rows:
            target = item["target"]
            fine_key = (
                item["scope_state"],
                item["ticket_state"],
                target.get("target_set_sha256"),
                target.get("ordered_target_sha256"),
                target.get("evaluated_target_sha256"),
                target.get("warmup_excluded_count"),
                target.get("target_evidence_issue"),
            )
            fine[fine_key].append(item)
        for fine_key, fine_rows in fine.items():
            exact_signatures = Counter(item["full_signature"] for item in fine_rows)
            duplicate_rows += sum(count - 1 for count in exact_signatures.values() if count > 1)
            result_signatures = {item["result_signature"] for item in fine_rows}
            if len(result_signatures) > 1:
                same_complete_conflicts.append((coarse_key, fine_key, fine_rows))

        for item in group_rows:
            target = item["target"]
            if target.get("target_evidence_issue") == "MISSING_OR_INVALID_TARGET_IDS":
                missing_target_rows += 1
            if target.get("target_evidence_issue") == "INVALID_WARMUP_BOUNDARY":
                invalid_warmup_rows += 1
            duplicate_count = target.get("duplicate_target_ids")
            if type(duplicate_count) is int and duplicate_count > 0:
                duplicate_target_rows += 1

        if len(partition_samples) < SAMPLE_LIMIT and (
            len(baseline_signatures) > 1
            or ticket_partition_count > 1
            or len(scopes) > 1
            or len(targets) > 1
        ):
            partition_samples.append(
                {
                    "group_ref": _digest(coarse_key),
                    "row_count": len(group_rows),
                    "original_baseline_conflict": len(baseline_signatures) > 1,
                    "original_signature_count": len(baseline_signatures),
                    "ticket_partitions": [
                        {
                            "state": state,
                            "ticket_count": ticket_count,
                            "row_count": row_count,
                        }
                        for (state, ticket_count), row_count in sorted(
                            ticket_states.items(), key=lambda item: (item[0][0], item[0][1] or -1)
                        )
                    ],
                    "scope_partition_count": len(scopes),
                    "target_partition_count": len(targets),
                    "same_complete_identity_result_conflict": any(
                        key == coarse_key for key, _fine_key, _rows in same_complete_conflicts
                    ),
                    "explanation_codes": sorted(
                        code
                        for code, condition in (
                            ("TICKET_COUNT_PARTITION", ticket_partition_count > 1),
                            ("SCOPE_PARTITION", len(scopes) > 1),
                            ("TARGET_OR_WARMUP_PARTITION", len(targets) > 1),
                            (
                                "SAME_COMPLETE_IDENTITY_RESULT_CONFLICT",
                                any(
                                    key == coarse_key
                                    for key, _fine_key, _rows in same_complete_conflicts
                                ),
                            ),
                        )
                        if condition
                    ),
                }
            )

    issue_samples: list[dict[str, Any]] = []
    for coarse_key, fine_key, fine_rows in same_complete_conflicts[:SAMPLE_LIMIT]:
        issue_samples.append(
            {
                "group_ref": _digest(coarse_key),
                "partition_ref": _digest(fine_key),
                "row_indexes": [item["index"] for item in fine_rows[:SAMPLE_LIMIT]],
                "result_signature_count": len({item["result_signature"] for item in fine_rows}),
            }
        )

    return {
        "schema_version": 1,
        "status": "FINDINGS_PRESENT"
        if baseline_conflicts or same_complete_conflicts or missing_key_rows
        else "NO_BASELINE_CONFLICT",
        "selection": {"lottery": lottery, "window": window},
        "snapshot_sha256": snapshot_sha256,
        "counts": {
            "raw_row_count": len(rows),
            "coarse_group_count": len(coarse),
            "original_conflicting_group_count": len(baseline_conflicts),
            "ticket_count_partition_group_count": ticket_partition_groups,
            "explicit_null_vs_positive_group_count": null_positive_partition_groups,
            "scope_partition_group_count": scope_partition_groups,
            "target_or_warmup_partition_group_count": target_partition_groups,
            "same_complete_identity_result_conflict_group_count": len(same_complete_conflicts),
            "exact_duplicate_row_count": duplicate_rows,
            "missing_identity_key_row_count": missing_key_rows,
            "explicit_null_ticket_count_row_count": null_ticket_rows,
            "missing_ticket_count_row_count": missing_ticket_rows,
            "invalid_ticket_count_row_count": invalid_ticket_rows,
            "missing_or_invalid_target_ids_row_count": missing_target_rows,
            "duplicate_target_id_row_count": duplicate_target_rows,
            "invalid_warmup_boundary_row_count": invalid_warmup_rows,
            "baseline_signature_histogram": dict(sorted(baseline_signature_counts.items())),
            "baseline_row_count_accounted": baseline_row_count,
        },
        "group_samples": partition_samples,
        "same_identity_conflict_samples": issue_samples,
        "limitations": [
            "Rows are classified independently; successes and evaluated counts are never added.",
            "Different Run identities are separate coarse groups and never complement one another.",
            "Digests summarize target identities; raw IDs and payloads are omitted.",
            "This diagnostic does not change rank, coverage, eligibility, or strategy state.",
        ],
    }


def analyze_snapshot(
    snapshot: Any, *, lottery: str, window: str, snapshot_sha256: str
) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be a JSON object")
    snapshot_mapping = cast(dict[str, Any], snapshot)
    rankings = snapshot_mapping.get("rankings")
    if not isinstance(rankings, dict):
        raise ValueError("snapshot is missing rankings")
    ranking_mapping = cast(dict[str, Any], rankings)
    scope_key = f"{lottery}/{window}"
    rows = ranking_mapping.get(scope_key)
    if not isinstance(rows, list):
        raise ValueError(f"snapshot is missing selected ranking scope {scope_key}")
    return audit_rows(
        cast(list[Any], rows),
        lottery=lottery,
        window=window,
        snapshot_sha256=snapshot_sha256,
    )


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--snapshot", required=True, type=Path, help="one explicit JSON ranking snapshot"
    )
    parser.add_argument("--lottery", required=True)
    parser.add_argument("--window", required=True)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        raw = args.snapshot.read_bytes()
        snapshot = json.loads(raw)
        report = analyze_snapshot(
            snapshot,
            lottery=args.lottery,
            window=args.window,
            snapshot_sha256=hashlib.sha256(raw).hexdigest(),
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(json.dumps({"status": "INVALID_INPUT", "error": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(report, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
