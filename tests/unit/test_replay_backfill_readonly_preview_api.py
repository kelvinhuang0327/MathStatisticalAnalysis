from __future__ import annotations

# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportPrivateUsage=false
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import lottolab.interfaces.api.replay_backfill as api_module
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore


class PreviewStore:
    def __init__(self, database: Path, *, read_only: bool = True) -> None:
        self.database = database
        self.read_only = read_only
        self.calls = 0

    @contextmanager
    def official_ranking_snapshot(
        self, lottery_type: str, window: str
    ) -> Generator[Any]:
        self.calls += 1
        assert lottery_type == "BIG_LOTTO"
        assert window == "FULL"
        yield [], iter(()), ()


class FallbackStore:
    database = Path("/official/replay.sqlite3")
    read_only = True
    calls = 0

    @contextmanager
    def official_ranking_snapshot(
        self, lottery_type: str, window: str
    ) -> Generator[Any]:
        self.calls += 1
        raise AssertionError("preview must never fall back to the official store")
        yield [], iter(()), ()


def _client(
    official_store: object | None,
    preview_store: object | None,
    monkeypatch: Any,
) -> TestClient:
    monkeypatch.setattr(api_module, "canonical_project_root", lambda: Path("/project"))
    monkeypatch.setattr(api_module, "is_project_scratch_database_boundary", lambda path, root: True)
    monkeypatch.setattr(api_module, "validate_database_path", lambda path: path)
    monkeypatch.setattr(
        api_module, "load_replay_strategy_inventory", lambda: SimpleNamespace(items=[])
    )
    app = FastAPI()
    app.include_router(
        api_module.create_replay_backfill_router(
            cast(SQLiteBackfillStore | None, official_store),
            read_only_preview_store=cast(SQLiteBackfillStore | None, preview_store),
        )
    )
    return TestClient(app)


def test_preview_route_uses_only_explicit_read_only_store_and_get(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "isolated.sqlite3"
    database.write_bytes(b"synthetic placeholder")
    store = PreviewStore(database)
    fallback = FallbackStore()
    client = _client(fallback, store, monkeypatch)

    response = client.get(
        "/api/v1/replay-backfill/official-ranking/readonly-preview",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": "true"},
    )

    assert response.status_code == 200
    assert response.json()["lottery_type"] == "BIG_LOTTO"
    assert response.json()["window"] == "FULL"
    assert store.calls == 1
    assert fallback.calls == 0
    assert client.post(
        "/api/v1/replay-backfill/official-ranking/readonly-preview",
        params={"lottery_type": "BIG_LOTTO"},
    ).status_code == 405
    assert store.calls == 1
    assert fallback.calls == 0


def test_preview_route_fails_closed_when_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    fallback = FallbackStore()
    client = _client(fallback, None, monkeypatch)

    response = client.get(
        "/api/v1/replay-backfill/official-ranking/readonly-preview",
        params={"lottery_type": "BIG_LOTTO"},
    )

    assert response.status_code == 503
    assert response.json() == {"error_code": "REPLAY_BACKFILL_PREVIEW_NOT_CONFIGURED"}
    assert fallback.calls == 0


def test_preview_route_rejects_a_writable_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "isolated.sqlite3"
    database.write_bytes(b"synthetic placeholder")
    store = PreviewStore(database, read_only=False)
    client = _client(None, store, monkeypatch)

    response = client.get(
        "/api/v1/replay-backfill/official-ranking/readonly-preview",
        params={"lottery_type": "BIG_LOTTO"},
    )

    assert response.status_code == 503
    assert response.json() == {"error_code": "REPLAY_BACKFILL_PREVIEW_NOT_READ_ONLY"}
    assert store.calls == 0


def test_preview_route_rejects_database_with_sqlite_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "isolated.sqlite3"
    database.write_bytes(b"synthetic placeholder")
    Path(f"{database}-wal").write_bytes(b"synthetic sidecar")
    store = PreviewStore(database)
    client = _client(None, store, monkeypatch)

    response = client.get(
        "/api/v1/replay-backfill/official-ranking/readonly-preview",
        params={"lottery_type": "BIG_LOTTO"},
    )

    assert response.status_code == 503
    assert response.json() == {"error_code": "REPLAY_BACKFILL_PREVIEW_NOT_READ_ONLY"}
    assert store.calls == 0


def test_preview_store_requires_explicit_scratch_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "isolated.sqlite3"
    database.write_bytes(b"synthetic placeholder")
    monkeypatch.setenv(api_module.READ_ONLY_PREVIEW_DATABASE_ENV, str(database))
    monkeypatch.setattr(api_module, "canonical_project_root", lambda: Path("/project"))
    monkeypatch.setattr(api_module, "is_project_scratch_database_boundary", lambda path, root: True)

    store = api_module.read_only_preview_store_from_environment()

    assert store is not None
    assert store.database == database
    assert store.read_only is True
    with pytest.raises(ValueError, match="read-only store"), store._connect(write=True):
        raise AssertionError("read-only preview store opened a write connection")


def test_preview_store_rejects_path_traversal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(
        api_module.READ_ONLY_PREVIEW_DATABASE_ENV,
        str(tmp_path / ".." / "outside.sqlite3"),
    )

    try:
        api_module.read_only_preview_store_from_environment()
    except ValueError as exc:
        assert "without traversal" in str(exc)
    else:
        raise AssertionError("read-only preview accepted a path with traversal")
