"""N6: backtest protocol v3 and the minimum detectable gain column."""

from __future__ import annotations

import math
from fractions import Fraction

import pytest

from lottolab.application import backtest_protocol_v3 as protocol
from lottolab.application import replay_official_ranking as ranking
from lottolab.application.replay_official_ranking import RankingPeriod
from lottolab.application.win_rate_reliability import predictive_gain
from lottolab.interfaces.api.replay_backfill import OfficialRankingRow


def test_protocol_fixes_two_periods_and_three_required_columns() -> None:
    assert protocol.EVALUATION_PERIODS == ("FULL", "FORWARD")
    assert set(protocol.REQUIRED_COLUMNS) == {
        "baseline",
        "exact_expectation",
        "minimum_detectable_gain",
    }
    assert protocol.SECONDARY_COLUMNS == ("expected_prize",)
    assert "expected_prize" not in protocol.REQUIRED_COLUMNS


def test_minimum_detectable_gain_shrinks_with_more_periods() -> None:
    small = protocol.minimum_detectable_gain(0.3, 100)
    large = protocol.minimum_detectable_gain(0.3, 400)
    assert small is not None and large is not None
    assert small == pytest.approx(2.4865 * math.sqrt(0.21 / 100), rel=1e-4)
    assert large == pytest.approx(small / 2)
    assert protocol.minimum_detectable_gain(0.3, 0) is None
    assert protocol.minimum_detectable_gain(1.0, 100) is None


def test_periods_needed_inverts_the_detectable_gain() -> None:
    needed = protocol.periods_needed(0.3, 0.01)
    assert needed is not None
    gain = protocol.minimum_detectable_gain(0.3, needed)
    assert gain is not None and gain <= 0.01
    assert protocol.minimum_detectable_gain(0.3, needed - 1) > 0.01  # type: ignore[operator]
    assert protocol.periods_needed(0.3, 0) is None


def test_ranking_row_carries_the_detectable_gain() -> None:
    probability = Fraction(3, 10)
    periods = [
        RankingPeriod(
            str(i + 1),
            f"2026-01-{i % 28 + 1:02d}",
            "EVALUATED",
            success=i < 40,
            ticket_count=1,
            exact_expectation=probability,
        )
        for i in range(100)
    ]
    summary = ranking.summarize_periods("BIG_LOTTO", periods, "FULL")
    fields = ranking.reliability_fields(summary["predictive_gain_reliability"])
    assert fields["minimum_detectable_gain"] == pytest.approx(
        protocol.minimum_detectable_gain(0.3, 100)
    )
    assert ranking.reliability_fields(None)["minimum_detectable_gain"] is None
    gain = predictive_gain([True], [0.0])
    assert ranking.reliability_fields(gain)["minimum_detectable_gain"] is None


def test_api_row_has_the_optional_field() -> None:
    field = OfficialRankingRow.model_fields["minimum_detectable_gain"]
    assert field.default is None
