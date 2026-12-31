"""Isolated SQLite storage for experimental results; never opens a data/ store."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, cast

from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root

FIELDS = (
    "strategy_id",
    "strategy_version",
    "lottery_type",
    "evaluation_window",
    "success_periods",
    "evaluated_periods",
    "missing_periods",
    "baseline_rate",
    "exact_expectation",
    "ticket_count",
    "success_definition",
    "source_commit",
    "params_sha256",
    "seed",
    "source_path",
    "recorded_at",
)
KEYS = FIELDS[:4]
_SCHEMA = """CREATE TABLE IF NOT EXISTS experiment_results (
    strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
    lottery_type TEXT NOT NULL, evaluation_window TEXT NOT NULL,
    success_periods INTEGER NOT NULL, evaluated_periods INTEGER NOT NULL,
    missing_periods INTEGER NOT NULL, baseline_rate REAL NOT NULL,
    exact_expectation REAL, ticket_count INTEGER NOT NULL,
    success_definition TEXT NOT NULL, source_commit TEXT NOT NULL,
    params_sha256 TEXT NOT NULL, seed INTEGER NOT NULL, source_path TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (strategy_id, strategy_version, lottery_type, evaluation_window)
)"""
_EXCLUSION_SCHEMA = """CREATE TABLE IF NOT EXISTS ranking_exclusions (
    strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
    lottery_type TEXT NOT NULL, evaluation_window TEXT NOT NULL, run_id TEXT NOT NULL,
    exclusion_reason TEXT NOT NULL, source_record_json TEXT NOT NULL, recorded_at TEXT NOT NULL,
    PRIMARY KEY (strategy_id, strategy_version, lottery_type, evaluation_window, run_id)
)"""
_EXCLUSION_V2_SCHEMA = """CREATE TABLE IF NOT EXISTS ranking_exclusions_v2 (
    archive_identity TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL, strategy_version TEXT NOT NULL,
    lottery_type TEXT NOT NULL, evaluation_window TEXT NOT NULL, run_id TEXT NOT NULL,
    exclusion_reason TEXT NOT NULL, source_record_json TEXT NOT NULL, recorded_at TEXT NOT NULL
)"""
_EXCLUSION_REASONS = {
    "NO_MANIFEST",
    "CUTOFF_UNKNOWN",
    "SOURCE_UNKNOWN",
    "CONFIRMED_FUTURE_PARAMETERS",
}
_RANKING_SCOPES = {"MANIFEST", "OUTSIDE_MANIFEST", "UNLINKED", "WINDOW_UNDETERMINED"}
_EXCLUSION_LEGACY_KEY = (
    "strategy_id", "strategy_version", "lottery_type", "evaluation_window", "run_id"
)
_EXCLUSION_EXTRA_IDENTITY = (
    "execution_version", "dataset_identity", "scope_status", "ticket_count"
)


def _validate_v2_target_scope(item: dict[str, Any], upper_bound: int) -> None:
    """Reject missing, ambiguous, or beyond-selection target IDs before storage or display."""
    targets = item.get("target_ids")
    if not isinstance(targets, list):
        raise ValueError("v2 exclusions require a target_ids array")
    values = cast(list[object], targets)
    if any(
        not isinstance(value, str)
        or re.fullmatch(r"[0-9]{9}", value) is None
        or not 1 <= int(value) <= upper_bound
        for value in values
    ):
        raise ValueError("v2 exclusion target_ids are invalid or outside the selection period")
    if len(set(cast(list[str], values))) != len(values):
        raise ValueError("v2 exclusion target_ids contain duplicates")


def _exclusion_identity_v2(item: dict[str, Any]) -> str:
    """Use the same row dimensions as ranking aggregation, plus lottery and window."""
    fields = (
        "lottery_type",
        "evaluation_window",
        "strategy_id",
        "strategy_version",
        "execution_version",
        "dataset_identity",
        "run_id",
        "scope_status",
    )
    if any(not isinstance(item.get(field), str) or not item[field].strip() for field in fields):
        raise ValueError("v2 exclusions require complete nonempty ranking identity fields")
    if item["scope_status"] not in _RANKING_SCOPES:
        raise ValueError("v2 exclusion scope_status is invalid")
    if "ticket_count" not in item:
        raise ValueError("v2 exclusions require ticket_count, including explicit null if unknown")
    count = item["ticket_count"]
    if count is not None and (type(count) is not int or not 1 <= count <= 9_007_199_254_740_991):
        raise ValueError("v2 exclusion ticket_count must be a safe positive integer or null")
    return json.dumps([*(item[field] for field in fields), count], ensure_ascii=False)


def _verify_exclusion_v2(row: dict[str, Any], upper_bound: int) -> None:
    try:
        item: object = json.loads(row["source_record_json"])
        if not isinstance(item, dict):
            raise ValueError("source is not an object")
        source = cast(dict[str, Any], item)
        _validate_v2_target_scope(source, upper_bound)
        if _exclusion_identity_v2(source) != row["archive_identity"]:
            raise ValueError("identity mismatch")
        if source.get("exclusion_reason") not in _EXCLUSION_REASONS:
            raise ValueError("unsupported exclusion reason")
        for field in (
            "strategy_id", "strategy_version", "lottery_type", "evaluation_window", "run_id",
            "exclusion_reason",
        ):
            if source.get(field) != row[field]:
                raise ValueError("record metadata mismatch")
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("invalid stored v2 ranking exclusion") from exc


def resolve_database_path(database: Path | None = None) -> Path:
    if database is None:
        configured = os.environ.get("LOTTOLAB_EXPERIMENT_RESULTS_DB")
        database = (
            Path(configured).expanduser()
            if configured
            else canonical_project_root()
            / ".task-data/_scratch/experiment-results/experiment_results.sqlite3"
        )
    selected = database.resolve()
    # Check the resolved path, so symlinks cannot redirect a store into data/.
    if "data" in selected.parts:
        raise ValueError("experiment database must not be inside data/")
    return selected


def validate_record(record: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = json.loads(json.dumps(record, allow_nan=False))
    missing = [
        field for field in FIELDS if field != "exact_expectation" and field not in normalized
    ]
    if missing:
        raise ValueError(f"missing required fields: {', '.join(missing)}")
    unknown = set(normalized) - set(FIELDS)
    if unknown:
        raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
    normalized.setdefault("exact_expectation", None)
    for field in (
        *KEYS,
        "success_definition",
        "source_commit",
        "params_sha256",
        "source_path",
        "recorded_at",
    ):
        if not isinstance(normalized[field], str) or not normalized[field].strip():
            raise ValueError(f"{field} must be a nonempty string")
    for field in (
        "success_periods",
        "evaluated_periods",
        "missing_periods",
        "ticket_count",
        "seed",
    ):
        if isinstance(normalized[field], bool) or not isinstance(normalized[field], int):
            raise ValueError(f"{field} must be an integer")
    if (
        normalized["evaluated_periods"] <= 0
        or normalized["success_periods"] < 0
        or normalized["success_periods"] > normalized["evaluated_periods"]
    ):
        raise ValueError("success_periods must be between 0 and positive evaluated_periods")
    if normalized["missing_periods"] < 0 or normalized["ticket_count"] <= 0:
        raise ValueError("missing_periods must be nonnegative and ticket_count positive")
    for field in ("baseline_rate", "exact_expectation"):
        value = normalized[field]
        if field == "exact_expectation" and value is None:
            continue
        if (
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not math.isfinite(value)
            or not 0 <= value <= 1
        ):
            raise ValueError(f"{field} must be a finite probability between 0 and 1")
    return normalized


class ExperimentResultsStore:
    def __init__(self, database: Path | None = None) -> None:
        self.database = resolve_database_path(database)

    def put(self, records: list[dict[str, Any]]) -> None:
        normalized = [validate_record(record) for record in records]
        if not normalized:
            raise ValueError("at least one record is required")
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.database) as connection:
            connection.execute(_SCHEMA)
            names = ", ".join(FIELDS)
            placeholders = ", ".join("?" for _ in FIELDS)
            updates = ", ".join(f"{field}=excluded.{field}" for field in FIELDS[4:])
            connection.executemany(
                f"INSERT INTO experiment_results ({names}) VALUES ({placeholders}) "
                f"ON CONFLICT ({', '.join(KEYS)}) DO UPDATE SET {updates}",
                [tuple(record[field] for field in FIELDS) for record in normalized],
            )

    def put_ranking_exclusions(
        self, records: list[dict[str, Any]], *, archive_version: int = 1
    ) -> None:
        """Persist excluded replay rows in the separate experiment store."""
        if type(archive_version) is not int or archive_version not in (1, 2):
            raise ValueError("unsupported ranking exclusion archive version")
        if not records:
            return
        normalized: list[dict[str, Any]] = []
        bounds: dict[str, int] = {}
        required = (
            "strategy_id",
            "strategy_version",
            "lottery_type",
            "evaluation_window",
            "run_id",
            "exclusion_reason",
        )
        for record in records:
            item = json.loads(json.dumps(record, allow_nan=False))
            if any(
                not isinstance(item.get(field), str) or not item[field].strip()
                for field in required
            ):
                raise ValueError("ranking exclusions require nonempty identity and reason fields")
            if item["exclusion_reason"] not in _EXCLUSION_REASONS:
                raise ValueError("unsupported ranking exclusion reason")
            if archive_version == 2:
                lottery = item["lottery_type"]
                if lottery not in bounds:
                    bounds[lottery] = selection_upper_bound(lottery)
                _validate_v2_target_scope(item, bounds[lottery])
            normalized.append(
                {
                    **{field: item[field] for field in required},
                    **(
                        {"archive_identity": _exclusion_identity_v2(item)}
                        if archive_version == 2 else {}
                    ),
                    "source_record_json": json.dumps(item, ensure_ascii=False, sort_keys=True),
                    "recorded_at": str(item.get("recorded_at") or ""),
                }
            )
        if not normalized:
            raise ValueError("at least one ranking exclusion is required")
        if archive_version == 2:
            identities = [item["archive_identity"] for item in normalized]
            if len(set(identities)) != len(identities):
                raise ValueError("duplicate v2 ranking exclusion identities in one request")
        else:
            legacy_keys = [
                tuple(item[field] for field in _EXCLUSION_LEGACY_KEY) for item in normalized
            ]
            if len(set(legacy_keys)) != len(legacy_keys):
                raise ValueError("duplicate legacy ranking keys; use archive_version=2")
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.database) as connection:
            if archive_version == 2:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(_EXCLUSION_V2_SCHEMA)
                connection.row_factory = sqlite3.Row
                for item in normalized:
                    existing = connection.execute(
                        "SELECT * FROM ranking_exclusions_v2 WHERE archive_identity=?",
                        (item["archive_identity"],),
                    ).fetchone()
                    if existing is not None:
                        _verify_exclusion_v2(dict(existing), bounds[item["lottery_type"]])
                connection.executemany(
                    "INSERT INTO ranking_exclusions_v2 "
                    "(archive_identity,strategy_id,strategy_version,lottery_type,evaluation_window,"
                    "run_id,exclusion_reason,source_record_json,recorded_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT (archive_identity) DO UPDATE SET "
                    "exclusion_reason=excluded.exclusion_reason, "
                    "source_record_json=excluded.source_record_json,recorded_at=excluded.recorded_at",
                    [
                        tuple(
                            item[field]
                            for field in (
                                "archive_identity", "strategy_id", "strategy_version",
                                "lottery_type", "evaluation_window", "run_id", "exclusion_reason",
                                "source_record_json",
                                "recorded_at",
                            )
                        )
                        for item in normalized
                    ],
                )
                return
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(_EXCLUSION_SCHEMA)
            for item in normalized:
                existing = connection.execute(
                    "SELECT source_record_json FROM ranking_exclusions WHERE "
                    "strategy_id=? AND strategy_version=? AND lottery_type=? "
                    "AND evaluation_window=? AND run_id=?",
                    tuple(item[field] for field in _EXCLUSION_LEGACY_KEY),
                ).fetchone()
                if existing is None:
                    continue
                try:
                    previous: object = json.loads(existing[0])
                    incoming: object = json.loads(item["source_record_json"])
                    if not isinstance(previous, dict) or not isinstance(incoming, dict):
                        raise ValueError("legacy record is not an object")
                    old_record = cast(dict[str, Any], previous)
                    new_record = cast(dict[str, Any], incoming)
                    if any(
                        (field in old_record) != (field in new_record)
                        or json.dumps(old_record.get(field), sort_keys=True, allow_nan=False)
                        != json.dumps(new_record.get(field), sort_keys=True, allow_nan=False)
                        for field in _EXCLUSION_EXTRA_IDENTITY
                    ):
                        raise ValueError("legacy key aliases distinct or incomplete identities")
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        "legacy ranking identity cannot be safely overwritten"
                    ) from exc
            connection.executemany(
                "INSERT INTO ranking_exclusions "
                "(strategy_id,strategy_version,lottery_type,evaluation_window,run_id,"
                "exclusion_reason,source_record_json,recorded_at) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT (strategy_id,strategy_version,lottery_type,evaluation_window,run_id) "
                "DO UPDATE SET exclusion_reason=excluded.exclusion_reason, "
                "source_record_json=excluded.source_record_json,recorded_at=excluded.recorded_at",
                [
                    tuple(
                        item[field]
                        for field in (
                            "strategy_id",
                            "strategy_version",
                            "lottery_type",
                            "evaluation_window",
                            "run_id",
                            "exclusion_reason",
                            "source_record_json",
                            "recorded_at",
                        )
                    )
                    for item in normalized
                ],
            )

    def list(
        self, lottery_type: str | None = None, window: str | None = None
    ) -> list[dict[str, Any]]:
        if not self.database.exists():
            return []
        filters: list[str] = []
        values: list[str] = []
        if lottery_type is not None:
            filters.append("lottery_type = ?")
            values.append(lottery_type)
        if window is not None:
            filters.append("evaluation_window = ?")
            values.append(window)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='experiment_results'"
            ).fetchone()
            if table is None:
                return []
            rows = connection.execute(
                f"SELECT * FROM experiment_results{where} "
                "ORDER BY strategy_id, strategy_version, lottery_type, evaluation_window",
                values,
            ).fetchall()
        return [dict(row) for row in rows]

    def list_ranking_exclusions(
        self, lottery_type: str | None = None, window: str | None = None
    ) -> list[dict[str, Any]]:
        if not self.database.exists():
            return []
        filters: list[str] = []
        values: list[str] = []
        if lottery_type is not None:
            filters.append("lottery_type = ?")
            values.append(lottery_type)
        if window is not None:
            filters.append("evaluation_window = ?")
            values.append(window)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('ranking_exclusions', 'ranking_exclusions_v2')"
                )
            }
            result: list[dict[str, Any]] = []
            bounds: dict[str, int] = {}
            for table, version in (("ranking_exclusions", 1), ("ranking_exclusions_v2", 2)):
                if table not in tables:
                    continue
                identity_column = "archive_identity" if version == 2 else "NULL AS archive_identity"
                rows = connection.execute(
                    f"SELECT strategy_id,strategy_version,lottery_type,evaluation_window,run_id,"
                    f"exclusion_reason,source_record_json,recorded_at,{identity_column} "
                    f"FROM {table}"
                    + where
                    + " ORDER BY strategy_id,strategy_version,lottery_type,"
                    "evaluation_window,run_id",
                    values,
                ).fetchall()
                for row in rows:
                    item = dict(row)
                    if version == 2:
                        lottery = str(item["lottery_type"])
                        if lottery not in bounds:
                            bounds[lottery] = selection_upper_bound(lottery)
                        _verify_exclusion_v2(item, bounds[lottery])
                    result.append({**item, "archive_version": version})
        return result
