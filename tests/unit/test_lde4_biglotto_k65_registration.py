from __future__ import annotations

from fractions import Fraction
from typing import cast

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, exact_win_probability
from lottolab.application.strategy_descriptors import strategy_descriptors
from lottolab.application.strategy_descriptors.lde4_biglotto_k65 import (
    DESCRIPTORS,
    TICKETS,
)
from lottolab.domain.draws import LotteryType
from lottolab.research.b649_official_any_prize_exact import evaluate_portfolio
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter


def test_lde4_k65_layout_is_legal_unique_and_exactly_scored() -> None:
    assert len(TICKETS) == 65
    assert len(set(TICKETS)) == 65
    assert all(len(ticket) == 6 for ticket in TICKETS)
    assert all(len(set(ticket)) == 6 for ticket in TICKETS)
    assert all(1 <= number <= 49 for ticket in TICKETS for number in ticket)

    repository_probability = exact_win_probability(TICKETS, OFFICIAL_ANY_PRIZE)
    independent_probability = evaluate_portfolio(TICKETS).official_any_prize
    assert repository_probability == independent_probability
    assert repository_probability == Fraction(41084075, 42950292)


def test_lde4_descriptors_are_registered_and_do_not_read_history() -> None:
    registered = {item.strategy_id: item for item in strategy_descriptors()}
    assert all(item.strategy_id in registered for item in DESCRIPTORS)
    assert {item.ticket_count for item in DESCRIPTORS} == {65}
    assert {item.lottery_type for item in DESCRIPTORS} == {LotteryType.BIG_LOTTO}

    for descriptor in DESCRIPTORS:
        implementation = cast(PortfolioBetAdapter, descriptor.implementation())
        assert implementation.get_bets((), LotteryType.BIG_LOTTO) == TICKETS
        for index in range(6):
            history = (
                CausalDrawRow(
                    str(115000001 - index),
                    f"2020-01-0{index + 1}",
                    tuple(range(index + 1, index + 7)),
                ),
            )
            assert implementation.get_bets(history, LotteryType.BIG_LOTTO) == TICKETS
