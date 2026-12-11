"""P8: shadow sequential e-value beside the frozen holdout promotion check."""

from __future__ import annotations

import random
from datetime import date
from fractions import Fraction
from typing import Any

import pytest

from lottolab.application.holdout import promotion as h
from lottolab.application.holdout.sequential_e_value import (
    BETS,
    SHADOW_LABEL,
    sequential_e_value,
    shadow_report,
)


@pytest.mark.parametrize("probability", [Fraction(3, 100), Fraction(1, 3), Fraction(3, 5)])
def test_each_bet_is_fair_under_the_null(probability: Fraction) -> None:
    for bet in BETS:
        win = 1 + bet * (1 - probability) / probability
        loss = 1 - bet
        assert probability * win + (1 - probability) * loss == 1
        assert loss >= 0


def test_false_alarm_rate_stays_below_five_percent_under_fair_draws() -> None:
    generator = random.Random(20261211)
    probabilities = [Fraction(3, 100), Fraction(3, 10), Fraction(3, 5)] * 33 + [Fraction(1, 10)]
    runs = 400
    alarms = 0
    for _ in range(runs):
        outcomes = [generator.random() < float(p) for p in probabilities]
        alarms += sequential_e_value(probabilities, outcomes).would_reject
    assert alarms / runs <= 0.05


def test_strong_and_weak_records_move_the_e_value_as_expected() -> None:
    probabilities = [Fraction(1, 10)] * 100
    assert sequential_e_value(probabilities, [True] * 100).would_reject
    losing = sequential_e_value(probabilities, [False] * 100)
    assert losing.e_value < 1
    assert losing.running_max == 1
    assert not losing.would_reject


def test_invalid_inputs_are_rejected() -> None:
    with pytest.raises(ValueError):
        sequential_e_value([Fraction(1, 2)], [])
    with pytest.raises(ValueError):
        sequential_e_value([Fraction(1)], [True])
    with pytest.raises(ValueError):
        sequential_e_value([Fraction(1, 2)], [True], bets=[Fraction(2)])


def test_shadow_report_is_labelled_and_never_affects_the_decision() -> None:
    report = shadow_report([Fraction(1, 10)] * 3, [True, False, False])
    assert report["label"] == SHADOW_LABEL
    assert report["affects_decision"] is False
    assert report["draws"] == 3


def _fake_probability(_portfolio: tuple[tuple[int, ...], ...]) -> Fraction:
    return Fraction(1, 10)


def test_promotion_decision_is_unchanged_whatever_the_shadow_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(h, "portfolio_probability", _fake_probability)
    ids = h.load_boundaries()["BIG_LOTTO"]["holdout_draw_ids"]
    tickets = [{"draw_id": d, "tickets": [[1, 2, 3, 4, 5, 6]]} for d in ids]
    draws = [
        {"draw_id": d, "main_numbers": [10, 11, 12, 13, 14, 15], "special_number": 20} for d in ids
    ]
    boundaries: dict[str, Any] = h.load_boundaries()
    boundaries["BIG_LOTTO"]["holdout_outcome_sha256"] = h.canonical_sha256(draws)

    def fixed_boundaries(*_args: object) -> dict[str, Any]:
        return boundaries

    monkeypatch.setattr(h, "load_boundaries", fixed_boundaries)
    source = {"git_commit": "a" * 40, "parameters": {"k": 1}, "seed": 0}

    def run() -> dict[str, Any]:
        return h.check_promotion(
            "new_strategy",
            "2026-12-09",
            source,
            tickets,
            draws,
            today=date(2026, 12, 10),
            completed_checks=0,
        )

    honest = run()
    assert honest["shadow_sequential_e_value"]["label"] == SHADOW_LABEL
    assert honest["shadow_sequential_e_value"]["would_reject"] is False

    def always_reject(*_args: object) -> dict[str, object]:
        return {"label": SHADOW_LABEL, "would_reject": True}

    monkeypatch.setattr(h, "shadow_report", always_reject)
    forced = run()
    for key in ("passed", "status", "p_value_exact", "threshold_exact", "successes"):
        assert forced[key] == honest[key]
    assert forced["passed"] is False
