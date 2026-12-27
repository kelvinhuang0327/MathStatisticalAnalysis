from __future__ import annotations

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

    def get_bets(self, history: object, lottery_type: LotteryType) -> tuple[tuple[int, ...], ...]:
        assert type(history) is tuple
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
