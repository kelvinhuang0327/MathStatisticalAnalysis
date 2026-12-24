from __future__ import annotations

import random
from datetime import date, timedelta

import pytest

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, InvalidOutput
from lottolab.strategies.adapters.biglotto_bocpd_conditional_portfolio import (
    BigLottoBocpdConditionalPortfolioK2Adapter,
    BigLottoBocpdConditionalPortfolioK3Adapter,
)
from lottolab.strategies.adapters.biglotto_causal_hypergeometric_transition import (
    BigLottoHypergeometricStructureK2Adapter,
    BigLottoHypergeometricStructureK3Adapter,
    BigLottoHypergeometricTransitionK2Adapter,
    BigLottoHypergeometricTransitionK3Adapter,
)


def _history(count: int, seed: int = 20261224) -> tuple[CausalDrawRow, ...]:
    rng = random.Random(seed)
    rows = []
    for index in range(count):
        rows.append(
            CausalDrawRow(
                draw=str(index + 1),
                date=(date(2020, 1, 1) + timedelta(days=index)).isoformat(),
                numbers=tuple(sorted(rng.sample(range(1, 50), 6))),
            )
        )
    return tuple(rows)


def test_hypergeometric_models_are_causal_and_control_has_matching_shape() -> None:
    history = _history(300)
    changed_future = history[:200] + _history(100, seed=7)
    for model_type, control_type, count in (
        (BigLottoHypergeometricTransitionK2Adapter, BigLottoHypergeometricStructureK2Adapter, 2),
        (BigLottoHypergeometricTransitionK3Adapter, BigLottoHypergeometricStructureK3Adapter, 3),
    ):
        model = model_type()
        control = control_type()
        model_tickets = model.get_bets_for_target(
            history[:200], LotteryType.BIG_LOTTO, "115000001"
        )
        assert model.get_bets_for_target(
            changed_future[:200], LotteryType.BIG_LOTTO, "115000001"
        ) == model_tickets
        control_tickets = control.get_bets_for_target(
            history[:200], LotteryType.BIG_LOTTO, "115000001"
        )
        assert len(model_tickets) == len(control_tickets) == count
        assert all(len(ticket) == 6 and len(set(ticket)) == 6 for ticket in model_tickets)
        assert all(len(ticket) == 6 and len(set(ticket)) == 6 for ticket in control_tickets)
        future_row = CausalDrawRow("115000002", "2026-02-07", (1, 2, 3, 4, 5, 6))
        with pytest.raises(InvalidOutput, match="history cutoff"):
            model.get_bets_for_target(
                (*history[:200], future_row), LotteryType.BIG_LOTTO, "115000001"
            )


def test_bocpd_native_versions_use_expanding_history_and_fixed_counts() -> None:
    history = _history(900)
    for adapter_type, count in (
        (BigLottoBocpdConditionalPortfolioK2Adapter, 2),
        (BigLottoBocpdConditionalPortfolioK3Adapter, 3),
    ):
        adapter = adapter_type()
        tickets = adapter.get_bets_for_target(history[:899], LotteryType.BIG_LOTTO, "115000001")
        assert adapter.strategy_version.endswith("_2.0.0")
        assert len(tickets) == count
        assert all(len(ticket) == 6 and len(set(ticket)) == 6 for ticket in tickets)
