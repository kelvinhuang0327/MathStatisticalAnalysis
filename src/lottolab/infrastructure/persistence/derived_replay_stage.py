"""Auditable extraction of a complete strategy subset from a replay stage."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    validate_database_path,
)

CONTRACT_VERSION = 1
_RUN_TABLES = (
    "replay_backfill_targets",
    "replay_backfill_strategy_inventory",
    "replay_backfill_run_cells",
    "replay_backfill_sources",
)
_COPY_RUN_TABLES = (
    "replay_backfill_targets",
    "replay_backfill_strategy_inventory",
    "replay_backfill_sources",
)


def _json_copy(value: object) -> Any:
    return json.loads(json.dumps(value, allow_nan=False))


def _canonical_json(value: object) -> str:
    return json.dumps(_json_copy(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _plain_stage(path: Path, label: str) -> Path:
    selected = validate_database_path(path)
    if not selected.is_file():
        raise ValueError(f"{label} replay stage does not exist")
    if any(Path(str(selected) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError(f"{label} replay stage has SQLite sidecars")
    return selected


def _readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def _require_schema(connection: sqlite3.Connection) -> None:
    rows = connection.execute("SELECT version,checksum FROM replay_backfill_schema").fetchall()
    if rows != [(SCHEMA_VERSION, SCHEMA_CHECKSUM)]:
        raise ValueError("source replay stage schema does not match")
    if connection.execute("PRAGMA foreign_key_check").fetchall():
        raise ValueError("replay stage contains foreign-key violations")


def _object(value: object, label: str) -> dict[str, Any]:
    if type(value) is not dict or any(
        type(key) is not str for key in cast(dict[object, object], value)
    ):
        raise ValueError(f"{label} must be a string-keyed JSON object")
    return cast(dict[str, Any], value)


def _pairs(value: object, label: str) -> tuple[tuple[str, str], ...]:
    if type(value) is not list or not value:
        raise ValueError(f"{label} must be a non-empty list")
    result: list[tuple[str, str]] = []
    for raw in cast(list[object], value):
        item = _object(raw, label)
        sid, version = item.get("strategy_id"), item.get("strategy_version")
        if (
            type(sid) is not str
            or not sid.strip()
            or type(version) is not str
            or not version.strip()
        ):
            raise ValueError(f"{label} contains an invalid strategy identity")
        result.append((sid, version))
    if len(result) != len(set(result)):
        raise ValueError(f"{label} contains duplicate strategy identities")
    return tuple(result)


def _run_row(connection: sqlite3.Connection, run_id: str) -> tuple[str, int, str]:
    rows = connection.execute(
        "SELECT manifest_json,expected_cells,created_at FROM replay_backfill_runs WHERE run_id=?",
        (run_id,),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError(f"source run {run_id} is missing or duplicated")
    raw_manifest, expected_cells, created_at = rows[0]
    if (
        type(raw_manifest) is not str
        or type(expected_cells) is not int
        or type(created_at) is not str
    ):
        raise ValueError(f"source run {run_id} has invalid stored fields")
    return raw_manifest, expected_cells, created_at


def _validate_source_run(
    connection: sqlite3.Connection, run_id: str
) -> tuple[dict[str, Any], str, tuple[tuple[str, str], ...], tuple[str, ...]]:
    raw_manifest, stored_expected, _created_at = _run_row(connection, run_id)
    try:
        run_manifest = _object(json.loads(raw_manifest), "source run manifest")
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError("source run manifest is invalid JSON") from exc
    if run_manifest.get("run_id") != run_id or "derived_slice" in run_manifest:
        raise ValueError("source run identity is invalid or recursively derived")
    raw_targets = run_manifest.get("target_draw_ids")
    if type(raw_targets) is not list or not raw_targets:
        raise ValueError("source run manifest has no target draw IDs")
    targets = tuple(cast(str, item) for item in cast(list[object], raw_targets))
    if any(type(item) is not str or not item.strip() for item in targets):
        raise ValueError("source run contains invalid target draw IDs")
    if len(targets) != len(set(targets)):
        raise ValueError("source run contains duplicate target draw IDs")
    strategies = _pairs(run_manifest.get("strategies"), "source strategies")
    expected = run_manifest.get("expected_cells")
    matrix_size = len(targets) * len(strategies)
    if type(expected) is not int or expected != stored_expected or expected != matrix_size:
        raise ValueError("source run does not bind a complete expected matrix")

    target_rows = connection.execute(
        "SELECT target_draw_id FROM replay_backfill_targets WHERE run_id=?",
        (run_id,),
    ).fetchall()
    if len(target_rows) != len(targets) or {str(row[0]) for row in target_rows} != set(targets):
        raise ValueError("source target rows do not match the full run manifest")
    inventory_rows = connection.execute(
        "SELECT strategy_id,strategy_version "
        "FROM replay_backfill_strategy_inventory WHERE run_id=?",
        (run_id,),
    ).fetchall()
    inventory = {(str(row[0]), str(row[1])) for row in inventory_rows}
    if len(inventory_rows) != len(strategies) or inventory != set(strategies):
        raise ValueError("source strategy inventory does not match the full run manifest")
    matrix_rows = connection.execute(
        "SELECT c.strategy_id,c.strategy_version,c.target_draw_id,c.execution_version,"
        "c.dataset_identity "
        "FROM replay_backfill_run_cells rc JOIN replay_backfill_cells c USING(cell_identity) "
        "WHERE rc.run_id=?",
        (run_id,),
    ).fetchall()
    if len(matrix_rows) != matrix_size:
        raise ValueError("source run cells do not cover the complete expected matrix")
    expected_execution = run_manifest.get("execution_version")
    expected_dataset = run_manifest.get("dataset_identity")
    if any(
        (str(row[0]), str(row[1])) not in set(strategies)
        or str(row[2]) not in set(targets)
        or row[3] != expected_execution
        or row[4] != expected_dataset
        for row in matrix_rows
    ):
        raise ValueError("source run cells contain an unexpected matrix coordinate")
    coordinates = {(str(row[0]), str(row[1]), str(row[2])) for row in matrix_rows}
    if len(coordinates) != matrix_size:
        raise ValueError("source run contains duplicate strategy/target coordinates")
    source_hash = run_manifest.get("source_hash")
    dataset_identity = run_manifest.get("dataset_identity")
    if type(source_hash) is not str or type(dataset_identity) is not str:
        raise ValueError("source run has no dataset hash or identity")
    sources = connection.execute(
        "SELECT source_identity,source_hash FROM replay_backfill_sources WHERE run_id=?",
        (run_id,),
    ).fetchall()
    if not any(
        str(identity) == dataset_identity and value == source_hash for identity, value in sources
    ):
        raise ValueError("source run dataset identity/hash is not recorded")
    return run_manifest, raw_manifest, strategies, targets


def _selected_cell_ids(
    connection: sqlite3.Connection, run_id: str, selected: tuple[tuple[str, str], ...]
) -> tuple[str, ...]:
    identity_clause = " OR ".join("(c.strategy_id=? AND c.strategy_version=?)" for _ in selected)
    identity_params = tuple(value for identity in selected for value in identity)
    rows = connection.execute(
        "SELECT c.cell_identity,c.strategy_id,c.strategy_version "
        "FROM replay_backfill_run_cells rc JOIN replay_backfill_cells c USING(cell_identity) "
        f"WHERE rc.run_id=? AND ({identity_clause}) ORDER BY c.cell_identity",
        (run_id, *identity_params),
    ).fetchall()
    if not rows or any((str(row[1]), str(row[2])) not in set(selected) for row in rows):
        raise ValueError("selected strategies have missing or unexpected source cells")
    return tuple(str(row[0]) for row in rows)


def _rows(
    connection: sqlite3.Connection, sql: str, params: tuple[object, ...]
) -> list[tuple[object, ...]]:
    return [tuple(row) for row in connection.execute(sql, params)]


def _compare_rows(
    source: sqlite3.Connection,
    derived: sqlite3.Connection,
    source_run_id: str,
    derived_run_id: str,
    selected: tuple[tuple[str, str], ...],
) -> None:
    cell_ids = _selected_cell_ids(source, source_run_id, selected)
    cell_placeholders = ",".join("?" for _ in cell_ids)
    identity_clause = " OR ".join("(c.strategy_id=? AND c.strategy_version=?)" for _ in selected)
    identity_params = tuple(value for identity in selected for value in identity)
    cell_columns = (
        "c.cell_identity,c.lottery_type,c.strategy_id,c.strategy_version,c.execution_version,"
        "c.dataset_identity,c.target_draw_id,c.target_draw_date,c.execution_status,"
        "c.result_identity,CAST(c.payload_json AS BLOB),c.attempts"
    )
    source_cells = _rows(
        source,
        "SELECT " + cell_columns + " FROM replay_backfill_run_cells rc "
        "JOIN replay_backfill_cells c USING(cell_identity) "
        f"WHERE rc.run_id=? AND ({identity_clause}) ORDER BY c.cell_identity",
        (source_run_id, *identity_params),
    )
    derived_cells = _rows(
        derived,
        "SELECT " + cell_columns + " FROM replay_backfill_run_cells rc "
        "JOIN replay_backfill_cells c USING(cell_identity) "
        "WHERE rc.run_id=? ORDER BY c.cell_identity",
        (derived_run_id,),
    )
    if source_cells != derived_cells:
        raise ValueError("derived cell/result identities or payload bytes differ from source")
    cell_count = len(source_cells)

    target_select = (
        "lottery_type,target_draw_id,target_draw_date,CAST(actual_main_numbers_json AS BLOB),"
        "CAST(actual_special_numbers_json AS BLOB),source_identity"
    )
    source_targets = _rows(
        source,
        f"SELECT {target_select} FROM replay_backfill_targets WHERE run_id=? "
        "ORDER BY target_draw_id",
        (source_run_id,),
    )
    derived_targets = _rows(
        derived,
        f"SELECT {target_select} FROM replay_backfill_targets WHERE run_id=? "
        "ORDER BY target_draw_id",
        (derived_run_id,),
    )
    if source_targets != derived_targets:
        raise ValueError("derived target rows differ from source")

    for table in _RUN_TABLES:
        columns = tuple(str(row[1]) for row in source.execute(f'PRAGMA table_info("{table}")'))
        where = "run_id=?"
        source_params: tuple[object, ...] = (source_run_id,)
        if table == "replay_backfill_strategy_inventory":
            inventory_clause = " OR ".join(
                "(strategy_id=? AND strategy_version=?)" for _identity in selected
            )
            where += f" AND ({inventory_clause})"
            source_params = (
                source_run_id,
                *(value for identity in selected for value in identity),
            )
        elif table == "replay_backfill_run_cells":
            where += f" AND cell_identity IN ({cell_placeholders})"
            source_params = (source_run_id, *cell_ids)
        selected_columns = ",".join(columns)
        order_by = ",".join(columns)
        source_rows = _rows(
            source,
            f'SELECT {selected_columns} FROM "{table}" WHERE {where} ORDER BY {order_by}',
            source_params,
        )
        derived_rows = _rows(
            derived,
            f'SELECT {selected_columns} FROM "{table}" WHERE run_id=? ORDER BY {order_by}',
            (derived_run_id,),
        )
        if [(None, *row[1:]) for row in source_rows] != [(None, *row[1:]) for row in derived_rows]:
            raise ValueError(f"derived {table} rows differ from source")

    for table, select in (
        (
            "replay_backfill_tickets",
            "cell_identity,ticket_position,CAST(main_numbers_json AS BLOB),"
            "CAST(special_numbers_json AS BLOB),main_hit_count,special_hit,prize_tier",
        ),
        (
            "replay_backfill_training",
            "cell_identity,training_status,model_version,training_cutoff,training_artifact_id,"
            "input_source_hash,trainer_identity,training_artifact_hash",
        ),
    ):
        source_rows = _rows(
            source,
            f"SELECT {select} FROM {table} WHERE cell_identity IN "
            f"({cell_placeholders}) ORDER BY cell_identity,2",
            cell_ids,
        )
        derived_rows = _rows(
            derived,
            f"SELECT {select} FROM {table} WHERE cell_identity IN "
            f"({cell_placeholders}) ORDER BY cell_identity,2",
            cell_ids,
        )
        if source_rows != derived_rows:
            raise ValueError(f"derived {table} rows differ; ticket position must be exact")
    if (
        derived.execute(
            "SELECT COUNT(*) FROM replay_backfill_run_cells WHERE run_id=?", (derived_run_id,)
        ).fetchone()[0]
        != cell_count
    ):
        raise ValueError("derived run cell count does not match selected source cells")
    all_derived_cells = tuple(
        str(row[0])
        for row in derived.execute(
            "SELECT cell_identity FROM replay_backfill_cells ORDER BY cell_identity"
        )
    )
    if all_derived_cells != tuple(sorted(cell_ids)):
        raise ValueError("derived stage contains cells outside the selected run subset")
    for table in ("replay_backfill_tickets", "replay_backfill_training"):
        if derived.execute(
            f"SELECT COUNT(*) FROM {table} WHERE cell_identity NOT IN ({cell_placeholders})",
            cell_ids,
        ).fetchone()[0]:
            raise ValueError(f"derived stage contains unselected {table} rows")


def validate_derived_slice_manifest(
    connection: sqlite3.Connection, manifest: dict[str, Any], *, db_sha256: str
) -> None:
    proof = _object(manifest.get("derived_slice"), "derived_slice proof")
    if proof.get("contract_version") != CONTRACT_VERSION:
        raise ValueError("unsupported derived stage contract version")
    source_path_raw = proof.get("source_stage_path")
    source_hash = proof.get("source_stage_sha256")
    source_run_id = proof.get("source_run_id")
    derived_run_id = proof.get("derived_run_id")
    source_manifest_hash = proof.get("source_run_manifest_sha256")
    if type(source_path_raw) is not str or not Path(source_path_raw).is_absolute():
        raise ValueError("derived source path must be absolute")
    if (
        type(source_hash) is not str
        or not source_hash
        or type(source_run_id) is not str
        or not source_run_id
        or type(derived_run_id) is not str
        or not derived_run_id
        or type(source_manifest_hash) is not str
        or not source_manifest_hash
    ):
        raise ValueError("derived proof has invalid source/output identities")
    source_path = _plain_stage(Path(source_path_raw), "source")
    if str(source_path) == manifest.get("db_path"):
        raise ValueError("derived source and output stage must differ")
    if (
        type(source_hash) is not str
        or len(source_hash) != 64
        or type(source_manifest_hash) is not str
        or len(source_manifest_hash) != 64
    ):
        raise ValueError("derived proof hashes are invalid")
    output_path_raw = manifest.get("db_path")
    if type(output_path_raw) is not str or not Path(output_path_raw).is_absolute():
        raise ValueError("derived output database path must be absolute")
    output_path = _plain_stage(Path(output_path_raw), "derived output")
    if _file_sha256(output_path) != db_sha256:
        raise ValueError("derived output bytes changed during verification")
    selected = _pairs(proof.get("selected_strategies"), "derived selected strategies")
    if selected != tuple(sorted(selected)):
        raise ValueError("derived selected strategies must be sorted")
    if _file_sha256(source_path) != source_hash:
        raise ValueError("derived source bytes changed since extraction")
    rows = connection.execute(
        "SELECT run_id,manifest_json,expected_cells FROM replay_backfill_runs ORDER BY run_id"
    ).fetchall()
    if len(rows) != 1 or rows[0][0] != derived_run_id:
        raise ValueError("derived output must contain exactly its distinct derived run")
    try:
        derived_manifest = _object(json.loads(rows[0][1]), "derived run manifest")
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError("derived run manifest is invalid JSON") from exc
    embedded = _object(derived_manifest.get("derived_slice"), "embedded derived proof")
    expected_embedded = {
        "contract_version": CONTRACT_VERSION,
        "source_stage_sha256": source_hash,
        "source_run_id": source_run_id,
        "source_run_manifest_sha256": source_manifest_hash,
        "selected_strategies": [
            {"strategy_id": sid, "strategy_version": version} for sid, version in selected
        ],
    }
    expected_run_id = (
        f"derived-slice-v{CONTRACT_VERSION}-"
        f"{hashlib.sha256(_canonical_json(expected_embedded).encode('utf-8')).hexdigest()}"
    )
    if derived_run_id != expected_run_id:
        raise ValueError("derived run ID does not match its deterministic source identity")
    if embedded != expected_embedded:
        raise ValueError("derived run manifest does not carry the source lineage")
    if _pairs(derived_manifest.get("strategies"), "derived run strategies") != selected:
        raise ValueError("derived run strategies differ from the extraction contract")
    raw_targets = derived_manifest.get("target_draw_ids")
    expected_cells = rows[0][2]
    source = _readonly(source_path)
    try:
        source.execute("BEGIN")
        _require_schema(source)
        source_manifest, raw_source_manifest, source_strategies, source_targets = (
            _validate_source_run(source, source_run_id)
        )
        if hashlib.sha256(raw_source_manifest.encode("utf-8")).hexdigest() != source_manifest_hash:
            raise ValueError("original source run manifest bytes changed")
        if source_manifest.get("run_id") == derived_run_id or not set(selected).issubset(
            source_strategies
        ):
            raise ValueError("derived run identity or selected strategy lineage is invalid")
        if type(raw_targets) is not list:
            raise ValueError("derived expected cell matrix is inconsistent")
        targets = cast(list[object], raw_targets)
        if (
            any(type(item) is not str for item in targets)
            or tuple(cast(list[str], targets)) != source_targets
            or expected_cells != len(targets) * len(selected)
        ):
            raise ValueError("derived expected cell matrix is inconsistent")
        _compare_rows(source, connection, source_run_id, derived_run_id, selected)
    finally:
        source.close()
    if _file_sha256(source_path) != source_hash:
        raise ValueError("derived source changed during verification")


def create_derived_stage_slice(
    source_database: Path,
    destination_database: Path,
    *,
    source_run_id: str,
    selected_strategies: tuple[tuple[str, str], ...],
    task_id: str,
    store_commit: str,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Create a derived stage with a distinct run identity and verified source lineage."""
    source_path = _plain_stage(source_database, "source")
    destination_path = validate_database_path(destination_database)
    manifest_path = destination_path.parent / "MERGE_PENDING.json"
    if source_path == destination_path or not source_run_id.strip() or not task_id.strip():
        raise ValueError("source/output stage identity and task ID must be distinct and non-empty")
    if not selected_strategies or len(selected_strategies) != len(set(selected_strategies)):
        raise ValueError("selected strategies must be non-empty and unique")
    if any(
        type(strategy_id) is not str
        or not strategy_id.strip()
        or type(strategy_version) is not str
        or not strategy_version.strip()
        for strategy_id, strategy_version in selected_strategies
    ):
        raise ValueError("selected strategy identities must be non-empty strings")
    selected = tuple(sorted(selected_strategies))
    if destination_path.exists() or manifest_path.exists():
        raise FileExistsError("derived stage database or MERGE_PENDING.json already exists")
    if not destination_path.parent.is_dir() or destination_path.parent.is_symlink():
        raise ValueError("derived stage parent must already exist and must not be a symlink")
    before_hash = _file_sha256(source_path)
    source = _readonly(source_path)
    try:
        source.execute("BEGIN")
        _require_schema(source)
        source_manifest, source_manifest_raw, source_strategies, targets = _validate_source_run(
            source, source_run_id
        )
        if not set(selected).issubset(set(source_strategies)):
            raise ValueError("selected strategy identity is not in the source run")
        source_manifest_hash = hashlib.sha256(source_manifest_raw.encode("utf-8")).hexdigest()
        source_strategies_by_identity: dict[tuple[str, str], dict[str, Any]] = {}
        for raw_strategy in cast(list[object], source_manifest["strategies"]):
            strategy = _object(raw_strategy, "source strategy")
            strategy_id = strategy.get("strategy_id")
            strategy_version = strategy.get("strategy_version")
            if type(strategy_id) is not str or type(strategy_version) is not str:
                raise ValueError("source strategy identity is invalid")
            source_strategies_by_identity[(strategy_id, strategy_version)] = strategy
        selected_objects = [source_strategies_by_identity[identity] for identity in selected]
        cell_ids = _selected_cell_ids(source, source_run_id, selected)
        contract_core = {
            "contract_version": CONTRACT_VERSION,
            "source_stage_sha256": before_hash,
            "source_run_id": source_run_id,
            "source_run_manifest_sha256": source_manifest_hash,
            "selected_strategies": [
                {"strategy_id": sid, "strategy_version": version} for sid, version in selected
            ],
        }
        digest = hashlib.sha256(_canonical_json(contract_core).encode("utf-8")).hexdigest()
        derived_run_id = f"derived-slice-v{CONTRACT_VERSION}-{digest}"
        if derived_run_id == source_run_id:
            raise ValueError("derived run identity must differ from source run identity")
        derived_run_manifest = dict(_json_copy(source_manifest))
        derived_run_manifest["run_id"] = derived_run_id
        derived_run_manifest["expected_cells"] = len(targets) * len(selected)
        derived_run_manifest["strategies"] = selected_objects
        derived_run_manifest["derived_slice"] = contract_core
        _raw, _expected, source_created_at = _run_row(source, source_run_id)

        fd = os.open(destination_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        output = sqlite3.connect(destination_path)
        try:
            output.execute("PRAGMA foreign_keys=ON")
            output.executescript(SCHEMA_SQL)
            output.execute(
                "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
                (SCHEMA_VERSION, SCHEMA_CHECKSUM),
            )
            output.commit()
            output.execute("BEGIN IMMEDIATE")
            output.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
                "VALUES(?,?,?,?)",
                (
                    derived_run_id,
                    _canonical_json(derived_run_manifest),
                    len(targets) * len(selected),
                    source_created_at,
                ),
            )
            for table in _COPY_RUN_TABLES:
                columns = tuple(
                    str(row[1]) for row in source.execute(f'PRAGMA table_info("{table}")')
                )
                where = "run_id=?"
                params: tuple[object, ...] = (source_run_id,)
                if table == "replay_backfill_strategy_inventory":
                    identity_clause = " OR ".join(
                        "(strategy_id=? AND strategy_version=?)" for _identity in selected
                    )
                    where += f" AND ({identity_clause})"
                    params = (
                        source_run_id,
                        *(value for identity in selected for value in identity),
                    )
                rows = source.execute(
                    f'SELECT {",".join(columns)} FROM "{table}" WHERE {where}', params
                ).fetchall()
                if not rows:
                    raise ValueError(f"source run has no rows in {table}")
                output.executemany(
                    f'INSERT INTO "{table}" VALUES({",".join("?" for _ in columns)})',
                    [(derived_run_id, *tuple(row)[1:]) for row in rows],
                )
            placeholders = ",".join("?" for _ in cell_ids)
            cell_rows = source.execute(
                f"SELECT * FROM replay_backfill_cells WHERE cell_identity IN ({placeholders})",
                cell_ids,
            ).fetchall()
            if len(cell_rows) != len(cell_ids):
                raise ValueError("selected source cell rows are incomplete")
            output.executemany(
                f"INSERT INTO replay_backfill_cells VALUES({','.join('?' for _ in cell_rows[0])})",
                [tuple(row) for row in cell_rows],
            )
            run_cell_rows = source.execute(
                "SELECT run_id,cell_identity FROM replay_backfill_run_cells "
                f"WHERE run_id=? AND cell_identity IN ({placeholders}) ORDER BY cell_identity",
                (source_run_id, *cell_ids),
            ).fetchall()
            if len(run_cell_rows) != len(cell_ids):
                raise ValueError("selected source run-cell mapping is incomplete")
            output.executemany(
                "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
                [(derived_run_id, str(row[1])) for row in run_cell_rows],
            )
            for table in ("replay_backfill_tickets", "replay_backfill_training"):
                child_rows = source.execute(
                    f'SELECT * FROM "{table}" WHERE cell_identity IN ({placeholders}) '
                    "ORDER BY cell_identity",
                    cell_ids,
                ).fetchall()
                if child_rows:
                    output.executemany(
                        f'INSERT INTO "{table}" VALUES({",".join("?" for _ in child_rows[0])})',
                        [tuple(row) for row in child_rows],
                    )
            output.commit()
        except BaseException:
            output.rollback()
            output.close()
            raise
        else:
            output.close()
        if _file_sha256(source_path) != before_hash:
            raise ValueError("source stage changed while derived rows were being built")
        output_hash = _file_sha256(destination_path)
        from lottolab.infrastructure.persistence.replay_stage_manifest import (
            build_stage_merge_manifest,
            validate_stage_merge_manifest,
        )

        timestamp = created_at or datetime.now(UTC).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        )
        with _readonly(destination_path) as output_connection:
            output_connection.execute("BEGIN")
            output_manifest = build_stage_merge_manifest(
                output_connection,
                task_id=task_id,
                db_path=str(destination_path),
                db_sha256=output_hash,
                store_commit=store_commit,
                created_at=timestamp,
            )
        output_manifest["derived_slice"] = {
            **contract_core,
            "source_stage_path": str(source_path),
            "derived_run_id": derived_run_id,
        }
        with manifest_path.open("x", encoding="utf-8") as stream:
            stream.write(_canonical_json(output_manifest) + "\n")
        if _file_sha256(source_path) != before_hash:
            raise ValueError("source stage changed while the derived manifest was written")
        with _readonly(destination_path) as output_connection:
            output_connection.execute("BEGIN")
            validate_stage_merge_manifest(output_connection, output_manifest, db_sha256=output_hash)
        return {
            "database": str(destination_path),
            "manifest": str(manifest_path),
            "database_sha256": output_hash,
            "source_database_sha256": before_hash,
            "source_run_id": source_run_id,
            "derived_run_id": derived_run_id,
            "strategies": contract_core["selected_strategies"],
            "expected_cells": len(targets) * len(selected),
        }
    finally:
        source.close()
