"""Unit tests for BIG_LOTTO disjoint-ticket repair wrapper and 8 native bindings."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import ast
import inspect
from datetime import date, timedelta
from pathlib import Path
from typing import cast

import pytest

from lottolab.application.historical_replay_adapters import BigLottoReplayAdapter
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior, ReplayDraw
from lottolab.domain.replay_strategy_inventory import (
    ReplayDataStatus,
    ReplayExecutionCapability,
)
from lottolab.strategies.adapters import biglotto_disjoint_repair as repair_module
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InsufficientHistory,
    InvalidOutput,
    PortfolioBetAdapter,
)
from lottolab.strategies.adapters.biglotto_disjoint_repair import (
    DISJOINT_REPAIR_ADAPTER_TYPES,
    BigLottoAprioriDisjointRepairAdapter,
    BigLottoSocialWisdomDisjointRepairAdapter,
    _BigLottoDisjointRepairAdapter,
    repair_tickets_disjoint,
)

EXPECTED_REPAIR_SPECS: tuple[tuple[str, int], ...] = (
    ("legacy_biglotto__high_prize_trend_optimizer__0fc72409150e", 7),
    ("legacy_biglotto__predict_biglotto_115000002_zone_balance__8febca575f5d", 5),
    ("legacy_biglotto__predict_biglotto_echo_phase2__51c44b5c13d4", 5),
    ("legacy_biglotto__predict_biglotto_apriori__cda690ae84c2", 7),
    ("legacy_biglotto__test_pce__9c0cf22b4217", 3),
    ("legacy_biglotto__predict_biglotto_7bets_cluster__8f55b5d94669", 7),
    ("legacy_biglotto__social_wisdom_predictor__a00829b5d875", 8),
    ("legacy_biglotto__predict_biglotto_elite7__eb46a9856446", 7),
)


def _draw(index: int, numbers: tuple[int, ...]) -> ReplayDraw:
    return ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number=str(96000000 + index),
        draw_date=date(2007, 1, 2) + timedelta(days=3 * (index - 1)),
        main_numbers=numbers,
        special_number=next(number for number in range(49, 0, -1) if number not in numbers),
    )


def _history(count: int) -> tuple[ReplayDraw, ...]:
    draws: list[ReplayDraw] = []
    for index in range(1, count + 1):
        pool: list[int] = []
        cursor = (index * 7) % 49 + 1
        while len(pool) < 6:
            if cursor not in pool:
                pool.append(cursor)
            cursor = (cursor + 7) % 49 + 1
        draws.append(_draw(index, tuple(sorted(pool))))
    return tuple(draws)


def test_disjoint_input_is_preserved_unchanged() -> None:
    for ticket_count in (3, 5, 7, 8):
        tickets = tuple(
            tuple(range(offset * 6 + 1, offset * 6 + 7)) for offset in range(ticket_count)
        )
        repaired = repair_tickets_disjoint(tickets, expected_ticket_count=ticket_count)
        assert repaired == tickets


def test_overlapping_tickets_keep_first_ticket_and_make_all_tickets_disjoint() -> None:
    tickets = (
        (5, 10, 15, 20, 25, 30),
        (5, 10, 12, 18, 25, 35),
        (10, 12, 20, 22, 30, 40),
    )
    repaired = repair_tickets_disjoint(tickets, expected_ticket_count=3)
    assert repaired[0] == tickets[0]
    assert repaired == (
        (5, 10, 15, 20, 25, 30),
        (1, 12, 18, 22, 35, 40),
        (2, 3, 4, 6, 7, 8),
    )
    flattened = [number for ticket in repaired for number in ticket]
    assert len(repaired) == 3
    assert len(flattened) == 18
    assert len(set(flattened)) == 18
    assert all(tuple(sorted(ticket)) == ticket for ticket in repaired)


def test_short_priority_list_fills_smallest_unused_numbers_ascending() -> None:
    tickets = (
        (2, 4, 6, 8, 10, 12),
        (2, 4, 6, 8, 10, 12),
        (2, 4, 6, 8, 10, 14),
    )
    # L before fill = [2, 4, 6, 8, 10, 12, 14] (7 numbers);
    # need 11 more: 1, 3, 5, 7, 9, 11, 13, 15, 16, 17, 18.
    repaired = repair_tickets_disjoint(tickets, expected_ticket_count=3)
    assert repaired == (
        (2, 4, 6, 8, 10, 12),
        (1, 3, 5, 7, 9, 14),
        (11, 13, 15, 16, 17, 18),
    )


def test_k8_uses_exactly_48_unique_numbers() -> None:
    identical_eight = tuple((1, 2, 3, 4, 5, 6) for _ in range(8))
    repaired = repair_tickets_disjoint(identical_eight, expected_ticket_count=8)
    assert len(repaired) == 8
    flattened = [number for ticket in repaired for number in ticket]
    assert len(flattened) == 48
    assert set(flattened) == set(range(1, 49))
    assert repaired[0] == (1, 2, 3, 4, 5, 6)
    assert repaired[-1] == (43, 44, 45, 46, 47, 48)


def test_repair_output_depends_only_on_tickets_and_never_reads_draw_outcomes() -> None:
    # Pure function signature takes only tickets + expected_ticket_count, no draw/db arguments.
    signature = inspect.signature(repair_tickets_disjoint)
    assert list(signature.parameters) == ["tickets", "expected_ticket_count"]

    # Source inspection confirms biglotto_disjoint_repair has no DB/file/network calls.
    source_path = Path(inspect.getsourcefile(repair_module) or "")
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported_modules.add(node.module)
    forbidden = (
        "sqlite3",
        "urllib",
        "http",
        "httpx",
        "requests",
        "pathlib",
        "lottolab.infrastructure",
    )
    assert not any(mod.startswith(forbidden) for mod in imported_modules)

    # Identical history with different target draw winning numbers yields identical tickets.
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    by_id = {b.strategy.strategy_id: b for b in bindings}
    repair_bindings = tuple(
        by_id[f"{parent_id}__disjoint_repair_v1"] for parent_id, _ in EXPECTED_REPAIR_SPECS
    )
    adapter = BigLottoReplayAdapter(repair_bindings)
    history = _history(160)
    target_a = _draw(161, (1, 2, 3, 4, 5, 6))
    target_b = _draw(161, (44, 45, 46, 47, 48, 49))
    for binding in repair_bindings:
        assert adapter.generate(binding.strategy, history, target_a) == adapter.generate(
            binding.strategy, history, target_b
        )


def test_invalid_inputs_fail_closed_without_fabricating_tickets() -> None:
    valid_ticket = (1, 2, 3, 4, 5, 6)
    with pytest.raises(InvalidOutput):
        repair_tickets_disjoint((valid_ticket, (7, 8, 9, 10, 11, 12)), expected_ticket_count=3)
    with pytest.raises(InvalidOutput):
        repair_tickets_disjoint(
            (
                valid_ticket,
                (7, 8, 9, 10, 11, 12),
                (13, 14, 15, 16, 17, 18),
                (19, 20, 21, 22, 23, 24),
            ),
            expected_ticket_count=3,
        )
    with pytest.raises(InvalidOutput):
        repair_tickets_disjoint(
            ((1, 2, 3, 4, 5), (7, 8, 9, 10, 11, 12), (13, 14, 15, 16, 17, 18)),
            expected_ticket_count=3,
        )
    with pytest.raises(InvalidOutput):
        repair_tickets_disjoint(
            ((1, 1, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12), (13, 14, 15, 16, 17, 18)),
            expected_ticket_count=3,
        )
    with pytest.raises(InvalidOutput):
        repair_tickets_disjoint(
            ((0, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12), (13, 14, 15, 16, 17, 18)),
            expected_ticket_count=3,
        )
    with pytest.raises(InvalidOutput):
        repair_tickets_disjoint(
            ((1, 2, 3, 4, 5, 50), (7, 8, 9, 10, 11, 12), (13, 14, 15, 16, 17, 18)),
            expected_ticket_count=3,
        )
    with pytest.raises(InvalidOutput):
        repair_tickets_disjoint(
            cast(
                tuple[tuple[int, ...], ...],
                ((True, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12), (13, 14, 15, 16, 17, 18)),
            ),
            expected_ticket_count=3,
        )
    with pytest.raises(InvalidOutput):
        repair_tickets_disjoint(
            cast(
                tuple[tuple[int, ...], ...],
                [valid_ticket, (7, 8, 9, 10, 11, 12), (13, 14, 15, 16, 17, 18)],
            ),
            expected_ticket_count=3,
        )

    # Parent failure (insufficient history) fails closed without fabrication.
    social_repair = BigLottoSocialWisdomDisjointRepairAdapter()
    with pytest.raises(InsufficientHistory):
        social_repair.get_bets((), LotteryType.BIG_LOTTO)

    # Parent emitting fewer than K tickets (e.g. mocked variable portfolio) raises InvalidOutput.
    class _ShortParentAdapter(PortfolioBetAdapter):
        strategy_id = "short_parent"
        strategy_name = "short"
        strategy_version = "v0.1"
        min_history = 1
        supported_lottery_types = (LotteryType.BIG_LOTTO,)
        native_ticket_count = 3
        minimum_native_ticket_count = 1
        maximum_native_ticket_count = 3

        def _predict_all(
            self,
            history: tuple[CausalDrawRow, ...],
            lottery_type: LotteryType,
        ) -> tuple[tuple[int, ...], ...]:
            del history, lottery_type
            return ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12))

    class _ShortRepairAdapter(_BigLottoDisjointRepairAdapter):
        strategy_id = "short_parent__disjoint_repair_v1"
        strategy_name = "short—重疊票改互斥修正版"
        parent_strategy_id = "short_parent"
        parent_adapter_type = _ShortParentAdapter
        native_ticket_count = 3

    short_repair = _ShortRepairAdapter()
    rows = (CausalDrawRow(draw="96000001", date="2007-01-02", numbers=(1, 2, 3, 4, 5, 6)),)
    with pytest.raises(InvalidOutput, match="expected 3 native tickets"):
        short_repair.get_bets(rows, LotteryType.BIG_LOTTO)


def test_apriori_disjoint_repair_inherits_parent_bounds_and_rejects_zero_output() -> None:
    adapter = BigLottoAprioriDisjointRepairAdapter()
    assert adapter.native_ticket_count_bounds() == (2, 7)

    no_rule_history = (
        CausalDrawRow(draw="96000001", date="2007-01-02", numbers=(1, 2, 3, 4, 5, 6)),
    )
    with pytest.raises(InvalidOutput, match="expected between 2 and 7 native tickets, got 0"):
        adapter.get_bets(no_rule_history, LotteryType.BIG_LOTTO)


def test_eight_disjoint_repair_strategies_registered_and_match_manual_repair() -> None:
    assert len(DISJOINT_REPAIR_ADAPTER_TYPES) == 8
    bindings, accounts = native_strategy_inventory(LotteryType.BIG_LOTTO)
    by_id = {b.strategy.strategy_id: b for b in bindings}
    inventory = load_replay_strategy_inventory()
    inv_by_key = {
        (item.lottery_type, item.strategy_id, item.strategy_version): item
        for item in inventory.items
    }

    history = _history(160)
    target = _draw(161, (3, 9, 15, 21, 27, 33))

    for parent_id, expected_k in EXPECTED_REPAIR_SPECS:
        repair_id = f"{parent_id}__disjoint_repair_v1"
        parent_binding = by_id[parent_id]
        repair_binding = by_id[repair_id]
        assert repair_binding.strategy.strategy_version == "v1"
        assert repair_binding.strategy.native_ticket_count == expected_k
        assert repair_binding.strategy.behavior is ReplayBehavior.DETERMINISTIC
        assert "重疊票改互斥修正版" in repair_binding.strategy.strategy_name
        assert accounts[repair_id]["status"] == "EXECUTABLE"

        inv_item = inv_by_key[(LotteryType.BIG_LOTTO, repair_id, "v1")]
        assert inv_item.execution_capability is ReplayExecutionCapability.EXECUTABLE
        assert inv_item.replay_data_status is ReplayDataStatus.RECONSTRUCTABLE
        assert inv_item.backfill_native_binding is True
        assert "重疊票改互斥修正版" in inv_item.display_name
        assert inv_item.adapter_mapping is not None
        assert inv_item.adapter_mapping.strategy_id == repair_id
        assert inv_item.adapter_mapping.strategy_version == "v1"
        assert (
            inv_item.adapter_mapping.replay_adapter
            == "lottolab.application.historical_replay_adapters.BigLottoReplayAdapter"
        )

        # Parent v0.1 stays untouched and executable.
        parent_item = inv_by_key[(LotteryType.BIG_LOTTO, parent_id, "v0.1")]
        assert parent_item.execution_capability is ReplayExecutionCapability.EXECUTABLE

        parent_adapter = BigLottoReplayAdapter((parent_binding,))
        repair_adapter = BigLottoReplayAdapter((repair_binding,))
        parent_tickets = parent_adapter.generate(parent_binding.strategy, history, target)
        repair_tickets = repair_adapter.generate(repair_binding.strategy, history, target)
        expected_tickets = repair_tickets_disjoint(
            tuple(t.main_numbers for t in parent_tickets),
            expected_ticket_count=expected_k,
        )
        assert tuple(t.main_numbers for t in repair_tickets) == expected_tickets
