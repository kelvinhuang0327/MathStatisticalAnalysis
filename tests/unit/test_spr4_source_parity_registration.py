"""Registration and source-order regression checks for SPR4 successors."""

from __future__ import annotations

import random
from collections.abc import Callable
from datetime import date, timedelta

import pytest
from pytest import MonkeyPatch

from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.spr4_power_layout import spr4_power_layout_spec
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters import powerlotto_biglotto_core as core
from lottolab.strategies.adapters.base import CausalDrawRow, InsufficientHistory
from lottolab.strategies.adapters.cross_lottery_spr4_mwsc import source_markov_ticket
from lottolab.strategies.adapters.daily539_spr4_source_parity import (
    Daily539MwscSourceParityAdapter,
    Daily539MwscSourceParityLayoutAdapter,
)
from lottolab.strategies.adapters.powerlotto_spr4_source_parity import SPR4_SOURCE_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow


def test_markov_retains_donor_string_order_at_year_boundary(monkeypatch: MonkeyPatch) -> None:
    seen: list[tuple[str, ...]] = []

    def capture(history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
        seen.append(tuple(row.draw for row in history))
        return (1, 2, 3, 4, 5, 6)

    replacement: Callable[[tuple[P638HistoryRow, ...]], tuple[int, ...]] = capture
    monkeypatch.setattr(core, "markov_ticket", replacement)
    history = (
        P638HistoryRow("99000100", "2010-12-30", (1, 2, 3, 4, 5, 6), 1),
        P638HistoryRow("100000001", "2011-01-03", (2, 3, 4, 5, 6, 7), 2),
    )
    source_markov_ticket(history)
    assert seen == [("100000001", "99000100")]


def test_replay_and_comparison_inventory_include_all_spr4_identities() -> None:
    big = "legacy_biglotto__optimized_ensemble__e05e0fde22d7__source_parity_v1"
    daily = "t539_biglotto_mwsc_3bet__source_parity_v1"
    parents = {
        LotteryType.BIG_LOTTO: {big},
        LotteryType.DAILY_539: {daily},
        LotteryType.POWER_LOTTO: {spec.strategy_id for spec in SPR4_SOURCE_STRATEGIES},
    }
    inventory = load_replay_strategy_inventory()
    visible = {(item.lottery_type, item.strategy_id) for item in inventory.items}
    for lottery, parent_ids in parents.items():
        expected = parent_ids | {sid + "_layout" for sid in parent_ids}
        bindings, _accounts = native_strategy_inventory(lottery)
        native = {binding.strategy.strategy_id for binding in bindings}
        assert expected <= native
        assert {(lottery, sid) for sid in expected} <= visible


def test_layouts_keep_exact_parent_numbers_and_power_second_zone() -> None:
    rng = random.Random(20261230)
    power_rows = tuple(
        P638HistoryRow(
            draw=str(97000001 + i),
            date=(date(2010, 1, 1) + timedelta(days=i)).isoformat(),
            numbers=tuple(sorted(rng.sample(range(1, 39), 6))),
            second_number=rng.randrange(1, 9),
        )
        for i in range(120)
    )
    for spec in SPR4_SOURCE_STRATEGIES:
        parent = spec.get_bets(power_rows, LotteryType.POWER_LOTTO)
        layout = spr4_power_layout_spec(spec).get_bets(power_rows, LotteryType.POWER_LOTTO)
        assert {n for ticket, _ in layout for n in ticket} == {
            n for ticket, _ in parent for n in ticket
        }
        assert tuple(second for _, second in layout) == tuple(second for _, second in parent)
        assert len(layout) == len(parent)

    daily_rows = tuple(
        CausalDrawRow(
            draw=str(97000001 + i),
            date=(date(2010, 1, 1) + timedelta(days=i)).isoformat(),
            numbers=tuple(sorted(rng.sample(range(1, 40), 5))),
        )
        for i in range(120)
    )
    daily_parent = Daily539MwscSourceParityAdapter().get_bets(daily_rows, LotteryType.DAILY_539)
    daily_layout = Daily539MwscSourceParityLayoutAdapter().get_bets(
        daily_rows, LotteryType.DAILY_539
    )
    assert {n for ticket in daily_layout for n in ticket} == {
        n for ticket in daily_parent for n in ticket
    }
    assert len(daily_layout) == len(daily_parent)
    assert Daily539MwscSourceParityAdapter.min_history == 10
    with pytest.raises(InsufficientHistory, match="needs 10 draws"):
        Daily539MwscSourceParityAdapter().get_bets(daily_rows[:9], LotteryType.DAILY_539)
    early = Daily539MwscSourceParityAdapter().get_bets(daily_rows[:10], LotteryType.DAILY_539)
    assert len(early) == 3
