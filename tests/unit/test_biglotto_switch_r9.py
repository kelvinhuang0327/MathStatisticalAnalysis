from __future__ import annotations

from collections import OrderedDict
from datetime import date, timedelta
from typing import ClassVar

import pytest

from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.strategy_descriptors import strategy_descriptors
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.domain.replay_strategy_inventory import ReplayExecutionCapability
from lottolab.strategies.adapters import biglotto_switch_r9 as switch
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.catalog import UnknownStrategyError, production_catalog
from lottolab.strategies.executable_registry import ExecutableRegistry

pytestmark = pytest.mark.synthetic

_ORTHOGONAL_TICKETS = (
    (1, 2, 3, 4, 5, 6),
    (7, 8, 9, 10, 11, 12),
    (13, 14, 15, 16, 17, 18),
    (19, 20, 21, 22, 23, 24),
    (25, 26, 27, 28, 29, 30),
)
_QUICK_TICKETS = (
    (31, 32, 33, 34, 35, 36),
    (37, 38, 39, 40, 41, 42),
    (43, 44, 45, 46, 47, 48),
    (1, 7, 13, 19, 25, 31),
    (2, 8, 14, 20, 26, 32),
)
_PORTFOLIOS = (_ORTHOGONAL_TICKETS, _QUICK_TICKETS)


def _mother_portfolios(
    _fingerprint: bytes,
    _prefix: tuple[CausalDrawRow, ...],
) -> tuple[tuple[tuple[int, ...], ...], tuple[tuple[int, ...], ...]]:
    return _PORTFOLIOS


class _FixedMother:
    strategy_id: ClassVar[str] = "fixed"

    def __init__(self, tickets: tuple[tuple[int, ...], ...]) -> None:
        self.tickets = tickets

    def get_bets(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        assert lottery_type is LotteryType.BIG_LOTTO
        return self.tickets


def _draw(index: int, winning: tuple[int, ...]) -> ReplayDraw:
    return ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number=str(100000000 + index),
        draw_date=date(2000, 1, 1) + timedelta(days=index),
        main_numbers=winning,
        special_number=49 if 49 not in winning else 48,
    )


def test_switch_r9_selects_quick_from_exactly_the_last_251_prior_outcomes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(switch, "_ORTHOGONAL", _FixedMother(_ORTHOGONAL_TICKETS))
    monkeypatch.setattr(switch, "_QUICK", _FixedMother(_QUICK_TICKETS))
    monkeypatch.setattr(switch, "_mother_portfolios", _mother_portfolios)
    history = tuple(
        _draw(index, _ORTHOGONAL_TICKETS[0] if index < 500 else _QUICK_TICKETS[0])
        for index in range(751)
    )
    target = ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number="100000751",
        draw_date=date(2002, 1, 21),
        main_numbers=(1, 3, 5, 7, 9, 11),
        special_number=49,
    )

    actual = switch.BigLottoSwitchR9Adapter().get_replay_tickets(history, target)

    assert tuple(ticket.main_numbers for ticket in actual) == _QUICK_TICKETS
    assert tuple(ticket.ticket_position for ticket in actual) == (1, 2, 3, 4, 5)


def test_switch_r9_tie_breaks_to_orthogonal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(switch, "_ORTHOGONAL", _FixedMother(_ORTHOGONAL_TICKETS))
    monkeypatch.setattr(switch, "_QUICK", _FixedMother(_QUICK_TICKETS))
    monkeypatch.setattr(switch, "_mother_portfolios", _mother_portfolios)
    history = tuple(_draw(index, (1, 8, 15, 22, 29, 36)) for index in range(751))
    target = ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number="100000751",
        draw_date=date(2002, 1, 21),
        main_numbers=(1, 3, 5, 7, 9, 11),
        special_number=49,
    )

    actual = switch.BigLottoSwitchR9Adapter().get_replay_tickets(history, target)

    assert tuple(ticket.main_numbers for ticket in actual) == _ORTHOGONAL_TICKETS


def test_switch_r9_fails_closed_when_historical_special_number_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(switch, "_mother_portfolios", _mother_portfolios)
    history = list(_draw(index, (1, 3, 5, 7, 9, 11)) for index in range(751))
    history[-1] = ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number="100000750",
        draw_date=date(2002, 1, 20),
        main_numbers=(1, 3, 5, 7, 9, 11),
        special_number=None,
    )
    target = ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number="100000751",
        draw_date=date(2002, 1, 21),
        main_numbers=(1, 3, 5, 7, 9, 11),
        special_number=49,
    )

    with pytest.raises(switch.InvalidOutput, match="missing special number"):
        switch.BigLottoSwitchR9Adapter().get_replay_tickets(tuple(history), target)


def test_switch_r9_selection_uses_both_historical_prize_eras(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orthogonal_tickets = (
        (30, 31, 32, 33, 34, 35),
        (36, 37, 38, 39, 40, 41),
        (42, 43, 44, 45, 46, 47),
        (8, 10, 12, 14, 16, 18),
        (9, 11, 13, 15, 17, 19),
    )
    quick_tickets = (
        (1, 2, 7, 8, 9, 10),
        (11, 12, 13, 14, 15, 16),
        (17, 18, 19, 27, 28, 29),
        (30, 31, 32, 33, 34, 35),
        (36, 37, 38, 39, 40, 41),
    )

    def fixed_mother_portfolios(
        _fingerprint: bytes,
        _prefix: tuple[CausalDrawRow, ...],
    ) -> tuple[
        tuple[tuple[int, ...], ...], tuple[tuple[int, ...], ...]
    ]:
        return orthogonal_tickets, quick_tickets

    monkeypatch.setattr(switch, "_ORTHOGONAL", _FixedMother(orthogonal_tickets))
    monkeypatch.setattr(switch, "_QUICK", _FixedMother(quick_tickets))
    monkeypatch.setattr(switch, "_mother_portfolios", fixed_mother_portfolios)

    def history_ending_at(last_draw_number: int) -> tuple[ReplayDraw, ...]:
        first_draw_number = last_draw_number - 750
        history = [
            ReplayDraw(
                lottery_type=LotteryType.BIG_LOTTO,
                draw_number=str(first_draw_number + index),
                draw_date=date(2000, 1, 1) + timedelta(days=index),
                main_numbers=(20, 21, 22, 23, 24, 25),
                special_number=26,
            )
            for index in range(751)
        ]
        history[-1] = ReplayDraw(
            lottery_type=LotteryType.BIG_LOTTO,
            draw_number=str(last_draw_number),
            draw_date=date(2000, 1, 1) + timedelta(days=750),
            main_numbers=(1, 2, 3, 4, 5, 6),
            special_number=7,
        )
        return tuple(history)

    target = ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number="103000082",
        draw_date=date(2002, 1, 21),
        main_numbers=(1, 3, 5, 7, 9, 11),
        special_number=49,
    )
    adapter = switch.BigLottoSwitchR9Adapter()

    before_boundary = adapter.get_replay_tickets(
        history_ending_at(103000080), target
    )
    at_boundary = adapter.get_replay_tickets(history_ending_at(103000081), target)

    assert tuple(ticket.main_numbers for ticket in before_boundary) == orthogonal_tickets
    assert tuple(ticket.main_numbers for ticket in at_boundary) == quick_tickets


def test_switch_r9_cache_separates_prefixes_when_prior_special_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CountingMother(_FixedMother):
        def __init__(self, tickets: tuple[tuple[int, ...], ...]) -> None:
            super().__init__(tickets)
            self.prefix_lengths: list[int] = []

        def get_bets(
            self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
        ) -> tuple[tuple[int, ...], ...]:
            self.prefix_lengths.append(len(history))
            return super().get_bets(history, lottery_type)

    orthogonal = CountingMother(_ORTHOGONAL_TICKETS)
    quick = CountingMother(_QUICK_TICKETS)
    monkeypatch.setattr(switch, "_ORTHOGONAL", orthogonal)
    monkeypatch.setattr(switch, "_QUICK", quick)
    cache: OrderedDict[
        bytes,
        tuple[tuple[tuple[int, ...], ...], tuple[tuple[int, ...], ...]],
    ] = OrderedDict()
    monkeypatch.setattr(switch, "_PORTFOLIO_CACHE", cache)

    history = [
        ReplayDraw(
            lottery_type=LotteryType.BIG_LOTTO,
            draw_number=str(200000000 + index),
            draw_date=date(2060, 1, 1) + timedelta(days=index),
            main_numbers=_ORTHOGONAL_TICKETS[0],
            special_number=48,
        )
        for index in range(751)
    ]
    first_history = tuple(history)
    second_history_list = list(first_history)
    first_draw = second_history_list[0]
    second_history_list[0] = ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number=first_draw.draw_number,
        draw_date=first_draw.draw_date,
        main_numbers=first_draw.main_numbers,
        special_number=49,
    )
    target = ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number="200000751",
        draw_date=date(2062, 1, 21),
        main_numbers=(1, 3, 5, 7, 9, 11),
        special_number=49,
    )

    adapter = switch.BigLottoSwitchR9Adapter()
    adapter.get_replay_tickets(first_history, target)
    adapter.get_replay_tickets(tuple(second_history_list), target)

    expected_prefix_lengths = list(range(500, 751)) * 2
    orthogonal_prefixes = [
        length for length in orthogonal.prefix_lengths if 500 <= length <= 750
    ]
    quick_prefixes = [length for length in quick.prefix_lengths if 500 <= length <= 750]
    assert sorted(orthogonal_prefixes) == sorted(expected_prefix_lengths)
    assert sorted(quick_prefixes) == sorted(expected_prefix_lengths)


def test_switch_r9_is_registered_in_native_inventory() -> None:
    descriptor = next(
        item
        for item in strategy_descriptors()
        if item.strategy_id == switch.BigLottoSwitchR9Adapter.strategy_id
    )
    bindings, _ = native_strategy_inventory(
        LotteryType.BIG_LOTTO,
        include_explicit_k5_research=True,
    )
    binding = next(item for item in bindings if item.strategy.strategy_id == descriptor.strategy_id)

    assert descriptor.ticket_count == 5
    assert descriptor.fingerprint_algorithm == "k5_switch_r9"
    assert binding.strategy.min_history == 751
    assert binding.strategy.fingerprint is not None


def test_switch_r9_is_historical_backfill_only_and_fails_closed_for_live_prediction() -> None:
    strategy_id = switch.BigLottoSwitchR9Adapter.strategy_id
    adapter = switch.BigLottoSwitchR9Adapter()
    history = tuple(
        CausalDrawRow(
            draw=str(100000000 + index),
            date=(date(2000, 1, 1) + timedelta(days=index)).isoformat(),
            numbers=(1, 2, 3, 4, 5, 6),
        )
        for index in range(adapter.min_history)
    )

    assert strategy_id not in ExecutableRegistry(production_catalog()).executable_ids()
    with pytest.raises(UnknownStrategyError, match=strategy_id):
        ExecutableRegistry(production_catalog()).load_adapter(strategy_id)
    with pytest.raises(switch.RejectPrediction, match="historical replay hook"):
        adapter.get_bets(history, LotteryType.BIG_LOTTO)

    item = next(
        candidate
        for candidate in load_replay_strategy_inventory().items
        if candidate.strategy_id == strategy_id
        and candidate.strategy_version == adapter.strategy_version
    )
    assert item.execution_capability is ReplayExecutionCapability.EXECUTABLE
    assert item.native_ticket_count == adapter.native_ticket_count == 5
    assert item.reconstructable is True
    assert item.wrapper_callable is True
    assert item.backfill_native_binding is True
    assert item.backfill_runnable is True
    assert "historical Replay Backfill adapter only" in item.reconstruction_reason
    assert "not registered in the production catalog" in item.reconstruction_reason
