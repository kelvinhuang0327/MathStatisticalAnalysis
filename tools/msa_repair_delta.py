"""Build and apply fingerprint-pinned replay database repair deltas."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast
from uuid import uuid4

REPAIR_MANIFEST_VERSION = 1
REPAIR_OPERATION = "replay_repair_delta"
REPAIR_TABLES = frozenset(
    {
        "replay_backfill_runs",
        "replay_backfill_targets",
        "replay_backfill_strategy_inventory",
        "replay_backfill_sources",
        "replay_backfill_cells",
        "replay_backfill_run_cells",
        "replay_backfill_tickets",
        "replay_backfill_training",
    }
)
REPAIR_BATCH_SIZE = 5_000
READ_SCOPE_TABLES = (
    "replay_backfill_tickets",
    "replay_backfill_cells",
    "replay_backfill_run_cells",
)
_BIG_LOTTO = "BIG_LOTTO"

_SCHEMA_SQL = """
CREATE TABLE replay_repair_delta_schema (
    version INTEGER PRIMARY KEY CHECK(version = 1),
    checksum TEXT NOT NULL
);
CREATE TABLE replay_repair_changes (
    sequence INTEGER PRIMARY KEY,
    table_name TEXT NOT NULL,
    key_json TEXT NOT NULL,
    operation TEXT NOT NULL CHECK(operation IN ('UPDATE','DELETE')),
    before_sha256 TEXT NOT NULL,
    after_json TEXT,
    reason TEXT NOT NULL CHECK(length(trim(reason)) > 0),
    UNIQUE(table_name,key_json)
);
CREATE INDEX replay_repair_changes_table ON replay_repair_changes(table_name,sequence);
"""
_SCHEMA_CHECKSUM = hashlib.sha256(_SCHEMA_SQL.encode("utf-8")).hexdigest()
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", flags=re.ASCII)
_SHA256 = re.compile(r"[0-9a-f]{64}", flags=re.ASCII)
RepairOperation = Literal["UPDATE", "DELETE"]
ParsedRepairRow = tuple[str, tuple[str, ...], dict[str, object], str, str | None]


def _quote_identifier(value: str) -> str:
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"invalid SQL identifier: {value!r}")
    return f'"{value}"'


def _roundtrip_json(value: object) -> object:
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _canonical_json(value: object) -> str:
    normalized = _roundtrip_json(value)
    return json.dumps(
        normalized,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def row_sha256(row: Mapping[str, object]) -> str:
    return hashlib.sha256(_canonical_json(dict(row)).encode("utf-8")).hexdigest()


def create_repair_delta(path: Path) -> sqlite3.Connection:
    """Create a new standalone delta database and return its open connection."""
    if path.exists() or path.is_symlink():
        raise ValueError("repair delta destination already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(_SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_repair_delta_schema(version,checksum) VALUES (1,?)",
            (_SCHEMA_CHECKSUM,),
        )
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
    except BaseException:
        connection.close()
        path.unlink(missing_ok=True)
        raise
    return connection


def record_change(
    connection: sqlite3.Connection,
    *,
    table_name: str,
    key: Mapping[str, object],
    operation: RepairOperation,
    before_row: Mapping[str, object],
    after_row: Mapping[str, object] | None,
    reason: str,
) -> None:
    """Record one exact row update or deletion in a repair delta."""
    record_changes(
        connection,
        (
            {
                "table_name": table_name,
                "key": key,
                "operation": operation,
                "before_row": before_row,
                "after_row": after_row,
                "reason": reason,
            },
        ),
    )


def record_changes(
    connection: sqlite3.Connection,
    changes: Iterable[Mapping[str, object]],
    *,
    batch_size: int = REPAIR_BATCH_SIZE,
) -> int:
    """Write repair rows with bounded executemany batches in the open transaction."""
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    values: list[tuple[object, ...]] = []
    inserted = 0

    def flush() -> None:
        nonlocal inserted
        if not values:
            return
        connection.executemany(
            "INSERT INTO replay_repair_changes "
            "(table_name,key_json,operation,before_sha256,after_json,reason) "
            "VALUES (?,?,?,?,?,?)",
            values,
        )
        inserted += len(values)
        values.clear()

    for change in changes:
        table_name_value = change.get("table_name")
        key_value = change.get("key")
        operation_value = change.get("operation")
        before_value = change.get("before_row")
        after_value = change.get("after_row")
        reason_value = change.get("reason")
        if type(table_name_value) is not str or table_name_value not in REPAIR_TABLES:
            raise ValueError(f"table is not eligible for repair: {table_name_value}")
        table_name = table_name_value
        if not isinstance(key_value, Mapping) or not key_value:
            raise ValueError("repair row key must be a non-empty object")
        if not isinstance(before_value, Mapping):
            raise ValueError("repair before image must be a row object")
        if type(reason_value) is not str or not reason_value.strip():
            raise ValueError("repair reason must be non-empty")
        key = cast(Mapping[str, object], key_value)
        before_row = cast(Mapping[str, object], before_value)
        if operation_value == "UPDATE":
            if not isinstance(after_value, Mapping):
                raise ValueError("an update must include every column in the row")
            after_row = cast(Mapping[str, object], after_value)
            if set(after_row) != set(before_row):
                raise ValueError("an update must include every column in the row")
            for column, value in key.items():
                if type(column) is not str or after_row.get(column) != value:
                    raise ValueError("updated row may not change its primary key")
            after_json = _canonical_json(dict(after_row))
        elif operation_value == "DELETE":
            if after_value is not None:
                raise ValueError("a deletion must not include an after row")
            after_json = None
        else:
            raise ValueError(f"unsupported repair operation: {operation_value}")
        if any(type(column) is not str for column in key):
            raise ValueError("repair key columns must be text")
        values.append(
            (
                table_name,
                _canonical_json(dict(key)),
                operation_value,
                row_sha256(before_row),
                after_json,
                reason_value.strip(),
            )
        )
        if len(values) >= batch_size:
            flush()
    flush()
    return inserted


def _schema_sha256(connection: sqlite3.Connection) -> str:
    rows = [
        tuple(row)
        for row in connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name,tbl_name"
        )
    ]
    return hashlib.sha256(_canonical_json(rows).encode("utf-8")).hexdigest()


def _ordered_primary_key(connection: sqlite3.Connection, table_name: str) -> tuple[str, ...]:
    return _primary_key_columns(connection, table_name)


def _big_lotto_selection_end() -> int:
    repository_root = Path(__file__).resolve().parents[1]
    source_root = str(repository_root / "src")
    if source_root not in sys.path:
        sys.path.insert(0, source_root)
    from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound

    selection_end = draw_upper_bound("BIG_LOTTO", DrawReadMode.EXPERIMENT)
    if selection_end is None:
        raise ValueError("BIG_LOTTO experiment selection_end is unavailable")
    return int(selection_end)


def _primary_key_index(connection: sqlite3.Connection, table_name: str) -> str:
    primary_key = _ordered_primary_key(connection, table_name)
    indexes = connection.execute(
        f"PRAGMA main.index_list({_quote_identifier(table_name)})"
    ).fetchall()
    matching: list[tuple[bool, str]] = []
    for index in indexes:
        index_name = str(index[1])
        index_columns = tuple(
            str(row[2])
            for row in sorted(
                connection.execute(
                    f"PRAGMA main.index_xinfo({_quote_identifier(index_name)})"
                ).fetchall(),
                key=lambda row: int(row[0]),
            )
            if int(row[5]) == 1 and int(row[1]) >= 0 and row[2] is not None
        )
        if index_columns == primary_key:
            matching.append((str(index[3]) == "pk", index_name))
    if not matching:
        raise ValueError(f"primary key index is unavailable for {table_name}")
    matching.sort(key=lambda item: not item[0])
    return matching[0][1]


def _read_scope_query(connection: sqlite3.Connection, table_name: str) -> str:
    if table_name not in READ_SCOPE_TABLES:
        raise ValueError(f"table is outside the repair read scope: {table_name}")
    columns = _table_columns(connection, table_name)
    primary_key = _ordered_primary_key(connection, table_name)
    index_name = _primary_key_index(connection, table_name)
    alias = "item"
    quoted_columns = ",".join(f'{alias}.{_quote_identifier(column)}' for column in columns)
    if table_name == "replay_backfill_cells":
        from_sql = (
            f'{_quote_identifier(table_name)} AS {alias} '
            f'INDEXED BY {_quote_identifier(index_name)}'
        )
        predicate = (
            f'{alias}."lottery_type"=? AND '
            f'CAST({alias}."target_draw_id" AS INTEGER)<=?'
        )
    else:
        from_sql = (
            f'{_quote_identifier(table_name)} AS {alias} '
            f'INDEXED BY {_quote_identifier(index_name)} '
            'CROSS JOIN "replay_backfill_cells" AS owner '
            'ON owner."cell_identity"=item."cell_identity"'
        )
        predicate = (
            'owner."lottery_type"=? AND '
            'CAST(owner."target_draw_id" AS INTEGER)<=?'
        )
    ordering = ",".join(f'{alias}.{_quote_identifier(column)}' for column in primary_key)
    return f"SELECT {quoted_columns} FROM {from_sql} WHERE {predicate} ORDER BY {ordering}"


def read_scope_fingerprints(connection: sqlite3.Connection) -> dict[str, dict[str, object]]:
    """Hash selected-period Big Lotto rows read by the main-hit recount."""
    result: dict[str, dict[str, object]] = {}
    selection_end = _big_lotto_selection_end()
    for table_name in READ_SCOPE_TABLES:
        columns = _table_columns(connection, table_name)
        query = _read_scope_query(connection, table_name)
        digest = hashlib.sha256()
        digest.update(table_name.encode("utf-8"))
        digest.update(b"\0")
        count = 0
        for row in connection.execute(query, (_BIG_LOTTO, selection_end)):
            row_payload = _canonical_json(dict(zip(columns, row, strict=True))).encode("utf-8")
            digest.update(len(row_payload).to_bytes(8, "big"))
            digest.update(row_payload)
            count += 1
        result[table_name] = {
            "sha256": digest.hexdigest(),
            "rows": count,
            "selection_end": selection_end,
        }
    return result


def capture_target_baseline(
    connection: sqlite3.Connection,
) -> tuple[str, dict[str, dict[str, object]]]:
    """Capture the target schema and the Big Lotto main-hit read range."""
    return _schema_sha256(connection), read_scope_fingerprints(connection)


def _validate_delta_rows(
    target: sqlite3.Connection,
    delta: sqlite3.Connection,
    *,
    errors: list[str] | None = None,
) -> tuple[int, Counter[str], list[ParsedRepairRow]]:
    total, counts = validate_delta_schema(delta)
    parsed: list[ParsedRepairRow] = []
    grouped: dict[str, list[tuple[dict[str, object], str, str, str | None]]] = {}
    for table_name, raw_key, operation, before_hash, raw_after, reason in delta.execute(
        "SELECT table_name,key_json,operation,before_sha256,after_json,reason "
        "FROM replay_repair_changes ORDER BY sequence"
    ):
        table = str(table_name)
        if table not in REPAIR_TABLES:
            raise ValueError(f"repair delta contains a forbidden table: {table}")
        try:
            key_value = json.loads(str(raw_key))
        except json.JSONDecodeError as exc:
            raise ValueError("repair delta has invalid key JSON") from exc
        if not isinstance(key_value, dict):
            raise ValueError("repair delta key must be an object with text columns")
        raw_key_object = cast(dict[object, object], key_value)
        if any(type(column) is not str for column in raw_key_object):
            raise ValueError("repair delta key must be an object with text columns")
        key = cast(dict[str, object], raw_key_object)
        key_columns = _primary_key_columns(target, table)
        if set(key) != set(key_columns):
            raise ValueError(f"repair key columns do not match {table} primary key")
        before = str(before_hash)
        if not _SHA256.fullmatch(before):
            raise ValueError("repair delta before hash is invalid")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("repair delta reason is missing")
        after_json = cast(str | None, raw_after)
        if operation == "UPDATE":
            if not isinstance(after_json, str):
                raise ValueError("repair update has no after image")
            try:
                after_value = json.loads(after_json)
            except json.JSONDecodeError as exc:
                raise ValueError("repair delta has invalid after JSON") from exc
            if not isinstance(after_value, dict):
                raise ValueError("repair after image must be a row object")
            after = cast(dict[str, object], after_value)
            if set(after) != set(_table_columns(target, table)):
                raise ValueError(f"repair after image columns differ: {table}")
            for column, value in key.items():
                if after.get(column) != value:
                    raise ValueError(f"repair after image changes a primary key: {table}")
        elif operation == "DELETE":
            if after_json is not None:
                raise ValueError("repair deletion includes an after image")
        else:
            raise ValueError(f"unsupported repair operation: {operation}")
        parsed.append((table, key_columns, key, str(operation), after_json))
        grouped.setdefault(table, []).append((key, before, str(operation), after_json))

    for table, rows in grouped.items():
        key_columns = _primary_key_columns(target, table)
        quoted_table = _quote_identifier(table)
        quoted_keys = ",".join(_quote_identifier(column) for column in key_columns)
        columns = _table_columns(target, table)
        for offset in range(0, len(rows), REPAIR_BATCH_SIZE):
            batch = rows[offset : offset + REPAIR_BATCH_SIZE]
            row_slots = ",".join("(" + ",".join("?" for _ in key_columns) + ")" for _ in batch)
            query = f"SELECT * FROM {quoted_table} WHERE ({quoted_keys}) IN ({row_slots})"
            parameters = tuple(
                key[column]
                for key, _before, _operation, _after in batch
                for column in key_columns
            )
            key_indexes = tuple(columns.index(column) for column in key_columns)
            current_rows = {
                tuple(row[index] for index in key_indexes): dict(zip(columns, row, strict=True))
                for row in target.execute(query, parameters)
            }
            for key, before_hash, _operation, _after_json in batch:
                key_tuple = tuple(key[column] for column in key_columns)
                current = current_rows.get(key_tuple)
                if current is None or row_sha256(current) != before_hash:
                    message = f"target row changed since repair was prepared: {table} {key}"
                    if errors is None:
                        raise ValueError(message)
                    errors.append(message)
    return total, counts, parsed



def _table_columns(connection: sqlite3.Connection, table_name: str) -> tuple[str, ...]:
    quoted = _quote_identifier(table_name)
    rows = connection.execute(f"PRAGMA main.table_info({quoted})").fetchall()
    if not rows:
        raise ValueError(f"target table is missing: {table_name}")
    return tuple(str(row[1]) for row in rows)


def _primary_key_columns(connection: sqlite3.Connection, table_name: str) -> tuple[str, ...]:
    quoted = _quote_identifier(table_name)
    rows = connection.execute(f"PRAGMA main.table_info({quoted})").fetchall()
    keys = sorted(
        ((int(row[5]), str(row[1])) for row in rows if int(row[5]) > 0),
        key=lambda item: item[0],
    )
    if not keys:
        raise ValueError(f"target table has no primary key: {table_name}")
    return tuple(column for _, column in keys)


def validate_delta_schema(connection: sqlite3.Connection) -> tuple[int, Counter[str]]:
    """Validate the standalone delta structure and return total/table counts."""
    objects = {
        (str(row[0]), str(row[1]))
        for row in connection.execute(
            "SELECT type,name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        )
    }
    expected = {
        ("table", "replay_repair_delta_schema"),
        ("table", "replay_repair_changes"),
        ("index", "replay_repair_changes_table"),
    }
    if objects != expected:
        raise ValueError("repair delta has an unexpected or incomplete schema")
    schema_rows = connection.execute(
        "PRAGMA table_info(replay_repair_delta_schema)"
    ).fetchall()
    if tuple((str(row[1]), str(row[2]).upper(), int(row[5])) for row in schema_rows) != (
        ("version", "INTEGER", 1),
        ("checksum", "TEXT", 0),
    ):
        raise ValueError("repair delta schema marker is incompatible")
    change_rows = connection.execute("PRAGMA table_info(replay_repair_changes)").fetchall()
    if tuple((str(row[1]), str(row[2]).upper(), int(row[5])) for row in change_rows) != (
        ("sequence", "INTEGER", 1),
        ("table_name", "TEXT", 0),
        ("key_json", "TEXT", 0),
        ("operation", "TEXT", 0),
        ("before_sha256", "TEXT", 0),
        ("after_json", "TEXT", 0),
        ("reason", "TEXT", 0),
    ):
        raise ValueError("repair delta changes table is incompatible")
    marker = connection.execute(
        "SELECT version,checksum FROM replay_repair_delta_schema"
    ).fetchall()
    if marker != [(REPAIR_MANIFEST_VERSION, _SCHEMA_CHECKSUM)]:
        raise ValueError("repair delta schema checksum does not match")
    integrity = connection.execute("PRAGMA integrity_check").fetchone()
    if integrity is None or integrity[0] != "ok":
        raise ValueError("repair delta integrity check failed")
    counts = Counter(
        {str(table): int(count) for table, count in connection.execute(
            "SELECT table_name,count(*) FROM replay_repair_changes GROUP BY table_name"
        )}
    )
    if any(table not in REPAIR_TABLES for table in counts):
        raise ValueError("repair delta contains a forbidden table")
    total = sum(counts.values())
    if total == 0:
        raise ValueError("repair delta is empty")
    return total, counts


def validate_row_preconditions(
    target: sqlite3.Connection,
    delta: sqlite3.Connection,
    *,
    errors: list[str] | None = None,
) -> tuple[int, Counter[str]]:
    """Check every row's pinned before hash and validate its after image."""
    total, counts, _parsed = _validate_delta_rows(target, delta, errors=errors)
    return total, counts


def apply_repair_delta(
    target: sqlite3.Connection,
    delta: sqlite3.Connection,
) -> tuple[int, Counter[str]]:
    """Apply a validated delta inside the caller's active transaction."""
    total, counts, parsed = _validate_delta_rows(target, delta)
    grouped: dict[tuple[str, str, tuple[str, ...]], list[tuple[object, ...]]] = {}
    for table, key_columns, key, operation, raw_after in parsed:
        if operation == "DELETE":
            columns = key_columns
            parameters = tuple(key[column] for column in key_columns)
        else:
            after = cast(dict[str, object], json.loads(cast(str, raw_after)))
            columns = tuple(after)
            parameters = tuple(after[column] for column in columns) + tuple(
                key[column] for column in key_columns
            )
        grouped.setdefault((table, operation, columns), []).append(parameters)

    for (table, operation, columns), rows in grouped.items():
        quoted_table = _quote_identifier(table)
        key_columns = _primary_key_columns(target, table)
        where = " AND ".join(f"{_quote_identifier(column)}=?" for column in key_columns)
        if operation == "DELETE":
            statement = f"DELETE FROM {quoted_table} WHERE {where}"
        else:
            assignments = ",".join(f"{_quote_identifier(column)}=?" for column in columns)
            statement = f"UPDATE {quoted_table} SET {assignments} WHERE {where}"
        for offset in range(0, len(rows), REPAIR_BATCH_SIZE):
            batch = rows[offset : offset + REPAIR_BATCH_SIZE]
            cursor = target.executemany(statement, batch)
            if cursor.rowcount != len(batch):
                raise ValueError(
                    f"repair delta affected an unexpected number of rows: {table} "
                    f"({cursor.rowcount} of {len(batch)})"
                )

    updates: dict[str, list[tuple[dict[str, object], dict[str, object]]]] = {}
    for table, _key_columns, key, operation, raw_after in parsed:
        if operation == "UPDATE":
            after = cast(dict[str, object], json.loads(cast(str, raw_after)))
            updates.setdefault(table, []).append((key, after))
    for table, rows in updates.items():
        key_columns = _primary_key_columns(target, table)
        columns = _table_columns(target, table)
        quoted_table = _quote_identifier(table)
        quoted_keys = ",".join(_quote_identifier(column) for column in key_columns)
        key_indexes = tuple(columns.index(column) for column in key_columns)
        for offset in range(0, len(rows), REPAIR_BATCH_SIZE):
            batch = rows[offset : offset + REPAIR_BATCH_SIZE]
            slots = ",".join("(" + ",".join("?" for _ in key_columns) + ")" for _ in batch)
            query = f"SELECT * FROM {quoted_table} WHERE ({quoted_keys}) IN ({slots})"
            parameters = tuple(
                key[column] for key, _after in batch for column in key_columns
            )
            current_rows = {
                tuple(row[index] for index in key_indexes): dict(zip(columns, row, strict=True))
                for row in target.execute(query, parameters)
            }
            for key, after in batch:
                key_tuple = tuple(key[column] for column in key_columns)
                current = current_rows.get(key_tuple)
                if current is None or row_sha256(current) != row_sha256(after):
                    raise ValueError(f"repair after image did not persist: {table} {key}")
    return total, counts


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _load_manifest(path: Path) -> dict[str, object]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("MERGE_PENDING.json is missing or a symlink")
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read MERGE_PENDING.json: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("repair manifest must be an object")
    manifest = cast(dict[str, object], parsed)
    if manifest.get("operation") != REPAIR_OPERATION:
        raise ValueError("repair manifest operation is incompatible")
    if manifest.get("manifest_version") != REPAIR_MANIFEST_VERSION:
        raise ValueError("repair manifest version is incompatible")
    return manifest


def _changelog_entries_between(
    path: Path,
    *,
    target: Path,
    old_sha256: str,
    new_sha256: str,
) -> int:
    if old_sha256 == new_sha256:
        return 0
    if path.is_symlink() or not path.is_file():
        raise ValueError("MERGE_CHANGELOG.jsonl is missing or a symlink")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        records: list[object] = [json.loads(line) for line in lines if line.strip()]
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read MERGE_CHANGELOG.jsonl: {exc}") from exc
    target_identity = str(target.resolve())
    state = old_sha256
    started = False
    count = 0
    for record_value in records:
        if not isinstance(record_value, dict):
            continue
        record = cast(dict[str, object], record_value)
        if record.get("target") != target_identity:
            continue
        before = record.get("before_sha256")
        after = record.get("after_sha256")
        if not isinstance(before, str) or not isinstance(after, str):
            if started:
                raise ValueError("MERGE_CHANGELOG has an unlinked entry between baselines")
            continue
        if not started:
            if before != state:
                continue
            started = True
        elif before != state:
            raise ValueError("MERGE_CHANGELOG does not form a continuous target hash chain")
        state = after
        count += 1
        if state == new_sha256:
            return count
    raise ValueError("MERGE_CHANGELOG cannot link the old and current target baselines")


def repin_delta(
    delta_path: Path,
    *,
    target_path: Path,
    changelog_path: Path,
) -> dict[str, object]:
    """Revalidate a scratch delta against the formal DB and repin only its manifest."""
    if delta_path.is_symlink() or target_path.is_symlink() or changelog_path.is_symlink():
        raise ValueError("repin paths must not be symlinks")
    source = delta_path.resolve()
    target_path = target_path.resolve()
    changelog_path = changelog_path.resolve()
    repository_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repository_root / "src"))
    from lottolab.infrastructure.persistence.project_database_paths import (
        canonical_project_root,
        is_project_scratch_database_boundary,
    )

    project_root = canonical_project_root()
    if not is_project_scratch_database_boundary(source, project_root):
        raise ValueError("repin may update only a manifest under project .task-data/_scratch")
    manifest_path = source.parent / "MERGE_PENDING.json"
    manifest = _load_manifest(manifest_path)
    if manifest.get("db_path") != str(source):
        raise ValueError("repair manifest path does not match the delta source")
    stage_hash = _sha256_file(source)
    if manifest.get("stage_sha256") != stage_hash:
        raise ValueError("repair delta SHA-256 does not match its manifest")
    old_target_hash = manifest.get("target_sha256")
    expected_schema = manifest.get("target_schema_sha256")
    expected_scope = manifest.get("read_scope_sha256")
    if not isinstance(old_target_hash, str) or not _SHA256.fullmatch(old_target_hash):
        raise ValueError("repair manifest target_sha256 is invalid")
    if not isinstance(expected_schema, str) or not _SHA256.fullmatch(expected_schema):
        raise ValueError("repair manifest target schema fingerprint is missing or invalid")
    if not isinstance(expected_scope, dict):
        raise ValueError("repair manifest read-scope fingerprints are missing")
    expected_scope = cast(dict[str, object], expected_scope)
    if not source.is_file() or not target_path.is_file():
        raise ValueError("repair delta or formal target is missing")
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(target_path) + suffix).exists():
            raise ValueError(f"formal target has SQLite sidecars: {suffix}")
    before_target_hash = _sha256_file(target_path)
    before_changelog_hash = _sha256_file(changelog_path) if changelog_path.exists() else None
    before_manifest_hash = _sha256_file(manifest_path)
    differences: list[str] = []
    with sqlite3.connect(target_path.as_uri() + "?mode=ro", uri=True) as target, sqlite3.connect(
        source.as_uri() + "?mode=ro", uri=True
    ) as delta:
        target.execute("PRAGMA query_only=ON")
        delta.execute("PRAGMA query_only=ON")
        total, counts = validate_delta_schema(delta)
        actual_schema, actual_scope = capture_target_baseline(target)
        if actual_schema != expected_schema:
            differences.append(f"schema: expected {expected_schema}, current {actual_schema}")
        for table in READ_SCOPE_TABLES:
            expected = expected_scope.get(table)
            actual = actual_scope[table]
            if expected != actual:
                differences.append(f"read scope {table}: expected {expected}, current {actual}")
        row_errors: list[str] = []
        checked, checked_counts = validate_row_preconditions(target, delta, errors=row_errors)
        if checked != total or checked_counts != counts:
            differences.append("delta row/table counts changed during repin")
        differences.extend(row_errors)
    current_target_hash = _sha256_file(target_path)
    if current_target_hash != before_target_hash:
        differences.append("formal target changed while repin was reading it")
    after_changelog_hash = _sha256_file(changelog_path) if changelog_path.exists() else None
    if after_changelog_hash != before_changelog_hash:
        differences.append("MERGE_CHANGELOG changed while repin was reading it")
    if _sha256_file(source) != stage_hash:
        differences.append("repair delta changed while repin was reading it")
    if _sha256_file(manifest_path) != before_manifest_hash:
        differences.append("MERGE_PENDING.json changed while repin was reading it")
    if differences:
        preview = differences[:50]
        suffix = (
            f"; {len(differences) - len(preview)} more"
            if len(differences) > len(preview)
            else ""
        )
        raise ValueError("repin rejected: " + "; ".join(preview) + suffix)
    if before_changelog_hash is None:
        raise ValueError("MERGE_CHANGELOG.jsonl is missing")
    changed_entries = _changelog_entries_between(
        changelog_path,
        target=target_path,
        old_sha256=old_target_hash,
        new_sha256=current_target_hash,
    )
    if (
        _sha256_file(target_path) != current_target_hash
        or _sha256_file(changelog_path) != before_changelog_hash
        or _sha256_file(source) != stage_hash
        or _sha256_file(manifest_path) != before_manifest_hash
    ):
        raise ValueError("repin inputs changed before manifest update")
    raw_history = manifest.get("repin_history", [])
    if not isinstance(raw_history, list):
        raise ValueError("repair manifest repin_history is invalid")
    history = cast(list[object], raw_history)
    history.append(
        {
            "old_target_sha256": old_target_hash,
            "new_target_sha256": current_target_hash,
            "merge_changelog_entries_between_baselines": changed_entries,
            "repinned_at_utc": datetime.now(UTC).isoformat(),
        }
    )
    updated = dict(manifest)
    updated["target_sha256"] = current_target_hash
    updated["repin_history"] = history
    serialized = json.dumps(
        _roundtrip_json(updated), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    temporary = manifest_path.with_name(f".{manifest_path.name}.{uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            stream.write(serialized)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, manifest_path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return {
        "old_target_sha256": old_target_hash,
        "new_target_sha256": current_target_hash,
        "merge_changelog_entries_between_baselines": changed_entries,
        "checked_rows": total,
        "table_rows": dict(counts),
    }


def make_repair_manifest(
    *,
    source: Path,
    task_id: str,
    target_sha256: str,
    source_sha256: str,
    changed_rows: int,
    table_rows: Mapping[str, int],
    target_schema_sha256: str,
    read_scope_sha256: Mapping[str, object],
) -> dict[str, object]:
    """Build the sidecar manifest consumed by msa_merge's repair mode."""
    if not _SHA256.fullmatch(target_sha256) or not _SHA256.fullmatch(source_sha256):
        raise ValueError("repair manifest hashes must be lowercase SHA-256 values")
    if not _SHA256.fullmatch(target_schema_sha256):
        raise ValueError("repair manifest target schema fingerprint is invalid")
    if not task_id.strip() or changed_rows < 1:
        raise ValueError("repair manifest task and row count must be non-empty")
    normalized_counts = {
        key: int(value) for key, value in sorted(table_rows.items()) if value > 0
    }
    if sum(normalized_counts.values()) != changed_rows:
        raise ValueError("repair manifest table counts do not match changed row count")
    return cast(
        dict[str, object],
        _roundtrip_json(
            {
                "operation": REPAIR_OPERATION,
                "manifest_version": REPAIR_MANIFEST_VERSION,
                "task_id": task_id,
                "db_path": str(source.resolve()),
                "target_sha256": target_sha256,
                "target_schema_sha256": target_schema_sha256,
                "read_scope_sha256": dict(read_scope_sha256),
                "stage_sha256": source_sha256,
                "changed_rows": changed_rows,
                "table_rows": normalized_counts,
            }
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    repin = subparsers.add_parser(
        "repin", help="revalidate and advance a scratch delta baseline"
    )
    repin.add_argument(
        "--delta", type=Path, required=True, help="repair delta under project scratch"
    )
    repin.add_argument(
        "--target", type=Path, required=True, help="formal replay database (read only)"
    )
    repin.add_argument(
        "--changelog", type=Path, required=True, help="formal MERGE_CHANGELOG.jsonl"
    )
    args = parser.parse_args(argv)
    try:
        repository_root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(repository_root / "src"))
        from lottolab.infrastructure.persistence.project_database_paths import (
            project_database_directory,
        )

        database_directory = project_database_directory()
        formal_target = database_directory / "lottolab.db"
        formal_changelog = database_directory / "MERGE_CHANGELOG.jsonl"
        if args.target.resolve() != formal_target.resolve():
            raise ValueError(f"--target must be the registered formal database: {formal_target}")
        if args.changelog.resolve() != formal_changelog.resolve():
            raise ValueError(f"--changelog must be the formal merge log: {formal_changelog}")
        result = repin_delta(args.delta, target_path=args.target, changelog_path=args.changelog)
    except Exception as exc:
        print(f"REPIN REJECTED: {exc}", file=sys.stderr)
        return 1
    print(
        "REPIN PASSED: "
        f"old={result['old_target_sha256']} new={result['new_target_sha256']} "
        f"MERGE_CHANGELOG entries={result['merge_changelog_entries_between_baselines']} "
        f"rows={result['checked_rows']} tables={json.dumps(result['table_rows'], sort_keys=True)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
