"""Per-run provenance for replay-backfill staging manifests."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any, cast

from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_VERSION,
)

STAGE_MANIFEST_VERSION = 2
STAGE_TABLES = (
    "replay_backfill_schema",
    "replay_backfill_runs",
    "replay_backfill_targets",
    "replay_backfill_strategy_inventory",
    "replay_backfill_sources",
    "replay_backfill_cells",
    "replay_backfill_run_cells",
    "replay_backfill_tickets",
    "replay_backfill_training",
)
_HASH_256 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _require_text(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"stage manifest has invalid {label}")
    return value


def _require_integer(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"stage manifest has invalid {label}")
    return value


def _json_object(value: object, label: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise ValueError(f"stage run has invalid {label}")
    raw_dict = cast(dict[object, object], value)
    if any(type(key) is not str for key in raw_dict):
        raise ValueError(f"stage run has invalid {label}")
    return cast(dict[str, Any], raw_dict)


def _table_rows(connection: sqlite3.Connection) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in STAGE_TABLES:
        try:
            row = connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()
        except sqlite3.Error as exc:
            raise ValueError(f"stage database is missing table {table}") from exc
        if row is None:
            raise ValueError(f"could not count stage table {table}")
        counts[table] = int(row[0])
    return counts


def _target_sort_key(item: tuple[str, str]) -> tuple[str, int, str]:
    draw_id, draw_date = item
    try:
        numeric_id = int(draw_id)
    except ValueError:
        numeric_id = 0
    return draw_date, numeric_id, draw_id


def _status_for(values: set[str]) -> str:
    if not values:
        return "UNKNOWN"
    if len(values) == 1:
        return next(iter(values))
    return "MIXED"


def _stage_facts(
    connection: sqlite3.Connection,
    *,
    code_inventory: set[tuple[str, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    try:
        schema_rows = connection.execute(
            "SELECT version,checksum FROM replay_backfill_schema"
        ).fetchall()
    except sqlite3.Error as exc:
        raise ValueError("stage database does not have the replay-backfill schema") from exc
    if schema_rows != [(SCHEMA_VERSION, SCHEMA_CHECKSUM)]:
        raise ValueError("stage schema version or checksum does not match the target schema")

    table_rows = _table_rows(connection)
    run_rows = connection.execute(
        "SELECT run_id,manifest_json,expected_cells FROM replay_backfill_runs ORDER BY run_id"
    ).fetchall()
    if not run_rows:
        raise ValueError("stage database contains no replay runs")

    run_records: list[dict[str, Any]] = []
    strategy_records: list[dict[str, Any]] = []
    seen_run_ids: set[str] = set()

    for raw_run_id, raw_manifest, raw_expected_cells in run_rows:
        run_id = _require_text(raw_run_id, "run_id")
        if run_id in seen_run_ids:
            raise ValueError("stage database contains duplicate run IDs")
        seen_run_ids.add(run_id)
        try:
            run_manifest = _json_object(json.loads(raw_manifest), "manifest JSON")
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError(f"stage run {run_id} has invalid manifest JSON") from exc
        if run_manifest.get("run_id") != run_id:
            raise ValueError(f"stage run {run_id} manifest identity does not match")

        lottery_type = _require_text(run_manifest.get("lottery_type"), "lottery_type")
        dataset_identity = _require_text(run_manifest.get("dataset_identity"), "dataset_identity")
        execution_version = _require_text(
            run_manifest.get("execution_version"), "execution_version"
        )
        source_hash = _require_text(run_manifest.get("source_hash"), "source_hash")
        expected_cells = _require_integer(raw_expected_cells, "stored expected_cells")
        manifest_expected_cells = _require_integer(
            run_manifest.get("expected_cells"), "manifest expected_cells"
        )
        if expected_cells < 1 or manifest_expected_cells != expected_cells:
            raise ValueError(f"stage run {run_id} expected cell count is inconsistent")

        raw_target_ids = run_manifest.get("target_draw_ids")
        if type(raw_target_ids) is not list or not raw_target_ids:
            raise ValueError(f"stage run {run_id} has no expected target IDs")
        target_ids = [
            _require_text(item, "target_draw_id") for item in cast(list[object], raw_target_ids)
        ]
        if len(target_ids) != len(set(target_ids)):
            raise ValueError(f"stage run {run_id} has duplicate expected target IDs")

        raw_strategies = run_manifest.get("strategies")
        if type(raw_strategies) is not list or not raw_strategies:
            raise ValueError(f"stage run {run_id} has no expected strategies")
        expected_strategies: dict[tuple[str, str], str] = {}
        for raw_strategy in cast(list[object], raw_strategies):
            strategy = _json_object(raw_strategy, "strategy identity")
            strategy_id = _require_text(strategy.get("strategy_id"), "strategy_id")
            strategy_version = _require_text(strategy.get("strategy_version"), "strategy_version")
            key = (strategy_id, strategy_version)
            if key in expected_strategies:
                raise ValueError(f"stage run {run_id} has duplicate strategy identities")
            expected_strategies[key] = _require_text(
                strategy.get("strategy_name", strategy_id), "strategy_name"
            )
        if expected_cells != len(target_ids) * len(expected_strategies):
            raise ValueError(f"stage run {run_id} expected cell matrix is inconsistent")

        target_rows = connection.execute(
            "SELECT target_draw_id,target_draw_date,source_identity "
            "FROM replay_backfill_targets WHERE run_id=? AND lottery_type=?",
            (run_id, lottery_type),
        ).fetchall()
        target_data: dict[str, tuple[str, str]] = {}
        for raw_draw_id, raw_draw_date, raw_source_identity in target_rows:
            draw_id = _require_text(raw_draw_id, "stored target_draw_id")
            draw_date = _require_text(raw_draw_date, "stored target_draw_date")
            source_identity = _require_text(raw_source_identity, "stored target source_identity")
            try:
                date.fromisoformat(draw_date)
            except ValueError as exc:
                raise ValueError(f"stage run {run_id} has invalid target date") from exc
            if draw_id in target_data:
                raise ValueError(f"stage run {run_id} has duplicate stored targets")
            if source_identity != dataset_identity:
                raise ValueError(f"stage run {run_id} target source identity is inconsistent")
            target_data[draw_id] = (draw_date, source_identity)

        raw_targets = run_manifest.get("targets")
        target_manifest_data: dict[str, tuple[str, str]] = {}
        if type(raw_targets) is list:
            for raw_target in cast(list[object], raw_targets):
                target = _json_object(raw_target, "target metadata")
                draw_id = _require_text(target.get("draw_number"), "target draw_number")
                draw_date = _require_text(target.get("draw_date"), "target draw_date")
                target_source = _require_text(
                    target.get("source_identity"), "target source_identity"
                )
                if draw_id in target_manifest_data:
                    raise ValueError(f"stage run {run_id} has duplicate manifest targets")
                if target_source != dataset_identity:
                    raise ValueError(f"stage run {run_id} manifest target source is inconsistent")
                try:
                    date.fromisoformat(draw_date)
                except ValueError as exc:
                    raise ValueError(
                        f"stage run {run_id} has invalid manifest target date"
                    ) from exc
                target_manifest_data[draw_id] = (draw_date, target_source)

        for draw_id in target_ids:
            stored_target = target_data.get(draw_id)
            manifest_target = target_manifest_data.get(draw_id)
            if stored_target is None:
                raise ValueError(f"stage run {run_id} is missing expected target {draw_id}")
            if manifest_target is not None and stored_target != manifest_target:
                raise ValueError(
                    f"stage run {run_id} target metadata is inconsistent for {draw_id}"
                )

        ordered_targets = sorted(
            ((draw_id, target_data[draw_id][0]) for draw_id in target_ids),
            key=_target_sort_key,
        )
        first_target_id, first_target_date = ordered_targets[0]
        last_target_id, last_target_date = ordered_targets[-1]
        target_draw_range = {
            "first_target_draw_id": first_target_id,
            "first_target_draw_date": first_target_date,
            "last_target_draw_id": last_target_id,
            "last_target_draw_date": last_target_date,
            "target_count": len(ordered_targets),
        }

        source_rows = connection.execute(
            "SELECT source_identity,source_kind,source_locator,source_hash,artifact_only "
            "FROM replay_backfill_sources WHERE run_id=? ORDER BY source_identity",
            (run_id,),
        ).fetchall()
        sources: list[dict[str, Any]] = []
        for raw_identity, raw_kind, raw_locator, raw_hash, raw_artifact_only in source_rows:
            source_identity = _require_text(raw_identity, "source identity")
            source_kind = _require_text(raw_kind, "source kind")
            source_locator = _require_text(raw_locator, "source locator")
            if raw_hash is not None:
                source_hash_value = _require_text(raw_hash, "source hash")
            else:
                source_hash_value = None
            if type(raw_artifact_only) is not int or raw_artifact_only not in (0, 1):
                raise ValueError(f"stage run {run_id} has invalid artifact-only source flag")
            sources.append(
                {
                    "source_identity": source_identity,
                    "source_kind": source_kind,
                    "source_locator": source_locator,
                    "source_hash": source_hash_value,
                    "artifact_only": bool(raw_artifact_only),
                }
            )
        if not any(
            item["source_identity"] == dataset_identity and item["source_hash"] == source_hash
            for item in sources
        ):
            raise ValueError(f"stage run {run_id} source identity/hash is not stored")

        cell_rows = connection.execute(
            "SELECT c.strategy_id,c.strategy_version,c.execution_version,c.dataset_identity,"
            "c.target_draw_id,c.target_draw_date,c.execution_status,c.payload_json "
            "FROM replay_backfill_run_cells r "
            "JOIN replay_backfill_cells c USING(cell_identity) WHERE r.run_id=?",
            (run_id,),
        )
        cell_count = 0
        observed_targets: set[str] = set()
        observed_strategies: set[tuple[str, str]] = set()
        status_counts: dict[str, int] = {}
        source_status_by_strategy: dict[tuple[str, str], set[str]] = {}
        strategy_cell_counts: dict[tuple[str, str], int] = {}
        actual_execution_versions: set[str] = set()
        actual_dataset_identities: set[str] = set()
        for (
            raw_strategy_id,
            raw_strategy_version,
            raw_execution_version,
            raw_dataset_identity,
            raw_target_id,
            raw_target_date,
            raw_execution_status,
            raw_payload,
        ) in cell_rows:
            strategy_id = _require_text(raw_strategy_id, "cell strategy_id")
            strategy_version = _require_text(raw_strategy_version, "cell strategy_version")
            execution_version_value = _require_text(raw_execution_version, "cell execution_version")
            dataset_identity_value = _require_text(raw_dataset_identity, "cell dataset_identity")
            target_id = _require_text(raw_target_id, "cell target_draw_id")
            target_date = _require_text(raw_target_date, "cell target_draw_date")
            status = _require_text(raw_execution_status, "cell execution_status")
            strategy_key = (strategy_id, strategy_version)
            if target_id not in target_ids or strategy_key not in expected_strategies:
                raise ValueError(f"stage run {run_id} contains an unexpected cell identity")
            if target_data.get(target_id) != (target_date, dataset_identity):
                raise ValueError(f"stage run {run_id} cell target provenance is inconsistent")
            if (
                execution_version_value != execution_version
                or dataset_identity_value != dataset_identity
            ):
                raise ValueError(
                    f"stage run {run_id} cell execution/dataset identity is inconsistent"
                )
            try:
                payload = _json_object(json.loads(raw_payload), "cell payload")
            except (json.JSONDecodeError, TypeError) as exc:
                raise ValueError(f"stage run {run_id} contains invalid cell payload JSON") from exc
            provenance_status = payload.get("source_history_provenance_status")
            if type(provenance_status) is str and provenance_status:
                source_status_by_strategy.setdefault(strategy_key, set()).add(provenance_status)
            observed_targets.add(target_id)
            observed_strategies.add(strategy_key)
            status_counts[status] = status_counts.get(status, 0) + 1
            strategy_cell_counts[strategy_key] = strategy_cell_counts.get(strategy_key, 0) + 1
            actual_execution_versions.add(execution_version_value)
            actual_dataset_identities.add(dataset_identity_value)
            cell_count += 1

        if actual_execution_versions and actual_execution_versions != {execution_version}:
            raise ValueError(f"stage run {run_id} has multiple execution versions")
        if actual_dataset_identities and actual_dataset_identities != {dataset_identity}:
            raise ValueError(f"stage run {run_id} has multiple dataset identities")

        inventory_rows = connection.execute(
            "SELECT strategy_id,strategy_version FROM replay_backfill_strategy_inventory "
            "WHERE run_id=? ORDER BY strategy_id,strategy_version",
            (run_id,),
        ).fetchall()
        inventory_identities = {
            (
                _require_text(row[0], "inventory strategy_id"),
                _require_text(row[1], "inventory strategy_version"),
            )
            for row in inventory_rows
        }
        if inventory_identities != set(expected_strategies):
            raise ValueError(f"stage run {run_id} strategy inventory does not match its manifest")

        observed_counts = {
            "cells": cell_count,
            "targets": len(observed_targets),
            "strategies": len(observed_strategies),
            "tickets": int(
                connection.execute(
                    "SELECT COUNT(*) FROM replay_backfill_tickets t "
                    "JOIN replay_backfill_run_cells r USING(cell_identity) WHERE r.run_id=?",
                    (run_id,),
                ).fetchone()[0]
            ),
            "training": int(
                connection.execute(
                    "SELECT COUNT(*) FROM replay_backfill_training t "
                    "JOIN replay_backfill_run_cells r USING(cell_identity) WHERE r.run_id=?",
                    (run_id,),
                ).fetchone()[0]
            ),
            "source_targets": len(target_rows),
            "inventory_strategies": len(inventory_identities),
        }
        expected_counts = {
            "cells": expected_cells,
            "targets": len(target_ids),
            "strategies": len(expected_strategies),
        }
        strategy_manifest_sha256 = _sha256(_canonical_json(run_manifest).encode("utf-8"))
        run_records.append(
            {
                "run_id": run_id,
                "run_manifest_sha256": strategy_manifest_sha256,
                "lottery_type": lottery_type,
                "source_identity": dataset_identity,
                "source_hash": source_hash,
                "source_records": sources,
                "execution_version": execution_version,
                "dataset_identity": dataset_identity,
                "target_draw_range": target_draw_range,
                "expected_counts": expected_counts,
                "observed_counts": observed_counts,
                "status_counts": dict(sorted(status_counts.items())),
            }
        )
        for strategy_id, strategy_version in sorted(expected_strategies):
            strategy_targets = [(draw_id, target_data[draw_id][0]) for draw_id in target_ids]
            strategy_targets.sort(key=_target_sort_key)
            strategy_records.append(
                {
                    "run_id": run_id,
                    "strategy_id": strategy_id,
                    "strategy_version": strategy_version,
                    "cells": strategy_cell_counts.get((strategy_id, strategy_version), 0),
                    "target_draw_range": {
                        "first_target_draw_id": strategy_targets[0][0],
                        "first_target_draw_date": strategy_targets[0][1],
                        "last_target_draw_id": strategy_targets[-1][0],
                        "last_target_draw_date": strategy_targets[-1][1],
                    },
                    "source_history_provenance_status": _status_for(
                        source_status_by_strategy.get((strategy_id, strategy_version), set())
                    ),
                    "in_code_inventory": code_inventory is not None
                    and (strategy_id, strategy_version) in code_inventory,
                }
            )

    return run_records, strategy_records, table_rows


def build_stage_merge_manifest(
    connection: sqlite3.Connection,
    *,
    task_id: str,
    db_path: str,
    db_sha256: str,
    store_commit: str,
    created_at: str,
    code_inventory: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    task_id = _require_text(task_id, "task_id")
    db_path = _require_text(db_path, "db_path")
    if not Path(db_path).is_absolute():
        raise ValueError("stage manifest db_path must be absolute")
    if not _HASH_256.fullmatch(db_sha256):
        raise ValueError("stage manifest db_sha256 must be lowercase SHA-256")
    if not _COMMIT_SHA.fullmatch(store_commit):
        raise ValueError("stage manifest store_commit must be a full Git commit SHA")
    try:
        datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("stage manifest created_at must be an ISO-8601 timestamp") from exc
    run_records, strategy_records, table_rows = _stage_facts(
        connection, code_inventory=code_inventory
    )
    return {
        "manifest_version": STAGE_MANIFEST_VERSION,
        "task_id": task_id,
        "db_path": db_path,
        "db_sha256": db_sha256,
        "schema_version": SCHEMA_VERSION,
        "schema_checksum": SCHEMA_CHECKSUM,
        "lottery_types": sorted({record["lottery_type"] for record in run_records}),
        "strategies": strategy_records,
        "run_ids": [record["run_id"] for record in run_records],
        "runs": run_records,
        "table_rows": table_rows,
        "store_commit": store_commit,
        "created_at": created_at,
    }


def _validate_common_fields(manifest: dict[str, Any], db_sha256: str) -> None:
    if manifest.get("task_id") is None:
        raise ValueError("stage manifest has no task_id")
    _require_text(manifest.get("task_id"), "task_id")
    db_path = _require_text(manifest.get("db_path"), "db_path")
    if not Path(db_path).is_absolute():
        raise ValueError("stage manifest db_path must be absolute")
    stored_db_hash = manifest.get("db_sha256")
    if type(stored_db_hash) is not str or not _HASH_256.fullmatch(stored_db_hash):
        raise ValueError("stage manifest db_sha256 must be lowercase SHA-256")
    if stored_db_hash != db_sha256:
        raise ValueError("stage manifest database hash does not match stage bytes")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("stage manifest schema_version does not match stage database")
    if manifest.get("schema_checksum") not in (None, SCHEMA_CHECKSUM):
        raise ValueError("stage manifest schema_checksum does not match stage database")
    store_commit = manifest.get("store_commit")
    if type(store_commit) is not str or not _COMMIT_SHA.fullmatch(store_commit):
        raise ValueError("stage manifest store_commit must be a full Git commit SHA")
    created_at = _require_text(manifest.get("created_at"), "created_at")
    try:
        datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("stage manifest created_at must be an ISO-8601 timestamp") from exc


def validate_stage_merge_manifest(
    connection: sqlite3.Connection,
    manifest: dict[str, Any],
    *,
    db_sha256: str,
) -> None:
    """Validate a sidecar against run, target, source and cell rows in its stage DB."""
    _validate_common_fields(manifest, db_sha256)
    actual_runs, actual_strategies, table_rows = _stage_facts(connection)
    actual_run_ids = [record["run_id"] for record in actual_runs]
    raw_run_ids = manifest.get("run_ids")
    if type(raw_run_ids) is not list:
        raise ValueError("stage manifest run_ids is invalid")
    run_id_items = cast(list[object], raw_run_ids)
    if any(type(value) is not str for value in run_id_items):
        raise ValueError("stage manifest run_ids is invalid")
    run_ids = cast(list[str], run_id_items)
    if len(run_ids) != len(set(run_ids)) or run_ids != actual_run_ids:
        raise ValueError("stage manifest run_ids do not exactly match stage runs")

    raw_lottery_types = manifest.get("lottery_types")
    actual_lottery_types = sorted({record["lottery_type"] for record in actual_runs})
    if raw_lottery_types != actual_lottery_types:
        raise ValueError("stage manifest lottery_types do not match stage runs")
    if manifest.get("table_rows", manifest.get("table_counts")) != table_rows:
        raise ValueError("stage manifest table row counts do not match stage database")

    version = manifest.get("manifest_version")
    has_derived_slice = "derived_slice" in manifest
    run_manifest_rows = connection.execute(
        "SELECT run_id,manifest_json FROM replay_backfill_runs ORDER BY run_id"
    ).fetchall()
    inner_derived_markers: list[bool] = []
    has_derived_run_identity = False
    for raw_run_id, raw_run_manifest in run_manifest_rows:
        if type(raw_run_id) is str and raw_run_id.startswith("derived-slice-v"):
            has_derived_run_identity = True
        try:
            run_manifest = _json_object(json.loads(raw_run_manifest), "run manifest")
        except (json.JSONDecodeError, TypeError) as exc:
            raise ValueError("stage run manifest is invalid JSON") from exc
        inner_derived_markers.append("derived_slice" in run_manifest)
    if has_derived_slice and (len(inner_derived_markers) != 1 or not all(inner_derived_markers)):
        raise ValueError("derived outer proof requires exactly one matching inner run proof")
    if not has_derived_slice and (any(inner_derived_markers) or has_derived_run_identity):
        raise ValueError("derived run is missing its outer slice proof")
    if has_derived_slice and version != STAGE_MANIFEST_VERSION:
        raise ValueError("derived stage contract requires a current versioned manifest")
    if version == STAGE_MANIFEST_VERSION:
        if manifest.get("schema_checksum") != SCHEMA_CHECKSUM:
            raise ValueError("versioned stage manifest requires the matching schema checksum")
        raw_runs = manifest.get("runs")
        if type(raw_runs) is not list:
            raise ValueError("stage manifest must contain exactly one record per run")
        run_records = cast(list[object], raw_runs)
        if len(run_records) != len(actual_runs):
            raise ValueError("stage manifest must contain exactly one record per run")
        run_map: dict[str, dict[str, Any]] = {}
        for raw_record in run_records:
            record = _json_object(raw_record, "per-run record")
            run_id = _require_text(record.get("run_id"), "per-run run_id")
            if run_id in run_map:
                raise ValueError("stage manifest contains duplicate per-run mappings")
            run_map[run_id] = record
        if list(run_map) != actual_run_ids:
            raise ValueError("stage manifest per-run mappings do not match stage runs")
        for expected in actual_runs:
            if run_map[expected["run_id"]] != expected:
                raise ValueError(
                    f"stage manifest provenance/counts do not match stage run {expected['run_id']}"
                )
        raw_strategies = manifest.get("strategies")
        if type(raw_strategies) is not list:
            raise ValueError("stage manifest strategy records do not match stage runs")
        strategy_records = cast(list[object], raw_strategies)
        if len(strategy_records) != len(actual_strategies):
            raise ValueError("stage manifest strategy records do not match stage runs")
        normalized_strategies: list[dict[str, Any]] = []
        for raw_strategy in strategy_records:
            strategy = _json_object(raw_strategy, "strategy record")
            if type(strategy.get("in_code_inventory")) is not bool:
                raise ValueError("stage manifest strategy in_code_inventory must be boolean")
            normalized_strategies.append(
                {key: value for key, value in strategy.items() if key != "in_code_inventory"}
            )
        expected_strategies = [
            {key: value for key, value in item.items() if key != "in_code_inventory"}
            for item in actual_strategies
        ]
        if normalized_strategies != expected_strategies:
            raise ValueError("stage manifest strategy rows do not match stage cells")
        if has_derived_slice:
            from lottolab.infrastructure.persistence.derived_replay_stage import (
                validate_derived_slice_manifest,
            )

            validate_derived_slice_manifest(connection, manifest, db_sha256=db_sha256)
        return

    if version not in (None, 1):
        raise ValueError("unsupported stage manifest version")
    if len(actual_runs) != 1:
        raise ValueError("legacy stage manifests are readable only for one-run stages")
    raw_strategies = manifest.get("strategies")
    if type(raw_strategies) is not list:
        raise ValueError("legacy stage manifest has no strategy rows")
    expected_by_id = {
        (item["strategy_id"], item["strategy_version"]): item for item in actual_strategies
    }
    seen: set[tuple[str, str]] = set()
    for raw_strategy in cast(list[object], raw_strategies):
        strategy = _json_object(raw_strategy, "legacy strategy record")
        strategy_id = _require_text(strategy.get("strategy_id"), "strategy_id")
        strategy_version = _require_text(strategy.get("strategy_version"), "strategy_version")
        key = (strategy_id, strategy_version)
        if key in seen or key not in expected_by_id:
            raise ValueError("legacy stage strategy mapping is missing, duplicated, or unexpected")
        seen.add(key)
        expected = expected_by_id[key]
        if "cells" in strategy and strategy["cells"] != expected["cells"]:
            raise ValueError(f"legacy stage strategy cell count does not match {strategy_id}")
        if (
            "target_draw_range" in strategy
            and strategy["target_draw_range"] != expected["target_draw_range"]
        ):
            raise ValueError(f"legacy stage strategy target range does not match {strategy_id}")
        if (
            "source_history_provenance_status" in strategy
            and strategy["source_history_provenance_status"]
            != expected["source_history_provenance_status"]
        ):
            raise ValueError(f"legacy stage strategy provenance does not match {strategy_id}")
        if "in_code_inventory" in strategy and type(strategy["in_code_inventory"]) is not bool:
            raise ValueError("legacy stage in_code_inventory must be boolean")
    if seen != set(expected_by_id):
        raise ValueError("legacy stage strategy identities do not exactly match stage run")
