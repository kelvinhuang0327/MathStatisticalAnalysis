from __future__ import annotations

from datetime import date, timedelta

import pytest

from lottolab.application.biglotto_rank30_k5 import Rank30K5
from lottolab.application.biglotto_tail_blocks_k5 import (
    InterleavedRank30TailK5,
    tickets_from_interleaved_ranked_tail,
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
            numbers=tuple(((index * 11 + offset * 7) % 49) + 1 for offset in range(6)),
        )
        for index in range(count)
    )


def test_interleaved_tail_preserves_front_and_uses_fixed_rank_blocks() -> None:
    tickets = tickets_from_interleaved_ranked_tail(tuple(range(1, 31)))

    assert tickets == (
        (1, 2, 3, 4, 5, 6),
        (7, 8, 9, 10, 11, 12),
        (13, 16, 19, 22, 25, 28),
        (14, 17, 20, 23, 26, 29),
        (15, 18, 21, 24, 27, 30),
    )
    assert len({number for ticket in tickets for number in ticket}) == 30


@pytest.mark.parametrize(
    "ranked_numbers",
    [tuple(range(1, 30)), (1, 1, *range(3, 31)), (0, *range(2, 31))],
)
def test_interleaved_tail_rejects_invalid_ranked_numbers(
    ranked_numbers: tuple[int, ...],
) -> None:
    with pytest.raises(ValueError, match="thirty distinct"):
        tickets_from_interleaved_ranked_tail(ranked_numbers)


def test_adapter_keeps_rank30_front_tickets_and_is_deterministic() -> None:
    history = _synthetic_history()
    candidate = InterleavedRank30TailK5()
    parent = Rank30K5()

    tickets = candidate.get_bets_for_target(
        history, LotteryType.BIG_LOTTO, "000000752"
    )
    repeated = candidate.get_bets_for_target(
        history, LotteryType.BIG_LOTTO, "000000753"
    )
    parent_tickets = parent.get_bets_for_target(
        history, LotteryType.BIG_LOTTO, "000000752"
    )

    assert tickets == repeated
    assert tickets[:2] == parent_tickets[:2]
    assert all(len(ticket) == len(set(ticket)) == 6 for ticket in tickets)
    assert len({number for ticket in tickets for number in ticket}) == 30


def test_adapter_rejects_insufficient_or_noncausal_history() -> None:
    strategy = InterleavedRank30TailK5()

    with pytest.raises(InsufficientHistory):
        strategy.get_bets_for_target(
            _synthetic_history(750), LotteryType.BIG_LOTTO, "000000751"
        )
    with pytest.raises(InvalidOutput, match="strictly prior"):
        strategy.get_bets_for_target(
            _synthetic_history(), LotteryType.BIG_LOTTO, "000000751"
        )
