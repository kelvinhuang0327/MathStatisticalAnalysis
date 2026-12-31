"""Source-derived synthetic goldens for the optimized-ensemble successor."""

from __future__ import annotations

import random

import pytest

from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_spr4_source_parity import (
    BigLottoOptimizedEnsembleSourceParityAdapter,
)

_GOLDENS = (
    (1, (1, 2, 3, 4, 5, 6)),
    (19, (1, 2, 3, 4, 5, 6)),
    (20, (3, 11, 12, 24, 39, 46)),
    (50, (17, 22, 39, 40, 46, 47)),
    (200, (2, 10, 14, 24, 27, 42)),
    (201, (4, 10, 12, 14, 24, 34)),
    (251, (5, 6, 20, 21, 33, 41)),
)


def _synthetic_history() -> tuple[CausalDrawRow, ...]:
    rng = random.Random(4321)
    return tuple(
        CausalDrawRow(
            draw=str(index + 1),
            date=f"2026-{index % 12 + 1:02d}-{index % 28 + 1:02d}",
            numbers=tuple(sorted(rng.sample(range(1, 50), 6))),
        )
        for index in range(251)
    )


@pytest.mark.parametrize(("history_count", "expected"), _GOLDENS)
def test_source_predictions_include_warmup_and_200_draw_boundary(
    history_count: int, expected: tuple[int, ...]
) -> None:
    adapter = BigLottoOptimizedEnsembleSourceParityAdapter()
    history = _synthetic_history()[:history_count]
    assert adapter.get_bets(history, LotteryType.BIG_LOTTO) == (expected,)


def test_replay_inventory_exposes_the_new_identity() -> None:
    bindings, _accounts = native_strategy_inventory(LotteryType.BIG_LOTTO)
    binding = next(
        binding
        for binding in bindings
        if binding.strategy.strategy_id == BigLottoOptimizedEnsembleSourceParityAdapter.strategy_id
    )
    assert binding.strategy.native_ticket_count == 1
