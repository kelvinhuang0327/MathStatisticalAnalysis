from __future__ import annotations

from datetime import date, timedelta

import pytest

from lottolab.application.biglotto_best_layout import BEST_LAYOUT_TICKETS
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    exact_win_probability,
)
from lottolab.application.biglotto_rank30_k5 import (
    Rank30K5,
    Rank30SerpentineK5,
    tickets_from_ranked_numbers,
)
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InsufficientHistory,
    InvalidOutput,
)


def _synthetic_history(count: int = 751) -> tuple[CausalDrawRow, ...]:
    return tuple(
        CausalDrawRow(
            draw=f"{index + 1:09d}",
            date=(date(2000, 1, 1) + timedelta(days=index)).isoformat(),
            numbers=tuple(((index + offset * 7) % 49) + 1 for offset in range(6)),
        )
        for index in range(count)
    )


def test_consecutive_allocation_uses_contiguous_rank_blocks() -> None:
    tickets = tickets_from_ranked_numbers(tuple(range(1, 31)), "consecutive")

    assert tickets == tuple(tuple(range(start, start + 6)) for start in range(1, 30, 6))
    assert len({number for ticket in tickets for number in ticket}) == 30


def test_serpentine_allocation_alternates_ticket_direction() -> None:
    tickets = tickets_from_ranked_numbers(tuple(range(1, 31)), "serpentine")

    expected = (
        (1, 10, 11, 20, 21, 30),
        (2, 9, 12, 19, 22, 29),
        (3, 8, 13, 18, 23, 28),
        (4, 7, 14, 17, 24, 27),
        (5, 6, 15, 16, 25, 26),
    )
    assert tickets == expected
    assert len({number for ticket in tickets for number in ticket}) == 30


@pytest.mark.parametrize("allocation", ["consecutive", "serpentine"])
def test_invalid_ranked_numbers_are_rejected(allocation: str) -> None:
    with pytest.raises(ValueError, match="thirty distinct"):
        tickets_from_ranked_numbers(tuple(range(1, 30)), allocation)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="thirty distinct"):
        tickets_from_ranked_numbers((1, 1, *range(3, 31)), allocation)  # type: ignore[arg-type]


def test_both_allocations_have_same_exact_any_prize_probability() -> None:
    ranked = tuple(range(1, 31))
    fixed_probability = exact_win_probability(BEST_LAYOUT_TICKETS[5], OFFICIAL_ANY_PRIZE)

    assert exact_win_probability(
        tickets_from_ranked_numbers(ranked, "consecutive"), OFFICIAL_ANY_PRIZE
    ) == fixed_probability
    assert exact_win_probability(
        tickets_from_ranked_numbers(ranked, "serpentine"), OFFICIAL_ANY_PRIZE
    ) == fixed_probability


def test_target_aware_adapters_are_deterministic_and_use_only_prior_history() -> None:
    history = _synthetic_history()
    strategies = (Rank30K5(), Rank30SerpentineK5())

    for strategy in strategies:
        first = strategy.get_bets_for_target(history, LotteryType.BIG_LOTTO, "000000752")
        repeated = strategy.get_bets_for_target(history, LotteryType.BIG_LOTTO, "000000753")
        assert first == repeated
        assert len(first) == 5
        assert all(len(ticket) == len(set(ticket)) == 6 for ticket in first)
        assert len({number for ticket in first for number in ticket}) == 30


def test_target_aware_adapter_rejects_insufficient_history() -> None:
    with pytest.raises(InsufficientHistory):
        Rank30K5().get_bets_for_target(
            _synthetic_history(750), LotteryType.BIG_LOTTO, "000000751"
        )


def test_target_aware_adapter_rejects_history_reaching_target() -> None:
    history = _synthetic_history()
    with pytest.raises(InvalidOutput, match="strictly prior"):
        Rank30K5().get_bets_for_target(history, LotteryType.BIG_LOTTO, "000000751")
