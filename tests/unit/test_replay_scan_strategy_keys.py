"""Coverage scan identities must not collapse into the same response key."""

# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false
# Starlette TestClient is partially untyped under the httpx compatibility shim.

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from typing import Any, NoReturn, cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    SQLiteBackfillStore,
)
from lottolab.interfaces.api.replay_backfill import create_replay_backfill_router

_COLLIDING = (("a@b", "c"), ("a", "b@c"), ("s3", "v"), ("s4", "v"), ("s5", "v"))
_DISTINCT = (("a@b", "c"), ("a", "other@c"), ("s3", "v"), ("s4", "v"), ("s5", "v"))
_PATH = "/api/v1/replay-backfill/coverage/scan"


def _params(strategies: tuple[tuple[str, str], ...]) -> list[tuple[str, str]]:
    return [
        ("lottery_type", "BIG_LOTTO"),
        ("start_date", "2020-01-01"),
        ("end_date", "2020-01-01"),
        *(("strategy_id", strategy) for strategy, _ in strategies),
        *(("strategy_version", version) for _, version in strategies),
    ]


def test_api_rejects_colliding_keys_before_reading_window(tmp_path: Path) -> None:
    def forbidden_reader(_lottery: LotteryType, _start: date, _end: date) -> NoReturn:
        raise AssertionError("colliding identities must be rejected before reading the source")

    app = FastAPI()
    app.include_router(
        create_replay_backfill_router(
            SQLiteBackfillStore(tmp_path / "unused.sqlite3", read_only=True),
            window_draw_reader=forbidden_reader,
        )
    )
    with TestClient(app) as client:
        response = client.get(_PATH, params=_params(_COLLIDING))
    assert response.status_code == 422
    assert response.json()["error_code"] == "AMBIGUOUS_STRATEGY_COUNT_KEYS"


def test_api_accepts_noncolliding_at_signs_for_an_empty_window(tmp_path: Path) -> None:
    def empty_reader(
        _lottery: LotteryType, _start: date, _end: date
    ) -> tuple[tuple[str, str], ...]:
        return ()

    app = FastAPI()
    app.include_router(
        create_replay_backfill_router(
            SQLiteBackfillStore(tmp_path / "unused.sqlite3", read_only=True),
            window_draw_reader=empty_reader,
        )
    )
    with TestClient(app) as client:
        response = client.get(_PATH, params=_params(_DISTINCT))
    assert response.status_code == 200
    body = cast(dict[str, Any], response.json())
    assert set(body["strategy_counts"]) == {f"{s}@{v}" for s, v in _DISTINCT}


def test_api_keeps_noncolliding_at_signs_as_separate_counts(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )
    def synthetic_reader(
        _lottery: LotteryType, _start: date, _end: date
    ) -> tuple[tuple[str, str], ...]:
        return (("1000", "2020-01-01"),)

    app = FastAPI()
    app.include_router(
        create_replay_backfill_router(
            SQLiteBackfillStore(database, read_only=True), window_draw_reader=synthetic_reader
        )
    )
    with TestClient(app) as client:
        response = client.get(_PATH, params=_params(_DISTINCT))
    assert response.status_code == 200
    body = cast(dict[str, Any], response.json())
    counts = body["strategy_counts"]
    assert set(counts) == {f"{s}@{v}" for s, v in _DISTINCT}
    assert all(count["incomplete"] == 1 for count in counts.values())
