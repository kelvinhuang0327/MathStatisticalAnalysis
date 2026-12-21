from __future__ import annotations

import fcntl
import json
import sqlite3

# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportPrivateUsage=false
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import lottolab.infrastructure.persistence.replay_backfill_store as store_module
import lottolab.interfaces.api.replay_backfill as api_module
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore


class PreviewStore:
    def __init__(self, database: Path, *, read_only: bool = True) -> None:
        self.database = database
        self.read_only = read_only
        self.immutable_read_only = True
        self.calls = 0

    def assert_immutable_database_identity(self) -> None:
        return None

    @contextmanager
    def official_ranking_snapshot(self, lottery_type: str, window: str) -> Generator[Any]:
        self.calls += 1
        assert lottery_type == "BIG_LOTTO"
        assert window == "FULL"
        yield [], iter(()), ()


class FallbackStore:
    database = Path("/official/replay.sqlite3")
    read_only = True
    calls = 0

    @contextmanager
    def official_ranking_snapshot(self, lottery_type: str, window: str) -> Generator[Any]:
        self.calls += 1
        raise AssertionError("preview must never fall back to the official store")
        yield [], iter(()), ()


def _write_preview_holder(database: Path) -> Path:
    lock_path = Path(f"{database}.writer.lock")
    lock_path.write_bytes(b"")
    metadata = lock_path.lstat()
    holder_path = Path(f"{database}.holder.json")
    holder_path.write_text(
        json.dumps({"writer_lock_identity": {"device": metadata.st_dev, "inode": metadata.st_ino}}),
        encoding="utf-8",
    )
    return lock_path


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
    with sqlite3.connect(database):
        pass
    _write_preview_holder(database)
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
    assert (
        client.post(
            "/api/v1/replay-backfill/official-ranking/readonly-preview",
            params={"lottery_type": "BIG_LOTTO"},
        ).status_code
        == 405
    )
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
    with sqlite3.connect(database):
        pass
    lock_path = _write_preview_holder(database)
    monkeypatch.setenv(api_module.READ_ONLY_PREVIEW_DATABASE_ENV, str(database))
    monkeypatch.setattr(api_module, "canonical_project_root", lambda: Path("/project"))
    monkeypatch.setattr(api_module, "is_project_scratch_database_boundary", lambda path, root: True)

    store = api_module.read_only_preview_store_from_environment()

    assert store is not None
    assert store.database == database
    assert store.read_only is True
    assert store.immutable_read_only is True
    with store._acquire_immutable_reader_lock(store.database):
        assert lock_path.stat().st_size == 0
    with store._open_connection(store.database, write=False, verify_schema=False) as connection:
        assert connection.execute("PRAGMA query_only").fetchone() == (1,)
        connection.execute("SELECT 1").fetchone()
    assert not any(Path(f"{database}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal"))
    with pytest.raises(ValueError, match="read-only store"), store._connect(write=True):
        raise AssertionError("read-only preview store opened a write connection")


def test_preview_store_refuses_a_concurrent_repository_writer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "isolated.sqlite3"
    with sqlite3.connect(database):
        pass
    lock_path = _write_preview_holder(database)
    monkeypatch.setenv(api_module.READ_ONLY_PREVIEW_DATABASE_ENV, str(database))
    monkeypatch.setattr(api_module, "canonical_project_root", lambda: Path("/project"))
    monkeypatch.setattr(api_module, "is_project_scratch_database_boundary", lambda path, root: True)

    store = api_module.read_only_preview_store_from_environment()

    assert store is not None
    with lock_path.open("rb") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(BlockingIOError), store._acquire_immutable_reader_lock(database):
                pass
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def test_preview_store_rejects_writer_lock_replaced_after_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "isolated.sqlite3"
    with sqlite3.connect(database):
        pass
    lock_path = _write_preview_holder(database)
    monkeypatch.setenv(api_module.READ_ONLY_PREVIEW_DATABASE_ENV, str(database))
    monkeypatch.setattr(api_module, "canonical_project_root", lambda: Path("/project"))
    monkeypatch.setattr(api_module, "is_project_scratch_database_boundary", lambda path, root: True)

    store = api_module.read_only_preview_store_from_environment()
    replacement = tmp_path / "replacement.lock"
    replacement.write_bytes(b"")
    replacement.replace(lock_path)

    assert store is not None
    with (
        pytest.raises(ValueError, match="identity changed since clone creation"),
        store._acquire_immutable_reader_lock(database),
    ):
        raise AssertionError("a replaced writer lock must not be read")


def test_preview_store_rejects_writer_lock_replaced_during_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "isolated.sqlite3"
    with sqlite3.connect(database):
        pass
    lock_path = _write_preview_holder(database)
    monkeypatch.setenv(api_module.READ_ONLY_PREVIEW_DATABASE_ENV, str(database))
    monkeypatch.setattr(api_module, "canonical_project_root", lambda: Path("/project"))
    monkeypatch.setattr(api_module, "is_project_scratch_database_boundary", lambda path, root: True)

    store = api_module.read_only_preview_store_from_environment()
    original_open = store_module.os.open
    replacement = tmp_path / "replacement.lock"
    replaced = False

    def replace_before_open(path: str | Path, flags: int, *args: Any, **kwargs: Any) -> int:
        nonlocal replaced
        if Path(path) == lock_path and not replaced:
            replacement.write_bytes(b"")
            replacement.replace(lock_path)
            replaced = True
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(store_module.os, "open", replace_before_open)
    assert store is not None
    with (
        pytest.raises(ValueError, match="identity changed while opening"),
        store._acquire_immutable_reader_lock(database),
    ):
        raise AssertionError("a lock replaced during open must not be read")
    assert replaced


def test_preview_store_rejects_writer_lock_replaced_during_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "isolated.sqlite3"
    with sqlite3.connect(database):
        pass
    lock_path = _write_preview_holder(database)
    monkeypatch.setenv(api_module.READ_ONLY_PREVIEW_DATABASE_ENV, str(database))
    monkeypatch.setattr(api_module, "canonical_project_root", lambda: Path("/project"))
    monkeypatch.setattr(api_module, "is_project_scratch_database_boundary", lambda path, root: True)

    store = api_module.read_only_preview_store_from_environment()
    replacement = tmp_path / "replacement.lock"
    assert store is not None
    with (
        pytest.raises(ValueError, match="writer lock was replaced"),
        store._acquire_immutable_reader_lock(database),
    ):
        replacement.write_bytes(b"")
        replacement.replace(lock_path)


def test_preview_store_rejects_holder_without_lock_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "isolated.sqlite3"
    with sqlite3.connect(database):
        pass
    Path(f"{database}.writer.lock").write_bytes(b"")
    Path(f"{database}.holder.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv(api_module.READ_ONLY_PREVIEW_DATABASE_ENV, str(database))
    monkeypatch.setattr(api_module, "canonical_project_root", lambda: Path("/project"))
    monkeypatch.setattr(api_module, "is_project_scratch_database_boundary", lambda path, root: True)

    with pytest.raises(ValueError, match="lacks writer lock identity"):
        api_module.read_only_preview_store_from_environment()


def test_preview_store_rejects_database_replacement_after_configuration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "isolated.sqlite3"
    database.write_bytes(b"synthetic placeholder")
    _write_preview_holder(database)
    monkeypatch.setenv(api_module.READ_ONLY_PREVIEW_DATABASE_ENV, str(database))
    monkeypatch.setattr(api_module, "canonical_project_root", lambda: Path("/project"))
    monkeypatch.setattr(api_module, "is_project_scratch_database_boundary", lambda path, root: True)

    store = api_module.read_only_preview_store_from_environment()
    replacement = tmp_path / "replacement.sqlite3"
    replacement.write_bytes(b"different synthetic file")
    replacement.replace(database)

    assert store is not None
    with pytest.raises(ValueError, match="identity changed"):
        store.assert_immutable_database_identity()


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
