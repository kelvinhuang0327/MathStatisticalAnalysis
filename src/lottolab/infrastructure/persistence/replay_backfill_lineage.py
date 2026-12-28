"""Explicit, auditable cell and cohort execution lineage for replay Store candidates.

Both lineage layers are optional additive extensions to replay Store schema v2.
Cell lineage maps exact target-level evidence; only execution lineage can select
one effective execution version for a whole strategy-version cohort. Installing
either extension is explicit; opening or preparing a Store never migrates it.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Literal, cast

from lottolab.domain.historical_replay import parse_source_history_provenance_status
from lottolab.infrastructure.persistence.replay_backfill_store import (
    BASE_TABLES,
    TABLES_WITH_EXECUTION_LINEAGE,
    TABLES_WITH_LINEAGE,
    SQLiteBackfillStore,
    identity,
)

SelectorKey = tuple[str, str, str, str]
ExecutionCohortKey = tuple[str, str, str]
DecisionType = Literal["ACTIVATE", "SUPERSEDE"]
RawExecutionDecisionRow = tuple[object, ...]
ExecutionDecisionRow = tuple[DecisionType, str, str | None, str, str, str, str]

LINEAGE_SCHEMA_DDL = (
    """CREATE TABLE replay_backfill_lineage_schema (
        version INTEGER PRIMARY KEY CHECK(version = 1),
        checksum TEXT NOT NULL
    )""",
    """CREATE TABLE replay_backfill_cell_lineage (
        decision_id TEXT PRIMARY KEY CHECK(length(trim(decision_id)) > 0),
        decision_type TEXT NOT NULL CHECK(decision_type IN ('ACTIVATE','SUPERSEDE')),
        cell_identity TEXT NOT NULL
            REFERENCES replay_backfill_cells(cell_identity) ON DELETE RESTRICT,
        replacement_cell_identity TEXT
            REFERENCES replay_backfill_cells(cell_identity) ON DELETE RESTRICT,
        decision_actor TEXT NOT NULL CHECK(length(trim(decision_actor)) > 0),
        decision_basis TEXT NOT NULL CHECK(length(trim(decision_basis)) > 0),
        source_locator TEXT NOT NULL CHECK(length(trim(source_locator)) > 0),
        source_sha256 TEXT NOT NULL CHECK(
            length(source_sha256) = 64 AND source_sha256 NOT GLOB '*[^0-9a-f]*'
        ),
        source_timestamp TEXT,
        recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        CHECK(
            (decision_type = 'ACTIVATE' AND replacement_cell_identity IS NULL) OR
            (decision_type = 'SUPERSEDE' AND replacement_cell_identity IS NOT NULL
                AND replacement_cell_identity <> cell_identity)
        )
    )""",
    """CREATE UNIQUE INDEX replay_backfill_lineage_one_activation
        ON replay_backfill_cell_lineage(cell_identity)
        WHERE decision_type = 'ACTIVATE'""",
    """CREATE UNIQUE INDEX replay_backfill_lineage_one_successor
        ON replay_backfill_cell_lineage(cell_identity)
        WHERE decision_type = 'SUPERSEDE'""",
    """CREATE UNIQUE INDEX replay_backfill_lineage_one_predecessor
        ON replay_backfill_cell_lineage(replacement_cell_identity)
        WHERE decision_type = 'SUPERSEDE'""",
    """CREATE INDEX replay_backfill_lineage_by_replacement
        ON replay_backfill_cell_lineage(replacement_cell_identity)""",
    """CREATE TRIGGER replay_backfill_lineage_same_selector_before_insert
        BEFORE INSERT ON replay_backfill_cell_lineage
        WHEN NEW.decision_type = 'SUPERSEDE'
        BEGIN
            SELECT CASE WHEN NOT EXISTS (
                SELECT 1
                FROM replay_backfill_cells AS prior
                JOIN replay_backfill_cells AS replacement
                  ON replacement.cell_identity = NEW.replacement_cell_identity
                WHERE prior.cell_identity = NEW.cell_identity
                  AND prior.lottery_type = replacement.lottery_type
                  AND prior.strategy_id = replacement.strategy_id
                  AND prior.strategy_version = replacement.strategy_version
                  AND prior.target_draw_id = replacement.target_draw_id
            ) THEN RAISE(ABORT, 'supersession endpoints must share selector key') END;
        END""",
    """CREATE TRIGGER replay_backfill_lineage_activation_root_before_insert
        BEFORE INSERT ON replay_backfill_cell_lineage
        WHEN NEW.decision_type = 'ACTIVATE'
        BEGIN
            SELECT CASE WHEN EXISTS (
                SELECT 1 FROM replay_backfill_cell_lineage
                WHERE decision_type = 'SUPERSEDE'
                  AND replacement_cell_identity = NEW.cell_identity
            ) THEN RAISE(ABORT, 'a superseded cell cannot be an activation root') END;
        END""",
    """CREATE TRIGGER replay_backfill_lineage_no_activated_replacement_before_insert
        BEFORE INSERT ON replay_backfill_cell_lineage
        WHEN NEW.decision_type = 'SUPERSEDE'
        BEGIN
            SELECT CASE WHEN EXISTS (
                SELECT 1 FROM replay_backfill_cell_lineage
                WHERE decision_type = 'ACTIVATE'
                  AND cell_identity = NEW.replacement_cell_identity
            ) THEN RAISE(ABORT, 'an activated root cannot replace another root') END;
        END""",
    """CREATE TRIGGER replay_backfill_lineage_immutable_update
        BEFORE UPDATE ON replay_backfill_cell_lineage
        BEGIN
            SELECT RAISE(ABORT, 'lineage decisions are immutable');
        END""",
    """CREATE TRIGGER replay_backfill_lineage_immutable_delete
        BEFORE DELETE ON replay_backfill_cell_lineage
        BEGIN
            SELECT RAISE(ABORT, 'lineage decisions are immutable');
        END""",
)
LINEAGE_SCHEMA_SQL = ";\n".join(LINEAGE_SCHEMA_DDL) + ";"
LINEAGE_SCHEMA_VERSION = 1
LINEAGE_SCHEMA_CHECKSUM = identity(LINEAGE_SCHEMA_SQL)
_LINEAGE_OBJECT_NAMES = {
    "replay_backfill_lineage_schema",
    "replay_backfill_cell_lineage",
    "replay_backfill_lineage_one_activation",
    "replay_backfill_lineage_one_successor",
    "replay_backfill_lineage_one_predecessor",
    "replay_backfill_lineage_by_replacement",
    "replay_backfill_lineage_same_selector_before_insert",
    "replay_backfill_lineage_activation_root_before_insert",
    "replay_backfill_lineage_no_activated_replacement_before_insert",
    "replay_backfill_lineage_immutable_update",
    "replay_backfill_lineage_immutable_delete",
}

EXECUTION_LINEAGE_SCHEMA_DDL = (
    """CREATE TABLE replay_backfill_execution_lineage_schema (
        version INTEGER PRIMARY KEY CHECK(version = 1),
        checksum TEXT NOT NULL
    )""",
    """CREATE TABLE replay_backfill_execution_lineage (
        decision_id TEXT PRIMARY KEY CHECK(length(trim(decision_id)) > 0),
        decision_type TEXT NOT NULL CHECK(decision_type IN ('ACTIVATE','SUPERSEDE')),
        lottery_type TEXT NOT NULL CHECK(length(trim(lottery_type)) > 0),
        strategy_id TEXT NOT NULL CHECK(length(trim(strategy_id)) > 0),
        strategy_version TEXT NOT NULL CHECK(length(trim(strategy_version)) > 0),
        execution_version TEXT NOT NULL CHECK(length(trim(execution_version)) > 0),
        replacement_execution_version TEXT,
        decision_actor TEXT NOT NULL CHECK(length(trim(decision_actor)) > 0),
        decision_basis TEXT NOT NULL CHECK(length(trim(decision_basis)) > 0),
        source_locator TEXT NOT NULL CHECK(length(trim(source_locator)) > 0),
        source_sha256 TEXT NOT NULL CHECK(
            length(source_sha256) = 64 AND source_sha256 NOT GLOB '*[^0-9a-f]*'
        ),
        source_timestamp TEXT,
        recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        CHECK(
            (decision_type = 'ACTIVATE' AND replacement_execution_version IS NULL) OR
            (decision_type = 'SUPERSEDE'
                AND replacement_execution_version IS NOT NULL
                AND replacement_execution_version <> execution_version)
        )
    )""",
    """CREATE UNIQUE INDEX replay_backfill_execution_lineage_one_activation
        ON replay_backfill_execution_lineage(lottery_type,strategy_id,strategy_version)
        WHERE decision_type = 'ACTIVATE'""",
    """CREATE UNIQUE INDEX replay_backfill_execution_lineage_one_successor
        ON replay_backfill_execution_lineage(
            lottery_type,strategy_id,strategy_version,execution_version
        ) WHERE decision_type = 'SUPERSEDE'""",
    """CREATE UNIQUE INDEX replay_backfill_execution_lineage_one_predecessor
        ON replay_backfill_execution_lineage(
            lottery_type,strategy_id,strategy_version,replacement_execution_version
        ) WHERE decision_type = 'SUPERSEDE'""",
    """CREATE INDEX replay_backfill_execution_lineage_by_replacement
        ON replay_backfill_execution_lineage(
            lottery_type,strategy_id,strategy_version,replacement_execution_version
        )""",
    """CREATE TRIGGER replay_backfill_execution_lineage_activation_root_before_insert
        BEFORE INSERT ON replay_backfill_execution_lineage
        WHEN NEW.decision_type = 'ACTIVATE'
        BEGIN
            SELECT CASE WHEN EXISTS (
                SELECT 1 FROM replay_backfill_execution_lineage
                WHERE lottery_type = NEW.lottery_type
                  AND strategy_id = NEW.strategy_id
                  AND strategy_version = NEW.strategy_version
                  AND decision_type = 'SUPERSEDE'
                  AND replacement_execution_version = NEW.execution_version
            ) THEN RAISE(ABORT, 'a superseded execution cannot be an activation root') END;
        END""",
    """CREATE TRIGGER replay_backfill_execution_lineage_no_activated_replacement_before_insert
        BEFORE INSERT ON replay_backfill_execution_lineage
        WHEN NEW.decision_type = 'SUPERSEDE'
        BEGIN
            SELECT CASE WHEN EXISTS (
                SELECT 1 FROM replay_backfill_execution_lineage
                WHERE lottery_type = NEW.lottery_type
                  AND strategy_id = NEW.strategy_id
                  AND strategy_version = NEW.strategy_version
                  AND decision_type = 'ACTIVATE'
                  AND execution_version = NEW.replacement_execution_version
            ) THEN RAISE(ABORT, 'an activation root cannot replace another execution') END;
        END""",
    """CREATE TRIGGER replay_backfill_execution_lineage_immutable_update
        BEFORE UPDATE ON replay_backfill_execution_lineage
        BEGIN
            SELECT RAISE(ABORT, 'execution lineage decisions are immutable');
        END""",
    """CREATE TRIGGER replay_backfill_execution_lineage_immutable_delete
        BEFORE DELETE ON replay_backfill_execution_lineage
        BEGIN
            SELECT RAISE(ABORT, 'execution lineage decisions are immutable');
        END""",
)
EXECUTION_LINEAGE_SCHEMA_SQL = ";\n".join(EXECUTION_LINEAGE_SCHEMA_DDL) + ";"
EXECUTION_LINEAGE_SCHEMA_VERSION = 1
# A retirement edge removes an earlier execution from a cohort without making it part of
# the effective chain. The schema has only ACTIVATE and SUPERSEDE and forbids superseding
# into an activation root, so a retirement is a SUPERSEDE edge whose replacement is this
# reserved, non-execution value followed by the retired execution version itself.
RETIRED_EXECUTION_PREFIX = "retired-before-terminal:"
EXECUTION_LINEAGE_SCHEMA_CHECKSUM = identity(EXECUTION_LINEAGE_SCHEMA_SQL)
_EXECUTION_LINEAGE_OBJECT_NAMES = {
    "replay_backfill_execution_lineage_schema",
    "replay_backfill_execution_lineage",
    "replay_backfill_execution_lineage_one_activation",
    "replay_backfill_execution_lineage_one_successor",
    "replay_backfill_execution_lineage_one_predecessor",
    "replay_backfill_execution_lineage_by_replacement",
    "replay_backfill_execution_lineage_activation_root_before_insert",
    "replay_backfill_execution_lineage_no_activated_replacement_before_insert",
    "replay_backfill_execution_lineage_immutable_update",
    "replay_backfill_execution_lineage_immutable_delete",
}


@dataclass(frozen=True)
class CellLineageDecision:
    """An immutable source-backed activation or exact-cell replacement decision."""

    decision_id: str
    decision_type: DecisionType
    cell_identity: str
    replacement_cell_identity: str | None
    decision_actor: str
    decision_basis: str
    source_locator: str
    source_sha256: str | None = None
    source_timestamp: str | None = None


@dataclass(frozen=True)
class CellLineageResolution:
    """Fail-closed effective-cell result for one Owner-approved selector key."""

    selector_key: SelectorKey
    candidate_cell_identities: tuple[str, ...]
    lineage_cell_identities: tuple[str, ...]
    lineage_status: Literal["ACTIVE", "AMBIGUOUS"]
    terminal_cell_identity: str | None
    execution_status: str | None
    provenance_status: str | None
    eligibility_status: Literal[
        "ELIGIBLE_VERIFIED_COMPLETE",
        "PROVENANCE_UNRESOLVED",
        "TERMINAL_NOT_COMPLETE",
        "AMBIGUOUS",
    ]
    eligible_for_ranking: bool
    reason: str


@dataclass(frozen=True)
class ExecutionLineageDecision:
    """One source-backed ACTIVATE root or SUPERSEDE edge for a cohort."""

    decision_id: str
    decision_type: DecisionType
    lottery_type: str
    strategy_id: str
    strategy_version: str
    execution_version: str
    replacement_execution_version: str | None
    decision_actor: str
    decision_basis: str
    source_locator: str
    source_sha256: str | None = None
    source_timestamp: str | None = None


@dataclass(frozen=True)
class ExecutionLineageResolution:
    """Cohort selection only; this says nothing about Runs, datasets, or completeness."""

    cohort_key: ExecutionCohortKey
    observed_execution_versions: tuple[str, ...]
    lineage_execution_versions: tuple[str, ...]
    lineage_status: Literal["RESOLVED", "AMBIGUOUS"]
    effective_execution_version: str | None
    reason: str


def retired_execution_marker(execution_version: str) -> str:
    """The reserved replacement value of the retirement edge for one execution version."""
    return RETIRED_EXECUTION_PREFIX + execution_version


def verify_cell_lineage_schema(connection: sqlite3.Connection) -> None:
    """Verify per-cell evidence lineage, including when cohort lineage is also installed."""
    SQLiteBackfillStore.verify_schema(connection)
    tables = {
        cast(str, row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if tables not in (set(TABLES_WITH_LINEAGE), set(TABLES_WITH_EXECUTION_LINEAGE)):
        raise ValueError("cell lineage schema is not fully installed")
    marker = connection.execute(
        "SELECT version,checksum FROM replay_backfill_lineage_schema"
    ).fetchall()
    if marker != [(LINEAGE_SCHEMA_VERSION, LINEAGE_SCHEMA_CHECKSUM)]:
        raise ValueError("unsupported cell lineage schema")
    objects = {
        cast(str, row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index','trigger') "
            "AND name NOT LIKE 'sqlite_%'"
        )
    }
    if not objects >= _LINEAGE_OBJECT_NAMES:
        raise ValueError("cell lineage schema objects are incomplete")


def verify_execution_lineage_schema(connection: sqlite3.Connection) -> None:
    """Require the cell and cohort execution lineage extensions with matching markers."""
    verify_cell_lineage_schema(connection)
    tables = {
        cast(str, row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if tables != set(TABLES_WITH_EXECUTION_LINEAGE):
        raise ValueError("cohort execution lineage schema is not fully installed")
    marker = connection.execute(
        "SELECT version,checksum FROM replay_backfill_execution_lineage_schema"
    ).fetchall()
    if marker != [(EXECUTION_LINEAGE_SCHEMA_VERSION, EXECUTION_LINEAGE_SCHEMA_CHECKSUM)]:
        raise ValueError("unsupported cohort execution lineage schema")
    objects = {
        cast(str, row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index','trigger') "
            "AND name NOT LIKE 'sqlite_%'"
        )
    }
    if not objects >= _EXECUTION_LINEAGE_OBJECT_NAMES:
        raise ValueError("cohort execution lineage schema objects are incomplete")


def install_cell_lineage_schema(connection: sqlite3.Connection) -> bool:
    """Install the additive extension in the caller's write transaction.

    Returns True when installed, False when an identical complete extension already exists.
    This never runs implicitly from ``SQLiteBackfillStore.prepare``.
    """
    if not connection.in_transaction:
        raise ValueError("cell lineage migration requires an active write transaction")
    if connection.execute("PRAGMA foreign_keys").fetchone() != (1,):
        raise ValueError("cell lineage migration requires foreign keys enabled")
    SQLiteBackfillStore.verify_schema(connection)
    tables = {
        cast(str, row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if tables == set(TABLES_WITH_EXECUTION_LINEAGE):
        verify_execution_lineage_schema(connection)
        return False
    if tables == set(TABLES_WITH_LINEAGE):
        verify_cell_lineage_schema(connection)
        return False
    if tables != set(BASE_TABLES):
        raise ValueError("cell lineage migration requires a complete Store v2 database")

    existing_extension_objects = {
        cast(str, row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index','trigger') "
            "AND (name LIKE 'replay_backfill_lineage_%' "
            "OR name='replay_backfill_cell_lineage' "
            "OR name LIKE 'replay_backfill_execution_lineage_%' "
            "OR name='replay_backfill_execution_lineage')"
        )
    }
    if existing_extension_objects:
        raise ValueError("partial cell lineage schema already exists")

    connection.execute("SAVEPOINT install_cell_lineage_schema")
    try:
        for statement in LINEAGE_SCHEMA_DDL:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO replay_backfill_lineage_schema(version,checksum) VALUES(?,?)",
            (LINEAGE_SCHEMA_VERSION, LINEAGE_SCHEMA_CHECKSUM),
        )
        verify_cell_lineage_schema(connection)
        connection.execute("RELEASE SAVEPOINT install_cell_lineage_schema")
    except Exception:
        connection.execute("ROLLBACK TO SAVEPOINT install_cell_lineage_schema")
        connection.execute("RELEASE SAVEPOINT install_cell_lineage_schema")
        raise
    return True


def record_execution_lineage_decision(
    connection: sqlite3.Connection, decision: ExecutionLineageDecision
) -> None:
    """Record a cohort-wide execution decision, independent of cell/Run/dataset identity."""
    if not connection.in_transaction:
        raise ValueError("execution lineage decisions require an active write transaction")
    verify_execution_lineage_schema(connection)
    _validate_execution_decision_fields(decision)
    cohort_key = (
        decision.lottery_type,
        decision.strategy_id,
        decision.strategy_version,
    )
    if decision.decision_type == "SUPERSEDE":
        _reject_execution_lineage_cycle(connection, cohort_key, decision)

    connection.execute("SAVEPOINT record_execution_lineage_decision")
    try:
        connection.execute(
            "INSERT INTO replay_backfill_execution_lineage("
            "decision_id,decision_type,lottery_type,strategy_id,strategy_version,"
            "execution_version,replacement_execution_version,decision_actor,decision_basis,"
            "source_locator,source_sha256,source_timestamp) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                decision.decision_id,
                decision.decision_type,
                decision.lottery_type,
                decision.strategy_id,
                decision.strategy_version,
                decision.execution_version,
                decision.replacement_execution_version,
                decision.decision_actor,
                decision.decision_basis,
                decision.source_locator,
                decision.source_sha256,
                decision.source_timestamp,
            ),
        )
        connection.execute("RELEASE SAVEPOINT record_execution_lineage_decision")
    except sqlite3.IntegrityError as exc:
        connection.execute("ROLLBACK TO SAVEPOINT record_execution_lineage_decision")
        connection.execute("RELEASE SAVEPOINT record_execution_lineage_decision")
        raise ValueError(f"invalid or duplicate execution lineage decision: {exc}") from exc
    except Exception:
        connection.execute("ROLLBACK TO SAVEPOINT record_execution_lineage_decision")
        connection.execute("RELEASE SAVEPOINT record_execution_lineage_decision")
        raise


def resolve_execution_lineage_groups(
    connection: sqlite3.Connection,
) -> tuple[ExecutionLineageResolution, ...]:
    """Resolve one execution version per cohort across draws, without Run/dataset joins.

    This is only a cohort identity selector. It does not define a Run target universe,
    denominator, completeness, provenance, score, or ranking result.
    """
    return _resolve_execution_lineage_groups(connection)


def resolve_execution_lineage_groups_for_strategies(
    connection: sqlite3.Connection,
    lottery_type: str,
    strategy_ids: frozenset[str],
) -> tuple[ExecutionLineageResolution, ...]:
    """Resolve only the requested strategy identities for lightweight status reads."""
    if not strategy_ids:
        return ()
    return _resolve_execution_lineage_groups(connection, lottery_type, strategy_ids)


_EXECUTION_COHORT_COLUMNS = (
    "lottery_type",
    "strategy_id",
    "strategy_version",
    "execution_version",
)


def _find_execution_cohort_index(connection: sqlite3.Connection) -> str | None:
    """Return an index on replay_backfill_cells whose leading columns are the cohort key."""
    for index_row in connection.execute("PRAGMA index_list(replay_backfill_cells)"):
        index_name = cast(str, index_row[1])
        quoted = index_name.replace('"', '""')
        columns = tuple(
            cast(str, col_row[2])
            for col_row in connection.execute(f'PRAGMA index_info("{quoted}")')
        )
        if columns[:4] == _EXECUTION_COHORT_COLUMNS:
            return index_name
    return None


def _distinct_cohort_column_values(
    connection: sqlite3.Connection,
    quoted_index: str,
    prefix: tuple[str, ...],
) -> list[str]:
    """Enumerate distinct values for the next cohort column via equality-prefix seeks."""
    column = _EXECUTION_COHORT_COLUMNS[len(prefix)]
    prefix_clause = " AND ".join(
        f"{name}=?" for name in _EXECUTION_COHORT_COLUMNS[: len(prefix)]
    )
    found: list[str] = []
    if prefix_clause:
        first_sql = (
            f'SELECT {column} FROM replay_backfill_cells INDEXED BY "{quoted_index}" '
            f"WHERE {prefix_clause} ORDER BY {column} LIMIT 1"
        )
        next_sql = (
            f'SELECT {column} FROM replay_backfill_cells INDEXED BY "{quoted_index}" '
            f"WHERE {prefix_clause} AND {column}>? ORDER BY {column} LIMIT 1"
        )
    else:
        first_sql = (
            f'SELECT {column} FROM replay_backfill_cells INDEXED BY "{quoted_index}" '
            f"ORDER BY {column} LIMIT 1"
        )
        next_sql = (
            f'SELECT {column} FROM replay_backfill_cells INDEXED BY "{quoted_index}" '
            f"WHERE {column}>? ORDER BY {column} LIMIT 1"
        )
    row = connection.execute(first_sql, prefix).fetchone()
    while row is not None:
        last = cast(str, row[0])
        found.append(last)
        row = connection.execute(next_sql, (*prefix, last)).fetchone()
    return found


def _observed_execution_versions_by_seek(
    connection: sqlite3.Connection,
    index_name: str,
    lottery_type: str | None,
    strategy_ids: frozenset[str] | None,
) -> dict[ExecutionCohortKey, set[str]]:
    quoted_index = index_name.replace('"', '""')
    observed: dict[ExecutionCohortKey, set[str]] = {}
    lotteries = (
        [lottery_type]
        if lottery_type is not None
        else _distinct_cohort_column_values(connection, quoted_index, ())
    )
    for lottery in lotteries:
        strategies = (
            sorted(strategy_ids)
            if strategy_ids is not None
            else _distinct_cohort_column_values(connection, quoted_index, (lottery,))
        )
        for sid in strategies:
            versions = _distinct_cohort_column_values(connection, quoted_index, (lottery, sid))
            for sv in versions:
                executions = _distinct_cohort_column_values(
                    connection, quoted_index, (lottery, sid, sv)
                )
                if executions:
                    observed[(lottery, sid, sv)] = set(executions)
    return observed


def _resolve_execution_lineage_groups(
    connection: sqlite3.Connection,
    lottery_type: str | None = None,
    strategy_ids: frozenset[str] | None = None,
) -> tuple[ExecutionLineageResolution, ...]:
    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute("BEGIN")
    try:
        verify_execution_lineage_schema(connection)
        filters: list[str] = []
        parameters: list[str] = []
        if lottery_type is not None:
            filters.append("lottery_type=?")
            parameters.append(lottery_type)
        if strategy_ids is not None:
            filters.append(f"strategy_id IN ({','.join('?' for _ in strategy_ids)})")
            parameters.extend(sorted(strategy_ids))
        filter_sql = f" WHERE {' AND '.join(filters)}" if filters else ""

        cohort_index = _find_execution_cohort_index(connection)
        observed: dict[ExecutionCohortKey, set[str]]
        if cohort_index is not None:
            observed = _observed_execution_versions_by_seek(
                connection, cohort_index, lottery_type, strategy_ids
            )
        else:
            observed = {}
            for row in connection.execute(
                "SELECT lottery_type,strategy_id,strategy_version,execution_version "
                f"FROM replay_backfill_cells{filter_sql}",
                parameters,
            ):
                key = cast(ExecutionCohortKey, tuple(cast(str, value) for value in row[:3]))
                observed.setdefault(key, set()).add(cast(str, row[3]))

        decisions: dict[ExecutionCohortKey, list[RawExecutionDecisionRow]] = {}
        for row in connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version,"
            "decision_actor,decision_basis,source_locator,source_sha256,"
            "lottery_type,strategy_id,strategy_version "
            f"FROM replay_backfill_execution_lineage{filter_sql}",
            parameters,
        ):
            key = cast(ExecutionCohortKey, tuple(cast(str, value) for value in row[7:10]))
            raw_decision: RawExecutionDecisionRow = tuple(row[:7])
            decisions.setdefault(key, []).append(raw_decision)

        resolved = tuple(
            _resolve_execution_group(key, versions, decisions.get(key, []))
            for key, versions in sorted(observed.items())
        )
        if owns_transaction:
            connection.execute("COMMIT")
        return resolved
    except Exception:
        if owns_transaction and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _resolve_execution_group(
    key: ExecutionCohortKey,
    observed_versions: set[str],
    decisions: list[RawExecutionDecisionRow],
) -> ExecutionLineageResolution:
    observed = tuple(sorted(observed_versions))
    if not decisions:
        return _ambiguous_execution(key, observed, "NO_EXPLICIT_LINEAGE")

    validated_decisions: list[ExecutionDecisionRow] = []
    for decision in decisions:
        if len(decision) != 7:
            return _ambiguous_execution(key, observed, "INVALID_LINEAGE_EVIDENCE")
        kind, version, replacement, actor, basis, locator, source_sha256 = decision
        if (
            not isinstance(kind, str)
            or kind not in ("ACTIVATE", "SUPERSEDE")
            or not isinstance(version, str)
            or not version.strip()
            or not isinstance(actor, str)
            or not actor.strip()
            or not isinstance(basis, str)
            or not basis.strip()
            or not isinstance(locator, str)
            or not locator.strip()
            or not isinstance(source_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", source_sha256) is None
            or (kind == "ACTIVATE" and replacement is not None)
            or (
                kind == "SUPERSEDE"
                and (
                    not isinstance(replacement, str)
                    or not replacement.strip()
                    or replacement == version
                )
            )
        ):
            return _ambiguous_execution(key, observed, "INVALID_LINEAGE_EVIDENCE")
        validated_decisions.append(
            (
                kind,
                version,
                cast(str | None, replacement),
                actor,
                basis,
                locator,
                source_sha256,
            )
        )

    # Retirement edges (see RETIRED_EXECUTION_PREFIX) only cover observed executions; they
    # never join the chain. Without any of them the chain rows are all decisions, unchanged.
    retired: set[str] = set()
    chain_decisions: list[ExecutionDecisionRow] = []
    for decision in validated_decisions:
        kind, version, replacement = decision[:3]
        if (
            kind == "SUPERSEDE"
            and replacement is not None
            and replacement.startswith(RETIRED_EXECUTION_PREFIX)
        ):
            if replacement != retired_execution_marker(version) or version in retired:
                return _ambiguous_execution(key, observed, "INVALID_RETIREMENT_EDGE")
            retired.add(version)
            continue
        chain_decisions.append(decision)

    activations = [
        version for kind, version, *_ in chain_decisions if kind == "ACTIVATE"
    ]
    if len(activations) != 1:
        reason = "NO_ACTIVATION_ROOT" if not activations else "MULTIPLE_ACTIVATION_ROOTS"
        return _ambiguous_execution(key, observed, reason)
    root = activations[0]

    outgoing: dict[str, str] = {}
    incoming: dict[str, str] = {}
    nodes = {root}
    for kind, prior, replacement, *_ in chain_decisions:
        if kind != "SUPERSEDE":
            continue
        if replacement is None or prior == replacement:
            return _ambiguous_execution(key, observed, "INVALID_SUPERSESSION_EDGE")
        if prior in outgoing or replacement in incoming:
            return _ambiguous_execution(key, observed, "BRANCHED_OR_MERGED_LINEAGE")
        outgoing[prior] = replacement
        incoming[replacement] = prior
        nodes.update((prior, replacement))

    if root in incoming:
        return _ambiguous_execution(key, observed, "ACTIVATION_ROOT_HAS_PREDECESSOR")

    for start in nodes:
        visited: set[str] = set()
        cursor = start
        while cursor in outgoing:
            if cursor in visited:
                return _ambiguous_execution(key, observed, "LINEAGE_CYCLE")
            visited.add(cursor)
            cursor = outgoing[cursor]
        if cursor in visited:
            return _ambiguous_execution(key, observed, "LINEAGE_CYCLE")

    chain: list[str] = []
    cursor = root
    while True:
        if cursor in chain:
            return _ambiguous_execution(key, observed, "LINEAGE_CYCLE")
        chain.append(cursor)
        successor = outgoing.get(cursor)
        if successor is None:
            break
        cursor = successor
    if set(chain) != nodes:
        return _ambiguous_execution(key, observed, "DISCONNECTED_LINEAGE_COMPONENT")
    if retired & set(chain):
        return _ambiguous_execution(key, observed, "RETIRED_EXECUTION_IN_CHAIN")
    if not observed_versions.issubset(set(chain) | retired):
        return _ambiguous_execution(key, observed, "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN")

    return ExecutionLineageResolution(
        cohort_key=key,
        observed_execution_versions=observed,
        lineage_execution_versions=tuple(chain),
        lineage_status="RESOLVED",
        effective_execution_version=chain[-1],
        reason=(
            "EXPLICIT_CHAIN_AND_RETIRED_EXECUTIONS_COVER_OBSERVED_EXECUTIONS"
            if retired
            else "EXPLICIT_SINGLE_ROOT_UNBRANCHED_CHAIN_COVERS_OBSERVED_EXECUTIONS"
        ),
    )


def _ambiguous_execution(
    key: ExecutionCohortKey, observed_versions: tuple[str, ...], reason: str
) -> ExecutionLineageResolution:
    return ExecutionLineageResolution(
        cohort_key=key,
        observed_execution_versions=observed_versions,
        lineage_execution_versions=(),
        lineage_status="AMBIGUOUS",
        effective_execution_version=None,
        reason=reason,
    )


def install_execution_lineage_schema(connection: sqlite3.Connection) -> bool:
    """Install cohort lineage explicitly after cell lineage in the caller's transaction."""
    if not connection.in_transaction:
        raise ValueError("execution lineage migration requires an active write transaction")
    if connection.execute("PRAGMA foreign_keys").fetchone() != (1,):
        raise ValueError("execution lineage migration requires foreign keys enabled")
    verify_cell_lineage_schema(connection)
    tables = {
        cast(str, row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if tables == set(TABLES_WITH_EXECUTION_LINEAGE):
        verify_execution_lineage_schema(connection)
        return False
    if tables != set(TABLES_WITH_LINEAGE):
        raise ValueError("execution lineage migration requires the complete cell lineage schema")

    existing_execution_objects = {
        cast(str, row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','index','trigger') "
            "AND (name LIKE 'replay_backfill_execution_lineage_%' "
            "OR name='replay_backfill_execution_lineage')"
        )
    }
    if existing_execution_objects:
        raise ValueError("partial cohort execution lineage schema already exists")

    connection.execute("SAVEPOINT install_execution_lineage_schema")
    try:
        for statement in EXECUTION_LINEAGE_SCHEMA_DDL:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO replay_backfill_execution_lineage_schema(version,checksum) "
            "VALUES(?,?)",
            (EXECUTION_LINEAGE_SCHEMA_VERSION, EXECUTION_LINEAGE_SCHEMA_CHECKSUM),
        )
        verify_execution_lineage_schema(connection)
        connection.execute("RELEASE SAVEPOINT install_execution_lineage_schema")
    except Exception:
        connection.execute("ROLLBACK TO SAVEPOINT install_execution_lineage_schema")
        connection.execute("RELEASE SAVEPOINT install_execution_lineage_schema")
        raise
    return True


def record_cell_lineage_decision(
    connection: sqlite3.Connection, decision: CellLineageDecision
) -> None:
    """Record target-level evidence mapping, not cohort execution selection."""
    if not connection.in_transaction:
        raise ValueError("lineage decisions require an active write transaction")
    verify_cell_lineage_schema(connection)
    _validate_decision_fields(decision)
    selector_key = _selector_key_for_cell(connection, decision.cell_identity)
    if selector_key is None:
        raise ValueError("lineage decision endpoint does not exist")
    if decision.decision_type == "SUPERSEDE":
        replacement_key = _selector_key_for_cell(
            connection, cast(str, decision.replacement_cell_identity)
        )
        if replacement_key is None:
            raise ValueError("lineage replacement endpoint does not exist")
        if replacement_key != selector_key:
            raise ValueError("supersession endpoints must share the exact selector key")
        _reject_cycle(connection, selector_key, decision)

    connection.execute("SAVEPOINT record_cell_lineage_decision")
    try:
        connection.execute(
            "INSERT INTO replay_backfill_cell_lineage("
            "decision_id,decision_type,cell_identity,replacement_cell_identity,"
            "decision_actor,decision_basis,source_locator,source_sha256,source_timestamp) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                decision.decision_id,
                decision.decision_type,
                decision.cell_identity,
                decision.replacement_cell_identity,
                decision.decision_actor,
                decision.decision_basis,
                decision.source_locator,
                decision.source_sha256,
                decision.source_timestamp,
            ),
        )
        if _explicit_lineage_component_count(connection, selector_key) > 1:
            raise ValueError("multiple incompatible lineage roots exist for selector key")
        connection.execute("RELEASE SAVEPOINT record_cell_lineage_decision")
    except sqlite3.IntegrityError as exc:
        connection.execute("ROLLBACK TO SAVEPOINT record_cell_lineage_decision")
        connection.execute("RELEASE SAVEPOINT record_cell_lineage_decision")
        raise ValueError(f"invalid or duplicate lineage decision: {exc}") from exc
    except Exception:
        connection.execute("ROLLBACK TO SAVEPOINT record_cell_lineage_decision")
        connection.execute("RELEASE SAVEPOINT record_cell_lineage_decision")
        raise


def resolve_cell_lineage_groups(
    connection: sqlite3.Connection,
) -> tuple[CellLineageResolution, ...]:
    """Resolve per-cell evidence by exact draw key; this cannot select a cohort version.

    It intentionally does not multiply through Run links. The separate execution
    resolver decides one execution version for the full strategy-version cohort.
    """
    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute("BEGIN")
    try:
        verify_cell_lineage_schema(connection)
        candidates: dict[SelectorKey, dict[str, dict[str, str | None]]] = {}
        rows = connection.execute(
            "SELECT cell_identity,lottery_type,strategy_id,strategy_version,target_draw_id,"
            "execution_status,payload_json FROM replay_backfill_cells"
        )
        for row in rows:
            key = cast(SelectorKey, tuple(cast(str, value) for value in row[1:5]))
            cell_identity = cast(str, row[0])
            try:
                payload: object = json.loads(cast(str, row[6]))
                payload_fields = (
                    cast(dict[str, object], payload) if isinstance(payload, dict) else {}
                )
                raw_provenance: object | None = payload_fields.get(
                    "source_history_provenance_status"
                )
                provenance = str(parse_source_history_provenance_status(raw_provenance))
            except (TypeError, ValueError):
                provenance = "UNKNOWN"
            candidates.setdefault(key, {})[cell_identity] = {
                "execution_status": cast(str, row[5]),
                "provenance_status": provenance,
            }

        decisions_by_key: dict[SelectorKey, list[tuple[str, str, str | None]]] = {}
        decision_rows = connection.execute(
            "SELECT d.decision_type,d.cell_identity,d.replacement_cell_identity,"
            "c.lottery_type,c.strategy_id,c.strategy_version,c.target_draw_id "
            "FROM replay_backfill_cell_lineage AS d "
            "JOIN replay_backfill_cells AS c ON c.cell_identity=d.cell_identity"
        )
        for row in decision_rows:
            key = cast(SelectorKey, tuple(cast(str, value) for value in row[3:7]))
            decisions_by_key.setdefault(key, []).append(
                (cast(str, row[0]), cast(str, row[1]), cast(str | None, row[2]))
            )

        resolved = tuple(
            _resolve_group(key, cells, decisions_by_key.get(key, []))
            for key, cells in sorted(candidates.items())
        )
        if owns_transaction:
            connection.execute("COMMIT")
        return resolved
    except Exception:
        if owns_transaction and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _resolve_group(
    key: SelectorKey,
    cells: dict[str, dict[str, str | None]],
    decisions: list[tuple[str, str, str | None]],
) -> CellLineageResolution:
    candidates = tuple(sorted(cells))
    activations = {cell for kind, cell, _ in decisions if kind == "ACTIVATE"}
    edges = [(cell, replacement) for kind, cell, replacement in decisions if kind == "SUPERSEDE"]
    outgoing: dict[str, str] = {}
    incoming: dict[str, str] = {}
    for prior, replacement in edges:
        if replacement is None or prior == replacement:
            return _ambiguous(key, candidates, "INVALID_EDGE")
        if prior in outgoing or replacement in incoming:
            return _ambiguous(key, candidates, "BRANCH_OR_MERGE")
        outgoing[prior] = replacement
        incoming[replacement] = prior

    lineage_nodes = set(outgoing) | set(outgoing.values())
    if not edges:
        if len(candidates) != 1 or activations != {candidates[0]}:
            return _ambiguous(key, candidates, "NO_UNIQUE_EXPLICIT_LINEAGE")
        chain = [candidates[0]]
    else:
        roots = lineage_nodes - set(incoming)
        if len(roots) != 1:
            return _ambiguous(key, candidates, "MULTIPLE_OR_MISSING_LINEAGE_ROOTS")
        root = next(iter(roots))
        if activations and activations != {root}:
            return _ambiguous(key, candidates, "ACTIVATION_CONFLICTS_WITH_LINEAGE")
        chain: list[str] = []
        cursor = root
        while cursor not in chain:
            chain.append(cursor)
            if cursor not in outgoing:
                break
            cursor = outgoing[cursor]
        if cursor in outgoing and cursor in chain[:-1]:
            return _ambiguous(key, candidates, "LINEAGE_CYCLE")
        if set(chain) != set(candidates):
            return _ambiguous(key, candidates, "UNLINKED_OR_COMPETING_CANDIDATE")

    terminal = chain[-1]
    terminal_record = cells.get(terminal)
    if terminal_record is None:
        return _ambiguous(key, candidates, "TERMINAL_ENDPOINT_MISSING")
    execution_status = terminal_record["execution_status"]
    provenance = terminal_record["provenance_status"]
    if execution_status != "COMPLETE":
        eligibility = "TERMINAL_NOT_COMPLETE"
        eligible = False
        reason = "EXPLICIT_TERMINAL_IS_NOT_COMPLETE"
    elif provenance != "VERIFIED":
        eligibility = "PROVENANCE_UNRESOLVED"
        eligible = False
        reason = "EXPLICIT_TERMINAL_PROVENANCE_NOT_VERIFIED"
    else:
        eligibility = "ELIGIBLE_VERIFIED_COMPLETE"
        eligible = True
        reason = "EXPLICIT_UNIQUE_LINEAGE_AND_VERIFIED_COMPLETE_TERMINAL"
    return CellLineageResolution(
        selector_key=key,
        candidate_cell_identities=candidates,
        lineage_cell_identities=tuple(chain),
        lineage_status="ACTIVE",
        terminal_cell_identity=terminal,
        execution_status=execution_status,
        provenance_status=provenance,
        eligibility_status=eligibility,
        eligible_for_ranking=eligible,
        reason=reason,
    )


def _ambiguous(
    key: SelectorKey, candidates: tuple[str, ...], reason: str
) -> CellLineageResolution:
    return CellLineageResolution(
        selector_key=key,
        candidate_cell_identities=candidates,
        lineage_cell_identities=(),
        lineage_status="AMBIGUOUS",
        terminal_cell_identity=None,
        execution_status=None,
        provenance_status=None,
        eligibility_status="AMBIGUOUS",
        eligible_for_ranking=False,
        reason=reason,
    )


def _selector_key_for_cell(
    connection: sqlite3.Connection, cell_identity: str
) -> SelectorKey | None:
    row = connection.execute(
        "SELECT lottery_type,strategy_id,strategy_version,target_draw_id "
        "FROM replay_backfill_cells WHERE cell_identity=?",
        (cell_identity,),
    ).fetchone()
    if row is None:
        return None
    return cast(SelectorKey, tuple(cast(str, value) for value in row))


def _validate_decision_fields(decision: CellLineageDecision) -> None:
    _require_non_empty_string("decision_id", decision.decision_id)
    _require_non_empty_string("decision_actor", decision.decision_actor)
    _require_non_empty_string("decision_basis", decision.decision_basis)
    _require_non_empty_string("source_locator", decision.source_locator)
    _require_non_empty_string("cell_identity", decision.cell_identity)
    if decision.decision_type == "ACTIVATE":
        if decision.replacement_cell_identity is not None:
            raise ValueError("ACTIVATE decisions must not name a replacement")
    elif decision.decision_type == "SUPERSEDE":
        replacement: object = decision.replacement_cell_identity
        if not isinstance(replacement, str) or not replacement.strip():
            raise ValueError("SUPERSEDE decisions require a replacement cell identity")
    else:
        raise ValueError("unsupported cell lineage decision type")
    source_sha256: object = decision.source_sha256
    if not isinstance(source_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", source_sha256) is None:
        raise ValueError("source_sha256 must be 64 lowercase hexadecimal characters")


def _require_non_empty_string(name: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _validate_execution_decision_fields(decision: ExecutionLineageDecision) -> None:
    _require_non_empty_string("decision_id", decision.decision_id)
    _require_non_empty_string("lottery_type", decision.lottery_type)
    _require_non_empty_string("strategy_id", decision.strategy_id)
    _require_non_empty_string("strategy_version", decision.strategy_version)
    _require_non_empty_string("execution_version", decision.execution_version)
    _require_non_empty_string("decision_actor", decision.decision_actor)
    _require_non_empty_string("decision_basis", decision.decision_basis)
    _require_non_empty_string("source_locator", decision.source_locator)
    if decision.decision_type == "ACTIVATE":
        if decision.replacement_execution_version is not None:
            raise ValueError("ACTIVATE decisions must not name a replacement execution")
    elif decision.decision_type == "SUPERSEDE":
        replacement: object = decision.replacement_execution_version
        if not isinstance(replacement, str) or not replacement.strip():
            raise ValueError("SUPERSEDE decisions require a replacement execution version")
        if replacement == decision.execution_version:
            raise ValueError("an execution version cannot supersede itself")
        if replacement.startswith(RETIRED_EXECUTION_PREFIX) and replacement != (
            retired_execution_marker(decision.execution_version)
        ):
            raise ValueError("a retirement edge must name the execution it retires")
    else:
        raise ValueError("unsupported execution lineage decision type")
    source_sha256: object = decision.source_sha256
    if not isinstance(source_sha256, str) or re.fullmatch(r"[0-9a-f]{64}", source_sha256) is None:
        raise ValueError("source_sha256 must be 64 lowercase hexadecimal characters")


def _reject_execution_lineage_cycle(
    connection: sqlite3.Connection,
    key: ExecutionCohortKey,
    proposed: ExecutionLineageDecision,
) -> None:
    rows = connection.execute(
        "SELECT execution_version,replacement_execution_version "
        "FROM replay_backfill_execution_lineage "
        "WHERE decision_type='SUPERSEDE' AND lottery_type=? AND strategy_id=? "
        "AND strategy_version=?",
        key,
    )
    outgoing = {
        cast(str, prior): cast(str, replacement)
        for prior, replacement in rows
        if replacement is not None
    }
    prior = proposed.execution_version
    if prior in outgoing:
        raise ValueError("execution version already has a supersession decision")
    cursor = cast(str, proposed.replacement_execution_version)
    visited: set[str] = set()
    while cursor in outgoing:
        if cursor == prior or cursor in visited:
            raise ValueError("execution supersession decision would create a cycle")
        visited.add(cursor)
        cursor = outgoing[cursor]
    if cursor == prior:
        raise ValueError("execution supersession decision would create a cycle")


def _reject_cycle(
    connection: sqlite3.Connection,
    key: SelectorKey,
    proposed: CellLineageDecision,
) -> None:
    placeholders = ",".join("?" for _ in key)
    rows = connection.execute(
        "SELECT d.cell_identity,d.replacement_cell_identity "
        "FROM replay_backfill_cell_lineage AS d "
        "JOIN replay_backfill_cells AS c ON c.cell_identity=d.cell_identity "
        f"WHERE d.decision_type='SUPERSEDE' AND "
        f"(c.lottery_type,c.strategy_id,c.strategy_version,c.target_draw_id)=({placeholders})",
        key,
    )
    outgoing = {cast(str, prior): cast(str, replacement) for prior, replacement in rows}
    prior = proposed.cell_identity
    if prior in outgoing:
        raise ValueError("cell already has a supersession decision")
    cursor = cast(str, proposed.replacement_cell_identity)
    visited: set[str] = set()
    while cursor in outgoing:
        if cursor == prior or cursor in visited:
            raise ValueError("supersession decision would create a cycle")
        visited.add(cursor)
        cursor = outgoing[cursor]
    if cursor == prior:
        raise ValueError("supersession decision would create a cycle")


def _explicit_lineage_component_count(
    connection: sqlite3.Connection, key: SelectorKey
) -> int:
    placeholders = ",".join("?" for _ in key)
    rows = connection.execute(
        "SELECT d.decision_type,d.cell_identity,d.replacement_cell_identity "
        "FROM replay_backfill_cell_lineage AS d "
        "JOIN replay_backfill_cells AS c ON c.cell_identity=d.cell_identity "
        f"WHERE (c.lottery_type,c.strategy_id,c.strategy_version,c.target_draw_id)="
        f"({placeholders})",
        key,
    )
    adjacency: dict[str, set[str]] = {}
    explicit_nodes: set[str] = set()
    for kind, cell, replacement in rows:
        cell_identity = cast(str, cell)
        explicit_nodes.add(cell_identity)
        adjacency.setdefault(cell_identity, set())
        if kind == "SUPERSEDE" and replacement is not None:
            replacement_identity = cast(str, replacement)
            explicit_nodes.add(replacement_identity)
            adjacency.setdefault(replacement_identity, set())
            adjacency[cell_identity].add(replacement_identity)
            adjacency[replacement_identity].add(cell_identity)
    components = 0
    unseen = set(explicit_nodes)
    while unseen:
        components += 1
        pending = [unseen.pop()]
        while pending:
            for neighbor in adjacency.get(pending.pop(), set()) & unseen:
                unseen.remove(neighbor)
                pending.append(neighbor)
    return components
