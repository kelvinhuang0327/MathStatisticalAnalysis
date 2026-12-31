from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from tools.msa_backfill_resume import lookup_complete_for_resume

from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    install_cell_lineage_schema,
    install_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    LEGACY_V1_SCHEMA_CHECKSUM,
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    SQLiteBackfillStore,
)


def _database(path: Path) -> SQLiteBackfillStore:
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES(?, ?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
    return SQLiteBackfillStore(path, read_only=True)


def _insert(
    connection: sqlite3.Connection,
    *,
    lottery: str = "BIG_LOTTO",
    strategy: str = "strategy-a",
    version: str = "v1",
    execution: str = "exec-a",
    dataset: str = "data-a",
    target: str = "100000001",
    status: str = "COMPLETE",
    payload_override: str | None = None,
) -> None:
    payload = {
        "lottery_type": lottery,
        "strategy_id": strategy,
        "strategy_version": version,
        "execution_version": execution,
        "dataset_identity": dataset,
        "target_draw_id": target,
    }
    identity = "|".join((lottery, strategy, version, execution, dataset, target))
    connection.execute(
        "INSERT INTO replay_backfill_cells "
        "(cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
        "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
        "payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            identity,
            lottery,
            strategy,
            version,
            execution,
            dataset,
            target,
            "2020-01-01",
            status,
            identity,
            json.dumps(payload) if payload_override is None else payload_override,
        ),
    )


def _normalized(
    results: dict[tuple[str, str, str, str], tuple[dict[str, object], ...]],
) -> dict[tuple[str, str, str, str], list[str]]:
    return {
        key: sorted(json.dumps(value, sort_keys=True) for value in values)
        for key, values in results.items()
    }


@pytest.mark.parametrize("lineage", ["base", "cell", "execution"])
def test_grouped_lookup_matches_original_across_versions_and_long_inputs(
    tmp_path: Path, lineage: str
) -> None:
    database = tmp_path / "candidate.sqlite3"
    store = _database(database)
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        if lineage in {"cell", "execution"}:
            connection.execute("BEGIN")
            install_cell_lineage_schema(connection)
            if lineage == "execution":
                install_execution_lineage_schema(connection)
        for number in range(520):
            _insert(connection, target=f"{100000000 + number}")
        _insert(connection, target="100000001", execution="exec-b")
        _insert(connection, target="100000001", dataset="data-b")
        _insert(connection, target="100000002", execution="failed", status="FAILED")
        _insert(connection, strategy="strategy-b", target="100000001")
        _insert(connection, lottery="DAILY_539", target="100000001")
    keys = tuple(("BIG_LOTTO", "strategy-a", "v1", f"{100000000 + n}") for n in range(530))
    keys += (
        ("BIG_LOTTO", "strategy-b", "v1", "100000001"),
        ("DAILY_539", "strategy-a", "v1", "100000001"),
    )
    original = store.lookup_complete_by_logical_keys(keys)
    actual = lookup_complete_for_resume(store, keys)
    assert _normalized(actual) == _normalized(original)
    assert len(actual[("BIG_LOTTO", "strategy-a", "v1", "100000001")]) == 3
    assert len(actual) == 522
    repeated = keys[:1] + keys[:1] + keys[1:]
    assert lookup_complete_for_resume(store, repeated) == (
        store.lookup_complete_by_logical_keys(repeated)
    )


@pytest.mark.parametrize("bad_payload", ["not-json", "[]", '{"lottery_type":"BIG_LOTTO"}'])
def test_grouped_lookup_rejects_the_same_corrupt_complete_payloads(
    tmp_path: Path, bad_payload: str
) -> None:
    database = tmp_path / "candidate.sqlite3"
    store = _database(database)
    with sqlite3.connect(database) as connection:
        _insert(connection, payload_override=bad_payload)
    keys = (("BIG_LOTTO", "strategy-a", "v1", "100000001"),)
    with pytest.raises(ValueError):
        store.lookup_complete_by_logical_keys(keys)
    with pytest.raises(ValueError):
        lookup_complete_for_resume(store, keys)


@pytest.mark.parametrize("damage", ["extra_table", "schema_checksum", "lineage_checksum"])
def test_grouped_lookup_fails_closed_on_schema_damage(tmp_path: Path, damage: str) -> None:
    database = tmp_path / "candidate.sqlite3"
    store = _database(database)
    with sqlite3.connect(database) as connection:
        if damage == "extra_table":
            connection.execute("CREATE TABLE unexpected (value TEXT)")
        elif damage == "schema_checksum":
            connection.execute("UPDATE replay_backfill_schema SET checksum='bad'")
        else:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("BEGIN")
            install_cell_lineage_schema(connection)
            connection.execute("UPDATE replay_backfill_lineage_schema SET checksum='bad'")
    keys = (("BIG_LOTTO", "strategy-a", "v1", "100000001"),)
    with pytest.raises(ValueError):
        store.lookup_complete_by_logical_keys(keys)
    with pytest.raises(ValueError):
        lookup_complete_for_resume(store, keys)


def test_grouped_lookup_for_missing_or_empty_database_is_read_only(tmp_path: Path) -> None:
    path = tmp_path / "missing.sqlite3"
    store = SQLiteBackfillStore(path, read_only=True)
    key = (("BIG_LOTTO", "strategy-a", "v1", "100000001"),)
    assert lookup_complete_for_resume(store, key) == {}
    assert not path.exists()
    path.touch()
    assert lookup_complete_for_resume(store, key) == {}
    assert path.stat().st_size == 0


def test_grouped_lookup_supports_legacy_v1_without_migration(tmp_path: Path) -> None:
    database = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            CREATE TABLE replay_backfill_schema (version INTEGER, checksum TEXT);
            CREATE TABLE replay_backfill_runs (run_id TEXT);
            CREATE TABLE replay_backfill_run_cells (run_id TEXT, cell_identity TEXT);
            CREATE TABLE replay_backfill_cells (
                cell_identity TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT,
                execution_version TEXT, dataset_identity TEXT, target_draw_id TEXT,
                target_draw_date TEXT, execution_status TEXT, result_identity TEXT,
                payload_json TEXT
            );
            """
        )
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES(?, ?)", (1, LEGACY_V1_SCHEMA_CHECKSUM)
        )
        _insert(connection)
    store = SQLiteBackfillStore(database, read_only=True)
    keys = (("BIG_LOTTO", "strategy-a", "v1", "100000001"),)
    assert lookup_complete_for_resume(store, keys) == store.lookup_complete_by_logical_keys(keys)
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT version FROM replay_backfill_schema").fetchone() == (1,)
