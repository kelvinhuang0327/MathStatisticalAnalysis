"""Focused failed-cell and read-only Stage parity checks for contract fixes."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path
from typing import cast

import pytest

from lottolab.application.historical_replay_adapters import BigLottoReplayAdapter
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw, ReplayStrategy, ReplayTicket
from lottolab.strategies.adapters.base import CausalDrawRow, InvalidOutput
from lottolab.strategies.adapters.biglotto_apriori import BigLottoAprioriPredictorAdapter

_WORKTREE_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = (
    _WORKTREE_ROOT.parent.parent
    if _WORKTREE_ROOT.parent.name == ".task-worktrees"
    else _WORKTREE_ROOT
)
STAGE_DATABASES = {
    "legacy_biglotto__negative_selection_biglotto__98f860c52cc2": (
        REPO_ROOT / ".task-data/_scratch/biglotto_lane2_longwindow_20261205/replay-backfill.sqlite3"
    ),
    "legacy_biglotto__predict_biglotto_apriori__cda690ae84c2__disjoint_repair_v1": (
        REPO_ROOT
        / ".task-data/_scratch/biglotto_lane2_lane1_queue_20261205/replay-backfill.sqlite3"
    ),
}
SOURCE_DATABASE = REPO_ROOT / ".task-data/_scratch/biglotto_lane2_source_20261205/lottolab.db"
NEGATIVE_ID = "legacy_biglotto__negative_selection_biglotto__98f860c52cc2"
APRIORI_REPAIR_ID = "legacy_biglotto__predict_biglotto_apriori__cda690ae84c2__disjoint_repair_v1"


@contextmanager
def _readonly_database(path: Path) -> Generator[sqlite3.Connection]:
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    try:
        yield connection
    finally:
        connection.close()


def _require_reference_databases() -> None:
    missing = [path for path in (*STAGE_DATABASES.values(), SOURCE_DATABASE) if not path.is_file()]
    if missing:
        pytest.skip("read-only reference databases are unavailable")


def _read_numbers(value: str, count: int) -> tuple[int, ...]:
    decoded: object = json.loads(value)
    assert type(decoded) is list
    items = cast(list[object], decoded)
    assert len(items) == count
    numbers: list[int] = []
    for item in items:
        assert type(item) is int
        numbers.append(item)
    return tuple(numbers)


def _read_draws() -> tuple[ReplayDraw, ...]:
    _require_reference_databases()
    with _readonly_database(SOURCE_DATABASE) as connection:
        rows = connection.execute(
            "SELECT draw_number,draw_date,main_numbers_json,special_numbers_json "
            "FROM draws WHERE lottery_type=? "
            "ORDER BY draw_date,CAST(draw_number AS INTEGER)",
            (LotteryType.BIG_LOTTO.value,),
        ).fetchall()
    draws: list[ReplayDraw] = []
    for row in rows:
        main_numbers = _read_numbers(row["main_numbers_json"], 6)
        special_numbers = _read_numbers(row["special_numbers_json"], 1)
        draws.append(
            ReplayDraw(
                lottery_type=LotteryType.BIG_LOTTO,
                draw_number=str(row["draw_number"]),
                draw_date=date.fromisoformat(row["draw_date"]),
                main_numbers=main_numbers,
                special_number=special_numbers[0],
            )
        )
    assert draws
    return tuple(draws)


def _read_cells(database: Path, strategy_id: str, status: str) -> list[sqlite3.Row]:
    with _readonly_database(database) as connection:
        return connection.execute(
            "SELECT cell_identity,target_draw_id,target_draw_date,payload_json "
            "FROM replay_backfill_cells "
            "WHERE strategy_id=? AND execution_status=? "
            "ORDER BY target_draw_date,CAST(target_draw_id AS INTEGER)",
            (strategy_id, status),
        ).fetchall()


def _replay_bindings() -> dict[str, tuple[BigLottoReplayAdapter, ReplayStrategy]]:
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    by_id = {binding.strategy.strategy_id: binding for binding in bindings}
    return {
        strategy_id: (BigLottoReplayAdapter((by_id[strategy_id],)), by_id[strategy_id].strategy)
        for strategy_id in (NEGATIVE_ID, APRIORI_REPAIR_ID)
    }


def _history_and_target(
    draws: tuple[ReplayDraw, ...], positions: dict[str, int], target_id: str
) -> tuple[tuple[ReplayDraw, ...], ReplayDraw, int]:
    target_position = positions[target_id]
    return draws[:target_position], draws[target_position], target_position


def _ticket_payload(tickets: tuple[ReplayTicket, ...]) -> list[object]:
    return json.loads(json.dumps([asdict(ticket) for ticket in tickets]))


def _payload_sha256(payload: object) -> str:
    normalized = json.loads(json.dumps(payload))
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class _AprioriReferenceAdapter(BigLottoAprioriPredictorAdapter):
    def raw_tickets(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        return self._predict_all(history, lottery_type)


def _causal_rows(history: tuple[ReplayDraw, ...]) -> tuple[CausalDrawRow, ...]:
    return tuple(
        CausalDrawRow(
            draw=draw.draw_number,
            date=draw.draw_date.isoformat(),
            numbers=draw.main_numbers,
        )
        for draw in history
    )


@pytest.fixture(scope="module")
def reference_draws() -> tuple[ReplayDraw, ...]:
    return _read_draws()


@pytest.fixture(scope="module")
def replay_bindings() -> dict[str, tuple[BigLottoReplayAdapter, ReplayStrategy]]:
    return _replay_bindings()


@pytest.mark.parametrize(
    ("strategy_id", "database"),
    (
        (NEGATIVE_ID, STAGE_DATABASES[NEGATIVE_ID]),
        (APRIORI_REPAIR_ID, STAGE_DATABASES[APRIORI_REPAIR_ID]),
    ),
)
def test_five_completed_cells_match_read_only_stage_output_sha256(
    strategy_id: str,
    database: Path,
    reference_draws: tuple[ReplayDraw, ...],
    replay_bindings: dict[str, tuple[BigLottoReplayAdapter, ReplayStrategy]],
) -> None:
    _require_reference_databases()
    cells = _read_cells(database, strategy_id, "COMPLETE")
    sample = cells[:5]
    assert len(sample) == 5
    positions = {draw.draw_number: index for index, draw in enumerate(reference_draws)}
    replay, strategy = replay_bindings[strategy_id]

    checked = 0
    for cell in sample:
        history, target, _ = _history_and_target(reference_draws, positions, cell["target_draw_id"])
        assert target.draw_date.isoformat() == cell["target_draw_date"]
        expected = json.loads(cell["payload_json"])["predicted_tickets"]
        actual_tickets = replay.generate(strategy, history, target)
        actual = _ticket_payload(actual_tickets)
        assert actual == expected
        assert replay.expected_native_ticket_count(strategy, history, target) == len(actual)
        assert _payload_sha256(actual) == _payload_sha256(expected)
        checked += 1
    assert checked == 5


def test_all_negative_selection_failed_cells_now_emit_native_outputs(
    reference_draws: tuple[ReplayDraw, ...],
    replay_bindings: dict[str, tuple[BigLottoReplayAdapter, ReplayStrategy]],
) -> None:
    cells = _read_cells(STAGE_DATABASES[NEGATIVE_ID], NEGATIVE_ID, "FAILED")
    assert len(cells) == 3
    positions = {draw.draw_number: index for index, draw in enumerate(reference_draws)}
    replay, strategy = replay_bindings[NEGATIVE_ID]

    produced = 0
    for cell in cells:
        history, target, _ = _history_and_target(reference_draws, positions, cell["target_draw_id"])
        tickets = replay.generate(strategy, history, target)
        resolved_count = replay.expected_native_ticket_count(strategy, history, target)
        assert resolved_count == len(tickets)
        assert 6 <= len(tickets) <= 8
        assert all(len(ticket.main_numbers) == 6 for ticket in tickets)
        assert all(len(set(ticket.main_numbers)) == 6 for ticket in tickets)
        produced += 1
    assert produced == 3


def test_apriori_disjoint_repairs_all_nonempty_failures_and_rejects_empty_parent(
    reference_draws: tuple[ReplayDraw, ...],
    replay_bindings: dict[str, tuple[BigLottoReplayAdapter, ReplayStrategy]],
) -> None:
    cells = _read_cells(STAGE_DATABASES[APRIORI_REPAIR_ID], APRIORI_REPAIR_ID, "FAILED")
    assert len(cells) == 56
    positions = {draw.draw_number: index for index, draw in enumerate(reference_draws)}
    replay, strategy = replay_bindings[APRIORI_REPAIR_ID]
    parent = _AprioriReferenceAdapter()
    legal_outputs = 0
    zero_outputs = 0

    for cell in cells:
        history, target, _ = _history_and_target(reference_draws, positions, cell["target_draw_id"])
        raw_parent = parent.raw_tickets(_causal_rows(history), LotteryType.BIG_LOTTO)
        if not raw_parent:
            zero_outputs += 1
            with pytest.raises(InvalidOutput, match="got 0"):
                replay.expected_native_ticket_count(strategy, history, target)
            with pytest.raises(InvalidOutput, match="got 0"):
                replay.generate(strategy, history, target)
            continue

        resolved_count = replay.expected_native_ticket_count(strategy, history, target)
        tickets = replay.generate(strategy, history, target)
        assert resolved_count == len(raw_parent) == len(tickets)
        assert 2 <= len(tickets) <= 7
        flattened = [number for ticket in tickets for number in ticket.main_numbers]
        assert len(flattened) == 6 * len(tickets)
        assert len(set(flattened)) == len(flattened)
        legal_outputs += 1

    assert legal_outputs == 48
    assert zero_outputs == 8


def test_failed_sample_outputs_are_invariant_to_post_target_draw_mutation(
    reference_draws: tuple[ReplayDraw, ...],
    replay_bindings: dict[str, tuple[BigLottoReplayAdapter, ReplayStrategy]],
) -> None:
    positions = {draw.draw_number: index for index, draw in enumerate(reference_draws)}
    selected: list[tuple[str, str]] = [
        (NEGATIVE_ID, cell["target_draw_id"])
        for cell in _read_cells(STAGE_DATABASES[NEGATIVE_ID], NEGATIVE_ID, "FAILED")
    ]
    parent = _AprioriReferenceAdapter()
    apriori_cells = _read_cells(STAGE_DATABASES[APRIORI_REPAIR_ID], APRIORI_REPAIR_ID, "FAILED")
    for cell in apriori_cells:
        history, _, _ = _history_and_target(reference_draws, positions, cell["target_draw_id"])
        if parent.raw_tickets(_causal_rows(history), LotteryType.BIG_LOTTO):
            selected.append((APRIORI_REPAIR_ID, cell["target_draw_id"]))
            if sum(strategy_id == APRIORI_REPAIR_ID for strategy_id, _ in selected) == 5:
                break
    assert sum(strategy_id == NEGATIVE_ID for strategy_id, _ in selected) == 3
    assert sum(strategy_id == APRIORI_REPAIR_ID for strategy_id, _ in selected) == 5

    checked = 0
    for strategy_id, target_id in selected:
        replay, strategy = replay_bindings[strategy_id]
        history, target, target_position = _history_and_target(
            reference_draws, positions, target_id
        )
        original = _ticket_payload(replay.generate(strategy, history, target))

        tampered_draws = list(reference_draws)
        for future_position in range(target_position + 1, len(tampered_draws)):
            future = tampered_draws[future_position]
            numbers = tuple(sorted(((future_position + offset) % 49) + 1 for offset in range(6)))
            special = next(number for number in range(49, 0, -1) if number not in numbers)
            tampered_draws[future_position] = replace(
                future,
                main_numbers=numbers,
                special_number=special,
            )
        tampered_history = tuple(tampered_draws[:target_position])
        altered = _ticket_payload(replay.generate(strategy, tampered_history, target))
        assert _payload_sha256(original) == _payload_sha256(altered)
        checked += 1
    assert checked == 8
