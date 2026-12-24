from __future__ import annotations

import json
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date
from typing import Any, cast

from pytest import MonkeyPatch

from lottolab.infrastructure.persistence import replay_history_selection_end
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.infrastructure.persistence.replay_history_selection_end import (
    ReplayHistoryPageStore,
)


def _test_bound(_lottery: str) -> int:
    return 102


def test_recent_period_is_selected_after_excluding_post_selection_targets(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(replay_history_selection_end, "selection_upper_bound", _test_bound)
    store = ReplayHistoryPageStore.__new__(ReplayHistoryPageStore)
    manifest = {
        "targets": [
            {"draw_number": str(draw_id), "draw_date": f"2026-01-{day:02d}"}
            for day, draw_id in enumerate((100, 101, 102, 103, 104), start=1)
        ]
    }

    original_store = SQLiteBackfillStore.__new__(SQLiteBackfillStore)
    original_selected = original_store._scope_target_ids(  # pyright: ignore[reportPrivateUsage]
        "run",
        "BIG_LOTTO",
        manifest,
        from_date=None,
        to_date=None,
        period=2,
    )
    selected = store._scope_target_ids(  # pyright: ignore[reportPrivateUsage]
        "run",
        "BIG_LOTTO",
        manifest,
        from_date=None,
        to_date=None,
        period=2,
    )

    assert original_selected == ["104", "103"]
    assert selected == ["102", "101"]


def test_legacy_results_query_filters_post_selection_rows(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(replay_history_selection_end, "selection_upper_bound", _test_bound)
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE replay_backfill_cells (cell_identity TEXT, lottery_type TEXT, "
        "strategy_id TEXT, strategy_version TEXT, target_draw_id TEXT, "
        "target_draw_date TEXT, execution_status TEXT, payload_json TEXT)"
    )
    for draw_id in (100, 101, 102, 103):
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES (?,?,?,?,?,?,?,?)",
            (
                str(draw_id),
                "BIG_LOTTO",
                "strategy",
                "v1",
                str(draw_id),
                "2026-01-01",
                "COMPLETE",
                json.dumps({"target_draw_id": draw_id}),
            ),
        )
    connection.commit()

    @contextmanager
    def connect(_self: object) -> Generator[sqlite3.Connection]:
        yield connection
        connection.commit()

    monkeypatch.setattr(SQLiteBackfillStore, "_connect", connect)
    store = ReplayHistoryPageStore.__new__(ReplayHistoryPageStore)
    second_page = store.query(lottery_type="BIG_LOTTO", limit=2, offset=2)
    assert [
        item["target_draw_id"] for item in cast(list[dict[str, Any]], second_page["items"])
    ] == [102]
    assert second_page["total_count"] == 3
    response = store.query(
        lottery_type="BIG_LOTTO",
        limit=10,
        offset=0,
    )

    assert [item["target_draw_id"] for item in cast(list[dict[str, Any]], response["items"])] == [
        100,
        101,
        102,
    ]
    assert response["total_count"] == 3
    assert response["hidden_after_selection_count"] == 1


def test_coverage_scan_drops_source_targets_after_selection_end(
    monkeypatch: MonkeyPatch,
) -> None:

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lottolab.interfaces.api import replay_backfill

    monkeypatch.setattr(replay_backfill, "selection_upper_bound", _test_bound)
    observed: dict[str, Any] = {}

    class ScanStore:
        def scan_window_coverage(self, **kwargs: Any) -> dict[str, object]:
            observed.update(kwargs)
            return {"items": [], "total_count": 0}

    def draw_reader(
        _lottery: replay_backfill.LotteryType, _start: date, _end: date
    ) -> tuple[tuple[str, str], ...]:
        return (("101", "2026-01-01"), ("103", "2026-01-02"))

    app = FastAPI()
    app.include_router(
        replay_backfill.create_replay_backfill_router(
            cast(SQLiteBackfillStore, ScanStore()),
            window_draw_reader=draw_reader,
        )
    )
    strategies = [(f"strategy-{index}", "v1") for index in range(5)]
    response = cast(Any, TestClient(app)).get(
        "/api/v1/replay-backfill/coverage/scan",
        params=[
            ("lottery_type", "BIG_LOTTO"),
            ("start_date", "2026-01-01"),
            ("end_date", "2026-01-02"),
            *(("strategy_id", strategy) for strategy, _ in strategies),
            *(("strategy_version", version) for _, version in strategies),
        ],
    )

    assert response.status_code == 200
    assert observed["targets"] == (("101", "2026-01-01"),)
    assert response.json()["selection_end_draw_id"] == 102
    assert response.json()["hidden_after_selection_count"] == 1


def test_k3_comparison_drops_post_selection_targets(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(replay_history_selection_end, "selection_upper_bound", _test_bound)
    rows = [{"identity": {"target_draw_id": str(draw_id)}} for draw_id in (102, 103)]

    def payloads(*_: object) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return rows, list(rows)

    monkeypatch.setattr(SQLiteBackfillStore, "k3_comparison_payloads", payloads)
    store = ReplayHistoryPageStore.__new__(ReplayHistoryPageStore)

    candidates, originals = store.k3_comparison_payloads("run", "new", "old")

    assert candidates == rows[:1]
    assert originals == rows[:1]
