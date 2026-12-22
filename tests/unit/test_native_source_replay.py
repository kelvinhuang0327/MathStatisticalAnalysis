"""Native producer replay preserves positions and the experiment boundary."""

# pyright: reportPrivateUsage=false

from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pytest

from lottolab.application import native_source_replay as replay
from lottolab.application.legacy_history_native_portfolios import LegacyHistoryDraw
from lottolab.application.legacy_history_native_portfolios_wave5 import (
    LegacyHistoryNativeWave5Request,
    generate_legacy_history_native_wave5_portfolio,
)
from lottolab.application.use_cases.historical_replay_controller import ReplayTypedClosure
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.interfaces.cli.replay_backfill import execution_source_files


def _history() -> tuple[ReplayDraw, ...]:
    return tuple(
        ReplayDraw(
            LotteryType.BIG_LOTTO,
            str(115000001 + index),
            date(2026, 1, 1) + timedelta(days=index),
            (1, 2, 3, 4, 5, 6),
        )
        for index in range(10)
    )


def _target() -> ReplayDraw:
    return ReplayDraw(LotteryType.BIG_LOTTO, "115000011", date(2026, 1, 11), (7, 8, 9, 10, 11, 12))


def test_source_portfolio_matches_native_module_and_positions() -> None:
    spec = next(
        s
        for s in replay.native_source_specs()
        if s.source_path == "tools/backtest_moderate_selection.py"
    )
    history = _history()
    legacy = tuple(LegacyHistoryDraw(row.draw_number, (1, 2, 3, 4, 5, 6)) for row in history)
    expected = generate_legacy_history_native_wave5_portfolio(
        LegacyHistoryNativeWave5Request(spec.source_path, _target().draw_number, legacy)
    ).tickets
    actual = replay.NativeSourceReplay(spec).get_replay_tickets(history, _target())
    assert tuple(row.main_numbers for row in actual) == expected
    assert tuple(row.ticket_position for row in actual) == tuple(range(1, len(expected) + 1))


def test_narrower_boundary_rejects_even_a_cached_portfolio(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = next(
        s
        for s in replay.native_source_specs()
        if s.source_path == "tools/backtest_moderate_selection.py"
    )
    monkeypatch.setattr(replay, "selection_upper_bound", _bound_allowed)
    replay.NativeSourceReplay(spec).get_replay_tickets(_history(), _target())
    monkeypatch.setattr(replay, "selection_upper_bound", _bound_narrowed)
    with pytest.raises(ReplayTypedClosure, match="TARGET_AFTER_SELECTION_BOUNDARY"):
        replay.NativeSourceReplay(spec).get_replay_tickets(_history(), _target())


def test_target_outcome_is_not_used_and_future_history_is_rejected() -> None:
    spec = next(
        s
        for s in replay.native_source_specs()
        if s.source_path == "tools/backtest_moderate_selection.py"
    )
    target = _target()
    alternative = ReplayDraw(
        LotteryType.BIG_LOTTO, target.draw_number, target.draw_date, (13, 14, 15, 16, 17, 18)
    )
    adapter = replay.NativeSourceReplay(spec)
    assert adapter.get_replay_tickets(_history(), target) == adapter.get_replay_tickets(
        _history(), alternative
    )
    with pytest.raises(ValueError, match="CAUSAL_CUTOFF_VIOLATION"):
        adapter.get_replay_tickets((*_history(), target), target)


def _bound_allowed(_: str) -> int:
    return 115000011


def _bound_narrowed(_: str) -> int:
    return 115000010


def test_execution_identity_covers_native_sources() -> None:
    names = {path.name for path in execution_source_files()}
    assert "native_source_replay.py" in names
    assert "l8a1_native_source_manifest_v1.json" in names
    assert all(f"{spec.module}.py" in names for spec in replay.native_source_specs())


def test_count_contract_violation_is_not_hidden_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = next(
        s
        for s in replay.native_source_specs()
        if s.source_path == "tools/backtest_moderate_selection.py"
    )
    request, _, source_error = replay._runtime(spec.module)

    def invalid_count(_: object) -> Any:
        raise source_error("FROZEN_SOURCE_NATIVE_TICKET_COUNT_CHANGED")

    def runtime(_: str) -> tuple[Callable[..., Any], Callable[..., Any], type[Exception]]:
        return request, invalid_count, source_error

    replay._produce_checked.cache_clear()
    monkeypatch.setattr(replay, "_runtime", runtime)
    with pytest.raises(source_error, match="FROZEN_SOURCE_NATIVE_TICKET_COUNT_CHANGED"):
        replay.NativeSourceReplay(spec).get_replay_tickets(_history(), _target())


def test_orthogonal_producer_accepts_twenty_one_tickets(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = next(
        s
        for s in replay.native_source_specs()
        if s.source_path == "tools/research_true_orthogonal.py"
    )
    request, _, source_error = replay._runtime(spec.module)

    class Portfolio:
        tickets = ((1, 2, 3, 4, 5, 6),) * 21

    def produce(_: object) -> Portfolio:
        return Portfolio()

    def runtime(_: str) -> tuple[Callable[..., Any], Callable[..., Any], type[Exception]]:
        return request, produce, source_error

    replay._produce_checked.cache_clear()
    monkeypatch.setattr(replay, "_runtime", runtime)
    tickets = replay.NativeSourceReplay(spec).get_replay_tickets(_history(), _target())
    assert len(tickets) == 21
    assert [ticket.ticket_position for ticket in tickets] == list(range(1, 22))
