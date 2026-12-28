"""Isolated SQLite storage for experimental results; never opens a data/ store."""

from __future__ import annotations

import json
import math
import os
import sqlite3
from pathlib import Path
from typing import Any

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
_EXCLUSION_REASONS = {
    "NO_MANIFEST",
    "CUTOFF_UNKNOWN",
    "SOURCE_UNKNOWN",
    "CONFIRMED_FUTURE_PARAMETERS",
}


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

    def put_ranking_exclusions(self, records: list[dict[str, Any]]) -> None:
        """Persist excluded replay rows in the separate experiment store."""
        if not records:
            return
        normalized: list[dict[str, Any]] = []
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
            normalized.append(
                {
                    **{field: item[field] for field in required},
                    "source_record_json": json.dumps(item, ensure_ascii=False, sort_keys=True),
                    "recorded_at": str(item.get("recorded_at") or ""),
                }
            )
        if not normalized:
            raise ValueError("at least one ranking exclusion is required")
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.database) as connection:
            connection.execute(_EXCLUSION_SCHEMA)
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
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ranking_exclusions'"
            ).fetchone()
            if table is None:
                return []
            rows = connection.execute(
                "SELECT strategy_id,strategy_version,lottery_type,evaluation_window,run_id,"
                "exclusion_reason,source_record_json,recorded_at FROM ranking_exclusions"
                + where
                + " ORDER BY strategy_id,strategy_version,lottery_type,evaluation_window,run_id",
                values,
            ).fetchall()
        return [dict(row) for row in rows]
