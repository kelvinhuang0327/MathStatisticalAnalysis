# pyright: reportPrivateUsage=false

from __future__ import annotations

import random
from datetime import date, timedelta

import pytest

from lottolab.application.strategy_descriptors.bhy1_bocpd_hypergeometric import (
    DESCRIPTORS,
)
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, InvalidOutput
from lottolab.strategies.adapters.biglotto_bocpd_conditional_portfolio import (
    BigLottoBocpdConditionalPortfolioK2Adapter,
    BigLottoBocpdConditionalPortfolioK3Adapter,
    _posterior_predictive,
)
from lottolab.strategies.adapters.biglotto_causal_hypergeometric_transition import (
    BigLottoHypergeometricTransitionK2Adapter,
    BigLottoHypergeometricTransitionK3Adapter,
)


def _history(count: int, seed: int = 20261224) -> tuple[CausalDrawRow, ...]:
    rng = random.Random(seed)
    rows: list[CausalDrawRow] = []
    for index in range(count):
        rows.append(
            CausalDrawRow(
                draw=str(index + 1),
                date=(date(2020, 1, 1) + timedelta(days=index)).isoformat(),
                numbers=tuple(sorted(rng.sample(range(1, 50), 6))),
            )
        )
    return tuple(rows)


def test_hypergeometric_models_are_causal_and_have_fixed_ticket_counts() -> None:
    history = _history(300)
    changed_future = history[:200] + _history(100, seed=7)
    for model_type, count in (
        (BigLottoHypergeometricTransitionK2Adapter, 2),
        (BigLottoHypergeometricTransitionK3Adapter, 3),
    ):
        model = model_type()
        model_tickets = model.get_bets_for_target(
            history[:200], LotteryType.BIG_LOTTO, "115000001"
        )
        assert model.get_bets_for_target(
            changed_future[:200], LotteryType.BIG_LOTTO, "115000001"
        ) == model_tickets
        assert len(model_tickets) == count
        assert all(len(ticket) == 6 and len(set(ticket)) == 6 for ticket in model_tickets)
        future_row = CausalDrawRow("115000002", "2026-02-07", (1, 2, 3, 4, 5, 6))
        with pytest.raises(InvalidOutput, match="history cutoff"):
            model.get_bets_for_target(
                (*history[:200], future_row), LotteryType.BIG_LOTTO, "115000001"
            )


def test_only_four_bhy1_methods_are_registered() -> None:
    assert {descriptor.strategy_id for descriptor in DESCRIPTORS} == {
        "research_bocpd_conditional_portfolio_k2",
        "research_bocpd_conditional_portfolio_k3",
        "research_causal_hypergeometric_transition_k2",
        "research_causal_hypergeometric_transition_k3",
    }


def test_bocpd_native_versions_use_expanding_history_and_fixed_counts() -> None:
    history = _history(900)
    _posterior_predictive.cache_clear()
    for adapter_type, count in (
        (BigLottoBocpdConditionalPortfolioK2Adapter, 2),
        (BigLottoBocpdConditionalPortfolioK3Adapter, 3),
    ):
        adapter = adapter_type()
        tickets = adapter.get_bets_for_target(history[:899], LotteryType.BIG_LOTTO, "115000001")
        assert adapter.strategy_version.endswith("_2.0.0")
        assert len(tickets) == count
        assert all(len(ticket) == 6 and len(set(ticket)) == 6 for ticket in tickets)
    assert _posterior_predictive.cache_info().misses == 1
    assert _posterior_predictive.cache_info().hits == 1
