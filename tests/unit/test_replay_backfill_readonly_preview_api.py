from __future__ import annotations

import fcntl
import json
import sqlite3

# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportPrivateUsage=false
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import lottolab.infrastructure.persistence.replay_backfill_store as store_module
import lottolab.interfaces.api.replay_backfill as api_module
from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionLineageDecision,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    record_execution_lineage_decision,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    SQLiteBackfillStore,
)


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


def _write_selection_boundary_fixture(database: Path) -> None:
    runs = (("selection-end", "115000011"), ("post-selection", "115000112"))
    strategies = ("eligible", "source-unknown")
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        for run_id, draw_id in runs:
            draw_date = (
                date(2026, 1, 1) + timedelta(days=int(draw_id[-6:]) - 1)
            ).isoformat()
            targets = [
                {
                    "draw_number": draw_id,
                    "draw_date": draw_date,
                    "main_numbers": [1, 2, 3, 4, 5, 6],
                    "special_numbers": [7],
                    "source_identity": "synthetic",
                }
            ]
            manifest = {
                "lottery_type": "BIG_LOTTO",
                "execution_version": "execution-v1",
                "dataset_identity": "synthetic-selection-boundary",
                "rule": "RULE_N",
                "rule_boundary_exclusive": "115000012",
                "scorer_sha256": "a" * 64,
                "prize_rule_version": "synthetic-prize-v1",
                "strategies": [
                    {
                        "strategy_id": strategy_id,
                        "strategy_version": "v1",
                        "strategy_name": strategy_id,
                    }
                    for strategy_id in strategies
                ],
                "target_draw_ids": [draw_id],
                "targets": targets,
                "expected_cells": len(strategies),
            }
            connection.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
                "VALUES (?,?,?)",
                (run_id, json.dumps(manifest), manifest["expected_cells"]),
            )
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,?)",
                (
                    run_id,
                    "BIG_LOTTO",
                    draw_id,
                    draw_date,
                    json.dumps(targets[0]["main_numbers"]),
                    json.dumps(targets[0]["special_numbers"]),
                    "synthetic",
                ),
            )
            for strategy_id in strategies:
                connection.execute(
                    "INSERT INTO replay_backfill_strategy_inventory "
                    "(run_id,lottery_type,strategy_id,strategy_version,display_name,lifecycle_status,"
                    "data_status,source_kind,executable,available_target_count,training_status,"
                    "source_identity) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        "BIG_LOTTO",
                        strategy_id,
                        "v1",
                        strategy_id,
                        "ONLINE",
                        "REBUILDABLE",
                        "NATIVE_REPLAY",
                        1,
                        1,
                        "UNKNOWN",
                        "synthetic",
                    ),
                )
                cell_identity = f"{run_id}:{strategy_id}:v1:{draw_id}"
                provenance = "UNKNOWN" if strategy_id == "source-unknown" else "VERIFIED"
                payload = {
                    "source_history_provenance_status": provenance,
                    "expected_native_ticket_count": 1,
                    "predicted_tickets": [
                        {"ticket_position": 1, "main_numbers": [1, 2, 8, 9, 10, 11]}
                    ],
                    "winning_numbers": {"main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 7},
                }
                connection.execute(
                    "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
                    "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
                    "execution_status,result_identity,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        cell_identity,
                        "BIG_LOTTO",
                        strategy_id,
                        "v1",
                        "execution-v1",
                        "synthetic-selection-boundary",
                        draw_id,
                        draw_date,
                        "COMPLETE",
                        f"result:{cell_identity}",
                        json.dumps(payload),
                    ),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_run_cells VALUES (?,?)", (run_id, cell_identity)
                )
                connection.execute(
                    "INSERT INTO replay_backfill_tickets(cell_identity,ticket_position,"
                    "main_numbers_json,special_numbers_json) VALUES (?,?,?,?)",
                    (cell_identity, 1, json.dumps([1, 2, 8, 9, 10, 11]), "[]"),
                )
        install_cell_lineage_schema(connection)
        install_execution_lineage_schema(connection)
        for index, strategy_id in enumerate(strategies):
            record_execution_lineage_decision(
                connection,
                ExecutionLineageDecision(
                    decision_id=f"activate-{strategy_id}",
                    decision_type="ACTIVATE",
                    lottery_type="BIG_LOTTO",
                    strategy_id=strategy_id,
                    strategy_version="v1",
                    execution_version="execution-v1",
                    replacement_execution_version=None,
                    decision_actor="synthetic-test-fixture",
                    decision_basis="selection boundary regression fixture",
                    source_locator=f"synthetic://selection-boundary/{strategy_id}",
                    source_sha256=f"{index + 1:x}" * 64,
                ),
            )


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
    assert store.ranking_read_mode is DrawReadMode.EXPERIMENT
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


def test_preview_ranking_hides_post_selection_draw_and_official_mode_stays_standard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "selection-boundary.sqlite3"
    _write_selection_boundary_fixture(database)
    _write_preview_holder(database)
    monkeypatch.setenv(api_module.READ_ONLY_PREVIEW_DATABASE_ENV, str(database))
    monkeypatch.setattr(api_module, "canonical_project_root", lambda: Path("/project"))
    monkeypatch.setattr(api_module, "is_project_scratch_database_boundary", lambda path, root: True)
    monkeypatch.setattr(store_module, "validate_database_path", lambda path: path)

    preview_store = api_module.read_only_preview_store_from_environment()
    assert preview_store is not None
    preview_client = _client(None, preview_store, monkeypatch)
    preview_response = preview_client.get(
        "/api/v1/replay-backfill/official-ranking/readonly-preview",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": "true"},
    )

    assert preview_response.status_code == 200, preview_response.text
    preview = preview_response.json()
    preview_rows = [*preview["items"], *(preview.get("excluded_items") or [])]
    assert preview["items"]
    assert preview["excluded_items"]
    assert all(row["target_ids"] == ["115000011"] for row in preview_rows)
    assert "115000112" not in json.dumps(preview)
    assert preview_store.ranking_read_mode is DrawReadMode.EXPERIMENT

    official_store = SQLiteBackfillStore(database, read_only=True)
    assert official_store.ranking_read_mode is DrawReadMode.STANDARD
    monkeypatch.setattr(
        api_module,
        "project_database_environment",
        lambda _: {"LOTTOLAB_REPLAY_BACKFILL_DB": str(database)},
    )
    monkeypatch.setattr(api_module, "require_project_database_write_ready", lambda path: None)
    official_client = _client(official_store, None, monkeypatch)
    official_response = official_client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": "true"},
    )

    assert official_response.status_code == 200, official_response.text
    official = official_response.json()
    official_rows = [*official["items"], *(official.get("excluded_items") or [])]
    assert any("115000112" in row["target_ids"] for row in official_rows)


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
