from __future__ import annotations

import sqlite3
import threading
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lottolab.infrastructure.persistence.replay_backfill_store import (
    JsonObject,
    SQLiteBackfillStore,
)
from lottolab.infrastructure.persistence.replay_history_coverage import (
    CoverageQueryInterrupted,
    replay_history_coverage,
    replay_history_coverage_summary,
)
from lottolab.interfaces.api import replay_backfill as replay_backfill_api


class SlowConnection:
    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        slow: bool,
        query_log: list[str],
    ) -> None:
        self.connection = connection
        self.slow = slow
        self.query_log = query_log

    def set_progress_handler(self, handler: Any, instructions: int) -> None:
        self.connection.set_progress_handler(handler, instructions)

    def execute(self, sql: str, parameters: list[object]) -> sqlite3.Cursor:
        self.query_log.append(sql)
        if self.slow:
            return self.connection.execute(
                "WITH RECURSIVE counter(value) AS (VALUES(1) "
                "UNION ALL SELECT value + 1 FROM counter WHERE value < 100000000) "
                "SELECT value, value FROM counter"
            )
        return self.connection.execute(sql, parameters)


class FakeCoverageStore:
    def __init__(self, *, slow: bool = False) -> None:
        self.slow = slow
        self.query_log: list[str] = []

    def latest_run_id(self, lottery_type: str) -> str:
        assert lottery_type == "BIG_LOTTO"
        return "run-1"

    def run_manifest(self, run_id: str) -> JsonObject:
        assert run_id == "run-1"
        return {
            "lottery_type": "BIG_LOTTO",
            "strategies": [{"strategy_id": "strategy-1"}, {"strategy_id": "strategy-2"}],
        }

    def _scope_target_ids(
        self,
        run_id: str,
        lottery_type: str,
        manifest: JsonObject,
        *,
        from_date: str | None,
        to_date: str | None,
        period: int | None,
    ) -> list[str]:
        assert run_id == "run-1"
        ids = ["114000001", "114000002", "114000003"]
        return ids[:period] if period is not None else ids

    @contextmanager
    def read_connection(self) -> Generator[SlowConnection]:
        connection = sqlite3.connect(":memory:")
        try:
            connection.executescript(
                "CREATE TABLE replay_backfill_cells ("
                "cell_identity TEXT, lottery_type TEXT, target_draw_id TEXT, "
                "strategy_id TEXT, execution_status TEXT);"
                "CREATE TABLE replay_backfill_run_cells (cell_identity TEXT, run_id TEXT);"
            )
            yield SlowConnection(connection, slow=self.slow, query_log=self.query_log)
        finally:
            connection.close()


def _store(slow: bool = False) -> SQLiteBackfillStore:
    return cast(SQLiteBackfillStore, FakeCoverageStore(slow=slow))


def test_manifest_summary_does_not_read_cell_statuses() -> None:
    summary = replay_history_coverage_summary(
        _store(), "BIG_LOTTO", strategy_id="strategy-1", period=50
    )
    assert summary["run_id"] == "run-1"
    assert summary["expected_strategy_count"] == 1
    assert summary["expected_target_count"] == 3
    assert summary["expected_cell_count"] == 3


def test_coverage_drives_from_run_cells_to_avoid_scanning_the_lottery() -> None:
    store = FakeCoverageStore()
    result = replay_history_coverage(cast(SQLiteBackfillStore, store), "BIG_LOTTO")

    assert result["expected_cell_count"] == 6
    assert len(store.query_log) == 2
    for sql in store.query_log:
        normalized_sql = " ".join(sql.split())
        assert (
            "FROM replay_backfill_run_cells r CROSS JOIN replay_backfill_cells c"
            in normalized_sql
        )


def test_strategy_coverage_drives_from_the_selective_cell_index() -> None:
    store = FakeCoverageStore()
    result = replay_history_coverage(
        cast(SQLiteBackfillStore, store), "BIG_LOTTO", strategy_id="strategy-1"
    )

    assert result["expected_cell_count"] == 3
    assert len(store.query_log) == 2
    for sql in store.query_log:
        normalized_sql = " ".join(sql.split())
        assert (
            "FROM replay_backfill_cells c CROSS JOIN replay_backfill_run_cells r"
            in normalized_sql
        )


def test_coverage_timeout_interrupts_sqlite_and_a_following_query_succeeds() -> None:
    with pytest.raises(CoverageQueryInterrupted, match="timeout") as captured:
        replay_history_coverage(
            _store(slow=True), "BIG_LOTTO", timeout_seconds=0.02
        )
    assert captured.value.reason == "timeout"

    result = replay_history_coverage(_store(), "BIG_LOTTO", timeout_seconds=1.0)
    assert result["expected_cell_count"] == 6
    assert result["completed_cell_count"] == 0


def test_coverage_cancellation_interrupts_sqlite_and_returns_no_partial_counts() -> None:
    cancellation_event = threading.Event()
    timer = threading.Timer(0.02, cancellation_event.set)
    timer.start()
    try:
        with pytest.raises(CoverageQueryInterrupted, match="cancelled") as captured:
            replay_history_coverage(
                _store(slow=True),
                "BIG_LOTTO",
                cancellation_event=cancellation_event,
                timeout_seconds=5.0,
            )
        assert captured.value.reason == "cancelled"
    finally:
        timer.cancel()
        timer.join(timeout=1.0)

    result = replay_history_coverage(_store(), "BIG_LOTTO", timeout_seconds=1.0)
    assert result["expected_cell_count"] == 6
    assert result["completed_cell_count"] == 0


def test_api_returns_timeout_error_and_accepts_the_next_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow_store = FakeCoverageStore(slow=True)
    app = FastAPI()
    app.include_router(
        replay_backfill_api.create_replay_backfill_router(
            cast(SQLiteBackfillStore, slow_store)
        )
    )
    monkeypatch.setattr(replay_backfill_api, "COVERAGE_QUERY_TIMEOUT_SECONDS", 0.02)
    client = cast(httpx.Client, TestClient(app))

    timed_out = client.get(
        "/api/v1/replay-backfill/coverage", params={"lottery_type": "BIG_LOTTO"}
    )
    assert timed_out.status_code == 504
    assert timed_out.json()["error_code"] == "REPLAY_BACKFILL_COVERAGE_TIMEOUT"

    slow_store.slow = False
    next_request = client.get(
        "/api/v1/replay-backfill/coverage", params={"lottery_type": "BIG_LOTTO"}
    )
    assert next_request.status_code == 200
    assert next_request.json()["expected_cell_count"] == 6
