# pyright: reportPrivateUsage=false

from __future__ import annotations

from collections.abc import Callable

import pytest

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.biglotto_unified_portfolio_successors import (
    BigLottoClusterCoverSuccessorAdapter,
    BigLottoTestEcpSuccessorAdapter,
    BigLottoThreeBetOptimizerSuccessorAdapter,
    _complete_candidate_pool,
    _full_deviation_ranking,
    _full_markov_ranking,
)
from lottolab.strategies.adapters.biglotto_wave3 import (
    _unified_deviation_ticket,
    _unified_markov_ticket,
)
from lottolab.strategies.adapters.biglotto_wave4 import BigLottoThreeBetOptimizerAdapter
from lottolab.strategies.adapters.biglotto_wave9 import (
    BigLottoClusterCoverAdapter,
    _diversified_top18,
)
from lottolab.strategies.adapters.biglotto_wave13 import _base_top18
from lottolab.strategies.adapters.biglotto_wave14 import (
    BigLottoTestEcpAdapter,
    _ecp_top18,
)
from lottolab.strategies.catalog import production_catalog
from lottolab.strategies.executable_registry import ExecutableRegistry

_OBSERVED_HISTORY = (
    (13, 21, 23, 27, 31, 49),
    (12, 19, 23, 42, 44, 48),
    (26, 28, 35, 39, 44, 45),
    (10, 16, 26, 28, 31, 33),
    (13, 28, 33, 38, 43, 48),
    (6, 26, 27, 44, 45, 46),
    (6, 7, 15, 31, 36, 44),
    (8, 13, 18, 26, 34, 36),
    (6, 18, 26, 39, 42, 45),
    (7, 8, 10, 12, 47, 48),
    (12, 16, 26, 32, 41, 48),
    (7, 28, 30, 41, 45, 48),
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


def _assert_three_legal_tickets(
    tickets: tuple[tuple[int, ...], ...],
) -> None:
    assert len(tickets) == 3
    assert len(set(tickets)) == 3
    for ticket in tickets:
        assert len(ticket) == 6
        assert len(set(ticket)) == 6
        assert all(type(number) is int and 1 <= number <= 49 for number in ticket)


def test_successors_have_separate_loadable_catalog_identities() -> None:
    catalog = production_catalog()
    registry = ExecutableRegistry(catalog)
    successors = (
        (
            BigLottoClusterCoverSuccessorAdapter,
            "biglotto__test_cluster_cover__5b43959e7c55__rank_successor",
        ),
        (
            BigLottoThreeBetOptimizerSuccessorAdapter,
            "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor",
        ),
        (BigLottoTestEcpSuccessorAdapter, "biglotto__test_ecp__c9d5ac6decdd__rank_successor"),
    )
    for adapter_type, strategy_id in successors:
        descriptor = catalog.get(strategy_id)
        assert descriptor.version == "v1.0"
        assert descriptor.native_ticket_count == 3
        assert registry.load_adapter(strategy_id) is adapter_type


@pytest.mark.parametrize("length", (1, 12, 50, 150))
def test_full_fallback_rankings_preserve_the_frozen_top_six(length: int) -> None:
    history = _synthetic_history(length)
    assert tuple(sorted(_full_deviation_ranking(history)[:6])) == _unified_deviation_ticket(
        history
    )
    assert tuple(sorted(_full_markov_ranking(history)[:6])) == _unified_markov_ticket(history)


def test_cluster_cover_successor_completes_exact_observed_17_candidate_failure() -> None:
    history = _history(_OBSERVED_HISTORY[:2])
    assert len(_diversified_top18(history)) == 17
    assert len(_complete_candidate_pool(
        history,
        _diversified_top18(history),
        required_size=18,
        deviation_weight=2.0,
        markov_weight=1.5,
    )) == 18
    with pytest.raises(ValueError, match="FROZEN_UNIFIED_INVALID_TICKET"):
        BigLottoClusterCoverAdapter().get_bets(history, LotteryType.BIG_LOTTO)
    _assert_three_legal_tickets(
        BigLottoClusterCoverSuccessorAdapter().get_bets(history, LotteryType.BIG_LOTTO)
    )


@pytest.mark.parametrize(
    ("original", "successor", "candidate_pool"),
    (
        (BigLottoThreeBetOptimizerAdapter, BigLottoThreeBetOptimizerSuccessorAdapter, _base_top18),
        (BigLottoTestEcpAdapter, BigLottoTestEcpSuccessorAdapter, _ecp_top18),
    ),
)
def test_slice_successors_complete_exact_observed_13_candidate_failure(
    original: type[PortfolioBetAdapter],
    successor: type[PortfolioBetAdapter],
    candidate_pool: Callable[[tuple[CausalDrawRow, ...]], list[int]],
) -> None:
    history = _history(_OBSERVED_HISTORY)
    pool = candidate_pool(history)
    assert len(pool) == 13
    with pytest.raises(ValueError, match="FROZEN_UNIFIED_INVALID_TICKET"):
        original().get_bets(history, LotteryType.BIG_LOTTO)
    _assert_three_legal_tickets(
        successor().get_bets(history, LotteryType.BIG_LOTTO)
    )


@pytest.mark.parametrize(
    ("original", "successor", "pool_builder", "minimum_size"),
    (
        (
            BigLottoClusterCoverAdapter,
            BigLottoClusterCoverSuccessorAdapter,
            _diversified_top18,
            18,
        ),
        (
            BigLottoThreeBetOptimizerAdapter,
            BigLottoThreeBetOptimizerSuccessorAdapter,
            _base_top18,
            14,
        ),
        (BigLottoTestEcpAdapter, BigLottoTestEcpSuccessorAdapter, _ecp_top18, 14),
    ),
)
def test_successors_preserve_control_outputs_when_the_old_pool_is_sufficient(
    original: type[PortfolioBetAdapter],
    successor: type[PortfolioBetAdapter],
    pool_builder: Callable[[tuple[CausalDrawRow, ...]], list[int]],
    minimum_size: int,
) -> None:
    history = _synthetic_history(500)
    assert len(pool_builder(history)) >= minimum_size
    assert successor().get_bets(history, LotteryType.BIG_LOTTO) == original().get_bets(
        history, LotteryType.BIG_LOTTO
    )
