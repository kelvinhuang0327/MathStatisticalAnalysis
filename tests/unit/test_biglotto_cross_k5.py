from __future__ import annotations

from datetime import date, timedelta

import pytest

from lottolab.application.biglotto_best_layout import BEST_LAYOUT_TICKETS
from lottolab.application.biglotto_cross_k5 import (
    RankedAscendingSupplementK5,
    WeightedRankedSupplementK5,
    cross_portfolio,
    tickets_from_components,
    weighted_first_ten,
)
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    remap_to_best_known_layout,
)
from lottolab.application.biglotto_rank30_k5 import Rank30K5
from lottolab.application.biglotto_wide_marginal_coverage import (
    WeightedPool10K5,
)
from lottolab.domain.draws import LotteryType
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as ranker,
)
from lottolab.strategies.adapters.base import CausalDrawRow, InsufficientHistory, InvalidOutput


def _synthetic_history(
    count: int = 751, *, start_issue: int = 1, pattern_offset: int = 0
) -> tuple[CausalDrawRow, ...]:
    return tuple(
        CausalDrawRow(
            draw=f"{start_issue + index:09d}",
            date=(date(2000, 1, 1) + timedelta(days=pattern_offset + index)).isoformat(),
            numbers=tuple(((pattern_offset + index + offset * 7) % 49) + 1 for offset in range(6)),
        )
        for index in range(count)
    )


def test_weighted_ascending_cross_reproduces_existing_weighted_layout() -> None:
    history = _synthetic_history()
    target = "000000752"
    parent = WeightedPool10K5(752).get_bets_for_target(
        history, LotteryType.BIG_LOTTO, target
    )

    assert cross_portfolio(history, target, "weighted", "ascending") == (
        remap_to_best_known_layout(parent, OFFICIAL_ANY_PRIZE)
    )
    assert WeightedRankedSupplementK5().get_bets_for_target(
        history, LotteryType.BIG_LOTTO, target
    ) == cross_portfolio(history, target, "weighted", "ranked")


def test_ranked_cross_reproduces_existing_consecutive_rank30_layout() -> None:
    history = _synthetic_history()
    target = "000000752"

    assert cross_portfolio(history, target, "ranked", "ranked") == Rank30K5().get_bets_for_target(
        history, LotteryType.BIG_LOTTO, target
    )
    assert RankedAscendingSupplementK5().get_bets_for_target(
        history, LotteryType.BIG_LOTTO, target
    ) == cross_portfolio(history, target, "ranked", "ascending")


def test_weighted_and_fused_rank_top_ten_have_same_members() -> None:
    history = _synthetic_history()
    target = "000000752"
    weighted = weighted_first_ten(history, target)
    ranked = ranker.calculate_fused_number_ranking(
        tuple(row.numbers for row in history), len(history)
    ).ORDERED_NUMBERS[:10]

    assert len(weighted) == len(set(weighted)) == len(ranked) == 10
    assert set(weighted) == set(ranked)


def test_cross_portfolio_has_thirty_disjoint_numbers_and_fixed_first_ten() -> None:
    history = _synthetic_history()
    target = "000000752"
    first_ten = weighted_first_ten(history, target)
    tickets = cross_portfolio(history, target, "weighted", "ranked")

    assert tickets[0] == tuple(sorted(first_ten[:6]))
    assert set(first_ten[6:]).issubset(tickets[1])
    assert len(tickets) == 5
    assert all(len(ticket) == 6 for ticket in tickets)
    assert len({number for ticket in tickets for number in ticket}) == 30


def test_components_reject_overlap_and_invalid_cardinality() -> None:
    with pytest.raises(ValueError, match="disjoint"):
        tickets_from_components(tuple(range(1, 11)), tuple(range(10, 30)))
    with pytest.raises(ValueError, match="twenty distinct"):
        tickets_from_components(tuple(range(1, 11)), tuple(range(11, 30)))
    with pytest.raises(ValueError, match="first ten"):
        tickets_from_components(tuple(range(1, 10)), tuple(range(10, 30)))  # type: ignore[arg-type]


def test_cross_adapter_rejects_insufficient_history_and_future_history() -> None:
    with pytest.raises(InsufficientHistory):
        RankedAscendingSupplementK5().get_bets_for_target(
            _synthetic_history(750), LotteryType.BIG_LOTTO, "000000751"
        )

    history = _synthetic_history()
    with pytest.raises(InvalidOutput, match="strictly prior"):
        WeightedRankedSupplementK5().get_bets_for_target(
            history, LotteryType.BIG_LOTTO, "000000751"
        )


def test_weighted_ranked_cross_ignores_extra_earlier_history() -> None:
    history = _synthetic_history(751, start_issue=11, pattern_offset=10)
    extended_history = _synthetic_history(761)

    assert WeightedRankedSupplementK5().get_bets_for_target(
        history, LotteryType.BIG_LOTTO, "000000762"
    ) == WeightedRankedSupplementK5().get_bets_for_target(
        extended_history, LotteryType.BIG_LOTTO, "000000762"
    )


def test_fixed_k5_geometry_remains_equal_to_existing_control() -> None:
    assert BEST_LAYOUT_TICKETS[5] == tuple(
        tuple(range(start, start + 6)) for start in range(20, 50, 6)
    )
