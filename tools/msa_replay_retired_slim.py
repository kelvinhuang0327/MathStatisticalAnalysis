#!/usr/bin/env python3
"""Inventory, archive, and restore replay cells retired by a terminal replacement."""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

CELL_TABLE = "replay_backfill_cells"
CHILD_TABLES = (
    "replay_backfill_run_cells",
    "replay_backfill_tickets",
    "replay_backfill_training",
    "replay_backfill_cell_lineage",
)
LINEAGE_TABLE = "replay_backfill_execution_lineage"


def _connect(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    resolved = path.resolve(strict=True)
    if read_only:
        return sqlite3.connect(f"file:{resolved}?mode=ro", uri=True)
    return sqlite3.connect(resolved)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


def _cell_child_tables(connection: sqlite3.Connection) -> tuple[str, ...]:
    names: list[str] = []
    available = {
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    for table in CHILD_TABLES:
        if table in available:
            names.append(table)
    for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        table_name = str(table)
        if table_name in names or table_name == CELL_TABLE:
            continue
        columns = {str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table_name}")')}
        references_cells = any(
            str(row[2]) == CELL_TABLE and str(row[4]) == "cell_identity"
            for row in connection.execute(f'PRAGMA foreign_key_list("{table_name}")')
        )
        if references_cells and "cell_identity" in columns:
            names.append(table_name)
    return tuple(sorted(names))


def _require_scratch_output(path: Path) -> Path:
    root = Path(__file__).resolve().parents[1] / ".task-data" / "_scratch"
    resolved = path.resolve(strict=False)
    if root.resolve() not in resolved.parents:
        raise ValueError("output must be beneath project .task-data/_scratch")
    return resolved


def lineage_states(
    connection: sqlite3.Connection,
) -> tuple[
    set[tuple[str, str, str, str]],
    set[tuple[str, str, str, str]],
    dict[tuple[str, str, str], list[tuple[str, str]]],
]:
    """Only retire one-edge cohorts; all versions in longer chains stay recoverable in place."""
    if not _table_exists(connection, LINEAGE_TABLE):
        return set(), set(), {}
    rows = connection.execute(
        f"SELECT decision_type,lottery_type,strategy_id,strategy_version,execution_version,"
        f"replacement_execution_version FROM {LINEAGE_TABLE}"
    )
    activated: set[tuple[str, str, str, str]] = set()
    superseded: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
    for kind, lottery, strategy, version, execution, replacement in rows:
        cohort = (str(lottery), str(strategy), str(version))
        if kind == "ACTIVATE":
            activated.add((*cohort, str(execution)))
        elif kind == "SUPERSEDE" and replacement is not None:
            superseded.setdefault(cohort, []).append((str(execution), str(replacement)))
    candidates: set[tuple[str, str, str, str]] = set()
    effective: set[tuple[str, str, str, str]] = {
        item for item in activated if item[:3] not in superseded
    }
    for cohort, edges in superseded.items():
        sources = {prior for prior, _replacement in edges}
        roots = {root[3] for root in activated if root[:3] == cohort}
        if len(roots) != 1:
            continue
        for root_execution in roots:
            cursor = root_execution
            seen = {cursor}
            while True:
                successor = next((target for prior, target in edges if prior == cursor), None)
                if successor is None or successor in seen:
                    break
                seen.add(successor)
                cursor = successor
            if cursor not in sources:
                effective.add((*cohort, cursor))
        if len(edges) != 1:
            continue
        prior, replacement = edges[0]
        # Keep every version in a multi-edge chain. Only the single historical
        # execution in a one-edge cohort can be retired from the database.
        if (
            len(roots) == 1
            and (*cohort, prior) in activated
            and (*cohort, replacement) in effective
        ):
            candidates.add((*cohort, prior))
    return candidates, effective, superseded


def _rows(connection: sqlite3.Connection, table: str, cell_ids: list[str]) -> list[tuple[Any, ...]]:
    if not cell_ids:
        return []
    results: list[tuple[Any, ...]] = []
    for offset in range(0, len(cell_ids), 500):
        batch = cell_ids[offset : offset + 500]
        marks = ",".join("?" for _ in batch)
        results.extend(
            connection.execute(f"SELECT * FROM {table} WHERE cell_identity IN ({marks})", batch)
        )
    return results


def _row_digest(table: str, values: tuple[Any, ...]) -> str:
    return hashlib.sha256(_json([table, list(values)]).encode("utf-8")).hexdigest()


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _clone_apfs(source: Path, destination: Path) -> None:
    import ctypes

    clonefile = ctypes.CDLL(None, use_errno=True).clonefile
    clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
    clonefile.restype = ctypes.c_int
    if clonefile(os.fsencode(source), os.fsencode(destination), 0) != 0:
        raise OSError(ctypes.get_errno(), "clonefile failed")


def inventory(database: Path, output: Path) -> None:
    """Write one line per lottery/status with cells, tickets, and UTF-8 content bytes."""
    output = _require_scratch_output(output)
    connection = _connect(database, read_only=True)
    try:
        _candidates, effective, superseded = lineage_states(connection)
        query = (
            "SELECT lottery_type,strategy_id,strategy_version,execution_version,"
            "COUNT(*),SUM(length(CAST(payload_json AS BLOB))) "
            "FROM replay_backfill_cells "
            "GROUP BY lottery_type,strategy_id,strategy_version,execution_version"
        )
        aggregates: dict[tuple[str, str], list[int]] = {}
        versions: dict[tuple[str, str], set[tuple[str, str]]] = {}
        for lottery, strategy, version, execution, count, payload_bytes in connection.execute(
            query
        ):
            identity = (lottery, strategy, version, execution)
            retired_versions = {
                (*cohort, prior) for cohort, edges in superseded.items() for prior, _target in edges
            }
            state = (
                "retired"
                if identity in retired_versions
                else "active"
                if identity in effective
                else "unactivated"
            )
            key = (str(lottery), state)
            versions.setdefault(key, set()).add((str(strategy), str(version)))
            count_tickets = connection.execute(
                "SELECT COUNT(*) FROM replay_backfill_tickets t JOIN replay_backfill_cells c "
                "USING(cell_identity) WHERE c.lottery_type=? AND c.strategy_id=? "
                "AND c.strategy_version=? AND c.execution_version=?",
                (lottery, strategy, version, execution),
            ).fetchone()[0]
            # The content byte count includes stored payload and ticket material.
            ticket_bytes = connection.execute(
                "SELECT COALESCE(SUM(length(CAST(t.main_numbers_json AS BLOB)) + "
                "length(CAST(t.special_numbers_json AS BLOB))),0) FROM replay_backfill_tickets t "
                "JOIN replay_backfill_cells c USING(cell_identity) WHERE c.lottery_type=? "
                "AND c.strategy_id=? AND c.strategy_version=? AND c.execution_version=?",
                (lottery, strategy, version, execution),
            ).fetchone()[0]
            values = aggregates.setdefault(key, [0, 0, 0, 0])
            values[0] += int(count)
            values[1] += int(count_tickets)
            values[2] += int(payload_bytes or 0) + int(ticket_bytes or 0)
            values[3] += 1
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_name(f".{output.name}.partial")
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                (
                    "lottery_type",
                    "lineage_state",
                    "version_count",
                    "cell_count",
                    "ticket_count",
                    "content_bytes",
                )
            )
            for (lottery, state), values in sorted(aggregates.items()):
                writer.writerow(
                    (
                        lottery,
                        state,
                        len(versions[(lottery, state)]),
                        values[0],
                        values[1],
                        values[2],
                    )
                )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output)
    finally:
        connection.close()


def _archive_execution(
    source: sqlite3.Connection,
    key: tuple[str, str, str, str],
    path: Path,
    child_tables: tuple[str, ...],
) -> dict[str, Any]:
    cells = list(
        source.execute(
            "SELECT * FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? "
            "AND strategy_version=? AND execution_version=? ORDER BY cell_identity",
            key,
        )
    )
    ids = [str(row[0]) for row in cells]
    records: list[tuple[str, tuple[Any, ...]]] = [(CELL_TABLE, row) for row in cells]
    for table in child_tables:
        records.extend(
            (table, row) for row in sorted(_rows(source, table, ids), key=lambda r: _json(r))
        )
    hashes = [_row_digest(table, row) for table, row in records]
    with path.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as zipped:
            for table, row in records:
                zipped.write((_json({"table": table, "values": list(row)}) + "\n").encode("utf-8"))
        raw.flush()
        os.fsync(raw.fileno())
    return {
        "identity": list(key),
        "cell_count": len(cells),
        "row_count": len(records),
        "row_sha256": hashes,
        "archive_sha256": _file_sha256(path),
        "archive": path.name,
    }


def slim(database: Path, output: Path, lottery: str | None) -> None:
    """Clone a read-only APFS source, archive removable rows, then publish atomically."""
    if sys.platform != "darwin":
        raise RuntimeError("slim requires APFS clonefile support")
    output = _require_scratch_output(output)
    if output.exists():
        raise FileExistsError("output directory already exists")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(prefix=f".{output.name}.partial-", dir=output.parent))
    temporary_db = staging_dir / "slim.sqlite3"
    bundle = staging_dir / "bundle"
    bundle.mkdir()
    try:
        source_path = database.resolve(strict=True)
        _clone_apfs(source_path, temporary_db)
        os.chmod(temporary_db, 0o644)
        connection = sqlite3.connect(temporary_db)
        try:
            removable, _effective, _superseded = lineage_states(connection)
            candidates = sorted(key for key in removable if lottery is None or key[0] == lottery)
            child_tables = _cell_child_tables(connection)
            manifest: dict[str, Any] = {
                "format": 1,
                "source": str(source_path),
                "child_tables": list(child_tables),
                "executions": [],
            }
            archived_ids: list[str] = []
            for number, key in enumerate(candidates):
                archive = bundle / f"execution-{number:04d}.jsonl.gz"
                item = _archive_execution(connection, key, archive, child_tables)
                manifest["executions"].append(item)
                archived_ids.extend(
                    str(row[0])
                    for row in connection.execute(
                        "SELECT cell_identity FROM replay_backfill_cells WHERE lottery_type=? "
                        "AND strategy_id=? AND strategy_version=? AND execution_version=?",
                        key,
                    )
                )
            if archived_ids:
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("BEGIN IMMEDIATE")
                for offset in range(0, len(archived_ids), 500):
                    batch = archived_ids[offset : offset + 500]
                    marks = ",".join("?" for _ in batch)
                    for table in child_tables:
                        connection.execute(
                            f"DELETE FROM {table} WHERE cell_identity IN ({marks})", batch
                        )
                    connection.execute(
                        f"DELETE FROM {CELL_TABLE} WHERE cell_identity IN ({marks})", batch
                    )
                connection.commit()
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise RuntimeError("slim database integrity check failed")
        finally:
            connection.close()
        manifest_path = bundle / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(staging_dir, output)
    except BaseException:
        temporary_db.unlink(missing_ok=True)
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def restore(database: Path, bundle: Path, identity: tuple[str, str, str, str]) -> int:
    database = _require_scratch_output(database)
    bundle = _require_scratch_output(bundle)
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    item = next(
        (entry for entry in manifest["executions"] if tuple(entry["identity"]) == identity), None
    )
    if item is None:
        raise ValueError("execution identity is not present in bundle")
    archive = bundle / item["archive"]
    if _file_sha256(archive) != item["archive_sha256"]:
        raise ValueError("archive SHA-256 mismatch")
    tables = (CELL_TABLE, *tuple(str(table) for table in manifest["child_tables"]))
    restored = 0
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        with gzip.open(archive, "rt", encoding="utf-8") as stream:
            records = [json.loads(line) for line in stream]
        hashes = [_row_digest(record["table"], tuple(record["values"])) for record in records]
        if hashes != item["row_sha256"]:
            raise ValueError("archive row SHA-256 mismatch")
        connection.execute("BEGIN IMMEDIATE")
        for table in tables:
            table_records = [record["values"] for record in records if record["table"] == table]
            if not table_records:
                continue
            columns = [str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")]
            marks = ",".join("?" for _ in columns)
            connection.executemany(f"INSERT INTO {table} VALUES ({marks})", table_records)
            restored += len(table_records)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()
    return restored


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    p_inventory = subparsers.add_parser("inventory")
    p_inventory.add_argument("database", type=Path)
    p_inventory.add_argument("--output", type=Path, required=True)
    p_slim = subparsers.add_parser("slim")
    p_slim.add_argument("database", type=Path)
    p_slim.add_argument("--output", type=Path, required=True)
    p_slim.add_argument("--lottery")
    p_restore = subparsers.add_parser("restore")
    p_restore.add_argument("database", type=Path)
    p_restore.add_argument("bundle", type=Path)
    p_restore.add_argument("--lottery", required=True)
    p_restore.add_argument("--strategy-id", required=True)
    p_restore.add_argument("--strategy-version", required=True)
    p_restore.add_argument("--execution-version", required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "inventory":
            inventory(args.database, args.output)
        elif args.action == "slim":
            slim(args.database, args.output, args.lottery)
        else:
            count = restore(
                args.database,
                args.bundle,
                (args.lottery, args.strategy_id, args.strategy_version, args.execution_version),
            )
            print(f"RESTORED_ROWS={count}")
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"msa-replay-retired-slim: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
