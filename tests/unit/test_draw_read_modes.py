"""Data-layer cutoff checks for experiment, promotion, and standard reads."""

from __future__ import annotations

import sqlite3
from typing import Any, cast

import pytest

import lottolab.application.holdout.promotion as promotion
from lottolab.application.holdout.promotion import (
    DrawReadMode,
    load_boundaries,
    visible_history,
)
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.persistence.repositories import SQLiteDrawRepository


def _draw_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        """
        CREATE TABLE draws (
            id INTEGER PRIMARY KEY,
            lottery_type TEXT NOT NULL,
            draw_number TEXT NOT NULL,
            draw_date TEXT NOT NULL,
            main_numbers_json TEXT NOT NULL,
            special_numbers_json TEXT NOT NULL,
            normalized_record_hash TEXT NOT NULL,
            source_name TEXT,
            source_reference TEXT,
            ingestion_run_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    return connection


def _insert_draw(connection: sqlite3.Connection, lottery: str, draw_number: str) -> None:
    connection.execute(
        """
        INSERT INTO draws (
            lottery_type, draw_number, draw_date, main_numbers_json,
            special_numbers_json, normalized_record_hash, source_name,
            source_reference, ingestion_run_id, created_at, updated_at
        ) VALUES (?, ?, '2026-01-01', '[1,2,3,4,5,6]', '[7]', 'hash',
                  'test', 'test', 'test-run', '2026-01-01T00:00:00Z',
                  '2026-01-01T00:00:00Z')
        """,
        (lottery, draw_number),
    )


def _readable_periods(lottery: str) -> tuple[str, str, str, str]:
    boundary = load_boundaries()[lottery]
    selection_end = str(boundary["selection_end"])
    holdout_ids = cast(list[str], boundary["holdout_draw_ids"])
    first_holdout = str(holdout_ids[0])
    last_holdout = str(holdout_ids[-1])
    after_retention = f"{int(last_holdout) + 1:09d}"
    return selection_end, first_holdout, last_holdout, after_retention


@pytest.mark.parametrize("lottery_type", tuple(LotteryType))
def test_default_and_experiment_reads_stop_at_selection_end(
    lottery_type: LotteryType,
) -> None:
    selection_end, first_holdout, last_holdout, after_retention = _readable_periods(
        lottery_type.value
    )
    connection = _draw_connection()
    for draw_number in (selection_end, first_holdout, last_holdout, after_retention):
        _insert_draw(connection, lottery_type.value, draw_number)

    default_reader = SQLiteDrawRepository(connection)
    explicit_experiment_reader = SQLiteDrawRepository(
        connection, mode=DrawReadMode.EXPERIMENT
    )

    assert default_reader.find(lottery_type, selection_end) is not None
    assert default_reader.find(lottery_type, first_holdout) is None
    assert explicit_experiment_reader.find(lottery_type, first_holdout) is None
    connection.close()


@pytest.mark.parametrize("lottery_type", tuple(LotteryType))
def test_promotion_reads_holdout_but_stops_after_retention(
    lottery_type: LotteryType,
) -> None:
    _selection_end, first_holdout, last_holdout, after_retention = _readable_periods(
        lottery_type.value
    )
    connection = _draw_connection()
    for draw_number in (first_holdout, last_holdout, after_retention):
        _insert_draw(connection, lottery_type.value, draw_number)

    reader = SQLiteDrawRepository(connection, mode=DrawReadMode.PROMOTION)
    assert reader.find(lottery_type, first_holdout) is not None
    assert reader.find(lottery_type, last_holdout) is not None
    assert reader.find(lottery_type, after_retention) is None
    connection.close()


@pytest.mark.parametrize("lottery_type", tuple(LotteryType))
def test_standard_reads_require_explicit_mode_and_exclude_reserved_holdout(
    lottery_type: LotteryType,
) -> None:
    selection_end, first_holdout, _last_holdout, after_retention = _readable_periods(
        lottery_type.value
    )
    deferred_start = str(
        load_boundaries()[lottery_type.value]["deferred_selection_draw_ids"][0]
    )
    assert after_retention == deferred_start
    connection = _draw_connection()
    for draw_number in (selection_end, first_holdout, after_retention):
        _insert_draw(connection, lottery_type.value, draw_number)

    default_reader = SQLiteDrawRepository(connection)
    standard_reader = SQLiteDrawRepository(connection, mode=DrawReadMode.STANDARD)
    assert default_reader.find(lottery_type, after_retention) is None
    assert standard_reader.find(lottery_type, first_holdout) is None
    assert standard_reader.find(lottery_type, after_retention) is not None
    with pytest.raises(ValueError, match="deferred next-selection period"):
        visible_history(
            lottery_type.value, [deferred_start], mode=DrawReadMode.EXPERIMENT
        )
    connection.close()


def test_experiment_mode_rejects_lottery_without_selection_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        promotion,
        "load_boundaries",
        lambda: cast(dict[str, Any], {"UNCONFIGURED": {"holdout_draw_ids": []}}),
    )

    with pytest.raises(ValueError, match="no selection end is configured"):
        promotion.draw_upper_bound("UNCONFIGURED", DrawReadMode.EXPERIMENT)


def test_visible_history_defaults_to_experiment_mode() -> None:
    selection_end, first_holdout, _last_holdout, _after_retention = _readable_periods(
        LotteryType.BIG_LOTTO.value
    )

    assert visible_history(LotteryType.BIG_LOTTO.value, [selection_end]) == [selection_end]
    with pytest.raises(ValueError, match="exceeds selection end"):
        visible_history(LotteryType.BIG_LOTTO.value, [first_holdout])
