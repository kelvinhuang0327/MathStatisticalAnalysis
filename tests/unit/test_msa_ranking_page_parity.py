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


def _compare(
    api_rows: list[JsonObject],
    page_rows: list[JsonObject],
    *,
    snapshot_rows: list[JsonObject] | None = None,
    lottery: str = "DAILY_539",
    window: str = "FULL",
    mode: str = "all",
) -> JsonObject:
    actual_snapshot = api_rows if snapshot_rows is None else snapshot_rows
    return parity.compare_files(
        {"rankings": {f"{lottery}/{window}": actual_snapshot}},
        {"lottery_type": lottery, "window": window, "items": api_rows},
        page_rows,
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


def test_same_display_identity_with_multiple_versions_is_ambiguous() -> None:
    first = _row("alpha", version="v1", run_id="run-v1")
    second = _row("alpha", version="v2", run_id="run-v2")
    result = _compare([first, second], [_page(first), _page(second)], mode="api-page")
    assert result["status"] == "INDETERMINATE"
    assert result["comparisons"]["api_page"]["ambiguous_page_rows"] == 2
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


def test_structural_variant_is_hidden_from_page_population_but_in_acceptance() -> None:
    visible = _row("alpha")
    hidden = _row("alpha-layout", structural_variant_id="alpha-layout")
    result = _compare([visible, hidden], [_page(visible)])
    assert result["status"] == "PASS"
    page_result = result["comparisons"]["api_page"]
    assert page_result["visible_api_rows"] == 1
    assert page_result["hidden_structural_variants"] == 1
    assert result["comparisons"]["api_acceptance"]["acceptance_rows"] == 2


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
        "page.json": [_page(api)],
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
