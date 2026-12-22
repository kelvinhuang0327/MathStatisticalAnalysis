"""Safety and positional output contracts for selection-only ledgers."""

import json
from datetime import date
from hashlib import sha256

import pytest

from lottolab.application import selection_ledger_replay as replay
from lottolab.application.use_cases.historical_replay_controller import ReplayTypedClosure
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.interfaces.cli.replay_backfill import execution_source_files


def _draw(number: str, day: int, numbers: tuple[int, ...]) -> ReplayDraw:
    return ReplayDraw(LotteryType.BIG_LOTTO, number, date(2026, 1, day), numbers)


def _selection_bound(_: str) -> int:
    return 115000011


def test_execution_identity_covers_selection_code_and_resources() -> None:
    names = {path.name for path in execution_source_files()}
    assert "selection_ledger_replay.py" in names
    assert "l8a1_selection_manifest_v1.json" in names
    assert all(spec.resource in names for spec in replay.ledger_specs())
    assert all(
        binding.strategy.fingerprint is None for binding in replay.selection_ledger_bindings()
    )


def test_selection_ledger_checks_history_and_preserves_ticket_positions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = (_draw("115000001", 1, (1, 2, 3, 4, 5, 6)),)
    target = _draw("115000002", 2, (7, 8, 9, 10, 11, 12))
    context = sha256(json.dumps([[1, 2, 3, 4, 5, 6]], separators=(",", ":")).encode()).hexdigest()
    spec = replay.LedgerSpec("id", "v1", "source", "resource", "hash", "original", 2, 0)
    adapter = replay.SelectionLedgerReplay(spec)
    ledger: dict[str, object] = {
        "targets": ["115000001", "115000002"],
        "contexts": ["unused", context],
        "tickets": {"source": [None, [[1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6]]]},
    }

    def load_selection(_: str, __: str) -> dict[str, object]:
        return ledger

    monkeypatch.setattr(replay, "selection_upper_bound", _selection_bound)
    monkeypatch.setattr(replay, "_load_selection", load_selection)
    tickets = adapter.get_replay_tickets(history, target)
    assert [t.ticket_position for t in tickets] == [1, 2]
    assert tickets[0].main_numbers == tickets[1].main_numbers == (1, 2, 3, 4, 5, 6)
    changed = (_draw("115000001", 1, (1, 2, 3, 4, 5, 7)),)
    with pytest.raises(ValueError, match="FROZEN_SOURCE_CONTEXT_IDENTITY_MISMATCH"):
        adapter.get_replay_tickets(changed, target)
    with pytest.raises(ReplayTypedClosure, match="TARGET_OUTSIDE_AVAILABLE"):
        adapter.get_replay_tickets(history, _draw("115000003", 3, (7, 8, 9, 10, 11, 12)))


def test_restricted_target_is_rejected_before_ledger_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = replay.LedgerSpec("id", "v1", "source", "resource", "hash", "original", 2, 0)
    monkeypatch.setattr(replay, "selection_upper_bound", _selection_bound)

    def forbidden(*args: object) -> object:
        raise AssertionError("ledger must not be read")

    monkeypatch.setattr(replay, "_load_selection", forbidden)
    with pytest.raises(ReplayTypedClosure, match="TARGET_AFTER_SELECTION_BOUNDARY"):
        replay.SelectionLedgerReplay(spec).get_replay_tickets(
            (), _draw("115000012", 2, (1, 2, 3, 4, 5, 6))
        )
