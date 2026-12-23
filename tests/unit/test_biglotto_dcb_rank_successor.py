# pyright: reportPrivateUsage=false

from __future__ import annotations

import pytest

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_dcb_rank_successor import (
    BigLottoTestFourBetDcbSuccessorAdapter,
)
from lottolab.strategies.adapters.biglotto_unified_portfolio_successors import (
    _complete_candidate_pool,
)
from lottolab.strategies.adapters.biglotto_wave4 import _kill_numbers
from lottolab.strategies.adapters.biglotto_wave13 import (
    BigLottoTestFourBetDcbAdapter,
    _dcb_top18,
)
from lottolab.strategies.catalog import production_catalog
from lottolab.strategies.executable_registry import ExecutableRegistry

_STRATEGY_ID = "biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor"

_OBSERVED_HISTORY = (
    (13, 21, 23, 27, 31, 49),
    (12, 19, 23, 42, 44, 48),
    (26, 28, 35, 39, 44, 45),
    (10, 16, 26, 28, 31, 33),
    (13, 28, 33, 38, 43, 48),
    (6, 26, 27, 44, 45, 46),
    (6, 7, 15, 31, 36, 44),
    (8, 13, 18, 26, 34, 36),
)


def _history(numbers: tuple[tuple[int, ...], ...]) -> tuple[CausalDrawRow, ...]:
    return tuple(
        CausalDrawRow(
            draw=f"observed-{index + 1:05d}",
            date=f"2007-02-{index + 1:02d}",
            numbers=row,
        )
        for index, row in enumerate(numbers)
    )


def _synthetic_history(length: int) -> tuple[CausalDrawRow, ...]:
    return tuple(
        CausalDrawRow(
            draw=f"control-{index:05d}",
            date=f"2020-{(index % 12) + 1:02d}-{(index % 28) + 1:02d}",
            numbers=tuple(sorted(((index + step * 8) % 49) + 1 for step in range(6))),
        )
        for index in range(length)
    )


def _assert_four_legal_tickets(tickets: tuple[tuple[int, ...], ...]) -> None:
    assert len(tickets) == 4
    for ticket in tickets:
        assert len(ticket) == 6
        assert len(set(ticket)) == 6
        assert all(type(number) is int and 1 <= number <= 49 for number in ticket)


def test_successor_has_a_separate_loadable_catalog_identity() -> None:
    catalog = production_catalog()
    descriptor = catalog.get(_STRATEGY_ID)

    assert descriptor.version == "v1.0"
    assert descriptor.native_ticket_count == 4
    assert (
        ExecutableRegistry(catalog).load_adapter(_STRATEGY_ID)
        is BigLottoTestFourBetDcbSuccessorAdapter
    )


@pytest.mark.parametrize("length", (3, 4, 7, 8))
def test_successor_completes_observed_short_candidate_pools(length: int) -> None:
    history = _history(_OBSERVED_HISTORY[:length])
    original_pool = _dcb_top18(history)
    assert len(original_pool) < 18
    with pytest.raises(ValueError, match="FROZEN_UNIFIED_INVALID_TICKET"):
        BigLottoTestFourBetDcbAdapter().get_bets(history, LotteryType.BIG_LOTTO)

    completed = _complete_candidate_pool(
        history, original_pool, required_size=18, deviation_weight=1.5, markov_weight=1.5
    )
    assert completed[: len(original_pool)] == original_pool
    assert len(set(completed)) == 18
    assert not set(completed[len(original_pool) :]) & set(_kill_numbers(history, count=10))

    tickets = BigLottoTestFourBetDcbSuccessorAdapter().get_bets(history, LotteryType.BIG_LOTTO)
    _assert_four_legal_tickets(tickets)
    assert tickets[:2] == tuple(
        tuple(sorted(completed[start:end])) for start, end in ((0, 6), (4, 10))
    )


@pytest.mark.parametrize(
    "history",
    (_history(_OBSERVED_HISTORY[:1]), _history(_OBSERVED_HISTORY[:5]), _synthetic_history(500)),
    ids=("observed-1", "observed-5", "synthetic-500"),
)
def test_successor_preserves_the_original_tickets_when_the_pool_is_full(
    history: tuple[CausalDrawRow, ...],
) -> None:
    assert len(_dcb_top18(history)) == 18
    assert BigLottoTestFourBetDcbSuccessorAdapter().get_bets(
        history, LotteryType.BIG_LOTTO
    ) == BigLottoTestFourBetDcbAdapter().get_bets(history, LotteryType.BIG_LOTTO)
