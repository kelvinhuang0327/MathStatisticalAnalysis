"""Ledger layout variants remap one draw's parent tickets and change nothing else."""

from __future__ import annotations

from datetime import date
from typing import ClassVar

import pytest

from lottolab.application.biglotto_ledger_layout_variants import (
    LEDGER_LAYOUT_PARENT_IDS,
    MAX_LEDGER_LAYOUT_TICKETS,
    BigLottoLedgerLayout,
    add_ledger_layout_variants,
)
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    remap_to_best_known_layout,
)
from lottolab.application.biglotto_selection_layout import MAX_LAYOUT_TICKETS
from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    binding_from_implementation,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.use_cases.historical_replay_controller import ReplayTypedClosure
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw, ReplayTicket
from lottolab.strategies.adapters.base import InsufficientHistory, SourceNativePortfolioClosure

pytestmark = pytest.mark.synthetic

# Fourteen heavily overlapping tickets: each one differs from the next by a single number.
_PARENT_TICKETS = tuple((1, 2, 3, 4, 5, number) for number in range(6, 20))


class _Parent:
    strategy_id: ClassVar[str] = "legacy_biglotto__fixture"
    strategy_name: ClassVar[str] = "fixture"
    strategy_version: ClassVar[str] = "v1"
    min_history: ClassVar[int] = 0
    native_ticket_count: ClassVar[int] = 14

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.targets: list[ReplayDraw] = []

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        self.targets.append(target)
        if self.error is not None:
            raise self.error
        return tuple(ReplayTicket(i, numbers) for i, numbers in enumerate(_PARENT_TICKETS, 1))


def _draw(number: str, day: int) -> ReplayDraw:
    return ReplayDraw(LotteryType.BIG_LOTTO, number, date(2026, 1, day), (7, 8, 9, 10, 11, 12), 13)


_HISTORY = (_draw("115000001", 1),)
_TARGET = _draw("115000002", 2)


def test_variant_remaps_this_draws_parent_tickets_and_hides_the_result() -> None:
    parent = _Parent()
    binding = binding_from_implementation(parent)
    layout = BigLottoLedgerLayout(binding)

    tickets = layout.get_replay_tickets(_HISTORY, _TARGET)

    assert layout.strategy_id == "legacy_biglotto__fixture_layout"
    assert layout.strategy_version == "v1+layout_v1"
    assert [t.ticket_position for t in tickets] == list(range(1, 15))
    assert tuple(t.main_numbers for t in tickets) == remap_to_best_known_layout(
        _PARENT_TICKETS, OFFICIAL_ANY_PRIZE
    )
    assert len({t.main_numbers for t in tickets}) == 14
    assert all(
        len(set(t.main_numbers)) == 6 and 1 <= min(t.main_numbers) <= max(t.main_numbers) <= 49
        for t in tickets
    )
    assert parent.targets[0].main_numbers == (0,)
    assert parent.targets[0].special_number is None
    assert BigLottoReplayAdapter((binding,)).generate(binding.strategy, _HISTORY, _TARGET) == tuple(
        ReplayTicket(i, numbers) for i, numbers in enumerate(_PARENT_TICKETS, 1)
    )


def test_variant_rejects_history_at_or_after_the_target() -> None:
    layout = BigLottoLedgerLayout(binding_from_implementation(_Parent()))

    with pytest.raises(ValueError, match="strictly earlier"):
        layout.get_replay_tickets((_TARGET,), _TARGET)


@pytest.mark.parametrize(
    "error", [ReplayTypedClosure("OUTSIDE_LEDGER"), InsufficientHistory("warm-up")]
)
def test_parent_cell_status_exceptions_pass_through(error: Exception) -> None:
    layout = BigLottoLedgerLayout(binding_from_implementation(_Parent(error)))

    with pytest.raises(type(error)) as caught:
        layout.get_replay_tickets(_HISTORY, _TARGET)

    assert caught.value is error


def test_source_native_closure_is_rebound_to_the_variant() -> None:
    closure = SourceNativePortfolioClosure(
        strategy_id=_Parent.strategy_id, expected_ticket_count=14, actual_ticket_count=13
    )
    layout = BigLottoLedgerLayout(binding_from_implementation(_Parent(closure)))

    with pytest.raises(SourceNativePortfolioClosure) as caught:
        layout.get_replay_tickets(_HISTORY, _TARGET)

    assert caught.value.strategy_id == "legacy_biglotto__fixture_layout"
    assert caught.value.actual_ticket_count == 13


def test_wider_cap_does_not_move_the_existing_one() -> None:
    assert (MAX_LAYOUT_TICKETS, MAX_LEDGER_LAYOUT_TICKETS) == (10, 54)


def test_a_missing_listed_parent_fails_loudly() -> None:
    with pytest.raises(ValueError, match="parent is not bound"):
        add_ledger_layout_variants({}, {})


def test_registry_view_adds_exactly_the_listed_variants() -> None:
    bindings, accounts = native_strategy_inventory(
        LotteryType.BIG_LOTTO, include_explicit_k5_research=True
    )
    by_id = {binding.strategy.strategy_id: binding for binding in bindings}
    added = {
        sid
        for sid, binding in by_id.items()
        if isinstance(binding.implementation, BigLottoLedgerLayout)
    }

    assert len(LEDGER_LAYOUT_PARENT_IDS) == 14
    assert added == {f"{parent_id}_layout" for parent_id in LEDGER_LAYOUT_PARENT_IDS}
    for parent_id in LEDGER_LAYOUT_PARENT_IDS:
        parent = by_id[parent_id].strategy
        variant = by_id[f"{parent_id}_layout"].strategy
        assert variant.strategy_version == f"{parent.strategy_version}+layout_v1"
        assert variant.native_ticket_count == parent.native_ticket_count
        assert variant.min_history == parent.min_history
        assert variant.behavior is parent.behavior
        assert variant.fingerprint
        assert accounts[variant.strategy_id]["parent_strategy_id"] == parent_id

    default_bindings, _accounts = native_strategy_inventory(LotteryType.BIG_LOTTO)
    assert not {b.strategy.strategy_id for b in default_bindings} & added
