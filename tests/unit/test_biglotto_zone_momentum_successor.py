"""Focused contracts for the registered Zone Momentum Complete v1 adapter."""

import pytest

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters import biglotto_batch15
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_batch15 import (
    BigLottoZoneMomentumCompleteAdapter,
    BigLottoZoneMomentumPredictAdapter,
)
from lottolab.strategies.catalog import production_catalog


def _history(count: int) -> tuple[CausalDrawRow, ...]:
    rows: list[CausalDrawRow] = []
    for index in range(count):
        numbers = tuple(sorted(((index + step * 11) % 49) + 1 for step in range(6)))
        rows.append(
            CausalDrawRow(
                draw=f"draw-{index:04d}",
                date=f"2020-{(index % 12) + 1:02d}-{(index % 28) + 1:02d}",
                numbers=numbers,
            )
        )
    return tuple(rows)


def test_successor_preserves_valid_frozen_zone_momentum_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fixed_zone_momentum(_history: tuple[CausalDrawRow, ...]) -> dict[int, float]:
        return {1: -0.1, 2: 0.0, 3: 0.0, 4: 0.0, 5: 0.0}

    def _fixed_gaps(_history: tuple[CausalDrawRow, ...]) -> dict[int, int]:
        return {number: 50 - number for number in range(1, 50)}

    monkeypatch.setattr(biglotto_batch15, "_zone_momentum", _fixed_zone_momentum)
    monkeypatch.setattr(biglotto_batch15, "_gaps_desc", _fixed_gaps)
    history = _history(10)

    frozen, _ = BigLottoZoneMomentumPredictAdapter().get_one_bet(
        history, LotteryType.BIG_LOTTO
    )
    successor, _ = BigLottoZoneMomentumCompleteAdapter().get_one_bet(
        history, LotteryType.BIG_LOTTO
    )

    assert successor == frozen


def test_successor_fills_underfilled_ticket_by_prior_gap_then_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _flat_zone_momentum(_history: tuple[CausalDrawRow, ...]) -> dict[int, float]:
        return {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0, 5: 0.0}

    gaps = {number: 0 for number in range(1, 50)}
    gaps[2] = 7
    gaps[3] = 7

    def _fixed_gaps(_history: tuple[CausalDrawRow, ...]) -> dict[int, int]:
        return gaps

    monkeypatch.setattr(biglotto_batch15, "_zone_momentum", _flat_zone_momentum)
    monkeypatch.setattr(biglotto_batch15, "_gaps_desc", _fixed_gaps)
    history = _history(1)

    with pytest.raises(ValueError, match="FROZEN_UNIFIED_INVALID_TICKET"):
        BigLottoZoneMomentumPredictAdapter().get_one_bet(history, LotteryType.BIG_LOTTO)

    first, _ = BigLottoZoneMomentumCompleteAdapter().get_one_bet(
        history, LotteryType.BIG_LOTTO
    )
    second, _ = BigLottoZoneMomentumCompleteAdapter().get_one_bet(
        history, LotteryType.BIG_LOTTO
    )

    assert first == second == (2, 3, 10, 19, 28, 37)
    assert len(first) == len(set(first)) == 6
    assert all(1 <= number <= 49 for number in first)


def test_registered_successor_uses_existing_identity_and_version() -> None:
    descriptor = production_catalog().get("research_biglotto__zone_momentum_complete_v1")

    assert descriptor.version == "v1"
    assert descriptor.executable is True
    assert descriptor.adapter_path == (
        "lottolab.strategies.adapters.biglotto_batch15:"
        "BigLottoZoneMomentumCompleteAdapter"
    )
