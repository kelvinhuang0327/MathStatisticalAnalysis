"""Anytime-valid sequential e-value test (plan task B3)."""

from __future__ import annotations

import math
from fractions import Fraction

import pytest

from lottolab.application.win_rate_sequential import (
    sequential_test,
    simulate_rejection_rate,
)


def test_single_bet_wealth_matches_hand_computation() -> None:
    outcomes = [True, False, False, True]
    probabilities = [Fraction(1, 5)] * 4
    result = sequential_test(outcomes, probabilities, bet_fractions=(0.5,))
    bet = 0.5 / 0.2
    expected = (1 + bet * 0.8) ** 2 * (1 - bet * 0.2) ** 2
    assert result.final_e_value == pytest.approx(expected)
    assert result.max_e_value == pytest.approx(max(1 + bet * 0.8, expected))
    assert result.periods == 4


def test_many_wins_reject_and_report_when() -> None:
    result = sequential_test([True] * 40, [0.1435] * 40)
    assert result.rejected
    assert result.rejected_at is not None and result.rejected_at <= 10
    assert result.max_e_value >= 1 / result.alpha


def test_no_wins_never_reject() -> None:
    result = sequential_test([False] * 500, [0.1435] * 500)
    assert not result.rejected
    assert result.final_e_value < 1


def test_false_alarm_rate_stays_at_alpha_under_continuous_monitoring() -> None:
    rate = simulate_rejection_rate(0.1435, 0.1435, periods=600, runs=400, seed=11)
    assert rate <= 0.07


def test_power_grows_with_skill_and_length() -> None:
    weak = simulate_rejection_rate(0.1435, 0.1635, periods=300, runs=150, seed=3)
    strong = simulate_rejection_rate(0.1435, 0.1935, periods=1500, runs=150, seed=3)
    assert weak < strong
    assert strong >= 0.9


def test_rejects_bad_arguments() -> None:
    with pytest.raises(ValueError, match="same length"):
        sequential_test([True], [0.1, 0.2])
    with pytest.raises(ValueError, match="strictly between"):
        sequential_test([True], [1.0])
    with pytest.raises(ValueError, match="alpha"):
        sequential_test([True], [0.1], alpha=0)
    with pytest.raises(ValueError, match="bet fractions"):
        sequential_test([True], [0.1], bet_fractions=(1.5,))
    with pytest.raises(ValueError, match="max_probability"):
        sequential_test([True], [0.3], max_probability=0.2)
    with pytest.raises(ValueError, match="positive"):
        simulate_rejection_rate(0.1, 0.1, periods=0, runs=1)


def test_empty_record_has_unit_wealth() -> None:
    result = sequential_test([], [])
    assert (result.final_e_value, result.rejected) == (1.0, False)
    assert math.isclose(result.max_e_value, 1.0)
