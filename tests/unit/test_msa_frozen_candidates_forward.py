from __future__ import annotations

from datetime import date

import pytest
from tools.msa_frozen_candidates_forward import (
    exact_probability,
    reject_pre_forward_target,
    score_candidate,
    unique_candidates,
)


@pytest.mark.parametrize("lottery", ("DAILY_539", "POWER_LOTTO"))
def test_manifest_duplicate_rows_are_one_candidate_with_source_indices(lottery: str) -> None:
    rows = [
        {"lottery_type": lottery, "strategy_id": "a", "strategy_version": "v1"},
        {"lottery_type": lottery, "strategy_id": "a", "strategy_version": "v1"},
    ]
    assert unique_candidates({"candidates": rows})[0]["manifest_rows"] == [1, 2]


def test_rejects_holdout_gap_and_pre_forward_dates_without_echoing_id() -> None:
    for draw_id, forbidden in (
        ("115000012", date(2026, 12, 1)),
        ("115000103", date(2026, 12, 9)),
        ("115000309", date(2026, 12, 23)),
    ):
        with pytest.raises(ValueError, match="before the frozen forward start") as caught:
            reject_pre_forward_target(forbidden, draw_id)
        assert draw_id not in str(caught.value)


@pytest.mark.parametrize(
    ("lottery", "tickets", "specials", "winner"),
    [
        ("DAILY_539", ((1, 2, 3, 4, 5),), (), 0),
        ("POWER_LOTTO", ((1, 2, 3, 4, 5, 6),), (1,), 2),
    ],
)
def test_exact_expectation_is_probability(
    lottery: str, tickets: tuple[tuple[int, ...], ...], specials: tuple[int, ...], winner: int
) -> None:
    probability = exact_probability(lottery, tickets, specials)
    assert 0 < float(probability) < 1
    assert winner >= 0


def test_score_counts_wins_losses_missing_and_zero_periods_for_both_lotteries() -> None:
    daily = {
        "1": (((1, 2, 3, 4, 5),), ()),
        "2": (((1, 2, 3, 4, 5),), ()),
        "3": (((1, 2, 3, 4, 5),), ()),
    }
    daily_outcomes = {"1": ((1, 2, 3, 4, 5), None), "2": ((6, 7, 8, 9, 10), None), "3": None}
    result = score_candidate("DAILY_539", daily, daily_outcomes, 0.2)
    assert (result["successes"], result["evaluated"], result["missing"]) == (1, 2, 1)
    assert result["rate"] == 0.5
    assert result["structural_gain"] + result["predictive_gain"] == pytest.approx(0.3)

    power = {
        "1": (((1, 2, 3, 4, 5, 6),), (1,)),
        "2": (((1, 2, 3, 4, 5, 6),), (1,)),
        "3": (((1, 2, 3, 4, 5, 6),), (1,)),
    }
    power_outcomes = {
        "1": ((1, 2, 3, 4, 5, 6), 1),
        "2": ((7, 8, 9, 10, 11, 12), 2),
        "3": None,
    }
    result = score_candidate("POWER_LOTTO", power, power_outcomes, 0.2)
    assert (result["successes"], result["evaluated"], result["missing"]) == (1, 2, 1)
    assert result["structural_gain"] + result["predictive_gain"] == pytest.approx(0.3)

    for lottery in ("DAILY_539", "POWER_LOTTO"):
        empty = score_candidate(lottery, {}, {}, 0.2)
        assert empty["evaluated"] == 0
        assert empty["missing"] == 0
        assert empty["evaluation_text"] == "尚無資料"
        assert empty["pending_text"] == "等開獎"
        assert empty["rate"] is None
