from __future__ import annotations

import random
from datetime import date, timedelta

import pytest

from lottolab.application.biglotto_eh_k5_gates import (
    BigLottoEH03RecurrenceGateAdapter,
    BigLottoEH06EventKernelGateAdapter,
    BigLottoEH07NvarGateAdapter,
    BigLottoEH08H0PersistenceGateAdapter,
    BigLottoEH11MmdGateAdapter,
    BigLottoEH12WassersteinGateAdapter,
    BigLottoEH15ChangePointGateAdapter,
    clear_eh_k5_gate_caches,
)
from lottolab.application.strategy_descriptors.ehg4_seven_eh_gates import DESCRIPTORS
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_wave1 import BigLottoEchoPhase2Adapter
from lottolab.strategies.adapters.biglotto_wave7 import (
    BigLottoFiveMeAdapter,
    BigLottoZoneBalanceFiveAdapter,
)

_ADAPTERS = (
    BigLottoEH03RecurrenceGateAdapter,
    BigLottoEH06EventKernelGateAdapter,
    BigLottoEH07NvarGateAdapter,
    BigLottoEH08H0PersistenceGateAdapter,
    BigLottoEH11MmdGateAdapter,
    BigLottoEH12WassersteinGateAdapter,
    BigLottoEH15ChangePointGateAdapter,
)


def _history(count: int, seed: int) -> tuple[CausalDrawRow, ...]:
    rng = random.Random(seed)
    start = date(2020, 1, 1)
    return tuple(
        CausalDrawRow(
            draw=str(index + 1),
            date=(start + timedelta(days=index)).isoformat(),
            numbers=tuple(sorted(rng.sample(range(1, 50), 6))),
        )
        for index in range(count)
    )


def test_descriptors_register_seven_five_ticket_native_gates() -> None:
    assert len(DESCRIPTORS) == 7
    assert {descriptor.strategy_id for descriptor in DESCRIPTORS} == {
        adapter.strategy_id for adapter in _ADAPTERS
    }
    assert all(descriptor.version == "v1.0.0" for descriptor in DESCRIPTORS)
    assert all(descriptor.ticket_count == 5 for descriptor in DESCRIPTORS)


@pytest.mark.parametrize("adapter_type", _ADAPTERS)
def test_gate_returns_one_of_three_current_native_source_portfolios(
    adapter_type: type,
) -> None:
    history = _history(140, 20261224)
    clear_eh_k5_gate_caches()

    tickets = adapter_type().get_bets(history, LotteryType.BIG_LOTTO)
    source_portfolios = tuple(
        adapter.get_bets(history, LotteryType.BIG_LOTTO)
        for adapter in (
            BigLottoFiveMeAdapter(),
            BigLottoZoneBalanceFiveAdapter(),
            BigLottoEchoPhase2Adapter(),
        )
    )

    assert tickets in source_portfolios
    assert len(tickets) == 5
    assert all(len(ticket) == 6 and len(set(ticket)) == 6 for ticket in tickets)


@pytest.mark.parametrize("adapter_type", _ADAPTERS)
def test_gate_cache_rebuilds_for_a_different_history(adapter_type: type) -> None:
    first_history = _history(145, 20261224)
    second_history = first_history[:20] + _history(125, 20261225)
    adapter = adapter_type()
    clear_eh_k5_gate_caches()
    adapter.get_bets(first_history, LotteryType.BIG_LOTTO)
    after_history_change = adapter.get_bets(second_history, LotteryType.BIG_LOTTO)

    clear_eh_k5_gate_caches()
    isolated_second_history = adapter_type().get_bets(
        second_history, LotteryType.BIG_LOTTO
    )

    assert after_history_change == isolated_second_history


@pytest.mark.parametrize("adapter_type", _ADAPTERS)
def test_isolated_target_matches_continuous_prefix_replay(adapter_type: type) -> None:
    history = _history(150, 20261224)
    adapter = adapter_type()
    clear_eh_k5_gate_caches()
    continuous = {
        index: adapter.get_bets(history[:index], LotteryType.BIG_LOTTO)
        for index in range(1, len(history) + 1)
    }

    for target_index in (1, 39, 79, 119, 150):
        clear_eh_k5_gate_caches()
        isolated = adapter_type().get_bets(
            history[:target_index], LotteryType.BIG_LOTTO
        )
        assert isolated == continuous[target_index]

