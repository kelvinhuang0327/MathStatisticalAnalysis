"""Regression checks for the additive, source-default Power MWSC binding."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import random
import sys
from datetime import date, timedelta
from importlib.metadata import PackageNotFoundError, version

import pytest

from lottolab.application import native_replay_inventory as inventory
from lottolab.application import powerlotto_mwsc_source_parity as mwsc
from lottolab.application.historical_replay_adapters import PowerLottoReplayAdapter
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.strategies.adapters.base import SourceNativePortfolioClosure
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow


def _history() -> tuple[P638HistoryRow, ...]:
    rng = random.Random(20261226)
    return tuple(
        P638HistoryRow(
            draw=str(100000001 + index),
            date=(date(2020, 1, 1) + timedelta(days=index)).isoformat(),
            numbers=tuple(sorted(rng.sample(range(1, 39), 6))),
            second_number=index % 8 + 1,
        )
        for index in range(50)
    )


def test_source_defaults_match_frozen_synthetic_oracle() -> None:
    """Golden outputs come from the frozen donor on this synthetic history."""
    history = _history()
    assert mwsc._source_deviation(history[-20:]) == (2, 4, 6, 17, 20, 21)
    assert mwsc._source_statistical(history[-20:]) == (9, 10, 17, 21, 28, 37)
    assert mwsc._source_frequency(history[-20:]) == (7, 14, 21, 26, 36, 37)
    assert mwsc._predict_mwsc(history) == (
        (8, 17, 28, 33, 36, 37),
        (4, 9, 10, 21, 28, 33),
        (4, 10, 12, 20, 25, 27),
    )


def test_source_short_portfolio_is_a_closure(monkeypatch: pytest.MonkeyPatch) -> None:
    def same_six(_history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
        return (1, 2, 3, 4, 5, 6)

    def no_kills(_history: tuple[P638HistoryRow, ...], _count: int) -> tuple[int, ...]:
        return ()

    monkeypatch.setattr(mwsc, "_source_deviation", same_six)
    monkeypatch.setattr(mwsc, "_source_statistical", same_six)
    monkeypatch.setattr(mwsc, "source_markov_ticket", same_six)
    monkeypatch.setattr(mwsc, "kill_numbers", no_kills)

    with pytest.raises(SourceNativePortfolioClosure):
        mwsc.MWSC_SOURCE_PARITY_V1.get_bets(_history(), LotteryType.POWER_LOTTO)


def test_native_binding_pins_numpy_and_ignores_target_outcome() -> None:
    bindings, accounts = native_strategy_inventory(LotteryType.POWER_LOTTO)
    strategy_id = "power_biglotto_mwsc_3bet__source_parity_v1"
    binding = next(item for item in bindings if item.strategy.strategy_id == strategy_id)
    assert binding.strategy.strategy_version == "v1-source-default-numpy-p638"
    assert binding.strategy.native_ticket_count == 3
    assert accounts[strategy_id]["implementation_fingerprint_runtime_dependencies"] == {
        "numpy": version("numpy")
    }
    assert "src/lottolab/strategies/powerlotto_second_zone.py" in accounts[strategy_id][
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
    first = ReplayDraw(
        LotteryType.POWER_LOTTO, "100000051", date(2020, 2, 20), (1, 2, 3, 4, 5, 6), 1
    )
    second = ReplayDraw(
        LotteryType.POWER_LOTTO, "100000051", date(2020, 2, 20), (7, 8, 9, 10, 11, 12), 8
    )
    adapter = PowerLottoReplayAdapter((binding,))
    original = adapter.generate(binding.strategy, history, first)
    assert original == adapter.generate(binding.strategy, history, second)
    assert len(original) == 3
    assert all(ticket.special_number is not None for ticket in original)


def test_missing_numpy_keeps_other_power_bindings_discoverable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing_distribution(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(inventory, "distribution_version", missing_distribution)
    bindings, accounts = inventory.native_strategy_inventory(LotteryType.POWER_LOTTO)
    strategy_id = "power_biglotto_mwsc_3bet__source_parity_v1"
    assert len(bindings) > 1
    assert accounts[strategy_id]["implementation_fingerprint_runtime_dependencies"] == {
        "numpy": "unavailable"
    }
    monkeypatch.setitem(sys.modules, "numpy", None)
    with pytest.raises(ModuleNotFoundError):
        mwsc._predict_mwsc(_history())
