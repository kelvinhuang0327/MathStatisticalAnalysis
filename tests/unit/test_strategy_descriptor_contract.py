"""Every packaged descriptor must run through the causal backfill entry point."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import cast

import pytest

from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    Daily539ReplayAdapter,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.strategy_descriptors import strategy_descriptors
from lottolab.application.use_cases.replay_backfill import (
    BackfillSelection,
    BackfillStore,
    JsonObject,
    ReplayBackfill,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.strategies.adapters.base import PortfolioBetAdapter

pytestmark = pytest.mark.synthetic


def _draw(index: int, lottery_type: LotteryType) -> ReplayDraw:
    if lottery_type is LotteryType.BIG_LOTTO:
        maximum, count = 49, 6
    elif lottery_type is LotteryType.DAILY_539:
        maximum, count = 39, 5
    else:
        raise AssertionError(f"no synthetic draw fixture for {lottery_type}")
    numbers = tuple(sorted(((index * 7 + offset * 11) % maximum) + 1 for offset in range(count)))
    return ReplayDraw(
        lottery_type=lottery_type,
        draw_number=str(110000000 + index),
        draw_date=date(2018, 1, 1) + timedelta(days=index),
        main_numbers=numbers,
        special_number=(
            next(n for n in range(1, 50) if n not in numbers)
            if lottery_type is LotteryType.BIG_LOTTO
            else None
        ),
    )


class _MemoryStore:
    def __init__(self) -> None:
        self.rows: list[JsonObject] = []

    def prepare(self, manifest: JsonObject) -> None:
        pass

    def lookup_complete_by_logical_keys(self, keys: object) -> dict[object, object]:
        return {}

    def lookup_many_by_unique_keys(self, keys: object) -> dict[object, object]:
        return {}

    def save_many(self, run_id: str, results: tuple[JsonObject, ...]) -> None:
        self.rows.extend(results)

    def summary(self, run_id: str) -> JsonObject:
        return {"failed_cells": sum(row["execution_status"] == "FAILED" for row in self.rows)}


@pytest.mark.parametrize("descriptor", strategy_descriptors(), ids=lambda item: item.strategy_id)
def test_descriptor_backfill_excludes_target_and_future(descriptor: object) -> None:
    # The fixture deliberately fails closed when a new lottery family needs its own fixture.
    from lottolab.application.strategy_descriptors import StrategyDescriptor

    assert isinstance(descriptor, StrategyDescriptor)
    assert descriptor.lottery_type in (LotteryType.BIG_LOTTO, LotteryType.DAILY_539)
    binding = next(
        item
        for item in native_strategy_inventory(
            descriptor.lottery_type, include_explicit_k5_research=True
        )[0]
        if item.strategy.strategy_id == descriptor.strategy_id
    )
    assert (binding.strategy.strategy_version, binding.strategy.native_ticket_count) == (
        descriptor.version,
        descriptor.ticket_count,
    )
    target_index = binding.strategy.min_history
    draws = tuple(_draw(index, descriptor.lottery_type) for index in range(target_index + 2))
    target = draws[target_index]
    replacement = (
        (1, 2, 3, 4, 5, 6) if descriptor.lottery_type is LotteryType.BIG_LOTTO else (1, 2, 3, 4, 5)
    )
    replacement_special = 7 if descriptor.lottery_type is LotteryType.BIG_LOTTO else None
    changed = tuple(
        replace(draw, main_numbers=replacement, special_number=replacement_special)
        if index >= target_index
        else draw
        for index, draw in enumerate(draws)
    )

    def run(source: tuple[ReplayDraw, ...]) -> JsonObject:
        store = _MemoryStore()
        adapter = (
            BigLottoReplayAdapter((binding,))
            if descriptor.lottery_type is LotteryType.BIG_LOTTO
            else Daily539ReplayAdapter((binding,))
        )
        worker = ReplayBackfill(
            adapter=adapter,
            strategies=(binding.strategy,),
            draws=source,
            source_identity="synthetic-descriptor-contract",
            store=cast(BackfillStore, store),
            execution_version="synthetic",
            source_history_provenance_status="UNKNOWN",
        )
        summary = worker.execute(
            BackfillSelection(start_date=target.draw_date, end_date=target.draw_date)
        )
        assert summary["newly_calculated_count"] == 1
        assert summary["failed_count"] == 0
        assert len(store.rows) == 1
        return store.rows[0]

    original, perturbed = run(draws), run(changed)
    assert original["history_count"] == perturbed["history_count"] == target_index
    assert original["predicted_tickets"] == perturbed["predicted_tickets"]
    assert len(original["predicted_tickets"]) == descriptor.ticket_count


def test_variant_uses_existing_family_entry_without_a_registry_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lottolab.application.native_replay_inventory as native

    original = strategy_descriptors()[0]
    variant = replace(
        original,
        strategy_id="synthetic_renewal_variant",
        display_name="Synthetic renewal variant",
        version="contract-v1",
    )
    monkeypatch.setattr(native, "strategy_descriptors", lambda: (*strategy_descriptors(), variant))
    bindings, _ = native.native_strategy_inventory(variant.lottery_type)
    binding = next(item for item in bindings if item.strategy.strategy_id == variant.strategy_id)
    assert binding.strategy.strategy_name == variant.display_name
    assert binding.strategy.strategy_version == variant.version
    assert binding.strategy.native_ticket_count == variant.ticket_count
    assert isinstance(binding.implementation, PortfolioBetAdapter)
    assert binding.implementation.strategy_id == variant.strategy_id


def test_renewal_k5_is_discovered_once() -> None:
    matches = [
        descriptor
        for descriptor in strategy_descriptors()
        if descriptor.strategy_id == "research_causal_renewal_hazard_k5"
    ]
    assert len(matches) == 1
    assert matches[0].ticket_count == 5
