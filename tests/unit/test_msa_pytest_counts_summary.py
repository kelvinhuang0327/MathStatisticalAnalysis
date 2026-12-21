from __future__ import annotations

import json
import tracemalloc
from io import StringIO
from typing import Any, cast

import pytest
from tools.msa_pytest_counts_summary import (
    main,
    parse_json_envelope,
    summarize_envelope,
)


def group(
    execution_id: str = "run-a",
    *,
    index: int = 0,
    total: int = 1,
    exit_code: int = 0,
    collected: int = 2,
    selected: int = 2,
    started: int = 2,
    completed: int = 2,
    passed: int = 2,
    failed: int = 0,
    skipped: int = 0,
    errors: int = 0,
    collection_errors: int = 0,
    xfailed: int = 0,
    xpassed: int = 0,
    complete: bool = True,
    incomplete_reasons: list[str] | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "schema_version": 1,
        "source": "pytest_hooks",
        "group_index": index,
        "group_count": total,
        "exit_code": exit_code,
        "collected": collected,
        "selected": selected,
        "started": started,
        "completed": completed,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "errors": errors,
        "collection_errors": collection_errors,
        "xfailed": xfailed,
        "xpassed": xpassed,
        "complete": complete,
        "incomplete_reasons": incomplete_reasons or [],
    }
    return {"execution_id": execution_id, "record": record}


def envelope(
    groups: list[dict[str, Any]],
    *,
    execution_id: str = "run-a",
    wrapper_exit: int = 0,
    group_count: int | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "msa_focused_pytest_dispatch",
        "execution_id": execution_id,
        "wrapper_exit_code": wrapper_exit,
        "group_count": len(groups) if group_count is None else group_count,
        "groups": groups,
    }


def rs5_focused_check(check: dict[str, Any]) -> bool | None:
    """Expected RS5 _check_exit behavior for the focused-pytest subcheck."""
    exit_value = check.get("exit")
    invalid_count = False
    if type(exit_value) is not int:
        exit_value = None
    elif exit_value != 0:
        return False
    for key in ("passed", "failed", "skipped", "errors"):
        if key not in check:
            continue
        value = check[key]
        if type(value) is not int or value < 0:
            invalid_count = True
            continue
        if key in {"failed", "errors"} and value > 0:
            return False
    if invalid_count:
        return None
    if check.get("passed") == 0:
        return None
    if exit_value == 0:
        return True
    return None


def rs5_acceptance_status(acceptance: dict[str, Any]) -> str:
    """Keep missing RS5 categories UNKNOWN even when focused pytest passes."""
    focused = acceptance.get("focused_pytest")
    if not isinstance(focused, dict):
        return "UNKNOWN"
    focused_object = cast(dict[str, Any], focused)
    focused_status = rs5_focused_check(focused_object)
    if focused_status is False:
        return "FAIL"
    if focused_status is None:
        return "UNKNOWN"
    return "UNKNOWN"  # This summary intentionally does not fabricate other checks.


def test_full_pass_aggregates_groups_and_matches_rs5_focused_contract() -> None:
    result = summarize_envelope(
        envelope(
            [
                group(index=0, total=2, collected=3, selected=2, started=2, completed=2),
                group(index=1, total=2, collected=2, selected=2, started=2, completed=2),
            ]
        )
    )
    check = result["acceptance"]["focused_pytest"]
    assert check == {"exit": 0, "passed": 4, "failed": 0, "skipped": 0, "errors": 0}
    assert result["totals"]["selected"] == 4
    assert result["summary_complete"] is True
    assert result["execution_status"] == "PASS"
    assert (
        result["count_semantics"]["cross_group_duplicate_items"] == "not_identifiable_from_counts"
    )
    assert rs5_focused_check(check) is True
    assert rs5_acceptance_status(result["acceptance"]) == "UNKNOWN"


def test_skip_xfail_and_xpass_remain_distinct() -> None:
    record = group(
        selected=4,
        collected=4,
        started=4,
        completed=4,
        passed=1,
        skipped=1,
        xfailed=1,
        xpassed=1,
    )
    result = summarize_envelope(envelope([record]))
    assert result["totals"]["passed"] == 1
    assert result["totals"]["skipped"] == 1
    assert result["totals"]["xfailed"] == 1
    assert result["totals"]["xpassed"] == 1
    assert result["execution_status"] == "PASS"


def test_setup_and_teardown_errors_can_overlap_with_call_failure() -> None:
    result = summarize_envelope(
        envelope(
            [
                group(
                    exit_code=1,
                    selected=1,
                    collected=1,
                    started=1,
                    completed=1,
                    passed=0,
                    failed=1,
                    errors=1,
                )
            ],
            wrapper_exit=1,
        )
    )
    check = result["acceptance"]["focused_pytest"]
    assert check["failed"] == 1
    assert check["errors"] == 1
    assert result["totals"]["failed"] == 1
    assert result["totals"]["errors"] == 1
    assert rs5_focused_check(check) is False


def test_explicit_failure_wins_over_missing_count_fields() -> None:
    failing = group(
        exit_code=1,
        selected=2,
        collected=2,
        started=2,
        completed=2,
        passed=0,
        failed=1,
    )
    record = failing["record"]
    del record["passed"]
    result = summarize_envelope(envelope([failing], wrapper_exit=1))
    check = result["acceptance"]["focused_pytest"]
    assert check["failed"] == 1
    assert check["passed"] is None
    assert result["summary_complete"] is False
    assert rs5_focused_check(check) is False
    assert rs5_acceptance_status(result["acceptance"]) == "FAIL"


def test_missing_group_cannot_become_pass() -> None:
    result = summarize_envelope(envelope([group()], group_count=2))
    check = result["acceptance"]["focused_pytest"]
    assert result["summary_complete"] is False
    assert result["totals"]["passed"] is None
    assert check["passed"] is None
    assert check["failed"] is None
    assert rs5_focused_check(check) is None


def test_duplicate_group_index_is_incomplete() -> None:
    result = summarize_envelope(
        envelope([group(index=0, total=2), group(index=0, total=2)], group_count=2)
    )
    assert "duplicate_group_index" in result["issues"]
    assert result["summary_complete"] is False
    assert result["acceptance"]["focused_pytest"]["passed"] is None


def test_unordered_but_contiguous_group_indexes_are_complete() -> None:
    result = summarize_envelope(
        envelope(
            [
                group(index=1, total=2),
                group(index=0, total=2),
            ]
        )
    )
    assert result["summary_complete"] is True
    assert result["execution_status"] == "PASS"


@pytest.mark.parametrize(
    ("bad_index", "expected_issue"),
    [
        (-1, "invalid_group_index"),
        (True, "invalid_group_index"),
        (2, "group_index_partition_gap"),
    ],
)
def test_invalid_group_index_cannot_become_complete(bad_index: object, expected_issue: str) -> None:
    item = group(index=0, total=1)
    item["record"]["group_index"] = bad_index
    result = summarize_envelope(envelope([item]))
    assert result["summary_complete"] is False
    if expected_issue == "invalid_group_index":
        assert expected_issue in result["groups"][0]["issues"]
    else:
        assert expected_issue in result["issues"]


@pytest.mark.parametrize(
    ("overrides", "expected_issue"),
    [
        ({"collected": 1, "selected": 2}, "selected_exceeds_collected"),
        ({"passed": 3}, "passed_exceeds_completed"),
        ({"started": 1}, "completed_exceeds_started"),
        ({"collection_errors": 1}, "collection_errors_exceed_errors"),
    ],
)
def test_contradictory_count_fields_are_not_complete(
    overrides: dict[str, int], expected_issue: str
) -> None:
    item = group()
    item["record"].update(overrides)
    result = summarize_envelope(envelope([item]))
    assert result["summary_complete"] is False
    assert expected_issue in result["groups"][0]["issues"]
    assert result["acceptance"]["focused_pytest"]["passed"] is None


def test_complete_group_with_zero_outcomes_for_completed_items_is_incomplete() -> None:
    item = group(completed=2, passed=0)
    result = summarize_envelope(envelope([item]))

    assert result["summary_complete"] is False
    assert result["execution_status"] == "UNKNOWN"
    assert "outcome_counts_below_completed" in result["groups"][0]["issues"]
    assert all(value is None for value in result["totals"].values())
    assert rs5_acceptance_status(result["acceptance"]) == "UNKNOWN"


@pytest.mark.parametrize(
    ("field", "value", "expected_issue"),
    [
        ("passed", 3, "outcome_count_exceeds_completed:passed"),
        ("failed", 3, "outcome_count_exceeds_completed:failed"),
        ("skipped", 3, "outcome_count_exceeds_completed:skipped"),
        ("xfailed", 3, "outcome_count_exceeds_completed:xfailed"),
        ("xpassed", 3, "outcome_count_exceeds_completed:xpassed"),
        ("errors", 3, "outcome_count_exceeds_completed:item_errors"),
    ],
)
def test_complete_group_rejects_each_outcome_count_above_completed(
    field: str, value: int, expected_issue: str
) -> None:
    item = group(completed=2)
    cast(dict[str, Any], item["record"])[field] = value
    result = summarize_envelope(envelope([item]))

    assert result["summary_complete"] is False
    assert expected_issue in result["groups"][0]["issues"]
    assert all(value is None for value in result["totals"].values())


def test_collection_errors_are_removed_before_item_error_bound_check() -> None:
    item = group(completed=2, passed=2, errors=5, collection_errors=5)
    result = summarize_envelope(envelope([item]))

    assert result["groups"][0]["record_status"] == "COMPLETE"
    assert result["summary_complete"] is True
    assert result["totals"]["errors"] == 5


def test_outcome_counts_must_cover_completed_items_without_being_equal() -> None:
    item = group(
        exit_code=1,
        completed=2,
        passed=1,
        failed=1,
        skipped=1,
        errors=1,
        collection_errors=0,
    )
    result = summarize_envelope(envelope([item], wrapper_exit=1))

    assert result["groups"][0]["record_status"] == "COMPLETE"
    assert result["summary_complete"] is True
    assert result["execution_status"] == "FAIL"
    assert result["totals"]["passed"] == 1
    assert result["totals"]["failed"] == 1
    assert result["totals"]["errors"] == 1


def test_large_declared_group_count_uses_memory_for_observed_groups_only() -> None:
    item = group(index=0, total=1_000_000_000)
    tracemalloc.start()
    result = summarize_envelope(envelope([item], group_count=1_000_000_000))
    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak_bytes < 1_000_000
    assert result["summary_complete"] is False
    assert result["observed_group_count"] == 1
    assert result["expected_group_count"] == 1_000_000_000
    assert result["acceptance"]["focused_pytest"]["passed"] is None


def test_no_tests_exit_five_is_failure_not_empty_success() -> None:
    result = summarize_envelope(
        envelope(
            [
                group(
                    exit_code=5,
                    collected=0,
                    selected=0,
                    started=0,
                    completed=0,
                    passed=0,
                    complete=False,
                    incomplete_reasons=["pytest_selected_no_tests"],
                )
            ],
            wrapper_exit=5,
        )
    )
    assert result["summary_complete"] is False
    assert result["execution_status"] == "FAIL"
    assert rs5_focused_check(result["acceptance"]["focused_pytest"]) is False


def test_interrupted_group_preserves_unknown_counts_and_exit() -> None:
    interrupted = group(
        exit_code=-2,
        selected=4,
        started=2,
        completed=1,
        passed=1,
        failed=0,
        complete=False,
        incomplete_reasons=["selected_tests_did_not_all_finish"],
    )
    result = summarize_envelope(envelope([interrupted], wrapper_exit=-2))
    assert result["wrapper_exit_code"] == -2
    assert result["groups"][0]["counts"]["passed"] == 1
    assert result["groups"][0]["counts"]["selected"] == 4
    assert result["summary_complete"] is False
    assert result["execution_status"] == "FAIL"
    assert result["totals"]["passed"] is None


def test_wrapper_child_exit_conflict_is_unknown_not_pass() -> None:
    result = summarize_envelope(
        envelope(
            [
                group(
                    exit_code=1,
                    selected=1,
                    collected=1,
                    started=1,
                    completed=1,
                    passed=1,
                    errors=1,
                )
            ],
            wrapper_exit=0,
        )
    )
    assert "wrapper_child_exit_conflict" in result["issues"]
    check = result["acceptance"]["focused_pytest"]
    assert check["exit"] == 0
    assert check["passed"] is None
    assert rs5_focused_check(check) is False


def test_mixed_execution_ids_are_rejected_without_echoing_other_data() -> None:
    result = summarize_envelope(envelope([group(execution_id="run-b")], execution_id="run-a"))
    assert "mixed_execution_ids" in result["groups"][0]["issues"]
    assert result["summary_complete"] is False
    assert "run-b" not in json.dumps(result)


def test_observed_zero_is_distinct_from_historical_null() -> None:
    complete = summarize_envelope(
        envelope([group(passed=0, failed=1, exit_code=1)], wrapper_exit=1)
    )
    unknown = group()
    unknown["record"]["failed"] = None
    incomplete = summarize_envelope(envelope([unknown]))
    assert complete["groups"][0]["counts"]["passed"] == 0
    assert incomplete["groups"][0]["counts"]["failed"] is None
    assert "unknown_count:failed" in incomplete["groups"][0]["issues"]


@pytest.mark.parametrize("bad_count", [True, -1, 1.5, "2"])
def test_boolean_or_invalid_count_values_are_not_accepted(bad_count: object) -> None:
    item = group()
    item["record"]["passed"] = bad_count
    result = summarize_envelope(envelope([item]))
    assert result["groups"][0]["counts"]["passed"] is None
    assert "invalid_count:passed" in result["groups"][0]["issues"]
    assert result["acceptance"]["focused_pytest"]["passed"] is None


def test_json_duplicate_keys_are_rejected_by_cli_decoder() -> None:
    with pytest.raises(ValueError, match="duplicate_json_key"):
        parse_json_envelope('{"source":"a","source":"b"}')


def test_cli_reads_synthetic_envelope_and_emits_machine_summary(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(envelope([group()]))))
    assert main([]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["acceptance"]["focused_pytest"]["exit"] == 0
    assert "nodeid" not in json.dumps(output)
