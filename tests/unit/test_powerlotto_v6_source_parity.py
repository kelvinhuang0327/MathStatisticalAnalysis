"""Regression checks for the additive Power V6 source-order binding."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import random
from datetime import date, timedelta

from lottolab.application.historical_replay_adapters import PowerLottoReplayAdapter
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.strategies.adapters.powerlotto_v6_source_parity import _predict_v6
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow
from lottolab.strategies.adapters.powerlotto_wave5 import _diversified_ensemble_v6


def _history() -> tuple[P638HistoryRow, ...]:
    rng = random.Random(6)
    return tuple(
        P638HistoryRow(
            draw=str(100000001 + index),
            date=(date(2020, 1, 1) + timedelta(days=index)).isoformat(),
            numbers=tuple(sorted(rng.sample(range(1, 39), 6))),
            second_number=index % 8 + 1,
        )
        for index in range(100)
    )


def test_tail_tie_matches_frozen_source_without_changing_old_port() -> None:
    """The frozen donor produces this portfolio on the synthetic history."""
    history = _history()
    assert _predict_v6(history) == (
        (3, 6, 22, 29, 36, 37),
        (1, 3, 9, 17, 18, 29),
        (1, 2, 8, 18, 21, 25),
    )
    assert _diversified_ensemble_v6(history) == (
        (3, 6, 22, 29, 36, 37),
        (1, 3, 9, 17, 18, 29),
        (8, 14, 21, 25, 28, 31),
    )


def test_native_binding_preserves_second_zone_and_ignores_target_outcome() -> None:
    bindings, accounts = native_strategy_inventory(LotteryType.POWER_LOTTO)
    strategy_id = "power_biglotto_diversified_ensemble_v6_3bet__source_parity_v1"
    binding = next(item for item in bindings if item.strategy.strategy_id == strategy_id)
    assert binding.strategy.strategy_version == "v1-source-tail-order-p638"
    assert binding.strategy.native_ticket_count == 3
    assert "src/lottolab/strategies/adapters/powerlotto_wave5.py" in accounts[strategy_id][
        "implementation_fingerprint_source_sha256"
    ]
    history = tuple(
        ReplayDraw(
            LotteryType.POWER_LOTTO,
            row.draw,
            date.fromisoformat(row.date),
            row.numbers,
            row.second_number,
        )
        for row in _history()
    )
    target_date = date(2020, 1, 1) + timedelta(days=100)
    first = ReplayDraw(
        LotteryType.POWER_LOTTO, "100000101", target_date, (1, 2, 3, 4, 5, 6), 1
    )
    second = ReplayDraw(
        LotteryType.POWER_LOTTO, "100000101", target_date, (7, 8, 9, 10, 11, 12), 8
    )
    adapter = PowerLottoReplayAdapter((binding,))
    original = adapter.generate(binding.strategy, history, first)
    assert original == adapter.generate(binding.strategy, history, second)
    assert len(original) == 3
    assert all(row.special_number is not None for row in original)
