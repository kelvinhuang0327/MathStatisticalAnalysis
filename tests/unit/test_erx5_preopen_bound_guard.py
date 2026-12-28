from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, cast

import pytest

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    SelectionBoundProjection,
)
from lottolab.infrastructure.persistence import (
    replay_backfill_lineage,
)
from lottolab.infrastructure.persistence import (
    replay_official_ranking_reads as ranking_reads,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore

_SCHEMA = """
CREATE TABLE replay_backfill_runs (
    run_id TEXT, manifest_json TEXT, expected_cells INTEGER
);
CREATE TABLE replay_backfill_strategy_inventory (
    run_id TEXT, strategy_id TEXT, strategy_version TEXT, lottery_type TEXT
);
CREATE TABLE replay_backfill_targets (
    run_id TEXT, target_draw_id TEXT, target_draw_date TEXT,
    actual_main_numbers_json TEXT, actual_special_numbers_json TEXT,
    source_identity TEXT, lottery_type TEXT
);
CREATE TABLE replay_backfill_run_cells (run_id TEXT, cell_identity TEXT);
CREATE TABLE replay_backfill_cells (
    cell_identity TEXT, lottery_type TEXT, target_draw_id TEXT,
    target_draw_date TEXT, strategy_id TEXT, strategy_version TEXT,
    execution_version TEXT, dataset_identity TEXT, execution_status TEXT,
    payload_json TEXT
);
CREATE TABLE replay_backfill_tickets (
    cell_identity TEXT NOT NULL REFERENCES replay_backfill_cells(cell_identity),
    ticket_position INTEGER NOT NULL, main_numbers_json TEXT NOT NULL,
    special_numbers_json TEXT NOT NULL, main_hit_count INTEGER, special_hit INTEGER,
    prize_tier TEXT, PRIMARY KEY(cell_identity,ticket_position)
);
"""


_SEED_AROUND_BOUND = "".join(
    f"INSERT INTO replay_backfill_cells VALUES('{kind}-{draw}','BIG_LOTTO','{draw}',"
    "'2026-01-01','s','1','1','d','SUCCEEDED','{}');"
    for kind in ("linked", "unlinked")
    for draw in ("115000011", "115000012")
) + "".join(
    f"INSERT INTO replay_backfill_run_cells VALUES('run','linked-{draw}');"
    for draw in ("115000011", "115000012")
) + (
    "INSERT INTO replay_backfill_runs(run_id,manifest_json) VALUES('run',"
    """'{"lottery_type":"BIG_LOTTO","target_draw_ids":["115000011"]}');"""
)


class InstrumentedStore:
    def __init__(self, ranking_read_mode: object, *, seed: str = "") -> None:
        self.ranking_read_mode = ranking_read_mode
        self.seed = seed
        self.open_count = 0
        self.sql: list[str] = []

    @contextmanager
    def read_connection(self) -> Generator[sqlite3.Connection]:
        self.open_count += 1
        connection = sqlite3.connect(":memory:")
        connection.executescript(_SCHEMA)
        connection.executescript(self.seed)
        connection.set_trace_callback(self.sql.append)
        try:
            yield connection
        finally:
            connection.close()


def _read_snapshot(
    store: InstrumentedStore,
    lottery_type: str,
    selection_projection: SelectionBoundProjection | object,
) -> None:
    with ranking_reads.official_ranking_snapshot(
        cast(SQLiteBackfillStore, store),
        lottery_type,
        selection_projection=cast(SelectionBoundProjection, selection_projection),
    ) as (_targets, cells, _lineage):
        list(cells)


@pytest.mark.parametrize(
    ("mode", "projection", "lottery_type", "configured_bound", "message"),
    [
        (
            "invalid-mode",
            SelectionBoundProjection("BIG_LOTTO", "115000011"),
            "BIG_LOTTO",
            115000011,
            "unsupported ranking read mode",
        ),
        (
            DrawReadMode.STANDARD,
            SelectionBoundProjection("BIG_LOTTO", "115000011"),
            "BIG_LOTTO",
            115000011,
            "requires experiment read mode",
        ),
        (
            DrawReadMode.PROMOTION,
            SelectionBoundProjection("BIG_LOTTO", "115000011"),
            "BIG_LOTTO",
            115000011,
            "promotion read mode",
        ),
        (
            DrawReadMode.EXPERIMENT,
            SelectionBoundProjection("DAILY_539", "115000011"),
            "BIG_LOTTO",
            115000011,
            "lottery mismatch",
        ),
        (
            DrawReadMode.EXPERIMENT,
            SelectionBoundProjection("BIG_LOTTO", ""),
            "BIG_LOTTO",
            115000011,
            "draw_id",
        ),
        (
            DrawReadMode.EXPERIMENT,
            SelectionBoundProjection("BIG_LOTTO", "115000012"),
            "BIG_LOTTO",
            115000011,
            "conflicts with selection end",
        ),
    ],
)
def test_invalid_explicit_selection_projection_is_rejected_before_sqlite_open(
    monkeypatch: pytest.MonkeyPatch,
    mode: object,
    projection: SelectionBoundProjection,
    lottery_type: str,
    configured_bound: int,
    message: str,
) -> None:
    def selection_upper_bound(_lottery: str) -> int:
        return configured_bound

    monkeypatch.setattr(ranking_reads, "selection_upper_bound", selection_upper_bound)
    store = InstrumentedStore(mode)

    with pytest.raises(ValueError, match=message):
        _read_snapshot(store, lottery_type, projection)

    assert store.open_count == 0
    assert store.sql == []


def test_explicit_selection_bound_reaches_target_and_cell_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def selection_upper_bound(_lottery: str) -> int:
        return 115000011

    def no_lineage(_connection: sqlite3.Connection) -> tuple[Any, ...]:
        return ()

    monkeypatch.setattr(ranking_reads, "selection_upper_bound", selection_upper_bound)
    monkeypatch.setattr(replay_backfill_lineage, "resolve_execution_lineage_groups", no_lineage)
    store = InstrumentedStore(DrawReadMode.EXPERIMENT, seed=_SEED_AROUND_BOUND)
    projection = SelectionBoundProjection("BIG_LOTTO", "115000011")

    with ranking_reads.official_ranking_snapshot(
        cast(SQLiteBackfillStore, store),
        "BIG_LOTTO",
        selection_projection=projection,
    ) as (_targets, cells, _lineage):
        yielded = list(cells)

    # One linked and one unlinked cell on each side of the bound.
    assert sorted(cell["cell_identity"] for cell in yielded if cell.get("target_draw_id")) == [
        "linked-115000011",
        "unlinked-115000011",
    ]
    assert store.open_count == 1
    target_sql = [sql for sql in store.sql if "FROM replay_backfill_targets" in sql]
    assert len(target_sql) == 1
    assert "CAST(target_draw_id AS INTEGER)<=115000011" in target_sql[0]
    # Every read of cell data carries the bound; rowid-only lookups may not.
    cell_sql = [
        sql
        for sql in store.sql
        if "replay_backfill_cells c" in sql
        and not sql.startswith("SELECT c.rowid FROM replay_backfill_run_cells r ")
    ]
    assert any("c.payload_json" in sql or "c.cell_identity," in sql for sql in cell_sql)
    # The manifest-date lookup reads only draw dates, for IDs in a bounded manifest.
    unbounded = [
        sql
        for sql in cell_sql
        if "CAST(c.target_draw_id AS INTEGER)<=115000011" not in sql
        and not sql.startswith("SELECT c.target_draw_id,c.target_draw_date FROM ")
    ]
    assert unbounded == []
    assert all("<=115000012" not in sql for sql in store.sql)


def test_projection_missing_required_fields_is_rejected_before_sqlite_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InstrumentedStore(DrawReadMode.EXPERIMENT)

    with pytest.raises(ValueError, match="selection projection is invalid"):
        _read_snapshot(store, "BIG_LOTTO", object())

    assert store.open_count == 0
    assert store.sql == []


@pytest.mark.parametrize(
    ("mode", "expected_bound"),
    [
        (DrawReadMode.EXPERIMENT, 115000011),
        (DrawReadMode.STANDARD, None),
    ],
)
def test_default_read_modes_keep_their_existing_sql_bounds(
    monkeypatch: pytest.MonkeyPatch,
    mode: DrawReadMode,
    expected_bound: int | None,
) -> None:
    def draw_upper_bound(_lottery: str, _mode: DrawReadMode) -> int | None:
        return expected_bound

    def no_lineage(_connection: sqlite3.Connection) -> tuple[Any, ...]:
        return ()

    monkeypatch.setattr(ranking_reads, "draw_upper_bound", draw_upper_bound)
    monkeypatch.setattr(replay_backfill_lineage, "resolve_execution_lineage_groups", no_lineage)
    store = InstrumentedStore(mode)

    with ranking_reads.official_ranking_snapshot(cast(SQLiteBackfillStore, store), "BIG_LOTTO") as (
        _targets,
        cells,
        _lineage,
    ):
        list(cells)

    assert store.open_count == 1
    target_sql = next(sql for sql in store.sql if "FROM replay_backfill_targets" in sql)
    if expected_bound is None:
        assert "CAST(target_draw_id AS INTEGER)<=" not in target_sql
    else:
        assert f"CAST(target_draw_id AS INTEGER)<={expected_bound}" in target_sql
