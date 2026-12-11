"""Confidence intervals, predictive-gain tests and shrinkage (plan task B1)."""

from __future__ import annotations

import math
import random
from fractions import Fraction

import pytest

from lottolab.application.replay_official_ranking import RankingPeriod
from lottolab.application.win_rate_reliability import (
    exact_binomial_interval,
    poisson_binomial_upper_tail,
    predictive_gain,
    predictive_gain_from_periods,
    shrink_predictive_gains,
)


def test_clopper_pearson_matches_reference_values() -> None:
    # Reference values from the beta-quantile form (R binom.test).
    lower, upper = exact_binomial_interval(5, 20)
    assert lower == pytest.approx(0.0865715, abs=1e-6)
    assert upper == pytest.approx(0.4910459, abs=1e-6)
    lower, upper = exact_binomial_interval(0, 10)
    assert lower == 0.0
    assert upper == pytest.approx(1 - 0.025 ** (1 / 10), abs=1e-9)
    lower, upper = exact_binomial_interval(10, 10)
    assert lower == pytest.approx(0.025 ** (1 / 10), abs=1e-9)
    assert upper == 1.0


def test_interval_for_a_long_replay_brackets_the_rate() -> None:
    lower, upper = exact_binomial_interval(146, 1000)
    assert lower < 0.146 < upper
    assert upper - lower == pytest.approx(0.0446, abs=0.002)


@pytest.mark.parametrize(
    ("successes", "trials", "confidence"),
    [(-1, 10, 0.95), (11, 10, 0.95), (1, 0, 0.95), (1, 10, 1.0)],
)
def test_interval_rejects_bad_arguments(successes: int, trials: int, confidence: float) -> None:
    with pytest.raises(ValueError):
        exact_binomial_interval(successes, trials, confidence)


def test_poisson_binomial_tail_reduces_to_binomial() -> None:
    probabilities = [0.3] * 12
    expected = sum(math.comb(12, k) * 0.3**k * 0.7 ** (12 - k) for k in range(5, 13))
    assert poisson_binomial_upper_tail(5, probabilities) == pytest.approx(expected, rel=1e-12)
    assert poisson_binomial_upper_tail(0, probabilities) == 1.0
    assert poisson_binomial_upper_tail(13, probabilities) == 0.0
    with pytest.raises(ValueError):
        poisson_binomial_upper_tail(1, [1.5])


def test_predictive_gain_against_exact_expectation() -> None:
    probabilities = [Fraction(14350, 100000)] * 400
    outcomes = [index % 6 == 0 for index in range(400)]  # 67 wins, 16.75%
    result = predictive_gain(outcomes, probabilities)
    assert result.successes == 67
    assert result.expected_successes == pytest.approx(57.4)
    assert result.gain == pytest.approx((67 - 57.4) / 400)
    assert result.z_score == pytest.approx(9.6 / math.sqrt(400 * 0.1435 * 0.8565))
    assert 0.05 < result.p_value < 0.15
    lower, upper = result.rate_interval
    assert lower < result.expected_rate < upper


def test_no_skill_replays_reject_at_about_the_nominal_rate() -> None:
    generator = random.Random(7)
    probabilities = [0.1435] * 300
    rejections = 0
    for _ in range(400):
        outcomes = [generator.random() < p for p in probabilities]
        if predictive_gain(outcomes, probabilities).p_value <= 0.05:
            rejections += 1
    assert rejections / 400 <= 0.07


def test_predictive_gain_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="same length"):
        predictive_gain([True], [0.1, 0.2])
    with pytest.raises(ValueError, match="at least one"):
        predictive_gain([], [])


def test_shrinkage_pulls_noise_to_zero_and_keeps_real_spread() -> None:
    # One win in 50 periods at p = 0.02 is exactly the expectation: no spread.
    noise = [
        (f"noise-{index}", predictive_gain([False] * 49 + [True], [0.02] * 50))
        for index in range(5)
    ]
    shrunk = shrink_predictive_gains(noise)
    assert all(item.shrinkage_factor == 0.0 for item in shrunk)
    assert all(item.shrunk_gain == 0.0 for item in shrunk)

    strong = predictive_gain([True] * 300 + [False] * 700, [0.15] * 1000)
    weak = predictive_gain([True] * 16 + [False] * 84, [0.15] * 100)
    flat = predictive_gain([True] * 150 + [False] * 850, [0.15] * 1000)
    shrunk = {item.name: item for item in shrink_predictive_gains(
        [("strong", strong), ("weak", weak), ("flat", flat)]
    )}
    assert 0 < shrunk["weak"].shrinkage_factor < shrunk["strong"].shrinkage_factor < 1
    assert shrunk["strong"].shrunk_gain == pytest.approx(0.15, abs=0.01)
    assert shrink_predictive_gains([]) == ()


def test_cohort_helper_requires_every_period_scored() -> None:
    def period(index: int, success: bool | None, status: str = "EVALUATED") -> RankingPeriod:
        return RankingPeriod(
            target_draw_id=str(index),
            target_draw_date=f"2026-01-{index + 1:02d}",
            status=status,
            success=success,
            ticket_count=10 if status == "EVALUATED" else None,
            exact_expectation=Fraction(1, 7) if status == "EVALUATED" else None,
        )

    complete = [period(index, index == 0) for index in range(7)]
    result = predictive_gain_from_periods(complete)
    assert result is not None
    assert result.successes == 1
    assert result.expected_successes == pytest.approx(1.0)
    assert predictive_gain_from_periods([*complete, period(8, None, "MISSING")]) is None
    assert predictive_gain_from_periods([]) is None
