from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from tools import msa_ranking_page_parity as parity

JsonObject = dict[str, Any]


def _row(
    strategy_id: str,
    *,
    version: str = "v1",
    name: str | None = None,
    run_id: str = "run-a",
    window: str = "FULL",
    lottery: str = "DAILY_539",
    structural_variant_id: str | None = None,
    successes: int | None = 3,
    evaluated: int | None = 10,
    rank: int | None = 1,
    rate: float | None = 0.3,
    baseline: float | None = 0.1,
    delta: float | None = 0.2,
    structural_gain: float | None = None,
    predictive_gain: float | None = None,
) -> JsonObject:
    row: JsonObject = {
        "lottery_type": lottery,
        "window": window,
        "strategy_id": strategy_id,
        "strategy_name": name or f"Strategy {strategy_id}",
        "strategy_version": version,
        "execution_version": "exec-a",
        "dataset_identity": "dataset-a",
        "run_id": run_id,
        "scope_status": "MANIFEST",
        "ticket_count": 1,
        "rank": rank,
        "successes": successes,
        "evaluated": evaluated,
        "missing": 0,
        "rate": rate,
        "baseline": baseline,
        "delta": delta,
        "structural_gain": structural_gain,
        "predictive_gain": predictive_gain,
    }
    if structural_variant_id is not None:
        row["structural_variant_id"] = structural_variant_id
    return row


def _page(row: JsonObject, **overrides: Any) -> JsonObject:
    result: JsonObject = {
        "strategy": f"{row['strategy_name']} ({row['strategy_id']})",
        "strategy_version": row["strategy_version"],
        "execution_version": row["execution_version"],
        "dataset_identity": row["dataset_identity"],
        "run_id": row["run_id"],
        "scope_status": row["scope_status"],
        "ticket_count": (
            "UNKNOWN" if row.get("ticket_count") is None else str(row["ticket_count"])
        ),
        "ticket_count_state": (
            "UNKNOWN_VISIBLE" if row.get("ticket_count") is None else "VALUE_VISIBLE"
        ),
        "rank": str(row["rank"]) if row["rank"] is not None else "—",
        "success": (
            "UNKNOWN"
            if row["evaluated"] == 0 or row["successes"] is None
            else str(row["successes"])
        ),
        "evaluated": "UNKNOWN" if row["evaluated"] is None else str(row["evaluated"]),
        "missing": "0",
        "rate": "UNKNOWN" if row["rate"] is None else f"{row['rate'] * 100:.2f}%",
        "baseline": ("UNKNOWN" if row["baseline"] is None else f"{row['baseline'] * 100:.2f}%"),
        "delta": "UNKNOWN" if row["delta"] is None else f"{row['delta'] * 100:.2f} pp",
    }
    result.update(overrides)
    return result


def _identified_page(row: JsonObject, **overrides: Any) -> JsonObject:
    result = _page(row)
    for field in (
        "strategy_version",
        "execution_version",
        "dataset_identity",
        "run_id",
        "scope_status",
    ):
        result[field] = row[field]
    if row.get("ticket_count") is None:
        result["ticket_count_state"] = "UNKNOWN_VISIBLE"
    else:
        result["ticket_count_state"] = "VALUE_VISIBLE"
    result.update(overrides)
    return result


def _weak_page(row: JsonObject) -> JsonObject:
    result = _page(row)
    for field in (
        "strategy_version",
        "execution_version",
        "dataset_identity",
        "run_id",
        "scope_status",
        "ticket_count_state",
    ):
        result.pop(field)
    return result


def _page_envelope(
    page_rows: list[JsonObject], lottery: str, window: str, **overrides: Any
) -> JsonObject:
    result: JsonObject = {
        "status": "PASS",
        "lottery_type": lottery,
        "window": window,
        "requested_scope": {"lottery_type": lottery, "window": window},
        "filters": {
            "selected_lottery": lottery,
            "selected_window": window,
            "ticket_count_filter": "ALL",
            "all_ticket_counts": True,
            "original_visibility": "SHOWN",
        },
        "items": page_rows,
        "issues": [],
        "truncation": {
            "dom_rows": len(page_rows),
            "visible_rows": len(page_rows),
            "captured_rows": len(page_rows),
            "hidden_rows": 0,
            "pagination_controls": 0,
            "server_side_completeness": "UNKNOWN",
            "viewport_scrolled": False,
        },
    }
    result.update(overrides)
    return result


def _compare(
    api_rows: list[JsonObject],
    page_rows: list[JsonObject],
    *,
    snapshot_rows: list[JsonObject] | None = None,
    lottery: str = "DAILY_539",
    window: str = "FULL",
    mode: str = "all",
    page_input: object | None = None,
    envelope: bool = True,
) -> JsonObject:
    actual_snapshot = api_rows if snapshot_rows is None else snapshot_rows
    actual_page: object = page_input
    if page_input is None:
        actual_page = _page_envelope(page_rows, lottery, window) if envelope else page_rows
    return parity.compare_files(
        {"rankings": {f"{lottery}/{window}": actual_snapshot}},
        {"lottery_type": lottery, "window": window, "items": api_rows},
        actual_page,
        lottery,
        window,
        mode,
    )


def test_unique_identity_passes_all_three_sources() -> None:
    api = _row("alpha")
    result = _compare([api], [_page(api)])
    assert result["status"] == "PASS"
    assert result["comparisons"]["api_acceptance"]["exact_identity_matches"] == 1
    assert result["comparisons"]["api_page"]["one_to_one_identity_matches"] == 1


def test_same_display_identity_with_complete_identity_matches_exact_versions() -> None:
    first = _row("alpha", version="v1", run_id="run-v1")
    second = _row("alpha", version="v2", run_id="run-v2")
    result = _compare([first, second], [_page(first), _page(second)], mode="api-page")
    assert result["status"] == "PASS"
    assert result["comparisons"]["api_page"]["one_to_one_identity_matches"] == 2
    assert result["comparisons"]["api_page"]["ambiguous_page_rows"] == 0
    assert result["comparisons"]["api_page"]["unmatched_api_rows"] == 0


def test_unparseable_page_identity_is_indeterminate_not_pass() -> None:
    alpha = _row("alpha")
    page = _page(alpha)
    page["strategy"] = "Strategy alpha (alpha) with unverified suffix"
    result = _compare([alpha], [page], mode="api-page")
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "INDETERMINATE"
    assert comparison["unparseable_page_rows"] == 1
    assert comparison["unmatched_api_rows"] == 1


def test_identity_labels_control_matching_when_numeric_values_are_equal() -> None:
    alpha = _row("alpha")
    beta = _row("beta")
    alpha_page = _page(alpha)
    beta_page = _page(beta)
    result = _compare([alpha, beta], [beta_page, alpha_page], mode="api-page")
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "PASS"
    assert comparison["one_to_one_identity_matches"] == 2
    assert comparison["metric_differences"] == 0


def test_api_row_missing_from_page_fails_even_if_the_remaining_metrics_match() -> None:
    alpha = _row("alpha")
    beta = _row("beta")
    result = _compare([alpha, beta], [_page(alpha)], mode="api-page")
    assert result["status"] == "FAIL"
    assert result["comparisons"]["api_page"]["unmatched_api_rows"] == 1


def test_duplicate_page_rows_for_one_api_identity_are_indeterminate() -> None:
    alpha = _row("alpha")
    result = _compare([alpha], [_page(alpha), _page(alpha)], mode="api-page")
    assert result["status"] == "INDETERMINATE"
    assert result["comparisons"]["api_page"]["duplicate_page_rows"] == 1


def test_duplicate_api_identity_is_not_accepted() -> None:
    alpha = _row("alpha")
    result = _compare([alpha, dict(alpha)], [_page(alpha)], mode="api-page")
    assert result["status"] == "INDETERMINATE"
    assert result["comparisons"]["api_page"]["duplicate_visible_api_identity_groups"] == 1


def test_hidden_structural_original_is_only_a_partial_page_projection() -> None:
    original = _row("alpha", name="Alpha")
    original["structural_variant_id"] = "alpha-layout"
    layout = _row("alpha-layout", name="Alpha layout")
    layout["structural_parent_id"] = "alpha"
    envelope = _page_envelope([_page(layout)], "DAILY_539", "FULL")
    envelope["filters"]["original_visibility"] = "HIDDEN"
    result = _compare(
        [original, layout],
        [_page(layout)],
        page_input=envelope,
    )
    assert result["status"] == "INDETERMINATE"
    page_result = result["comparisons"]["api_page"]
    assert page_result["visible_api_rows"] == 1
    assert page_result["hidden_structural_variants"] == 1
    assert result["comparisons"]["api_acceptance"]["acceptance_rows"] == 2
    assert any(
        item["reason"] == "PAGE_ORIGINALS_NOT_SHOWN" for item in result["page_capture"]["issues"]
    )


def test_shown_structural_original_and_layout_are_both_in_page_population() -> None:
    original = _row("alpha", name="Alpha")
    original["structural_variant_id"] = "alpha-layout"
    layout = _row("alpha-layout", name="Alpha layout")
    layout["structural_parent_id"] = "alpha"
    pages = [_page(original), _page(layout)]
    envelope = _page_envelope(pages, "DAILY_539", "FULL")

    result = _compare(
        [original, layout],
        pages,
        mode="api-page",
        page_input=envelope,
    )

    assert result["status"] == "PASS"
    page_result = result["comparisons"]["api_page"]
    assert page_result["visible_api_rows"] == 2
    assert page_result["one_to_one_identity_matches"] == 2
    assert page_result["unmatched_api_rows"] == 0
    assert page_result["unmatched_page_rows"] == 0


@pytest.mark.parametrize("missing", ["original", "layout"])
def test_shown_structural_pair_missing_either_page_row_fails(missing: str) -> None:
    original = _row("alpha", name="Alpha")
    original["structural_variant_id"] = "alpha-layout"
    layout = _row("alpha-layout", name="Alpha layout")
    layout["structural_parent_id"] = "alpha"
    api_rows = [original, layout]
    missing_id = "alpha" if missing == "original" else "alpha-layout"
    page_rows = [_page(row) for row in api_rows if row["strategy_id"] != missing_id]

    result = _compare(api_rows, page_rows, mode="api-page")

    assert result["status"] == "FAIL"
    assert result["comparisons"]["api_page"]["unmatched_api_rows"] == 1


def test_shown_structural_original_metric_mismatch_fails() -> None:
    original = _row("alpha", name="Alpha")
    original["structural_variant_id"] = "alpha-layout"
    layout = _row("alpha-layout", name="Alpha layout")
    layout["structural_parent_id"] = "alpha"
    original_page = _page(original)
    original_page["rate"] = "99.00%"

    result = _compare(
        [original, layout],
        [original_page, _page(layout)],
        mode="api-page",
    )

    assert result["status"] == "FAIL"
    assert any(item["field"] == "rate" for item in result["comparisons"]["api_page"]["differences"])


def test_shown_structural_pair_with_duplicate_page_row_cannot_pass() -> None:
    original = _row("alpha", name="Alpha")
    original["structural_variant_id"] = "alpha-layout"
    layout = _row("alpha-layout", name="Alpha layout")
    layout["structural_parent_id"] = "alpha"
    result = _compare(
        [original, layout],
        [_page(original), _page(original), _page(layout)],
        mode="api-page",
    )

    assert result["status"] == "INDETERMINATE"
    assert result["comparisons"]["api_page"]["duplicate_page_rows"] == 1


def test_structural_relation_mismatch_makes_page_capture_partial() -> None:
    original = _row("alpha", name="Alpha")
    original["structural_variant_id"] = "alpha-layout"
    layout = _row("alpha-layout", name="Alpha layout")
    layout["structural_parent_id"] = "someone-else"
    result = _compare([original, layout], [_page(original), _page(layout)], mode="api-page")

    assert result["status"] == "INDETERMINATE"
    assert any(
        item["reason"] == "PAGE_STRUCTURAL_RELATION_INVALID"
        for item in result["page_capture"]["issues"]
    )


def test_structural_rows_without_visibility_metadata_cannot_pass() -> None:
    original = _row("alpha", name="Alpha")
    original["structural_variant_id"] = "alpha-layout"
    layout = _row("alpha-layout", name="Alpha layout")
    layout["structural_parent_id"] = "alpha"
    envelope = _page_envelope([_page(original), _page(layout)], "DAILY_539", "FULL")
    envelope["filters"].pop("original_visibility")

    result = _compare(
        [original, layout],
        [_page(original), _page(layout)],
        mode="api-page",
        page_input=envelope,
    )

    assert result["status"] == "INDETERMINATE"
    assert any(
        item["reason"] == "PAGE_ORIGINAL_VISIBILITY_MISSING_OR_INVALID"
        for item in result["page_capture"]["issues"]
    )


def test_hidden_visibility_with_original_row_in_capture_is_contradictory() -> None:
    original = _row("alpha", name="Alpha")
    original["structural_variant_id"] = "alpha-layout"
    layout = _row("alpha-layout", name="Alpha layout")
    layout["structural_parent_id"] = "alpha"
    envelope = _page_envelope([_page(original), _page(layout)], "DAILY_539", "FULL")
    envelope["filters"]["original_visibility"] = "HIDDEN"

    result = _compare(
        [original, layout],
        [_page(original), _page(layout)],
        mode="api-page",
        page_input=envelope,
    )

    assert result["status"] == "INDETERMINATE"
    assert any(
        item["reason"] == "PAGE_ORIGINALS_VISIBLE_WHILE_HIDDEN"
        for item in result["page_capture"]["issues"]
    )


def test_null_metrics_are_distinct_from_zero_with_no_denominator() -> None:
    empty = _row(
        "alpha",
        successes=None,
        evaluated=0,
        rank=None,
        rate=None,
        baseline=None,
        delta=None,
    )
    page = _page(empty)
    page["rank"] = "—"
    page["success"] = "UNKNOWN"
    page["evaluated"] = "0"
    page["rate"] = "0.00%"
    result = _compare([empty], [page], mode="api-page")
    assert result["status"] == "FAIL"
    difference = result["comparisons"]["api_page"]["differences"]
    assert any(item.get("field") == "rate" for item in difference)


def test_explicit_null_ticket_count_matches_only_explicit_unranked_page_row() -> None:
    api = _row(
        "alpha",
        lottery="BIG_LOTTO",
        successes=0,
        evaluated=0,
        rank=None,
        rate=None,
        baseline=None,
        delta=None,
    )
    api["ticket_count"] = None
    page = _identified_page(
        api,
        success="UNKNOWN",
        evaluated="0",
        ticket_count="UNKNOWN",
        structural_gain="UNKNOWN",
        predictive_gain="UNKNOWN",
    )
    result = _compare([api], [page], lottery="BIG_LOTTO", mode="api-page")
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "PASS"
    assert comparison["one_to_one_identity_matches"] == 1
    assert comparison["matched_explicit_null_ticket_rows"] == 1


def test_null_ticket_count_does_not_accept_missing_or_ranked_api_evidence() -> None:
    missing = _row("missing")
    missing.pop("ticket_count")
    missing_page = _page(missing)
    missing_result = _compare([missing], [missing_page], mode="api-page")
    assert missing_result["status"] == "INDETERMINATE"
    assert missing_result["comparisons"]["api_page"]["invalid_api_rows"][0]["reason"] == (
        "MISSING_TICKET_COUNT_FIELD"
    )

    complete_unranked = _row("missing-evidence", successes=0, evaluated=0, rank=None, rate=None)
    complete_unranked["ticket_count"] = None
    missing_unranked_evidence = dict(complete_unranked)
    missing_unranked_evidence.pop("evaluated")
    missing_evidence_result = _compare(
        [missing_unranked_evidence], [_identified_page(complete_unranked)], mode="api-page"
    )
    assert missing_evidence_result["status"] == "INDETERMINATE"
    assert missing_evidence_result["comparisons"]["api_page"]["invalid_api_rows"][0]["reason"] == (
        "NULL_TICKET_COUNT_MISSING_UNRANKED_EVIDENCE"
    )

    for overrides in ({"rank": 1}, {"evaluated": 1}, {"rate": 0.2}):
        ranked = _row("ranked", successes=0, evaluated=0, rank=None, rate=None)
        ranked["ticket_count"] = None
        ranked.update(overrides)
        result = _compare([ranked], [_identified_page(ranked)], mode="api-page")
        assert result["status"] == "INDETERMINATE"
        assert result["comparisons"]["api_page"]["invalid_api_rows"][0]["reason"] == (
            "NULL_TICKET_COUNT_NOT_UNRANKED"
        )


def test_null_ticket_count_rejects_weak_or_unknown_source_identity() -> None:
    api = _row("alpha", successes=0, evaluated=0, rank=None, rate=None)
    api["ticket_count"] = None
    weak_page = _weak_page(api)
    result = _compare([api], [weak_page], mode="api-page")
    assert result["status"] == "INDETERMINATE"
    assert result["comparisons"]["api_page"]["one_to_one_identity_matches"] == 0

    complete_page_without_ticket_state = _identified_page(api)
    complete_page_without_ticket_state.pop("ticket_count_state")
    missing_state = _compare([api], [complete_page_without_ticket_state], mode="api-page")
    assert missing_state["status"] == "INDETERMINATE"
    assert missing_state["comparisons"]["api_page"]["one_to_one_identity_matches"] == 0


def test_zero_ticket_count_is_not_treated_as_null_and_bool_is_invalid() -> None:
    zero = _row("zero")
    zero["ticket_count"] = 0
    zero_page = _page(zero)
    result = _compare([zero], [zero_page], mode="api-page")
    assert result["status"] == "PASS"
    assert result["comparisons"]["api_page"]["matched_explicit_null_ticket_rows"] == 0

    boolean = _row("boolean")
    boolean["ticket_count"] = True
    invalid = _compare([boolean], [_page(boolean)], mode="api-page")
    assert invalid["status"] == "INDETERMINATE"
    assert invalid["comparisons"]["api_page"]["invalid_api_rows"][0]["reason"] == (
        "INVALID_TICKET_COUNT"
    )

    positive = _row("positive")
    unknown_page = _identified_page(
        positive, ticket_count="UNKNOWN", ticket_count_state="UNKNOWN_VISIBLE"
    )
    unknown_source_result = _compare([positive], [unknown_page], mode="api-page")
    assert unknown_source_result["status"] == "INDETERMINATE"
    assert unknown_source_result["comparisons"]["api_page"]["one_to_one_identity_matches"] == 0


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("execution_version", "UNKNOWN", "UNKNOWN_EXECUTION_VERSION"),
        ("dataset_identity", "   ", "INVALID_OR_MISSING_DATASET_IDENTITY"),
        ("strategy_version", None, "INVALID_OR_MISSING_STRATEGY_VERSION"),
    ],
)
def test_unknown_or_blank_required_api_identity_is_isolated(
    field: str, value: object, reason: str
) -> None:
    api = _row("alpha")
    api[field] = value
    result = _compare([api], [_page(api)], mode="api-page")
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "INDETERMINATE"
    assert comparison["invalid_api_rows"][0]["reason"] == reason


def test_page_display_label_without_complete_identity_is_not_a_match() -> None:
    api = _row("alpha")
    result = _compare([api], [_weak_page(api)], mode="api-page")
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "INDETERMINATE"
    assert comparison["one_to_one_identity_matches"] == 0
    assert comparison["invalid_page_rows"][0]["reason"] == (
        "MISSING_PAGE_IDENTITY_STRATEGY_VERSION"
    )


def test_page_unknown_execution_version_is_not_matched_to_an_api_run() -> None:
    api = _row("alpha")
    page = _identified_page(api, execution_version="UNKNOWN")
    result = _compare([api], [page], mode="api-page")
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "INDETERMINATE"
    assert comparison["one_to_one_identity_matches"] == 0
    assert comparison["invalid_page_rows"][0]["reason"] == ("UNKNOWN_PAGE_EXECUTION_VERSION")


@pytest.mark.parametrize(
    ("scenario", "expected_reason"),
    [
        ("status", "PAGE_CAPTURE_STATUS_NOT_PASS"),
        ("reported_issue", "PAGE_CAPTURE_REPORTED_ISSUES"),
        ("scope", "PAGE_REQUESTED_SCOPE_MISMATCH"),
        ("ticket_filter", "PAGE_TICKET_FILTER_NOT_ALL"),
        ("originals_hidden", "PAGE_ORIGINALS_NOT_SHOWN"),
        ("hidden_row", "PAGE_ROWS_HIDDEN_OR_TRUNCATED"),
        ("pagination", "PAGE_PAGINATION_PRESENT"),
        ("truncated", "PAGE_ROWS_HIDDEN_OR_TRUNCATED"),
    ],
)
def test_incomplete_page_capture_never_passes(scenario: str, expected_reason: str) -> None:
    api = _row("alpha")
    page = _page(api)
    envelope = _page_envelope([page], "DAILY_539", "FULL")
    if scenario == "status":
        envelope["status"] = "INDETERMINATE"
    elif scenario == "reported_issue":
        envelope["issues"] = [{"code": "PAGE_LOADING"}]
    elif scenario == "scope":
        envelope["requested_scope"]["window"] = "RECENT_50"
    elif scenario == "ticket_filter":
        envelope["filters"]["ticket_count_filter"] = "1"
    elif scenario == "originals_hidden":
        envelope["filters"]["original_visibility"] = "HIDDEN"
    elif scenario == "hidden_row":
        envelope["truncation"]["hidden_rows"] = 1
    elif scenario == "pagination":
        envelope["truncation"]["pagination_controls"] = 1
    elif scenario == "truncated":
        envelope["truncation"]["captured_rows"] = 0

    result = _compare([api], [page], mode="api-page", page_input=envelope)
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "INDETERMINATE"
    assert result["page_capture"]["status"] == "PARTIAL_OR_UNVERIFIED"
    assert any(item["reason"] == expected_reason for item in result["page_capture"]["issues"])
    assert comparison["one_to_one_identity_matches"] == 1


def test_legacy_page_rows_remain_readable_but_cannot_claim_complete_pass() -> None:
    api = _row("alpha")
    result = _compare([api], [_page(api)], mode="api-page", envelope=False)
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "INDETERMINATE"
    assert result["page_capture"]["status"] == "UNVERIFIED"
    assert comparison["one_to_one_identity_matches"] == 1
    assert comparison["differences"][0]["reason"] == "PAGE_CAPTURE_ENVELOPE_MISSING"


def test_not_applicable_original_toggle_depends_on_structural_rows() -> None:
    api = _row("alpha")
    page = _page(api)
    no_toggle = _page_envelope([page], "DAILY_539", "FULL")
    no_toggle["filters"]["original_visibility"] = "NOT_APPLICABLE"
    ordinary = _compare([api], [page], mode="api-page", page_input=no_toggle)
    assert ordinary["status"] == "PASS"

    structural_original = _row("alpha")
    structural_original["structural_parent_id"] = "alpha-structural"
    structural_page = _page(structural_original)
    no_toggle_with_original = _page_envelope([structural_page], "DAILY_539", "FULL")
    no_toggle_with_original["filters"]["original_visibility"] = "NOT_APPLICABLE"
    partial = _compare(
        [structural_original],
        [structural_page],
        mode="api-page",
        page_input=no_toggle_with_original,
    )
    assert partial["status"] == "INDETERMINATE"
    assert any(
        item["reason"] == "PAGE_ORIGINALS_NOT_SHOWN" for item in partial["page_capture"]["issues"]
    )


def test_page_capture_envelope_requires_items_array() -> None:
    api = _row("alpha")
    envelope = _page_envelope([], "DAILY_539", "FULL")
    envelope.pop("items")
    result = _compare([api], [], mode="api-page", page_input=envelope)
    assert result["status"] == "INDETERMINATE"
    assert result["page_capture"]["issues"][0]["reason"] == ("PAGE_ITEMS_MISSING_OR_INVALID")


def test_known_metric_mismatch_survives_partial_capture_diagnostics() -> None:
    api = _row("alpha")
    page = _page(api, delta="9.00 pp")
    envelope = _page_envelope(
        [page], "DAILY_539", "FULL", status="INDETERMINATE", issues=[{"code": "PAGE_LOADING"}]
    )
    result = _compare([api], [page], mode="api-page", page_input=envelope)
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "FAIL"
    assert any(
        item.get("field") == "delta" and item["reason"] == "PAGE_METRIC_MISMATCH"
        for item in comparison["differences"]
    )
    assert any(
        item["reason"] == "PAGE_CAPTURE_STATUS_NOT_PASS" for item in comparison["differences"]
    )


def test_big_lotto_gains_use_percentage_points_and_preserve_nulls() -> None:
    api = _row(
        "alpha",
        lottery="BIG_LOTTO",
        rate=0.25,
        baseline=0.1,
        delta=0.0,
        structural_gain=0.02,
        predictive_gain=-0.005,
    )
    page = _identified_page(
        api,
        rate="25.00%",
        baseline="10.00%",
        delta="0.00 pp",
        structuralGain="2.00 pp",
        predictiveGain="-0.50 pp",
    )
    result = _compare([api], [page], lottery="BIG_LOTTO", mode="api-page")
    assert result["status"] == "PASS"

    wrong_unit = dict(page, structuralGain="2.00%")
    mismatch = _compare([api], [wrong_unit], lottery="BIG_LOTTO", mode="api-page")
    assert mismatch["status"] == "FAIL"
    assert any(
        item.get("field") == "structural_gain"
        for item in mismatch["comparisons"]["api_page"]["differences"]
    )


def test_null_big_lotto_gain_remains_unknown_not_zero() -> None:
    api = _row("alpha", lottery="BIG_LOTTO", structural_gain=0.0, predictive_gain=None)
    page = _identified_page(api, structuralGain="0.00 pp", predictiveGain="UNKNOWN")
    result = _compare([api], [page], lottery="BIG_LOTTO", mode="api-page")
    assert result["status"] == "PASS"


def test_null_ticket_page_wrong_window_is_rejected() -> None:
    api = _row("alpha", lottery="BIG_LOTTO", successes=0, evaluated=0, rank=None, rate=None)
    api["ticket_count"] = None
    page = _identified_page(api, window="RECENT_50")
    result = _compare([api], [page], lottery="BIG_LOTTO", mode="api-page")
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "INDETERMINATE"
    assert comparison["invalid_page_rows"] == [
        {"row": 0, "reason": "PAGE_ROW_WINDOW_SCOPE_MISMATCH"}
    ]


def test_null_ticket_rows_with_same_name_across_runs_match_by_complete_identity() -> None:
    unranked = _row("alpha", run_id="run-null", successes=0, evaluated=0, rank=None, rate=None)
    unranked["ticket_count"] = None
    ranked = _row("alpha", run_id="run-positive", name="Strategy alpha")
    rows = [unranked, ranked]
    pages = [_identified_page(unranked), _identified_page(ranked)]
    result = _compare(rows, pages, mode="api-page")
    comparison = result["comparisons"]["api_page"]
    assert result["status"] == "PASS"
    assert comparison["one_to_one_identity_matches"] == 2
    assert comparison["matched_explicit_null_ticket_rows"] == 1


def test_empty_scope_is_indeterminate_not_vacuously_passed() -> None:
    result = _compare([], [], mode="all")
    assert result["status"] == "INDETERMINATE"
    assert result["comparisons"]["api_page"]["status"] == "INDETERMINATE"


def test_diagnostics_keep_a_bounded_sample_and_omitted_count() -> None:
    alpha = _row("alpha")
    beta = _row("beta")
    changed_alpha = _row(
        "alpha", successes=4, evaluated=11, rank=2, rate=0.4, baseline=0.2, delta=0.3
    )
    changed_beta = _row(
        "beta", successes=5, evaluated=12, rank=3, rate=0.5, baseline=0.25, delta=0.4
    )
    result = _compare(
        [alpha, beta],
        [_page(alpha), _page(beta)],
        snapshot_rows=[changed_alpha, changed_beta],
        mode="api-acceptance",
    )
    comparison = result["comparisons"]["api_acceptance"]
    assert result["status"] == "FAIL"
    assert len(comparison["differences"]) == parity.DIFFERENCE_SAMPLE_LIMIT
    assert comparison["omitted_differences"] == 2


def test_api_window_mismatch_is_rejected() -> None:
    alpha = _row("alpha", window="FULL")
    with pytest.raises(parity.InputError, match="API response scope"):
        parity.compare_files(
            {"rankings": {"DAILY_539/FULL": [alpha]}},
            {"lottery_type": "DAILY_539", "window": "RECENT_50", "items": [alpha]},
            [_page(alpha)],
            "DAILY_539",
            "FULL",
            "all",
        )


def test_acceptance_identity_mismatch_and_metric_difference_are_separate() -> None:
    api = _row("alpha", successes=3)
    acceptance = _row("alpha", successes=4)
    result = _compare([api], [_page(api)], snapshot_rows=[acceptance], mode="api-acceptance")
    comparison = result["comparisons"]["api_acceptance"]
    assert result["status"] == "FAIL"
    assert comparison["exact_identity_matches"] == 1
    assert comparison["differences"][0]["reason"] == "API_ACCEPTANCE_VALUE_MISMATCH"


def test_big_lotto_requires_page_gain_metrics_when_not_exposed() -> None:
    api = _row(
        "alpha",
        lottery="BIG_LOTTO",
        structural_gain=0.02,
        predictive_gain=0.03,
    )
    result = _compare(
        [api],
        [_page(api)],
        lottery="BIG_LOTTO",
        mode="api-page",
    )
    assert result["status"] == "INDETERMINATE"
    assert result["comparisons"]["api_page"]["missing_required_page_metrics"] == 2


def test_cli_reads_explicit_files_and_reports_machine_readable_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api = _row("alpha")
    files: dict[str, object] = {
        "snapshot.json": {"rankings": {"DAILY_539/FULL": [api]}},
        "api.json": {"lottery_type": "DAILY_539", "window": "FULL", "items": [api]},
        "page.json": _page_envelope([_page(api)], "DAILY_539", "FULL"),
    }
    paths: dict[str, Path] = {}
    for name, value in files.items():
        path = tmp_path / name
        path.write_text(json.dumps(value), encoding="utf-8")
        paths[name] = path
    rc = parity.main(
        [
            "--snapshot",
            str(paths["snapshot.json"]),
            "--api",
            str(paths["api.json"]),
            "--page",
            str(paths["page.json"]),
            "--lottery",
            "DAILY_539",
            "--window",
            "FULL",
            "--mode",
            "all",
        ]
    )
    output = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert output["status"] == "PASS"
