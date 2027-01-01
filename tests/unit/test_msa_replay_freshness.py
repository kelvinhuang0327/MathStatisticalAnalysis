from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from tools.msa_replay_freshness import InputError, build_report

LOTTERY = "BIG_LOTTO"
STRATEGY = "fixture_strategy"
VERSION = "v1"
EXECUTION = "exec-a"
DATA = "dataset-a"
RUN = "run-a"
WINDOW = "FULL"
TICKETS = 3


def test_rankings_window_requires_selection_and_preserves_identity(tmp_path: Path) -> None:
    item = identity()
    item["target_ids"] = ["110000001"]
    source = write_json(
        tmp_path / "multi.json", {"rankings": {"BIG_LOTTO/FULL": [item], "DAILY_539/FULL": []}}
    )
    with pytest.raises(InputError, match="ranking-key"):
        build_report(ranking_snapshot_path=source)
    report = build_report(ranking_snapshot_path=source, ranking_key="BIG_LOTTO/FULL")
    assert report["ranking_key"] == "BIG_LOTTO/FULL"
    assert report["strategy_count"] == 1
    with pytest.raises(InputError, match="ranking-key"):
        build_report(ranking_snapshot_path=source, ranking_key="BIG_LOTTO/OTHER")


def test_rankings_rejects_conflicts_and_invalid_provenance(tmp_path: Path) -> None:
    item = identity()
    source = write_json(tmp_path / "multi.json", {"rankings": {"BIG_LOTTO/FULL": [item, item]}})
    with pytest.raises(InputError, match="duplicate ranking identity"):
        build_report(ranking_snapshot_path=source, ranking_key="BIG_LOTTO/FULL")
    item["lottery_type"] = "DAILY_539"
    write_json(source, {"rankings": {"BIG_LOTTO/FULL": [item]}})
    with pytest.raises(InputError, match="conflicts"):
        build_report(ranking_snapshot_path=source, ranking_key="BIG_LOTTO/FULL")
    write_json(
        source,
        {
            "rankings": {"BIG_LOTTO/FULL": []},
            "provenance": {
                "version": 1,
                "mode": "standard",
                "revision": "0" * 40,
                "bounds": {"BIG_LOTTO": 10},
                "fingerprints": {"BIG_LOTTO/FULL": "a" * 64},
            },
        },
    )
    with pytest.raises(InputError, match="provenance"):
        build_report(ranking_snapshot_path=source, ranking_key="BIG_LOTTO/FULL")


def test_strict_window_matches_legacy_projection(tmp_path: Path) -> None:
    first = identity()
    first["target_ids"] = ["110000001"]
    first["success_rate"] = 0.8
    second = identity(strategy_version="v2")
    second["target_ids"] = ["110000002"]
    legacy = write_json(
        tmp_path / "legacy.json",
        {"lottery_type": "BIG_LOTTO", "window": "FULL", "items": [first, second]},
    )
    multi = write_json(
        tmp_path / "strict.json",
        {
            "rankings": {"BIG_LOTTO/FULL": [first, second]},
            "provenance": {
                "version": 1,
                "mode": "experiment",
                "revision": "0" * 40,
                "bounds": {"BIG_LOTTO": 115000011},
                "fingerprints": {"BIG_LOTTO/FULL": "a" * 64},
            },
        },
    )
    left = build_report(ranking_snapshot_path=legacy)
    right = build_report(ranking_snapshot_path=multi, ranking_key="BIG_LOTTO/FULL")
    assert [s["identity"] for s in left["strategies"]] == [
        s["identity"] for s in right["strategies"]
    ]
    assert "success_rate" not in json.dumps(right)


def test_rankings_reject_duplicate_json_keys(tmp_path: Path) -> None:
    source = tmp_path / "dup.json"
    source.write_text('{"rankings":{"BIG_LOTTO/FULL":[],"BIG_LOTTO/FULL":[]}}')
    with pytest.raises(InputError, match="duplicate JSON key"):
        build_report(ranking_snapshot_path=source, ranking_key="BIG_LOTTO/FULL")


def identity(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "lottery_type": LOTTERY,
        "strategy_id": STRATEGY,
        "strategy_version": VERSION,
        "execution_version": EXECUTION,
        "data_identity": DATA,
        "run_id": RUN,
        "window": WINDOW,
        "ticket_count": TICKETS,
    }
    value.update(overrides)
    return value


def write_json(path: Path, value: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def make_roster(
    draw_ids: list[str],
    *,
    selection_end: str | None = None,
    latest_available: str | None = None,
    latest_result: str | None = None,
) -> dict[str, Any]:
    end = selection_end or draw_ids[-1]
    return {
        "schema_version": 1,
        "lottery_type": LOTTERY,
        "draw_ids": draw_ids,
        "scope": {
            "type": "EXPERIMENT",
            "boundary_status": "LEGAL",
            "selection_end_draw_id": end,
            "latest_available_draw_id": latest_available or end,
            "latest_result_draw_id": latest_result or end,
        },
    }


def stage_doc(
    stage: str,
    draw_ids: list[str],
    *,
    identity_overrides: dict[str, Any] | None = None,
    observed_at: str = "2026-12-01T00:00:00+00:00",
    repeated: int = 1,
) -> dict[str, Any]:
    row = identity(**(identity_overrides or {}))
    row["draw_ids"] = draw_ids
    row["observed_at"] = observed_at
    return {"schema_version": 1, "stage": stage, "records": [row] * repeated}


def report_for(
    tmp_path: Path,
    *,
    roster: dict[str, Any] | None,
    evidence: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    roster_path = write_json(tmp_path / "roster.json", roster) if roster is not None else None
    stage_paths = tuple(
        (stage, write_json(tmp_path / f"{stage}.json", document))
        for stage, document in evidence.items()
    )
    return build_report(roster_path=roster_path, stage_evidence_paths=stage_paths)


def by_window(report: dict[str, Any], window: str = WINDOW) -> dict[str, Any]:
    return next(item for item in report["strategies"] if item["identity"]["window"] == window)


def test_110_vs_106_counts_four_missing_roster_periods(tmp_path: Path) -> None:
    draw_ids = [str(value) for value in range(101, 111)]
    draw_source = {
        "stage": "draw_source",
        "lottery_type": LOTTERY,
        "records": [
            {
                "lottery_type": LOTTERY,
                "data_identity": DATA,
                "draw_id": draw_id,
                "observed_at": "2026-12-01T00:00:00+00:00",
            }
            for draw_id in draw_ids
        ],
    }
    report = report_for(
        tmp_path,
        roster=make_roster(draw_ids),
        evidence={
            "draw_source": draw_source,
            "stage": stage_doc("stage", [str(value) for value in range(101, 107)]),
        },
    )
    strategy = by_window(report)
    layer = strategy["layers"]["stage"]
    assert layer["latest_observed_draw_id"] == "106"
    assert layer["latest_expected_draw_id"] == "110"
    assert layer["missing_draw_count"] == 4
    assert layer["first_missing_draw_id"] == "107"
    assert layer["missing_classification"]["potential_pipeline_delay_count"] == 4


def test_middle_gap_is_found_even_when_maximum_period_matches(tmp_path: Path) -> None:
    report = report_for(
        tmp_path,
        roster=make_roster(["101", "102", "103"]),
        evidence={"ranking": stage_doc("ranking", ["101", "103"])},
    )
    layer = by_window(report)["layers"]["ranking"]
    assert layer["latest_observed_draw_id"] == "103"
    assert layer["continuous_through_draw_id"] == "101"
    assert layer["missing_draw_count"] == 1
    assert layer["first_missing_draw_id"] == "102"


def test_cross_year_gaps_use_roster_membership_not_id_subtraction(tmp_path: Path) -> None:
    draw_ids = ["115000060", "115000061", "116000001", "116000002"]
    report = report_for(
        tmp_path,
        roster=make_roster(draw_ids),
        evidence={"stage": stage_doc("stage", [draw_ids[0], draw_ids[-1]])},
    )
    layer = by_window(report)["layers"]["stage"]
    assert layer["latest_observed_draw_id"] == "116000002"
    assert layer["continuous_through_draw_id"] == "115000060"
    assert layer["missing_draw_count"] == 2
    assert layer["first_missing_draw_id"] == "115000061"


def test_strategy_version_mismatch_stays_incomparable(tmp_path: Path) -> None:
    report = report_for(
        tmp_path,
        roster=make_roster(["101", "102"]),
        evidence={
            "stage": stage_doc(
                "stage", ["101", "102"], identity_overrides={"strategy_version": "v2"}
            ),
            "ranking": stage_doc(
                "ranking", ["101", "102"], identity_overrides={"strategy_version": "v1"}
            ),
        },
    )
    version_one = next(
        item for item in report["strategies"] if item["identity"]["strategy_version"] == "v1"
    )
    comparison = version_one["layers"]["stage"]["identity_status"]
    assert comparison["status"] == "INCOMPARABLE"
    assert comparison["mismatched_fields"] == ["strategy_version"]


def test_different_windows_are_separate_incomparable_cohorts(tmp_path: Path) -> None:
    report = report_for(
        tmp_path,
        roster=make_roster(["101", "102"]),
        evidence={
            "ranking": stage_doc("ranking", ["101", "102"], identity_overrides={"window": "FULL"}),
            "ui": stage_doc("ui", ["101", "102"], identity_overrides={"window": "RECENT_300"}),
        },
    )
    full = by_window(report, "FULL")
    comparison = full["layers"]["ui"]["identity_status"]
    assert comparison["status"] == "INCOMPARABLE"
    assert comparison["mismatched_fields"] == ["window"]


def test_run_mismatch_is_incomparable_even_when_strategy_version_matches(
    tmp_path: Path,
) -> None:
    report = report_for(
        tmp_path,
        roster=make_roster(["101", "102"]),
        evidence={
            "stage": stage_doc("stage", ["101", "102"], identity_overrides={"run_id": "run-a"}),
            "ranking": stage_doc("ranking", ["101", "102"], identity_overrides={"run_id": "run-b"}),
        },
    )
    run_a = next(item for item in report["strategies"] if item["identity"]["run_id"] == "run-a")
    comparison = run_a["layers"]["ranking"]["identity_status"]
    assert comparison["status"] == "INCOMPARABLE"
    assert comparison["mismatched_fields"] == ["run_id"]


def test_observation_times_measure_pipeline_delay_for_same_draw(tmp_path: Path) -> None:
    draw_source = {
        "stage": "draw_source",
        "lottery_type": LOTTERY,
        "records": [
            {
                "lottery_type": LOTTERY,
                "data_identity": DATA,
                "draw_id": "101",
                "observed_at": "2026-12-01T00:00:00+00:00",
            }
        ],
    }
    report = report_for(
        tmp_path,
        roster=make_roster(["101"]),
        evidence={
            "draw_source": draw_source,
            "stage": stage_doc("stage", ["101"], observed_at="2026-12-01T00:05:00+00:00"),
        },
    )
    comparison = by_window(report)["consecutive_comparisons"]["draw_source->stage"]
    assert comparison["status"] == "COMPARABLE"
    assert comparison["observation_lag"]["status"] == "MEASURED"
    assert comparison["observation_lag"]["delay_seconds"] == 300


def test_latest_shared_draw_without_time_does_not_fall_back_to_an_older_delay(
    tmp_path: Path,
) -> None:
    draw_source = {
        "stage": "draw_source",
        "lottery_type": LOTTERY,
        "records": [
            {
                "lottery_type": LOTTERY,
                "data_identity": DATA,
                "draw_id": "101",
                "observed_at": "2026-12-01T00:00:00+00:00",
            },
            {
                "lottery_type": LOTTERY,
                "data_identity": DATA,
                "draw_id": "102",
                "observed_at": "2026-12-01T00:10:00+00:00",
            },
        ],
    }
    stage = {
        "stage": "stage",
        "records": [
            {
                **identity(),
                "draw_id": "101",
                "observed_at": "2026-12-01T00:01:00+00:00",
            },
            {**identity(), "draw_id": "102"},
        ],
    }
    report = report_for(
        tmp_path,
        roster=make_roster(["101", "102"]),
        evidence={"draw_source": draw_source, "stage": stage},
    )
    comparison = by_window(report)["consecutive_comparisons"]["draw_source->stage"]
    assert comparison["observation_lag"]["status"] == "UNKNOWN_LATEST_SHARED_DRAW_TIME"
    assert comparison["observation_lag"]["draw_id"] == "102"
    assert comparison["observation_lag"]["delay_seconds"] is None


def test_duplicate_keys_are_reported_without_double_counting(tmp_path: Path) -> None:
    report = report_for(
        tmp_path,
        roster=make_roster(["101", "102"]),
        evidence={"stage": stage_doc("stage", ["101", "102"], repeated=2)},
    )
    layer = by_window(report)["layers"]["stage"]
    assert layer["duplicate_key_count"] == 2
    assert layer["missing_draw_count"] == 0
    assert layer["status"] == "OBSERVED_WITH_DUPLICATE_KEYS"


def test_missing_ui_evidence_remains_unknown(tmp_path: Path) -> None:
    report = report_for(
        tmp_path,
        roster=make_roster(["101", "102"]),
        evidence={"ranking": stage_doc("ranking", ["101", "102"])},
    )
    layer = by_window(report)["layers"]["ui"]
    assert layer["status"] == "UNKNOWN_NO_UI_EVIDENCE"
    assert layer["missing_draw_count"] is None
    assert "per-draw identity list" in layer["minimum_input_needed"][0]


def test_legal_early_cutoff_is_expected_truncation_not_pipeline_delay(
    tmp_path: Path,
) -> None:
    eligible = [str(value) for value in range(101, 107)]
    available = [str(value) for value in range(101, 111)]
    source = {
        "stage": "draw_source",
        "lottery_type": LOTTERY,
        "records": [
            {
                "lottery_type": LOTTERY,
                "data_identity": DATA,
                "draw_id": draw_id,
                "observed_at": "2026-12-01T00:00:00+00:00",
            }
            for draw_id in available
        ],
    }
    report = report_for(
        tmp_path,
        roster=make_roster(
            eligible,
            selection_end="106",
            latest_available="110",
            latest_result="110",
        ),
        evidence={
            "draw_source": source,
            "stage": stage_doc("stage", eligible),
        },
    )
    strategy = by_window(report)
    assert report["roster"]["post_cutoff_status"] == "EXPECTED_TRUNCATION"
    assert strategy["layers"]["draw_source"]["outside_roster_record_count"] == 4
    assert strategy["layers"]["stage"]["missing_draw_count"] == 0
    assert (
        strategy["consecutive_comparisons"]["draw_source->stage"][
            "potential_pipeline_delay_draw_count"
        ]
        == 0
    )


def test_new_available_period_without_result_is_unverified(tmp_path: Path) -> None:
    roster = make_roster(
        ["101", "102", "103"],
        latest_available="103",
        latest_result="102",
    )
    report = report_for(
        tmp_path,
        roster=roster,
        evidence={"stage": stage_doc("stage", ["101", "102"])},
    )
    assert report["roster"]["newest_result_status"] == "UNVERIFIED_NEW_DRAW"
    assert report["strategies"][0]["layers"]["stage"]["missing_draw_count"] == 1
    assert (
        report["strategies"][0]["layers"]["stage"]["missing_classification"][
            "result_identity_unverified_count"
        ]
        == 1
    )


def test_missing_source_identity_before_latest_result_is_not_dropped(tmp_path: Path) -> None:
    source = {
        "stage": "draw_source",
        "lottery_type": LOTTERY,
        "records": [
            {"lottery_type": LOTTERY, "data_identity": DATA, "draw_id": "102"},
            {"lottery_type": LOTTERY, "data_identity": DATA, "draw_id": "104"},
            {"lottery_type": LOTTERY, "data_identity": "different-dataset", "draw_id": "103"},
        ],
    }
    report = report_for(
        tmp_path,
        roster=make_roster(["101", "102", "103", "104", "105"], latest_result="103"),
        evidence={"draw_source": source, "stage": stage_doc("stage", ["101"])},
    )
    layer = by_window(report)["layers"]["stage"]
    classified = layer["missing_classification"]

    assert layer["missing_draw_count"] == 4
    assert classified["upstream_present_downstream_missing_count"] == 2
    assert classified["result_identity_unverified_count"] == 2
    assert classified["unverified_at_or_before_latest_result_count"] == 1
    assert classified["unverified_after_latest_result_count"] == 1
    assert (
        classified["upstream_present_downstream_missing_count"]
        + classified["result_identity_unverified_count"]
        == layer["missing_draw_count"]
    )


def test_unknown_latest_result_does_not_imply_missing_periods_are_new(tmp_path: Path) -> None:
    roster = make_roster(["101", "102", "103"])
    roster["scope"]["latest_result_draw_id"] = None
    report = report_for(
        tmp_path,
        roster=roster,
        evidence={"stage": stage_doc("stage", ["101"])},
    )
    classification = by_window(report)["layers"]["stage"]["missing_classification"]

    assert classification["result_identity_unverified_count"] == 2
    assert classification["unverified_at_or_before_latest_result_count"] is None
    assert classification["unverified_after_latest_result_count"] is None


def test_without_roster_latest_seen_does_not_imply_complete_coverage(tmp_path: Path) -> None:
    report = report_for(
        tmp_path,
        roster=None,
        evidence={"stage": stage_doc("stage", ["101", "103"])},
    )
    layer = by_window(report)["layers"]["stage"]
    assert layer["status"] == "OBSERVED_ONLY_NO_ROSTER"
    assert layer["latest_observed_draw_id"] == "103"
    assert layer["continuous_through_draw_id"] is None
    assert layer["missing_draw_count"] is None
    assert layer["first_missing_draw_id"] is None


def test_actual_legacy_container_shapes_project_identity_and_coverage_only(
    tmp_path: Path,
) -> None:
    ds1 = write_json(
        tmp_path / "delivery-status.json",
        {
            "schema_version": 1,
            "generated_at": "2026-12-14T08:07:17+00:00",
            "strategies": [
                {
                    "lottery_type": LOTTERY,
                    "strategy_id": STRATEGY,
                    "strategy_version": VERSION,
                    "active_execution_version": None,
                    "formal_cell_count": 10,
                    "active_complete_cell_count": 0,
                    "execution_version_count": 2,
                    "rankable_windows": [],
                    "ranking_row_count": 1,
                }
            ],
        },
    )
    ranking = write_json(
        tmp_path / "BIG_LOTTO.json",
        {
            "lottery_type": LOTTERY,
            "window": WINDOW,
            "items": [
                {
                    "strategy_id": STRATEGY,
                    "strategy_version": VERSION,
                    "execution_version": EXECUTION,
                    "dataset_identity": DATA,
                    "run_id": RUN,
                    "ticket_count": TICKETS,
                    "start_date": "2026-11-01",
                    "end_date": "2026-12-01",
                    "target_ids": ["101", "103"],
                    "rate": 0.99,
                    "successes": 99,
                }
            ],
        },
    )
    report = build_report(delivery_status_path=ds1, ranking_snapshot_path=ranking)
    strategy = by_window(report)
    assert strategy["layers"]["formal_db"]["status"] == "UNKNOWN_AGGREGATE_ONLY"
    assert strategy["layers"]["formal_db"]["missing_draw_count"] is None
    assert strategy["layers"]["ranking"]["status"] == "OBSERVED_ONLY_NO_ROSTER"
    assert strategy["layers"]["ranking"]["latest_observed_draw_id"] == "103"
    assert strategy["layers"]["ui"]["status"] == "UNKNOWN_NO_UI_EVIDENCE"
    assert strategy["snapshot_alignment"][0]["status"] == "INCOMPARABLE"
    assert "run_id" in strategy["snapshot_alignment"][0]["missing_fields"]
    assert "observed_at" in strategy["snapshot_alignment"][0]["missing_fields"]
    report_text = json.dumps(report)
    assert "successes" not in report_text
    assert '"rate"' not in report_text
    assert "0.99" not in report_text
