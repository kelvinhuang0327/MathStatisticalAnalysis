"""Offline, identity-first comparison of official ranking API and page rows."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, cast

JsonObject = dict[str, object]
DIFFERENCE_SAMPLE_LIMIT = 10
IDENTITY_FIELDS = (
    "strategy_id",
    "strategy_version",
    "execution_version",
    "dataset_identity",
    "run_id",
    "scope_status",
    "ticket_count",
)
COMMON_METRICS = (
    "rank",
    "successes",
    "evaluated",
    "missing",
    "rate",
    "baseline",
    "delta",
)
BIG_LOTTO_METRICS = ("structural_gain", "predictive_gain")
PAGE_ALIASES = {
    "rank": ("rank",),
    "successes": ("success", "successes"),
    "evaluated": ("evaluated",),
    "missing": ("missing",),
    "rate": ("rate",),
    "baseline": ("baseline",),
    "delta": ("delta",),
    "structural_gain": ("structuralGain", "structural_gain", "structureGain"),
    "predictive_gain": ("predictiveGain", "predictive_gain"),
}
DISPLAY_LABEL = re.compile(r"^(?P<name>.+) \((?P<strategy_id>[^()]+)\)$")
PAGE_IDENTITY_ALIASES = {
    "strategy_version": ("strategyVersion", "strategy_version"),
    "execution_version": ("executionVersion", "execution_version"),
    "dataset_identity": ("datasetIdentity", "dataset_identity"),
    "run_id": ("runId", "run_id"),
    "scope_status": ("scopeStatus", "scope_status"),
    "ticket_count": ("ticketCount", "ticket_count"),
}


class InputError(ValueError):
    """A supplied evidence file is malformed or outside the requested scope."""


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject ambiguous object members before a later value can overwrite one."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object member name")
        result[key] = value
    return result


def read_json(path: Path) -> object:
    try:
        parsed = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_json_object,
            parse_constant=lambda token: (_ for _ in ()).throw(
                ValueError(f"non-finite JSON number: {token}")
            ),
        )
        return json.loads(json.dumps(parsed, ensure_ascii=False, allow_nan=False))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise InputError(f"cannot read JSON evidence: {path}: {exc}") from exc


def _object(value: object, label: str) -> JsonObject:
    if not isinstance(value, dict):
        raise InputError(f"{label} must be a JSON object")
    raw = cast(dict[object, object], value)
    if any(not isinstance(key, str) for key in raw):
        raise InputError(f"{label} must be a JSON object")
    return cast(JsonObject, raw)


def _rows(value: object, label: str) -> list[JsonObject]:
    if not isinstance(value, list):
        raise InputError(f"{label} must be a JSON array")
    result: list[JsonObject] = []
    for index, row in enumerate(cast(list[object], value)):
        result.append(_object(row, f"{label}[{index}]"))
    return result


def _check_scope(row: JsonObject, lottery: str, window: str, label: str) -> None:
    if "lottery_type" in row and row["lottery_type"] != lottery:
        raise InputError(f"{label} has lottery_type outside requested scope")
    if "window" in row and row["window"] != window:
        raise InputError(f"{label} has window outside requested scope")


def _identity_error(row: JsonObject) -> str | None:
    for field in IDENTITY_FIELDS[:-1]:
        value = row.get(field)
        if not isinstance(value, str) or not value.strip():
            return f"INVALID_OR_MISSING_{field.upper()}"
        if value.strip().casefold() == "unknown":
            return f"UNKNOWN_{field.upper()}"
    if "ticket_count" not in row:
        return "MISSING_TICKET_COUNT_FIELD"
    ticket_count = row["ticket_count"]
    if ticket_count is None:
        if not all(field in row for field in ("rank", "evaluated", "rate")):
            return "NULL_TICKET_COUNT_MISSING_UNRANKED_EVIDENCE"
        if (
            row["rank"] is not None
            or type(row["evaluated"]) is not int
            or row["evaluated"] != 0
            or row["rate"] is not None
        ):
            return "NULL_TICKET_COUNT_NOT_UNRANKED"
    elif type(ticket_count) is not int or ticket_count < 0:
        return "INVALID_TICKET_COUNT"
    return None


def _identity(row: JsonObject) -> tuple[object, ...]:
    return tuple(row[field] for field in IDENTITY_FIELDS)


def _identity_summary(row: JsonObject) -> JsonObject:
    return {
        "strategy_id": row.get("strategy_id"),
        "strategy_version": row.get("strategy_version"),
        "run_id": row.get("run_id"),
    }


def _metric_fields(lottery: str) -> tuple[str, ...]:
    return COMMON_METRICS + (BIG_LOTTO_METRICS if lottery == "BIG_LOTTO" else ())


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _index_rows(
    rows: list[JsonObject], lottery: str, window: str
) -> tuple[dict[tuple[object, ...], list[JsonObject]], list[JsonObject]]:
    indexed: dict[tuple[object, ...], list[JsonObject]] = {}
    invalid: list[JsonObject] = []
    for index, row in enumerate(rows):
        _check_scope(row, lottery, window, f"row {index}")
        error = _identity_error(row)
        if error:
            invalid.append({"row": index, "reason": error})
            continue
        indexed.setdefault(_identity(row), []).append(row)
    return indexed, invalid


def compare_api_acceptance(
    api_rows: list[JsonObject],
    snapshot_rows: list[JsonObject],
    lottery: str,
    window: str,
) -> JsonObject:
    api_index, invalid_api = _index_rows(api_rows, lottery, window)
    snapshot_index, invalid_snapshot = _index_rows(snapshot_rows, lottery, window)
    duplicate_api = [key for key, rows in api_index.items() if len(rows) != 1]
    duplicate_snapshot = [key for key, rows in snapshot_index.items() if len(rows) != 1]
    api_keys, snapshot_keys = set(api_index), set(snapshot_index)
    missing_snapshot = api_keys - snapshot_keys
    missing_api = snapshot_keys - api_keys
    differences: list[JsonObject] = []
    metric_fields = _metric_fields(lottery)
    missing_metric_evidence = 0
    for key in sorted(api_keys & snapshot_keys, key=repr):
        api_group, snapshot_group = api_index[key], snapshot_index[key]
        if len(api_group) != 1 or len(snapshot_group) != 1:
            continue
        api_row, snapshot_row = api_group[0], snapshot_group[0]
        for field in metric_fields:
            if field not in api_row or field not in snapshot_row:
                missing_metric_evidence += 1
                differences.append(
                    {
                        "reason": "MISSING_METRIC_EVIDENCE",
                        "identity": _identity_summary(api_row),
                        "field": field,
                    }
                )
            elif _canonical(api_row[field]) != _canonical(snapshot_row[field]):
                differences.append(
                    {
                        "reason": "API_ACCEPTANCE_VALUE_MISMATCH",
                        "identity": _identity_summary(api_row),
                        "field": field,
                    }
                )
    for key in sorted(missing_snapshot, key=repr):
        differences.append(
            {
                "reason": "API_IDENTITY_MISSING_FROM_ACCEPTANCE",
                "identity": _identity_summary(api_index[key][0]),
            }
        )
    for key in sorted(missing_api, key=repr):
        differences.append(
            {
                "reason": "ACCEPTANCE_IDENTITY_MISSING_FROM_API",
                "identity": _identity_summary(snapshot_index[key][0]),
            }
        )
    duplicate_count = len(duplicate_api) + len(duplicate_snapshot)
    if not api_rows and not snapshot_rows:
        status = "INDETERMINATE"
        differences.append({"reason": "EMPTY_SCOPE"})
    elif invalid_api or invalid_snapshot or duplicate_count or missing_metric_evidence:
        status = "INDETERMINATE"
    elif missing_snapshot or missing_api or differences:
        status = "FAIL"
    else:
        status = "PASS"
    return {
        "status": status,
        "api_rows": len(api_rows),
        "acceptance_rows": len(snapshot_rows),
        "exact_identity_matches": sum(
            len(api_index[key]) == 1 and len(snapshot_index[key]) == 1
            for key in api_keys & snapshot_keys
        ),
        "api_identity_missing_from_acceptance": len(missing_snapshot),
        "acceptance_identity_missing_from_api": len(missing_api),
        "duplicate_api_identity_groups": len(duplicate_api),
        "duplicate_acceptance_identity_groups": len(duplicate_snapshot),
        "invalid_api_rows": invalid_api,
        "invalid_acceptance_rows": invalid_snapshot,
        "missing_metric_evidence": missing_metric_evidence,
        "differences": differences[:DIFFERENCE_SAMPLE_LIMIT],
        "omitted_differences": max(0, len(differences) - DIFFERENCE_SAMPLE_LIMIT),
    }


def _compare_acceptance_partition(
    api_rows: list[JsonObject],
    snapshot_rows: list[JsonObject],
    lottery: str,
    window: str,
) -> JsonObject:
    if not api_rows and not snapshot_rows:
        return {
            "status": "PASS",
            "api_rows": 0,
            "acceptance_rows": 0,
            "exact_identity_matches": 0,
            "api_identity_missing_from_acceptance": 0,
            "acceptance_identity_missing_from_api": 0,
            "duplicate_api_identity_groups": 0,
            "duplicate_acceptance_identity_groups": 0,
            "invalid_api_rows": [],
            "invalid_acceptance_rows": [],
            "missing_metric_evidence": 0,
            "differences": [],
            "omitted_differences": 0,
        }
    return compare_api_acceptance(api_rows, snapshot_rows, lottery, window)


def _snapshot_ranking_partitions(
    snapshot_rows: list[JsonObject],
) -> tuple[list[JsonObject], list[JsonObject], JsonObject]:
    try:
        from lottolab.application.replay_official_ranking import (
            ranking_eligibility_summary,
            ranking_exclusion_reason,
        )
    except ImportError as exc:
        raise InputError(
            "ranking eligibility contract is unavailable; set PYTHONPATH to this worktree's src"
        ) from exc

    included: list[JsonObject] = []
    excluded: list[JsonObject] = []
    for row in snapshot_rows:
        reason = ranking_exclusion_reason(row)
        if reason is None:
            included.append(row)
        else:
            excluded.append({**row, "ranking_exclusion_reason": reason})

    try:
        summary = json.loads(
            json.dumps(
                ranking_eligibility_summary(snapshot_rows), ensure_ascii=False, allow_nan=False
            )
        )
    except (TypeError, ValueError) as exc:
        raise InputError(f"ranking eligibility summary is not JSON-compatible: {exc}") from exc
    if not isinstance(summary, dict):
        raise InputError("ranking eligibility summary is not a JSON object")
    return included, excluded, cast(JsonObject, summary)


def _eligibility_summary_comparison(actual_value: object, expected: JsonObject) -> JsonObject:
    required_reasons = (
        "NO_MANIFEST",
        "CUTOFF_UNKNOWN",
        "SOURCE_UNKNOWN",
        "CONFIRMED_FUTURE_PARAMETERS",
    )
    if not isinstance(actual_value, dict):
        return {
            "status": "INDETERMINATE",
            "reason": "API_ELIGIBILITY_SUMMARY_MISSING_OR_INVALID",
            "expected": expected,
            "actual": actual_value,
        }
    actual = cast(JsonObject, actual_value)
    excluded_by_reason = actual.get("excluded_by_reason")
    expected_excluded_by_reason = cast(JsonObject, expected["excluded_by_reason"])
    scalar_fields = ("strategy_versions", "included", "excluded")
    missing_fields = [field for field in scalar_fields if type(actual.get(field)) is not int]
    known_mismatches = [
        {"field": field, "expected": expected[field], "actual": actual[field]}
        for field in scalar_fields
        if type(actual.get(field)) is int and actual.get(field) != expected.get(field)
    ]
    if not isinstance(excluded_by_reason, dict):
        missing_fields.append("excluded_by_reason")
    else:
        actual_reasons = cast(dict[str, object], excluded_by_reason)
        for reason in required_reasons:
            value = actual_reasons.get(reason)
            if type(value) is not int:
                missing_fields.append(f"excluded_by_reason.{reason}")
            elif value != expected_excluded_by_reason.get(reason):
                known_mismatches.append(
                    {
                        "field": f"excluded_by_reason.{reason}",
                        "expected": expected_excluded_by_reason.get(reason),
                        "actual": value,
                    }
                )
    if known_mismatches:
        return {
            "status": "FAIL",
            "reason": "API_ELIGIBILITY_SUMMARY_MISMATCH",
            "expected": expected,
            "actual": actual,
            "field_differences": known_mismatches[:DIFFERENCE_SAMPLE_LIMIT],
            "omitted_field_differences": max(0, len(known_mismatches) - DIFFERENCE_SAMPLE_LIMIT),
        }
    if missing_fields:
        return {
            "status": "INDETERMINATE",
            "reason": "API_ELIGIBILITY_SUMMARY_INCOMPLETE",
            "expected": expected,
            "actual": actual,
            "missing_fields": missing_fields,
        }
    try:
        actual_json = json.loads(json.dumps(actual, ensure_ascii=False, allow_nan=False))
        expected_json = json.loads(json.dumps(expected, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError):
        return {
            "status": "INDETERMINATE",
            "reason": "API_ELIGIBILITY_SUMMARY_NOT_JSON_COMPATIBLE",
            "expected": expected,
            "actual": actual,
        }
    if _canonical(actual_json) != _canonical(expected_json):
        return {
            "status": "FAIL",
            "reason": "API_ELIGIBILITY_SUMMARY_MISMATCH",
            "expected": expected_json,
            "actual": actual_json,
        }
    return {
        "status": "PASS",
        "strategy_versions": expected_json["strategy_versions"],
        "included_versions_numerator": expected_json["included"],
        "version_denominator": expected_json["strategy_versions"],
        "excluded_versions": expected_json["excluded"],
        "excluded_by_reason": expected_json["excluded_by_reason"],
    }


def compare_api_partitioned_acceptance(
    api_items: list[JsonObject],
    api_excluded_items: list[JsonObject],
    eligibility_summary: object,
    snapshot_rows: list[JsonObject],
    lottery: str,
    window: str,
) -> JsonObject:
    expected_items, expected_excluded, expected_summary = _snapshot_ranking_partitions(
        snapshot_rows
    )
    included_result = _compare_acceptance_partition(api_items, expected_items, lottery, window)
    excluded_result = _compare_acceptance_partition(
        api_excluded_items, expected_excluded, lottery, window
    )
    summary_result = _eligibility_summary_comparison(eligibility_summary, expected_summary)

    item_index, invalid_items = _index_rows(api_items, lottery, window)
    excluded_index, invalid_excluded = _index_rows(api_excluded_items, lottery, window)
    combined_counts: dict[tuple[object, ...], int] = {}
    for index in (item_index, excluded_index):
        for key, rows in index.items():
            combined_counts[key] = combined_counts.get(key, 0) + len(rows)
    overlapping_identities = set(item_index) & set(excluded_index)
    duplicate_partition_identities = sum(count > 1 for count in combined_counts.values())

    differences: list[JsonObject] = []
    for partition, result in (("items", included_result), ("excluded_items", excluded_result)):
        for difference in cast(list[JsonObject], result["differences"]):
            differences.append({"partition": partition, **difference})

    reason_mismatches: list[JsonObject] = []
    missing_reasons: list[JsonObject] = []
    expected_excluded_index, _ = _index_rows(expected_excluded, lottery, window)
    for index, row in enumerate(api_excluded_items):
        if _identity_error(row) is not None:
            continue
        expected_rows = expected_excluded_index.get(_identity(row), [])
        if len(expected_rows) != 1:
            continue
        expected_reason = expected_rows[0].get("ranking_exclusion_reason")
        if "ranking_exclusion_reason" not in row or not isinstance(
            row.get("ranking_exclusion_reason"), str
        ):
            missing_reasons.append(
                {
                    "row": index,
                    "reason": "API_EXCLUSION_REASON_MISSING",
                    "expected": expected_reason,
                }
            )
        elif row.get("ranking_exclusion_reason") != expected_reason:
            reason_mismatches.append(
                {
                    "row": index,
                    "reason": "API_EXCLUSION_REASON_MISMATCH",
                    "expected": expected_reason,
                    "actual": row.get("ranking_exclusion_reason"),
                    "identity": _identity_summary(row),
                }
            )
    for index, row in enumerate(api_items):
        reason = row.get("ranking_exclusion_reason")
        if reason is not None:
            reason_mismatches.append(
                {
                    "row": index,
                    "reason": "EXCLUDED_ROW_IN_API_ITEMS",
                    "actual": reason,
                    "identity": _identity_summary(row),
                }
            )

    differences.extend(reason_mismatches)
    differences.extend(missing_reasons)
    if overlapping_identities:
        differences.append(
            {
                "reason": "API_INCLUDED_EXCLUDED_PARTITION_OVERLAP",
                "identity_groups": len(overlapping_identities),
            }
        )
    if duplicate_partition_identities:
        differences.append(
            {
                "reason": "API_PARTITION_DUPLICATE_IDENTITY",
                "identity_groups": duplicate_partition_identities,
            }
        )
    if invalid_items or invalid_excluded:
        differences.append(
            {
                "reason": "API_PARTITION_IDENTITY_UNVERIFIED",
                "invalid_items": invalid_items,
                "invalid_excluded_items": invalid_excluded,
            }
        )
    if summary_result["status"] != "PASS":
        differences.append(
            {
                "reason": str(summary_result.get("reason", "API_ELIGIBILITY_SUMMARY_MISMATCH")),
                "expected": summary_result.get("expected"),
                "actual": summary_result.get("actual"),
            }
        )
    if not snapshot_rows:
        differences.append({"reason": "EMPTY_SCOPE"})

    statuses = [
        str(included_result["status"]),
        str(excluded_result["status"]),
        str(summary_result["status"]),
    ]
    if reason_mismatches or overlapping_identities or duplicate_partition_identities:
        statuses.append("FAIL")
    elif missing_reasons or invalid_items or invalid_excluded or not snapshot_rows:
        statuses.append("INDETERMINATE")
    if "FAIL" in statuses:
        status = "FAIL"
    elif "INDETERMINATE" in statuses:
        status = "INDETERMINATE"
    else:
        status = "PASS"

    return {
        "status": status,
        "api_rows": len(api_items),
        "api_excluded_rows": len(api_excluded_items),
        "api_partition_rows": len(api_items) + len(api_excluded_items),
        "snapshot_rows": len(snapshot_rows),
        "expected_item_rows": len(expected_items),
        "expected_excluded_rows": len(expected_excluded),
        "item_partition": included_result,
        "excluded_partition": excluded_result,
        "eligibility_summary": summary_result,
        "partition_overlap_identity_groups": len(overlapping_identities),
        "partition_duplicate_identity_groups": duplicate_partition_identities,
        "missing_exclusion_reasons": len(missing_reasons),
        "wrong_exclusion_reasons": len(reason_mismatches),
        "invalid_api_items": invalid_items,
        "invalid_api_excluded_items": invalid_excluded,
        "differences": differences[:DIFFERENCE_SAMPLE_LIMIT],
        "omitted_differences": max(0, len(differences) - DIFFERENCE_SAMPLE_LIMIT),
    }


def _api_visible(row: JsonObject, original_visibility: object = None) -> bool:
    variant = row.get("structural_variant_id")
    is_structural_original = isinstance(variant, str) and bool(variant.strip())
    return original_visibility != "HIDDEN" or not is_structural_original


def _has_structural_relation(row: JsonObject) -> bool:
    return any(
        row.get(field) not in (None, "")
        for field in ("structural_parent_id", "structural_variant_id")
    )


def _structural_context(row: JsonObject) -> tuple[str, ...]:
    return tuple(_canonical(row.get(field)) for field in IDENTITY_FIELDS[1:])


def _structural_relation_issues(api_rows: list[JsonObject]) -> list[JsonObject]:
    issues: list[JsonObject] = []
    rows_by_identity: dict[tuple[str, tuple[str, ...]], list[JsonObject]] = {}
    for row in api_rows:
        strategy_id = row.get("strategy_id")
        if isinstance(strategy_id, str):
            key = (strategy_id, _structural_context(row))
            rows_by_identity.setdefault(key, []).append(row)

    for index, row in enumerate(api_rows):
        variant_id = row.get("structural_variant_id")
        parent_id = row.get("structural_parent_id")
        for field, value in (
            ("structural_variant_id", variant_id),
            ("structural_parent_id", parent_id),
        ):
            if value not in (None, "") and (not isinstance(value, str) or not value.strip()):
                issues.append(
                    {
                        "reason": "PAGE_STRUCTURAL_RELATION_INVALID",
                        "api_row": index,
                        "relationship": field.upper(),
                    }
                )
        if isinstance(variant_id, str) and variant_id.strip():
            candidates = rows_by_identity.get((variant_id, _structural_context(row)), [])
            if len(candidates) != 1 or candidates[0].get("structural_parent_id") != row.get(
                "strategy_id"
            ):
                issues.append(
                    {
                        "reason": "PAGE_STRUCTURAL_RELATION_INVALID",
                        "api_row": index,
                        "relationship": "ORIGINAL_TO_VARIANT",
                        "target_strategy_id": variant_id,
                    }
                )
        if isinstance(parent_id, str) and parent_id.strip():
            candidates = rows_by_identity.get((parent_id, _structural_context(row)), [])
            if len(candidates) != 1 or candidates[0].get("structural_variant_id") != row.get(
                "strategy_id"
            ):
                issues.append(
                    {
                        "reason": "PAGE_STRUCTURAL_RELATION_INVALID",
                        "api_row": index,
                        "relationship": "VARIANT_TO_ORIGINAL",
                        "target_strategy_id": parent_id,
                    }
                )
    return issues


def _parse_label(value: object) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    match = DISPLAY_LABEL.fullmatch(value)
    if not match:
        return None
    return match.group("name"), match.group("strategy_id")


def _page_identity_compatible(
    page_row: JsonObject,
    api_row: JsonObject,
) -> bool:
    if _page_identity_error(page_row) is not None or _identity_error(api_row) is not None:
        return False
    for field, names in PAGE_IDENTITY_ALIASES.items():
        present = next((name for name in names if name in page_row), None)
        if present is None:
            return False
        value = page_row[present]
        expected = api_row.get(field)
        if field == "ticket_count":
            if expected is None:
                if value != "UNKNOWN" or page_row.get("ticket_count_state") != "UNKNOWN_VISIBLE":
                    return False
            elif isinstance(value, str):
                if value != str(expected):
                    return False
            elif type(value) is not int or value != expected:
                return False
        elif value != expected:
            return False
    return True


def _page_identity_error(page_row: JsonObject) -> str | None:
    label = _parse_label(page_row.get("strategy"))
    if label is None:
        return "UNPARSEABLE_DISPLAY_IDENTITY"
    name, strategy_id = label
    if not name.strip() or name.strip().casefold() == "unknown":
        return "INVALID_PAGE_STRATEGY_NAME"
    if not strategy_id.strip() or strategy_id.strip().casefold() == "unknown":
        return "INVALID_PAGE_STRATEGY_ID"
    for field, names in PAGE_IDENTITY_ALIASES.items():
        if field == "ticket_count":
            continue
        present = next((name for name in names if name in page_row), None)
        if present is None:
            return f"MISSING_PAGE_IDENTITY_{field.upper()}"
        value = page_row[present]
        if not isinstance(value, str) or not value.strip():
            return f"INVALID_PAGE_IDENTITY_{field.upper()}"
        if value.strip().casefold() == "unknown":
            return f"UNKNOWN_PAGE_{field.upper()}"
    ticket_key = next(
        (name for name in PAGE_IDENTITY_ALIASES["ticket_count"] if name in page_row), None
    )
    if ticket_key is None or page_row[ticket_key] is None:
        return "MISSING_PAGE_TICKET_COUNT"
    ticket_count = page_row[ticket_key]
    if ticket_count == "UNKNOWN":
        if page_row.get("ticket_count_state") != "UNKNOWN_VISIBLE":
            return "UNKNOWN_PAGE_TICKET_COUNT_WITHOUT_VISIBLE_STATE"
        return None
    if isinstance(ticket_count, str):
        if not re.fullmatch(r"\d+", ticket_count):
            return "INVALID_PAGE_TICKET_COUNT"
    elif type(ticket_count) is not int or ticket_count < 0:
        return "INVALID_PAGE_TICKET_COUNT"
    if page_row.get("ticket_count_state") not in (None, "VALUE_VISIBLE"):
        return "INVALID_PAGE_TICKET_COUNT_STATE"
    return None


def _format_count(value: object) -> str:
    if value is None:
        return "UNKNOWN"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return str(value)


def _format_percent(value: object) -> str:
    if value is None:
        return "UNKNOWN"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value) * 100:.2f}%"
    return "INVALID"


def _format_delta(value: object) -> str:
    if value is None:
        return "UNKNOWN"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value) * 100:.2f} pp"
    return "INVALID"


def _expected_page_rank(row: JsonObject) -> str:
    """Mirror the page's rank text; API evidence without comparison fields keeps ``rank``."""
    rank = row.get("rank")
    if "comparison_group_size" in row:
        comparison = row.get("comparison_rank")
        size = row["comparison_group_size"]
        if comparison is not None and size is not None:
            return _format_count(comparison)
        if size == 1 or row.get("comparison_note") == "DRAW_EVIDENCE_UNVERIFIED":
            return "無法比較"
        if rank is not None:
            return "無比較資料"
    return "—" if rank is None else _format_count(rank)


def _expected_page_metric(row: JsonObject, field: str) -> str:
    value = row.get(field)
    if field == "rank":
        return _expected_page_rank(row)
    if field == "successes":
        if row.get("evaluated") == 0 or value is None:
            return "UNKNOWN"
        return _format_count(value)
    if field in {"evaluated", "missing"}:
        return _format_count(value)
    if field in {"rate", "baseline"}:
        return _format_percent(value)
    if field in {"delta", "structural_gain", "predictive_gain"}:
        return _format_delta(value)
    raise AssertionError(f"unsupported metric {field}")


def _actual_page_metric(row: JsonObject, field: str) -> str | None:
    for alias in PAGE_ALIASES[field]:
        if alias in row:
            value = row[alias]
            return "UNKNOWN" if value is None else str(value)
    return None


def _page_capture_assessment(
    page_value: object, lottery: str, window: str, api_rows: list[JsonObject]
) -> tuple[str, list[JsonObject], object]:
    if not isinstance(page_value, dict):
        return "UNVERIFIED", [{"reason": "PAGE_CAPTURE_ENVELOPE_MISSING"}], None
    page = cast(JsonObject, page_value)
    envelope_fields = {"status", "issues", "truncation", "filters", "requested_scope"}
    if not envelope_fields.intersection(page):
        return "UNVERIFIED", [{"reason": "PAGE_CAPTURE_ENVELOPE_MISSING"}], None

    issues: list[JsonObject] = []
    if not isinstance(page.get("items"), list):
        issues.append({"reason": "PAGE_ITEMS_MISSING_OR_INVALID"})
    if page.get("status") != "PASS":
        issues.append({"reason": "PAGE_CAPTURE_STATUS_NOT_PASS", "status": page.get("status")})
    reported_issues_value = page.get("issues")
    if not isinstance(reported_issues_value, list):
        issues.append({"reason": "PAGE_CAPTURE_ISSUES_MISSING_OR_INVALID"})
    else:
        reported_issues = cast(list[object], reported_issues_value)
        if reported_issues:
            issues.append(
                {
                    "reason": "PAGE_CAPTURE_REPORTED_ISSUES",
                    "count": len(reported_issues),
                    "sample": reported_issues[:DIFFERENCE_SAMPLE_LIMIT],
                }
            )

    for field, expected in (("lottery_type", lottery), ("window", window)):
        if page.get(field) != expected:
            issues.append(
                {"reason": "PAGE_CAPTURE_SCOPE_MISMATCH", "field": field, "actual": page.get(field)}
            )
    requested_scope_value = page.get("requested_scope")
    if not isinstance(requested_scope_value, dict):
        issues.append({"reason": "PAGE_REQUESTED_SCOPE_MISSING_OR_INVALID"})
    else:
        requested_scope = cast(JsonObject, requested_scope_value)
        for field, expected in (("lottery_type", lottery), ("window", window)):
            if requested_scope.get(field) != expected:
                issues.append(
                    {
                        "reason": "PAGE_REQUESTED_SCOPE_MISMATCH",
                        "field": field,
                        "actual": requested_scope.get(field),
                    }
                )

    filters_value = page.get("filters")
    if not isinstance(filters_value, dict):
        issues.append({"reason": "PAGE_FILTERS_MISSING_OR_INVALID"})
    else:
        filters = cast(JsonObject, filters_value)
        for field, expected in (("selected_lottery", lottery), ("selected_window", window)):
            if filters.get(field) != expected:
                issues.append(
                    {
                        "reason": "PAGE_FILTER_SCOPE_MISMATCH",
                        "field": field,
                        "actual": filters.get(field),
                    }
                )
        if (
            filters.get("ticket_count_filter") != "ALL"
            or filters.get("all_ticket_counts") is not True
        ):
            issues.append({"reason": "PAGE_TICKET_FILTER_NOT_ALL"})
        original_visibility = filters.get("original_visibility")
        structural_rows_present = any(_has_structural_relation(row) for row in api_rows)
        if not isinstance(original_visibility, str) or original_visibility not in (
            "SHOWN",
            "HIDDEN",
            "NOT_APPLICABLE",
        ):
            issues.append(
                {
                    "reason": "PAGE_ORIGINAL_VISIBILITY_MISSING_OR_INVALID",
                    "structural_rows_present": structural_rows_present,
                }
            )
        elif original_visibility == "HIDDEN" or (
            original_visibility == "NOT_APPLICABLE" and structural_rows_present
        ):
            issues.append(
                {
                    "reason": "PAGE_ORIGINALS_NOT_SHOWN",
                    "actual": original_visibility,
                }
            )
        if original_visibility == "HIDDEN":
            original_ids = {
                row.get("strategy_id")
                for row in api_rows
                if isinstance(row.get("structural_variant_id"), str)
                and cast(str, row["structural_variant_id"]).strip()
            }
            page_items = page.get("items")
            if isinstance(page_items, list):
                for page_index, item in enumerate(cast(list[object], page_items)):
                    if not isinstance(item, dict):
                        continue
                    page_row = cast(JsonObject, item)
                    label = _parse_label(page_row.get("strategy"))
                    strategy_id = page_row.get("strategy_id")
                    displayed_id = (
                        strategy_id
                        if isinstance(strategy_id, str)
                        else (label[1] if label is not None else None)
                    )
                    if displayed_id in original_ids:
                        issues.append(
                            {
                                "reason": "PAGE_ORIGINALS_VISIBLE_WHILE_HIDDEN",
                                "page_row": page_index,
                                "strategy_id": displayed_id,
                            }
                        )

    issues.extend(_structural_relation_issues(api_rows))

    truncation_value = page.get("truncation")
    server_side_completeness: object = None
    if not isinstance(truncation_value, dict):
        issues.append({"reason": "PAGE_TRUNCATION_MISSING_OR_INVALID"})
    else:
        truncation = cast(JsonObject, truncation_value)
        server_side_completeness = truncation.get("server_side_completeness")
        count_fields = (
            "dom_rows",
            "visible_rows",
            "captured_rows",
            "hidden_rows",
            "pagination_controls",
        )
        counts: dict[str, int] = {}
        for field in count_fields:
            value = truncation.get(field)
            if type(value) is not int or value < 0:
                issues.append(
                    {"reason": "PAGE_TRUNCATION_COUNT_MISSING_OR_INVALID", "field": field}
                )
            else:
                counts[field] = value
        page_items_value = page.get("items")
        captured_rows_value = truncation.get("captured_rows")
        if type(captured_rows_value) is int and isinstance(page_items_value, list):
            page_items = cast(list[object], page_items_value)
        else:
            page_items = None
        if page_items is not None and captured_rows_value != len(page_items):
            issues.append(
                {
                    "reason": "PAGE_CAPTURED_ROWS_ITEM_COUNT_MISMATCH",
                    "captured_rows": captured_rows_value,
                    "items_rows": len(page_items),
                }
            )
        if len(counts) == len(count_fields):
            if counts["dom_rows"] == 0:
                issues.append({"reason": "PAGE_DOM_EMPTY"})
            if not (
                counts["dom_rows"] == counts["visible_rows"] == counts["captured_rows"]
                and counts["hidden_rows"] == 0
            ):
                issues.append({"reason": "PAGE_ROWS_HIDDEN_OR_TRUNCATED", **counts})
            if counts["pagination_controls"] > 0:
                issues.append(
                    {"reason": "PAGE_PAGINATION_PRESENT", "count": counts["pagination_controls"]}
                )
    return (
        ("COMPLETE_DOM" if not issues else "PARTIAL_OR_UNVERIFIED"),
        issues,
        server_side_completeness,
    )


def compare_api_page(
    api_rows: list[JsonObject],
    page_rows: list[JsonObject],
    lottery: str,
    window: str,
    page_capture_issues: list[JsonObject] | None = None,
    original_visibility: object = None,
) -> JsonObject:
    visible: list[tuple[int, JsonObject]] = [
        (index, row) for index, row in enumerate(api_rows) if _api_visible(row, original_visibility)
    ]
    invalid_api: list[JsonObject] = []
    for index, row in visible:
        _check_scope(row, lottery, window, f"API row {index}")
        error = _identity_error(row)
        if error:
            invalid_api.append({"row": index, "reason": error})
    invalid_page: list[JsonObject] = []
    invalid_page_indexes: set[int] = set()
    for index, row in enumerate(page_rows):
        if row.get("lottery_type", lottery) != lottery:
            invalid_page.append({"row": index, "reason": "PAGE_ROW_LOTTERY_SCOPE_MISMATCH"})
            invalid_page_indexes.add(index)
        elif row.get("window", window) != window:
            invalid_page.append({"row": index, "reason": "PAGE_ROW_WINDOW_SCOPE_MISMATCH"})
            invalid_page_indexes.add(index)
        identity_error = _page_identity_error(row)
        if identity_error:
            invalid_page.append({"row": index, "reason": identity_error})
            invalid_page_indexes.add(index)

    used_api: set[int] = set()
    page_identity_candidates: set[int] = set()
    matched = 0
    ambiguous: list[JsonObject] = []
    unmatched_page: list[JsonObject] = []
    duplicate_page: list[JsonObject] = []
    metric_differences: list[JsonObject] = []
    missing_page_metrics: list[JsonObject] = []
    identity_conflicts: list[JsonObject] = []
    matched_explicit_null_ticket_rows = 0

    for page_index, page_row in enumerate(page_rows):
        if page_index in invalid_page_indexes:
            continue
        label = _parse_label(page_row.get("strategy"))
        if label is None:
            unmatched_page.append(
                {"page_row": page_index, "reason": "UNPARSEABLE_DISPLAY_IDENTITY"}
            )
            continue
        page_name, page_id = label
        candidates = [
            (api_index, api_row)
            for api_index, api_row in visible
            if api_row.get("strategy_id") == page_id
            and api_row.get("strategy_name") == page_name
            and _page_identity_compatible(page_row, api_row)
        ]
        if not candidates:
            same_label = [
                (api_index, row)
                for api_index, row in visible
                if row.get("strategy_id") == page_id and row.get("strategy_name") == page_name
            ]
            if same_label:
                page_identity_candidates.update(api_index for api_index, _ in same_label)
                identity_conflicts.append(
                    {"page_row": page_index, "identity": {"strategy_id": page_id}}
                )
            else:
                unmatched_page.append(
                    {"page_row": page_index, "identity": {"strategy_id": page_id}}
                )
            continue
        page_identity_candidates.update(api_index for api_index, _ in candidates)
        if len(candidates) > 1:
            ambiguous.append(
                {
                    "page_row": page_index,
                    "identity": {"strategy_id": page_id},
                    "api_candidates": len(candidates),
                    "reason": "DISPLAY_IDENTITY_MATCHES_MULTIPLE_API_RUNS",
                }
            )
            continue
        api_index, api_row = candidates[0]
        if api_index in used_api:
            duplicate_page.append(
                {
                    "page_row": page_index,
                    "api_row": api_index,
                    "identity": _identity_summary(api_row),
                    "reason": "MULTIPLE_PAGE_ROWS_MATCH_ONE_API_IDENTITY",
                }
            )
            continue
        used_api.add(api_index)
        matched += 1
        if api_row.get("ticket_count") is None:
            matched_explicit_null_ticket_rows += 1
        fields = COMMON_METRICS + (BIG_LOTTO_METRICS if lottery == "BIG_LOTTO" else ())
        for field in fields:
            actual = _actual_page_metric(page_row, field)
            if actual is None:
                if field in BIG_LOTTO_METRICS and lottery == "BIG_LOTTO":
                    missing_page_metrics.append(
                        {
                            "page_row": page_index,
                            "identity": _identity_summary(api_row),
                            "field": field,
                            "reason": "PAGE_DOES_NOT_EXPOSE_REQUIRED_BIG_LOTTO_GAIN",
                        }
                    )
                else:
                    metric_differences.append(
                        {
                            "page_row": page_index,
                            "identity": _identity_summary(api_row),
                            "field": field,
                            "reason": "PAGE_METRIC_MISSING",
                        }
                    )
                continue
            expected = _expected_page_metric(api_row, field)
            if actual != expected:
                metric_differences.append(
                    {
                        "page_row": page_index,
                        "identity": _identity_summary(api_row),
                        "field": field,
                        "expected": expected,
                        "actual": actual,
                        "reason": "PAGE_METRIC_MISMATCH",
                    }
                )

    unmatched_api = [
        {"api_row": index, "identity": _identity_summary(row)}
        for index, row in visible
        if index not in used_api and index not in page_identity_candidates
    ]
    visible_keys, invalid_rows = _index_rows([row for _, row in visible], lottery, window)
    duplicate_api_groups = [key for key, rows in visible_keys.items() if len(rows) > 1]
    if not visible and not page_rows:
        status = "INDETERMINATE"
        reason = [{"reason": "EMPTY_SCOPE"}]
    elif metric_differences:
        status = "FAIL"
        reason = metric_differences
    elif invalid_api or invalid_rows or invalid_page:
        status = "INDETERMINATE"
        reason = invalid_api + invalid_rows + invalid_page
    elif ambiguous or duplicate_page or identity_conflicts:
        status = "INDETERMINATE"
        reason = ambiguous + duplicate_page + identity_conflicts
    elif any(item.get("reason") == "UNPARSEABLE_DISPLAY_IDENTITY" for item in unmatched_page):
        status = "INDETERMINATE"
        reason = unmatched_page
    elif unmatched_page or unmatched_api:
        status = "INDETERMINATE" if page_capture_issues else "FAIL"
        reason = unmatched_page + unmatched_api
    elif missing_page_metrics or duplicate_api_groups:
        status = "INDETERMINATE"
        reason = missing_page_metrics + [
            {"reason": "DUPLICATE_VISIBLE_API_IDENTITY_GROUP"} for _ in duplicate_api_groups
        ]
    else:
        status = "PASS"
        reason = []
    if page_capture_issues:
        if status == "PASS":
            status = "INDETERMINATE"
        reason = reason + page_capture_issues
    return {
        "status": status,
        "all_api_rows": len(api_rows),
        "visible_api_rows": len(visible),
        "hidden_structural_variants": len(api_rows) - len(visible),
        "page_rows": len(page_rows),
        "one_to_one_identity_matches": matched,
        "explicit_null_ticket_api_rows": sum(
            "ticket_count" in row and row["ticket_count"] is None for _, row in visible
        ),
        "matched_explicit_null_ticket_rows": matched_explicit_null_ticket_rows,
        "unmatched_explicit_null_ticket_api_rows": sum(
            "ticket_count" in row and row["ticket_count"] is None and index not in used_api
            for index, row in visible
        ),
        "unmatched_api_rows": len(unmatched_api),
        "unmatched_page_rows": len(unmatched_page),
        "unparseable_page_rows": sum(
            item.get("reason") == "UNPARSEABLE_DISPLAY_IDENTITY"
            for item in unmatched_page + invalid_page
        ),
        "ambiguous_page_rows": len(ambiguous),
        "duplicate_page_rows": len(duplicate_page),
        "identity_conflict_rows": len(identity_conflicts),
        "duplicate_visible_api_identity_groups": len(duplicate_api_groups),
        "metric_differences": len(metric_differences),
        "missing_required_page_metrics": len(missing_page_metrics),
        "invalid_api_rows": invalid_api,
        "invalid_page_rows": invalid_page,
        "differences": reason[:DIFFERENCE_SAMPLE_LIMIT],
        "omitted_differences": max(0, len(reason) - DIFFERENCE_SAMPLE_LIMIT),
    }


def compare_files(
    snapshot_value: object,
    api_value: object,
    page_value: object,
    lottery: str,
    window: str,
    mode: str,
) -> JsonObject:
    snapshot = _object(snapshot_value, "snapshot")
    rankings = _object(snapshot.get("rankings"), "snapshot.rankings")
    snapshot_rows = _rows(rankings.get(f"{lottery}/{window}"), "snapshot ranking rows")
    api_payload = _object(api_value, "API response")
    if api_payload.get("lottery_type") != lottery or api_payload.get("window") != window:
        raise InputError("API response scope does not match requested lottery/window")
    api_rows = _rows(api_payload.get("items"), "API items")
    api_excluded_rows: list[JsonObject] = []
    has_excluded_partition = "excluded_items" in api_payload
    excluded_partition_error = False
    if has_excluded_partition:
        try:
            api_excluded_rows = _rows(api_payload.get("excluded_items"), "API excluded_items")
        except InputError:
            excluded_partition_error = True
    page_payload: object = page_value
    if isinstance(page_payload, dict):
        page_obj = _object(cast(object, page_payload), "page response")
        raw_page_items: object = page_obj.get("items", [])
        page_payload = (
            cast(list[object], raw_page_items) if isinstance(raw_page_items, list) else []
        )
    page_capture_status, page_capture_issues, server_side_completeness = _page_capture_assessment(
        page_value, lottery, window, api_rows
    )
    original_visibility: object = None
    if isinstance(page_value, dict):
        page_object = cast(JsonObject, page_value)
        filters_value = page_object.get("filters")
        if isinstance(filters_value, dict):
            original_visibility = cast(JsonObject, filters_value).get("original_visibility")
    page_rows = _rows(cast(object, page_payload), "page rows")

    results: dict[str, object] = {}
    selected: list[JsonObject] = []
    if mode in {"all", "api-acceptance"}:
        if has_excluded_partition and not excluded_partition_error:
            result = compare_api_partitioned_acceptance(
                api_rows,
                api_excluded_rows,
                api_payload.get("eligibility_summary"),
                snapshot_rows,
                lottery,
                window,
            )
        else:
            result = compare_api_acceptance(api_rows, snapshot_rows, lottery, window)
            if excluded_partition_error:
                if result["status"] != "FAIL":
                    result["status"] = "INDETERMINATE"
                result["differences"] = [
                    *cast(list[JsonObject], result["differences"]),
                    {"reason": "API_EXCLUDED_ITEMS_MISSING_OR_INVALID"},
                ][:DIFFERENCE_SAMPLE_LIMIT]
        results["api_acceptance"] = result
        selected.append(result)
    if mode in {"all", "api-page"}:
        result = compare_api_page(
            api_rows,
            page_rows,
            lottery,
            window,
            page_capture_issues=page_capture_issues,
            original_visibility=original_visibility,
        )
        results["api_page"] = result
        selected.append(result)
    statuses = [result["status"] for result in selected]
    if "FAIL" in statuses:
        overall = "FAIL"
    elif "INDETERMINATE" in statuses:
        overall = "INDETERMINATE"
    else:
        overall = "PASS"
    return {
        "schema_version": 1,
        "lottery": lottery,
        "window": window,
        "mode": mode,
        "status": overall,
        "page_capture": {
            "status": page_capture_status,
            "server_side_completeness": server_side_completeness,
            "issues": page_capture_issues[:DIFFERENCE_SAMPLE_LIMIT],
            "omitted_issues": max(0, len(page_capture_issues) - DIFFERENCE_SAMPLE_LIMIT),
        },
        "sources": {
            "snapshot_rows": len(snapshot_rows),
            "api_rows": len(api_rows),
            "api_excluded_rows": len(api_excluded_rows) if has_excluded_partition else None,
            "api_partition_rows": (
                len(api_rows) + len(api_excluded_rows) if has_excluded_partition else None
            ),
            "page_rows": len(page_rows),
        },
        "comparisons": results,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--api", type=Path, required=True)
    parser.add_argument("--page", type=Path, required=True)
    parser.add_argument(
        "--lottery", choices=("BIG_LOTTO", "DAILY_539", "POWER_LOTTO"), required=True
    )
    parser.add_argument(
        "--window", choices=("FULL", "RECENT_750", "RECENT_300", "RECENT_50"), required=True
    )
    parser.add_argument("--mode", choices=("all", "api-acceptance", "api-page"), required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = compare_files(
            read_json(args.snapshot),
            read_json(args.api),
            read_json(args.page),
            args.lottery,
            args.window,
            args.mode,
        )
    except InputError as exc:
        print(json.dumps({"status": "INDETERMINATE", "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    status = result["status"]
    return 0 if status == "PASS" else 1 if status == "FAIL" else 2


if __name__ == "__main__":
    raise SystemExit(main())
