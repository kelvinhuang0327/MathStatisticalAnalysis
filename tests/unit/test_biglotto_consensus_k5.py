from __future__ import annotations

from datetime import date, timedelta
from typing import Literal

import pytest

from lottolab.application.biglotto_consensus_k5 import (
    ConsensusAscendingSupplementK5,
    ConsensusRankedSupplementK5,
    combine_first_ten,
    consensus_portfolio,
)
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, InsufficientHistory, InvalidOutput


def _history(count: int = 751) -> tuple[CausalDrawRow, ...]:
    start = date(2000, 1, 1)
    return tuple(
        CausalDrawRow(
            draw=f"{index + 1:09d}",
            date=(start + timedelta(days=index)).isoformat(),
            numbers=tuple(((index + offset * 7) % 49) + 1 for offset in range(6)),
        )
        for index in range(count)
    )


def test_borda_ties_use_fused_rank_then_number() -> None:
    weighted = tuple(range(1, 11))
    ranked = tuple(range(10, 0, -1)) + tuple(range(11, 50))

    assert combine_first_ten(weighted, ranked) == ranked[:10]


def test_borda_rejects_different_top_ten_sets() -> None:
    with pytest.raises(ValueError, match="same ten distinct"):
        combine_first_ten(tuple(range(1, 11)), tuple(range(2, 12)) + tuple(range(12, 50)))


@pytest.mark.parametrize("supplement", ["ascending", "ranked"])
def test_consensus_portfolio_is_five_disjoint_sorted_tickets(
    supplement: Literal["ascending", "ranked"],
) -> None:
    result = consensus_portfolio(_history(), "000000752", supplement)

    assert len(result) == 5
    assert all(len(ticket) == 6 and ticket == tuple(sorted(ticket)) for ticket in result)
    assert len({number for ticket in result for number in ticket}) == 30


def test_consensus_strategy_ids_are_fixed_and_distinct() -> None:
    assert ConsensusAscendingSupplementK5.strategy_id == (
        "research_cwmc_consensus_borda10_ascending_k5_r6"
    )
    assert ConsensusRankedSupplementK5.strategy_id == (
        "research_cwmc_consensus_borda10_ranked_k5_r6"
    )
    assert ConsensusAscendingSupplementK5.strategy_version == "CWMC_CONSENSUS_V1"
    assert ConsensusRankedSupplementK5.strategy_version == "CWMC_CONSENSUS_V1"


def test_consensus_adapter_rejects_short_and_future_history() -> None:
    strategy = ConsensusAscendingSupplementK5()
    with pytest.raises(InsufficientHistory):
        strategy.get_bets_for_target(_history(750), LotteryType.BIG_LOTTO, "000000751")

    history = _history()
    with pytest.raises(InvalidOutput, match="strictly prior"):
        strategy.get_bets_for_target(history, LotteryType.BIG_LOTTO, "000000751")
