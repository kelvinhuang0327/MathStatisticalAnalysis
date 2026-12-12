"""P3: read-only reliability fields on the official ranking; rank order unchanged."""

from __future__ import annotations

from fractions import Fraction
from typing import Any

import pytest

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.replay_official_ranking import RankingPeriod
from lottolab.application.win_rate_multiple_comparison import holm_adjust
from lottolab.application.win_rate_reliability import predictive_gain
from lottolab.interfaces.api.replay_backfill import OfficialRankingRow


def _periods(wins: int, total: int, probability: Fraction) -> list[RankingPeriod]:
    return [
        RankingPeriod(
            target_draw_id=str(index + 1),
            target_draw_date=f"2026-01-{index % 28 + 1:02d}",
            status="EVALUATED",
            success=index < wins,
            ticket_count=1,
            exact_expectation=probability,
        )
        for index in range(total)
    ]


def test_summary_carries_exact_p_value_and_interval() -> None:
    probability = Fraction(1, 10)
    summary = ranking.summarize_periods("DAILY_539", _periods(4, 20, probability), "FULL")
    reliability = summary["predictive_gain_reliability"]
    expected = predictive_gain([True] * 4 + [False] * 16, [probability] * 20)
    assert reliability == expected
    fields = ranking.reliability_fields(reliability)
    low, high = expected.rate_interval
    assert fields["predictive_gain_ci_low"] == pytest.approx(low - 0.1)
    assert fields["predictive_gain_ci_high"] == pytest.approx(high - 0.1)
    assert fields["predictive_gain_p_value"] == expected.p_value
    assert fields["predictive_gain_p_holm"] is None


def test_summary_without_exact_expectation_has_no_reliability() -> None:
    periods = [
        RankingPeriod("1", "2026-01-01", "EVALUATED", success=True, ticket_count=1),
    ]
    summary = ranking.summarize_periods("DAILY_539", periods, "FULL")
    assert summary["predictive_gain_reliability"] is None
    assert all(value is None for value in ranking.reliability_fields(None).values())


def test_cohort_annotation_adds_holm_and_shrinkage_without_reordering() -> None:
    gains = {
        "a": predictive_gain([True] * 9 + [False] * 41, [0.1] * 50),
        "b": predictive_gain([True] * 5 + [False] * 45, [0.1] * 50),
        "c": predictive_gain([True] * 2 + [False] * 48, [0.1] * 50),
    }
    cohort: list[dict[str, Any]] = [
        {"strategy_id": name, "rank": rank, **ranking.reliability_fields(gain)}
        for rank, (name, gain) in enumerate(gains.items(), 1)
    ]
    by_row = {id(row): gains[row["strategy_id"]] for row in cohort}
    ranking.annotate_cohort_reliability(cohort, by_row)
    assert [row["strategy_id"] for row in cohort] == ["a", "b", "c"]
    assert [row["rank"] for row in cohort] == [1, 2, 3]
    expected_holm = holm_adjust([gain.p_value for gain in gains.values()])
    assert [row["predictive_gain_p_holm"] for row in cohort] == list(expected_holm)
    for row in cohort:
        assert row["predictive_gain_p_holm"] >= row["predictive_gain_p_value"]
        assert abs(row["predictive_gain_shrunk"]) <= abs(gains[row["strategy_id"]].gain) + 1e-12


def test_api_row_exposes_optional_reliability_fields() -> None:
    for field in ranking.RELIABILITY_FIELDS:
        assert field in OfficialRankingRow.model_fields
        assert OfficialRankingRow.model_fields[field].default is None
