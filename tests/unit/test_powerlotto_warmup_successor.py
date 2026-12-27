from __future__ import annotations

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.powerlotto_warmup_successors import (
    POWER_APRIORI_EXT_4BET_WARMUP_SUCCESSOR,
)
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow
from lottolab.strategies.adapters.powerlotto_wave2 import WAVE2_STRATEGY_BY_ID


def _history(count: int) -> tuple[P638HistoryRow, ...]:
    return tuple(
        P638HistoryRow(
            draw=f"synthetic-{index:04d}",
            date=f"2020-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            numbers=tuple(sorted(((index * 13 + offset * 5) % 38) + 1 for offset in range(6))),
            second_number=index % 8 + 1,
        )
        for index in range(count)
    )


def test_power_successor_waits_for_full_window_and_keeps_parent_tickets() -> None:
    parent = WAVE2_STRATEGY_BY_ID["power_apriori_ext_4bet"]
    successor = POWER_APRIORI_EXT_4BET_WARMUP_SUCCESSOR

    assert successor.strategy_id.endswith("__warmup_successor_v1")
    assert successor.min_history == 100
    history = _history(100)
    assert successor.get_bets(history, LotteryType.POWER_LOTTO) == parent.get_bets(
        history, LotteryType.POWER_LOTTO
    )
