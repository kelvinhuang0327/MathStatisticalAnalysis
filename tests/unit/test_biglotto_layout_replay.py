"""Official-prize layout variants preserve the parent budget and causal cutoff."""

from __future__ import annotations

import ast
import random
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from tests.fixtures.biglotto_layout import LAYOUT_IDENTITIES, LAYOUT_PARENTS, SELECTION_PARENTS

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    OFFICIAL_RANKED_PRIZE,
)
from lottolab.application.biglotto_layout_replay import BigLottoLayoutAdapter
from lottolab.application.biglotto_selection_layout import BigLottoSelectionLayout
from lottolab.application.biglotto_structural_variants import structural_variant
from lottolab.application.fixed_layout_reference_registration import (
    FIXED_LAYOUT_REFERENCE_SPECS,
)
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

# Ranked-prize imports are limited to the explicit research allowlist;
# native replay adapters use OFFICIAL_ANY_PRIZE.
RANKED_PRIZE_RESEARCH_IMPORT_ALLOWLIST = frozenset(
    {
        "lottolab.application.layout_paired_backtest",
        "lottolab.research.b649_k31_k40_layout_search_r2",
    }
)


def test_layout_bindings_preserve_parent_contracts() -> None:
    bindings, accounts = native_strategy_inventory(LotteryType.BIG_LOTTO)
    by_id = {binding.strategy.strategy_id: binding for binding in bindings}
    fixed_small_layout_reference_ids = {
        spec.strategy_id
        for spec in FIXED_LAYOUT_REFERENCE_SPECS
        if spec.lottery_type is LotteryType.BIG_LOTTO and spec.ticket_count <= 10
    }
    selection_parents = {
        sid: parent
        for sid, parent in SELECTION_PARENTS.items()
        if sid not in fixed_small_layout_reference_ids
    }
    expected_layout_identities = LAYOUT_IDENTITIES - {
        (f"{spec.strategy_id}_layout", f"{spec.strategy_version}+layout_v1")
        for spec in FIXED_LAYOUT_REFERENCE_SPECS
        if spec.lottery_type is LotteryType.BIG_LOTTO and spec.ticket_count <= 10
    }
    # The 25-ticket parent has its own layout adapter, so its source-order
    # sibling keeps that layout's version scheme.
    expected_layout_identities |= {
        (
            "legacy_biglotto__auto_optimizer_alpha__7eaa9572e384__source_order_v1_layout",
            "v1+source_order_v1",
        )
    }
    assert {
        (sid, b.strategy.strategy_version) for sid, b in by_id.items() if sid.endswith("_layout")
    } == expected_layout_identities
    source_order_parents = {sid for sid in selection_parents if sid.endswith("__source_order_v1")}
    # 30 parents, less three outside the default inventory and two above 10 tickets,
    # plus the catalog-registered backtest_sum_constraint source-order successor.
    assert len(source_order_parents) == 26
    assert Counter(
        p.native_ticket_count
        for sid, p in selection_parents.items()
        if sid not in source_order_parents
    ) == {
        1: 57,
        2: 27,
        3: 28,
        4: 7,
        5: 22,
        6: 3,
        7: 11,
        8: 4,
        10: 3,
    }
    for sid, strategy in selection_parents.items():
        child = by_id[f"{sid}_layout"]
        assert isinstance(child.implementation, BigLottoSelectionLayout)
        assert child.implementation.parent == strategy
        assert child.strategy.min_history == strategy.min_history
        assert child.strategy.native_ticket_count == strategy.native_ticket_count
        assert child.strategy.behavior is strategy.behavior
        assert child.strategy.seed_contract == strategy.seed_contract
        assert child.strategy.fingerprint and child.strategy.fingerprint != strategy.fingerprint
        account = accounts[child.strategy.strategy_id]
        assert account["parent_strategy_version"] == strategy.strategy_version
        assert account["parent_fingerprint"] == strategy.fingerprint
        assert account["training_status"] == accounts[sid]["training_status"]
        assert account.get("training_holdout_size") == accounts[sid].get("training_holdout_size")
        assert (
            "src/lottolab/application/biglotto_layout_catalog.py"
            in (account["implementation_fingerprint_source_sha256"])
        )
    for sid, budget in LAYOUT_PARENTS.items():
        parent = by_id[sid]
        child = by_id[f"{sid}_layout"]
        if budget[0] > 10:
            assert isinstance(child.implementation, BigLottoLayoutAdapter)
            assert child.implementation.parent_strategy_id == sid
            assert child.implementation.parent_adapter_type is type(parent.implementation)
            assert child.strategy.strategy_version == "v1"
            sources = accounts[child.strategy.strategy_id][
                "implementation_fingerprint_source_sha256"
            ]
            assert accounts[sid]["source_sha256"] in sources.values()
        assert parent.strategy.strategy_version == "v0.1"
        for binding in (parent, child):
            strategy = binding.strategy
            assert (strategy.native_ticket_count, strategy.min_history) == budget
            assert strategy.behavior is ReplayBehavior.DETERMINISTIC
            assert strategy.seed_contract is None
            assert accounts[strategy.strategy_id]["status"] == "EXECUTABLE"
        assert child.strategy.fingerprint
        assert child.strategy.fingerprint != parent.strategy.fingerprint
        sources = accounts[child.strategy.strategy_id]["implementation_fingerprint_source_sha256"]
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
def test_layout_matches_any_prize_variant_and_ignores_target_and_future(parent_id: str) -> None:
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    by_id = {binding.strategy.strategy_id: binding for binding in bindings}
    parent, child = by_id[parent_id], by_id[f"{parent_id}_layout"]
    replay = BigLottoReplayAdapter((parent, child))
    draws = _draws()
    history, target = draws[:-2], draws[-2]
    original = replay.generate(parent.strategy, history, target)
    variant = structural_variant(
        parent_id,
        tuple(ticket.main_numbers for ticket in original),
        OFFICIAL_ANY_PRIZE if len(original) <= 10 else OFFICIAL_RANKED_PRIZE,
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


def test_registered_layout_replay_keeps_ranked_prize_imports_in_research_allowlist() -> None:
    source_root = Path(__file__).resolve().parents[2] / "src" / "lottolab"
    if not source_root.is_dir():
        pytest.skip("lottolab source tree is unavailable in this checkout")

    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    registered_adapter_modules = {
        type(binding.implementation).__module__
        for binding in bindings
        if isinstance(binding.implementation, BigLottoLayoutAdapter)
    }
    assert registered_adapter_modules == {
        "lottolab.application.biglotto_layout_replay",
        "lottolab.application.biglotto_source_order_v1",
    }

    ranked_prize_importers: set[str] = set()
    source_parent = source_root.parent
    for source_path in source_root.rglob("*.py"):
        module_name = ".".join(source_path.relative_to(source_parent).with_suffix("").parts)
        syntax_tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        if any(
            isinstance(node, ast.ImportFrom)
            and any(alias.name == "OFFICIAL_RANKED_PRIZE" for alias in node.names)
            for node in ast.walk(syntax_tree)
        ):
            ranked_prize_importers.add(module_name)

    assert ranked_prize_importers == RANKED_PRIZE_RESEARCH_IMPORT_ALLOWLIST
    assert registered_adapter_modules.isdisjoint(ranked_prize_importers)


@pytest.mark.parametrize(
    "parent_id",
    [
        "legacy_biglotto__frontend_monte_carlo_strategy__9d8fe030546e",
        "legacy_biglotto__test_cluster_cover__5b43959e7c55",
        "legacy_biglotto__predict_biglotto_apriori__cda690ae84c2",
        "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor",
    ],
)
def test_selection_layout_keeps_seed_and_draw_specific_budget(parent_id: str) -> None:
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    by_id = {b.strategy.strategy_id: b.strategy for b in bindings}
    parent, child = by_id[parent_id], by_id[parent_id + "_layout"]
    replay = BigLottoReplayAdapter(bindings)
    draws = _draws()
    history, target = draws[:299], draws[299]
    expected_k = replay.expected_native_ticket_count(parent, history, target)
    original = replay.generate(parent, history, target)
    assert replay.expected_native_ticket_count(child, history, target) == expected_k
    mapped = replay.generate(child, history, target)
    assert len(mapped) == len(original) == expected_k
    assert len({n for ticket in mapped for n in ticket.main_numbers}) == 6 * expected_k
    if expected_k == 1:
        assert mapped == original
    changed = replace(target, main_numbers=(1, 2, 3, 4, 5, 6), special_number=7)
    assert replay.generate(child, history, changed) == mapped
    with pytest.raises(ValueError, match="strictly earlier"):
        replay.generate(child, (*history, target), target)


def test_short_parent_portfolio_closes_both_arms_without_filling_tickets() -> None:
    sid = "legacy_biglotto__test_cluster_cover__5b43959e7c55"
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    adapter = BigLottoReplayAdapter(
        b for b in bindings if b.strategy.strategy_id in {sid, sid + "_layout"}
    )
    draws = _draws()
    target = draws[300]
    request = HistoricalReplayRequest(
        LotteryType.BIG_LOTTO,
        HistoricalReplayMode.RECONCILE,
        ReplaySourceSnapshot(LotteryType.BIG_LOTTO, draws),
        adapter.strategies,
        cutoff_draw_number=target.draw_number,
    )
    cells = tuple(
        ReplayRepairCell(target.draw_number, strategy.strategy_id, ("MISSING",))
        for strategy in adapter.strategies
    )
    records = HistoricalReplayController(adapter).generate_repair_records(request, cells)
    assert len(records) == 2
    for record in records:
        assert record.status is ReplayCellStatus.TYPED_CLOSURE
        assert record.expected_native_ticket_count == 3
        assert not record.tickets and not record.evaluations
