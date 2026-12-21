"""Summarize one isolated focused-pytest dispatch from structured hook records.

Input is exactly one JSON envelope on stdin. The envelope keeps records from a
single execution together and binds every group to that execution identifier::

    {
      "schema_version": 1,
      "source": "msa_focused_pytest_dispatch",
      "execution_id": "run-2026-12-20-001",
      "wrapper_exit_code": 0,
      "group_count": 1,
      "groups": [{
        "execution_id": "run-2026-12-20-001",
        "record": {
          "schema_version": 1, "source": "pytest_hooks",
          "group_index": 0, "group_count": 1, "exit_code": 0,
          "collected": 2, "selected": 2, "started": 2, "completed": 2,
          "passed": 2, "failed": 0, "skipped": 0, "errors": 0,
          "collection_errors": 0, "xfailed": 0, "xpassed": 0,
          "complete": true, "incomplete_reasons": []
        }
      }]
    }

The output exposes `acceptance.focused_pytest` using the exit/count keys
recognized by RS5. Incomplete summaries retain the actual wrapper exit code,
but unknown aggregate counts stay null so RS5 cannot infer a pass. A known
failure remains visible even when other fields are missing.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any, TypeGuard, cast

SCHEMA_VERSION = 1
ENVELOPE_SOURCE = "msa_focused_pytest_dispatch"
GROUP_SOURCE = "pytest_hooks"
COUNT_FIELDS = (
    "collected",
    "selected",
    "started",
    "completed",
    "passed",
    "failed",
    "skipped",
    "errors",
    "collection_errors",
    "xfailed",
    "xpassed",
)
RS5_COUNT_FIELDS = ("passed", "failed", "skipped", "errors")
KNOWN_INCOMPLETE_REASONS = frozenset(
    {
        "collection_did_not_finish",
        "pytest_selected_no_tests",
        "pytest_collection_or_internal_error",
        "selected_tests_did_not_all_finish",
    }
)
EXECUTION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _is_int(value: Any) -> TypeGuard[int]:
    return type(value) is int


def _as_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    return None


def _safe_execution_id(value: Any) -> str | None:
    if isinstance(value, str) and EXECUTION_ID_PATTERN.fullmatch(value):
        return value
    return None


def _empty_counts() -> dict[str, int | None]:
    return {field: None for field in COUNT_FIELDS}


def _normalize_group(
    item: Any, execution_id: str | None, expected_group_count: int | None, position: int
) -> dict[str, Any]:
    issues: list[str] = []
    result: Any = None
    group_execution_id: str | None = None
    item_object = _as_object(item)
    if item_object is None:
        issues.append("group_envelope_not_object")
    else:
        group_execution_id = _safe_execution_id(item_object.get("execution_id"))
        if group_execution_id is None:
            issues.append("invalid_group_execution_id")
        elif execution_id is not None and group_execution_id != execution_id:
            issues.append("mixed_execution_ids")
        result = item_object.get("record")
        result_object = _as_object(result)
        if result_object is None:
            issues.append("group_record_not_object")
            result = None
        else:
            result = result_object

    counts = _empty_counts()
    group_index: int | None = None
    group_count: int | None = None
    exit_code: int | None = None
    complete: bool | None = None
    incomplete_reasons: list[str] = []
    result_object = _as_object(result)
    if result_object is not None:
        if (
            type(result_object.get("schema_version")) is not int
            or result_object["schema_version"] != 1
        ):
            issues.append("invalid_group_schema_version")
        if result_object.get("source") != GROUP_SOURCE:
            issues.append("invalid_group_source")
        if "execution_id" in result_object:
            record_execution_id = _safe_execution_id(result_object.get("execution_id"))
            if record_execution_id != execution_id:
                issues.append("mixed_execution_ids")

        raw_index = result_object.get("group_index")
        if _is_int(raw_index) and raw_index >= 0:
            group_index = raw_index
        else:
            issues.append("invalid_group_index")
        raw_group_count = result_object.get("group_count")
        if _is_int(raw_group_count) and raw_group_count >= 0:
            group_count = raw_group_count
            if expected_group_count is not None and group_count != expected_group_count:
                issues.append("group_count_mismatch")
        else:
            issues.append("invalid_group_count")

        raw_exit = result_object.get("exit_code")
        if _is_int(raw_exit):
            exit_code = raw_exit
        else:
            issues.append("missing_or_invalid_group_exit_code")

        for field in COUNT_FIELDS:
            value = result_object.get(field)
            if field not in result_object:
                issues.append(f"missing_count:{field}")
            elif value is None:
                issues.append(f"unknown_count:{field}")
            elif not _is_int(value) or value < 0:
                issues.append(f"invalid_count:{field}")
            else:
                counts[field] = value

        raw_complete = result_object.get("complete")
        if type(raw_complete) is bool:
            complete = raw_complete
            if not complete:
                issues.append("group_marked_incomplete")
        else:
            issues.append("missing_or_invalid_complete_flag")

        raw_reasons = result_object.get("incomplete_reasons")
        if not isinstance(raw_reasons, list):
            issues.append("missing_or_invalid_incomplete_reasons")
        else:
            for reason in cast(list[Any], raw_reasons):
                if isinstance(reason, str) and reason in KNOWN_INCOMPLETE_REASONS:
                    incomplete_reasons.append(reason)
                else:
                    incomplete_reasons.append("unrecognized_incomplete_reason")
                    issues.append("unrecognized_incomplete_reason")
            if complete is True and incomplete_reasons:
                issues.append("complete_flag_conflicts_with_incomplete_reasons")
            if complete is False and not incomplete_reasons:
                incomplete_reasons.append("group_marked_incomplete")

        selected = counts["selected"]
        started = counts["started"]
        completed = counts["completed"]
        if selected is not None and completed is not None:
            if completed < selected:
                issues.append("selected_count_gap")
            elif completed > selected:
                issues.append("completed_exceeds_selected")
        collected = counts["collected"]
        passed = counts["passed"]
        collection_errors = counts["collection_errors"]
        errors = counts["errors"]
        if selected is not None and collected is not None and selected > collected:
            issues.append("selected_exceeds_collected")
        if selected is not None and started is not None and started > selected:
            issues.append("started_exceeds_selected")
        if completed is not None and started is not None and completed > started:
            issues.append("completed_exceeds_started")
        if passed is not None and completed is not None and passed > completed:
            issues.append("passed_exceeds_completed")
        if complete is True and all(
            counts[field] is not None
            for field in (
                "completed",
                "passed",
                "failed",
                "skipped",
                "errors",
                "collection_errors",
                "xfailed",
                "xpassed",
            )
        ):
            item_errors = cast(int, errors) - cast(int, collection_errors)
            outcome_counts = {
                "passed": cast(int, counts["passed"]),
                "failed": cast(int, counts["failed"]),
                "skipped": cast(int, counts["skipped"]),
                "xfailed": cast(int, counts["xfailed"]),
                "xpassed": cast(int, counts["xpassed"]),
                "item_errors": item_errors,
            }
            completed_count = cast(int, completed)
            for field, value in outcome_counts.items():
                if value > completed_count:
                    issues.append(f"outcome_count_exceeds_completed:{field}")
            if sum(outcome_counts.values()) < completed_count:
                issues.append("outcome_counts_below_completed")
        if collection_errors is not None and errors is not None and collection_errors > errors:
            issues.append("collection_errors_exceed_errors")
        if selected == 0 and exit_code is not None and exit_code != 5:
            issues.append("zero_selected_without_no_tests_exit")
        if selected is not None and selected > 0 and exit_code == 5:
            issues.append("no_tests_exit_with_selected_items")
        if exit_code == 5 and complete is True:
            issues.append("no_tests_exit_marked_complete")

    structurally_valid = not any(
        issue.startswith(("invalid_", "missing_", "unknown_count:", "mixed_"))
        or issue.startswith("outcome_count_exceeds_completed:")
        or issue
        in {
            "outcome_counts_below_completed",
            "group_envelope_not_object",
            "group_record_not_object",
            "group_count_mismatch",
            "complete_flag_conflicts_with_incomplete_reasons",
            "completed_exceeds_selected",
            "selected_exceeds_collected",
            "started_exceeds_selected",
            "completed_exceeds_started",
            "passed_exceeds_completed",
            "collection_errors_exceed_errors",
            "zero_selected_without_no_tests_exit",
            "no_tests_exit_with_selected_items",
            "no_tests_exit_marked_complete",
            "unrecognized_incomplete_reason",
        }
        for issue in issues
    )
    group_complete = (
        structurally_valid
        and complete is True
        and not incomplete_reasons
        and all(value is not None for value in counts.values())
        and "selected_count_gap" not in issues
    )
    if group_complete:
        record_status = "COMPLETE"
    elif structurally_valid:
        record_status = "INCOMPLETE"
    else:
        record_status = "INVALID"
    return {
        "position": position,
        "group_index": group_index,
        "group_count": group_count,
        "execution_id_match": group_execution_id == execution_id and execution_id is not None,
        "exit_code": exit_code,
        "counts": counts,
        "complete": complete,
        "incomplete_reasons": incomplete_reasons,
        "record_status": record_status,
        "issues": list(dict.fromkeys(issues)),
    }


def _wrapper_consistent(
    wrapper_exit: int | None,
    groups: list[dict[str, Any]],
    complete_partition: bool,
) -> tuple[bool, list[str]]:
    if wrapper_exit is None or not complete_partition:
        return False, ["wrapper_group_consistency_not_verifiable"]
    child_exits = [group["exit_code"] for group in groups]
    if any(not _is_int(code) for code in child_exits):
        return False, ["wrapper_group_consistency_not_verifiable"]
    codes = [int(code) for code in child_exits]
    consistent = True
    if wrapper_exit == 0:
        consistent = all(code in (0, 5) for code in codes) and 0 in codes
    elif wrapper_exit == 5:
        consistent = all(code == 5 for code in codes)
    elif wrapper_exit in (1, 2, 3, 4):
        consistent = wrapper_exit in codes
    else:
        consistent = wrapper_exit in codes
    if consistent:
        return True, []
    return False, ["wrapper_child_exit_conflict"]


def _sum_observed(groups: list[dict[str, Any]], field: str) -> int | None:
    values = [group["counts"][field] for group in groups]
    known = [value for value in values if _is_int(value)]
    if not known:
        return None
    return sum(known)


def summarize_envelope(envelope: Any) -> dict[str, Any]:
    """Return a safe summary of one structured dispatch envelope."""
    issues: list[str] = []
    envelope_object = _as_object(envelope)
    if envelope_object is None:
        return _invalid_summary("envelope_not_object")

    schema_version = envelope_object.get("schema_version")
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        issues.append("invalid_envelope_schema_version")
    if envelope_object.get("source") != ENVELOPE_SOURCE:
        issues.append("invalid_envelope_source")

    execution_id = _safe_execution_id(envelope_object.get("execution_id"))
    if execution_id is None:
        issues.append("invalid_execution_id")
    raw_wrapper_exit = envelope_object.get("wrapper_exit_code")
    wrapper_exit = raw_wrapper_exit if _is_int(raw_wrapper_exit) else None
    if wrapper_exit is None:
        issues.append("missing_or_invalid_wrapper_exit_code")

    raw_group_count = envelope_object.get("group_count")
    expected_group_count = (
        raw_group_count if _is_int(raw_group_count) and raw_group_count >= 0 else None
    )
    if expected_group_count is None:
        issues.append("invalid_group_count")

    raw_groups = envelope_object.get("groups")
    if not isinstance(raw_groups, list):
        issues.append("groups_not_array")
        raw_groups = []
    group_items = cast(list[Any], raw_groups)
    normalized = [
        _normalize_group(item, execution_id, expected_group_count, position)
        for position, item in enumerate(group_items)
    ]
    if expected_group_count is not None and len(normalized) != expected_group_count:
        issues.append("group_record_count_mismatch")
    if expected_group_count == 0:
        issues.append("no_group_records")

    envelope_identity_valid = not any(
        issue
        in {
            "invalid_envelope_schema_version",
            "invalid_envelope_source",
            "invalid_execution_id",
            "missing_or_invalid_wrapper_exit_code",
            "invalid_group_count",
            "groups_not_array",
            "no_group_records",
        }
        for issue in issues
    )

    indexes = [group["group_index"] for group in normalized if _is_int(group["group_index"])]
    unique_indexes = set(indexes)
    if len(indexes) != len(unique_indexes):
        issues.append("duplicate_group_index")
    complete_index_partition = (
        expected_group_count is not None
        and expected_group_count > 0
        and len(normalized) == expected_group_count
        and len(indexes) == expected_group_count
        and len(unique_indexes) == len(indexes)
        and min(unique_indexes) == 0
        and max(unique_indexes) == expected_group_count - 1
    )
    if not complete_index_partition:
        issues.append("group_index_partition_gap")
    valid_partition = complete_index_partition and all(
        group["record_status"] != "INVALID" for group in normalized
    )
    wrapper_consistent, wrapper_issues = _wrapper_consistent(
        wrapper_exit, normalized, valid_partition
    )
    issues.extend(wrapper_issues)
    if (
        envelope_identity_valid
        and valid_partition
        and all(group["record_status"] == "COMPLETE" for group in normalized)
    ):
        structurally_complete = wrapper_consistent
    else:
        structurally_complete = False
    if not structurally_complete:
        issues.append("summary_incomplete")

    observed_totals = {field: _sum_observed(normalized, field) for field in COUNT_FIELDS}
    exact_totals: dict[str, int | None] = {}
    for field in COUNT_FIELDS:
        exact_totals[field] = observed_totals[field] if structurally_complete else None

    observed_failed = observed_totals["failed"]
    observed_errors = observed_totals["errors"]
    acceptance_counts: dict[str, int | None] = {}
    for field in RS5_COUNT_FIELDS:
        exact_value = exact_totals[field]
        if exact_value is not None:
            acceptance_counts[field] = exact_value
        elif field == "failed" and observed_failed is not None and observed_failed > 0:
            acceptance_counts[field] = observed_failed
        elif field == "errors" and observed_errors is not None and observed_errors > 0:
            acceptance_counts[field] = observed_errors
        else:
            acceptance_counts[field] = None

    explicit_failure = (observed_failed is not None and observed_failed > 0) or (
        observed_errors is not None and observed_errors > 0
    )
    if (wrapper_exit is not None and wrapper_exit != 0) or explicit_failure:
        execution_status = "FAIL"
    elif structurally_complete and wrapper_exit == 0:
        execution_status = "PASS"
    else:
        execution_status = "UNKNOWN"

    acceptance: dict[str, Any] = {
        "exit": wrapper_exit,
        "passed": acceptance_counts["passed"],
        "failed": acceptance_counts["failed"],
        "skipped": acceptance_counts["skipped"],
        "errors": acceptance_counts["errors"],
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "source": "msa_pytest_counts_summary",
        "execution_id": execution_id,
        "summary_complete": structurally_complete,
        "execution_status": execution_status,
        "wrapper_exit_code": wrapper_exit,
        "expected_group_count": expected_group_count,
        "observed_group_count": len(normalized),
        "wrapper_group_consistency": "MATCH" if wrapper_consistent else "UNKNOWN_OR_CONFLICT",
        "groups": normalized,
        "observed_totals": observed_totals,
        "totals": exact_totals,
        "count_semantics": {
            "aggregation": "sum per process group",
            "outcome_counts_are_not_assumed_mutually_exclusive": True,
            "cross_group_duplicate_items": "not_identifiable_from_counts",
        },
        "issues": list(dict.fromkeys(issues)),
        "acceptance": {"focused_pytest": acceptance},
    }


def parse_json_envelope(raw: str) -> Any:
    """Decode one JSON document while rejecting ambiguous duplicate keys."""
    return json.loads(raw, object_pairs_hook=_unique_json_object)


def _invalid_summary(issue: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "source": "msa_pytest_counts_summary",
        "execution_id": None,
        "summary_complete": False,
        "execution_status": "UNKNOWN",
        "wrapper_exit_code": None,
        "expected_group_count": None,
        "observed_group_count": 0,
        "wrapper_group_consistency": "UNKNOWN_OR_CONFLICT",
        "groups": [],
        "observed_totals": {field: None for field in COUNT_FIELDS},
        "totals": {field: None for field in COUNT_FIELDS},
        "count_semantics": {
            "aggregation": "sum per process group",
            "outcome_counts_are_not_assumed_mutually_exclusive": True,
            "cross_group_duplicate_items": "not_identifiable_from_counts",
        },
        "issues": [issue],
        "acceptance": {
            "focused_pytest": {
                "exit": None,
                "passed": None,
                "failed": None,
                "skipped": None,
                "errors": None,
            }
        },
    }


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments:
        print(json.dumps(_invalid_summary("unexpected_arguments"), sort_keys=True))
        return 2
    try:
        raw = sys.stdin.read()
        envelope = parse_json_envelope(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        print(json.dumps(_invalid_summary("invalid_json_input"), sort_keys=True))
        return 2
    print(json.dumps(summarize_envelope(envelope), sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
