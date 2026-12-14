from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from fractions import Fraction

import pytest
from tools.msa_layout_recount import recount

from lottolab.application.holdout import promotion
from lottolab.research.other_lottery_layout_historical_backtest_r1 import DrawRecord

DRAWS = (
    DrawRecord("100000001", "2011-01-01", (1, 2, 3, 10, 11, 12), 49),
    DrawRecord("100000002", "2011-01-05", (1, 2, 13, 14, 15, 16), 6),
)


@pytest.fixture
def replay(monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    monkeypatch.setattr(
        promotion, "load_boundaries", lambda: {"BIG_LOTTO": {"selection_end": "100000002"}}
    )
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE replay_backfill_run_cells(run_id, cell_identity);
        CREATE TABLE replay_backfill_cells(cell_identity, strategy_id, strategy_version,
            lottery_type, target_draw_id, target_draw_date, execution_status);
        CREATE TABLE replay_backfill_targets(run_id, lottery_type,
            target_draw_id, actual_main_numbers_json, actual_special_numbers_json);
        CREATE TABLE replay_backfill_tickets(cell_identity, ticket_position, main_numbers_json);
        INSERT INTO replay_backfill_run_cells VALUES ('r',1),('r',2),('r',3);
        INSERT INTO replay_backfill_cells VALUES
            (1,'s','v','BIG_LOTTO','100000001','2011-01-01','COMPLETE'),
            (2,'s','v','BIG_LOTTO','100000002','2011-01-05','COMPLETE'),
            (3,'s','v','BIG_LOTTO','100000003','2011-01-08','COMPLETE');
        INSERT INTO replay_backfill_targets VALUES
            ('r','BIG_LOTTO','100000001','[1,2,3,10,11,12]','[49]'),
            ('r','BIG_LOTTO','100000002','[1,2,13,14,15,16]','[6]'),
            ('r','BIG_LOTTO','100000003','invalid','invalid');
    """)
    db.executemany(
        "INSERT INTO replay_backfill_tickets VALUES (?,?,'[1,2,3,4,5,6]')",
        [(cell, pos) for cell in (1, 2) for pos in range(10)],
    )
    try:
        yield db
    finally:
        db.close()


def test_counts_general_and_two_plus_special_once_each(replay: sqlite3.Connection) -> None:
    row = recount(replay, DRAWS, "r", "s", "v")
    assert row["periods"] == row["original_hits"] == 2
    assert row["expected_hits"] == str(2 * Fraction(536005, 1827672))
    assert row["missing_in_span"] == []


def test_rejects_silent_truncation_and_draw_mismatch(replay: sqlite3.Connection) -> None:
    replay.execute("INSERT INTO replay_backfill_tickets VALUES (2,10,'[1,2,3,4,5,7]')")
    with pytest.raises(ValueError, match="found 11"):
        recount(replay, DRAWS, "r", "s", "v")
    replay.execute("UPDATE replay_backfill_targets SET actual_special_numbers_json='[42]'")
    with pytest.raises(ValueError, match="disagree at 100000001"):
        recount(replay, DRAWS, "r", "s", "v")
