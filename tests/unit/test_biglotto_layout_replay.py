"""Ranked-prize layout variants preserve the parent budget and causal cutoff."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, timedelta

import pytest
from tests.fixtures.biglotto_layout import LAYOUT_PARENTS

from lottolab.application.biglotto_layout_catalog import OFFICIAL_RANKED_PRIZE
from lottolab.application.biglotto_layout_replay import BigLottoLayoutAdapter
from lottolab.application.biglotto_structural_variants import structural_variant
from lottolab.application.historical_replay_adapters import BigLottoReplayAdapter
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.use_cases.historical_replay_controller import HistoricalReplayController
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    HistoricalReplayMode,
    HistoricalReplayRequest,
    ReplayBehavior,
    ReplayCellStatus,
    ReplayDraw,
    ReplayRepairCell,
    ReplaySourceSnapshot,
    ReplayTicket,
)

pytestmark = pytest.mark.synthetic


def test_layout_bindings_preserve_parent_contracts() -> None:
    bindings, accounts = native_strategy_inventory(LotteryType.BIG_LOTTO)
    by_id = {binding.strategy.strategy_id: binding for binding in bindings}
    assert {sid for sid in by_id if sid.endswith("_layout")} == {
        f"{sid}_layout" for sid in LAYOUT_PARENTS
    }
    for sid, budget in LAYOUT_PARENTS.items():
        parent = by_id[sid]
        child = by_id[f"{sid}_layout"]
        assert isinstance(child.implementation, BigLottoLayoutAdapter)
        assert child.implementation.parent_strategy_id == sid
        assert child.implementation.parent_adapter_type is type(parent.implementation)
        assert parent.strategy.strategy_version == "v0.1"
        assert child.strategy.strategy_version == "v1"
        for binding in (parent, child):
            strategy = binding.strategy
            assert (strategy.native_ticket_count, strategy.min_history) == budget
            assert strategy.behavior is ReplayBehavior.DETERMINISTIC
            assert strategy.seed_contract is None
            assert accounts[strategy.strategy_id]["status"] == "EXECUTABLE"
        assert child.strategy.fingerprint
        assert child.strategy.fingerprint != parent.strategy.fingerprint
        sources = accounts[child.strategy.strategy_id]["implementation_fingerprint_source_sha256"]
        assert accounts[sid]["source_sha256"] in sources.values()
        assert "src/lottolab/application/biglotto_layout_catalog.py" in sources


def _draws() -> tuple[ReplayDraw, ...]:
    rng = random.Random(20261212)
    draws: list[ReplayDraw] = []
    for index in range(302):
        numbers = rng.sample(range(1, 50), 7)
        draws.append(
            ReplayDraw(
                LotteryType.BIG_LOTTO,
                str(110000001 + index),
                date(2021, 1, 1) + timedelta(days=index),
                tuple(sorted(numbers[:6])),
                numbers[6],
            )
        )
    return tuple(draws)


@pytest.mark.parametrize("parent_id", LAYOUT_PARENTS)
def test_layout_matches_ranked_variant_and_ignores_target_and_future(parent_id: str) -> None:
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    by_id = {binding.strategy.strategy_id: binding for binding in bindings}
    parent, child = by_id[parent_id], by_id[f"{parent_id}_layout"]
    replay = BigLottoReplayAdapter((parent, child))
    draws = _draws()
    history, target = draws[:-2], draws[-2]
    original = replay.generate(parent.strategy, history, target)
    variant = structural_variant(
        parent_id, tuple(ticket.main_numbers for ticket in original), OFFICIAL_RANKED_PRIZE
    )
    expected = tuple(ReplayTicket(i, ticket) for i, ticket in enumerate(variant.tickets, 1))
    assert expected != original
    controller = HistoricalReplayController(replay)
    cell = ReplayRepairCell(target.draw_number, child.strategy.strategy_id, ("MISSING",))
    changed = tuple(
        replace(draw, main_numbers=(1, 2, 3, 4, 5, 6), special_number=7)
        if draw.sort_key > history[-1].sort_key
        else draw
        for draw in draws
    )
    for source in (draws, changed):
        request = HistoricalReplayRequest(
            LotteryType.BIG_LOTTO,
            HistoricalReplayMode.RECONCILE,
            ReplaySourceSnapshot(LotteryType.BIG_LOTTO, source),
            (child.strategy,),
            cutoff_draw_number=target.draw_number,
        )
        (record,) = controller.generate_repair_records(request, (cell,))
        assert record.status is ReplayCellStatus.COMPLETE, record.reason
        assert record.causal_history == history
        assert record.tickets == expected
