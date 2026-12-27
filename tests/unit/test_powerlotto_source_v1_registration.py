"""Registration and complete-ticket contracts for source-order successors."""

from __future__ import annotations

import random
from datetime import date, timedelta

from lottolab.application.historical_replay_adapters import PowerLottoReplayAdapter
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.strategy_parameter_sources import load_strategy_parameter_sources
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.strategies.adapters.powerlotto_source_v1 import SOURCE_V1_STRATEGIES


def _draws(count: int) -> tuple[ReplayDraw, ...]:
    rng = random.Random(20261224)
    return tuple(
        ReplayDraw(
            lottery_type=LotteryType.POWER_LOTTO,
            draw_number=str(100000000 + i),
            draw_date=date(2010, 1, 1) + timedelta(days=i),
            main_numbers=tuple(sorted(rng.sample(range(1, 39), 6))),
            special_number=rng.randint(1, 8),
        )
        for i in range(count)
    )


def test_all_successors_are_registered_with_only_eligible_layouts() -> None:
    bindings, accounts = native_strategy_inventory(LotteryType.POWER_LOTTO)
    ids = {spec.strategy_id for spec in SOURCE_V1_STRATEGIES}
    layouts = {spec.strategy_id + '_layout' for spec in SOURCE_V1_STRATEGIES
               if spec.native_ticket_count > 1}
    assert len(ids) == 16
    assert len(layouts) == 14
    actual = {b.strategy.strategy_id for b in bindings if '__source_v1' in b.strategy.strategy_id}
    assert actual == ids | layouts
    assert all(accounts[sid]['status'] == 'EXECUTABLE' for sid in actual)
    registry = load_strategy_parameter_sources()
    assert registry.available
    for binding in bindings:
        if binding.strategy.strategy_id in actual:
            row = registry.resolve('POWER_LOTTO', binding.strategy.strategy_id,
                                   binding.strategy.strategy_version)
            assert row.category == 'SOURCE_UNKNOWN'


def test_all_bindings_preserve_complete_tickets_and_ignore_target_contents() -> None:
    bindings, _ = native_strategy_inventory(LotteryType.POWER_LOTTO)
    selected = tuple(b for b in bindings if '__source_v1' in b.strategy.strategy_id)
    history = _draws(120)
    first, second = _draws(122)[-2:]
    adapter = PowerLottoReplayAdapter(selected)
    for binding in selected:
        strategy = binding.strategy
        tickets = adapter.generate(strategy, history, first)
        assert len(tickets) == strategy.native_ticket_count
        assert all(ticket.special_number is not None and 1 <= ticket.special_number <= 8
                   for ticket in tickets)
        assert tickets == adapter.generate(strategy, history, second)
