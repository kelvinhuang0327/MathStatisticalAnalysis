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
RETIRED_EXECUTION_PREFIX = "retired-before-terminal:"

CohortKey = tuple[str, str, str]
ExecutionKey = tuple[str, str, str, str]


def _connect(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    resolved = path.resolve(strict=True)
    if read_only:
        return sqlite3.connect(f"file:{resolved}?mode=ro", uri=True)
    return sqlite3.connect(resolved)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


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
        quoted = _quote_identifier(table_name)
        columns = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({quoted})")}
        references_cells = any(
            str(row[2]) == CELL_TABLE and str(row[4]) == "cell_identity"
            for row in connection.execute(f"PRAGMA foreign_key_list({quoted})")
        )
        if references_cells and "cell_identity" in columns:
            names.append(table_name)
    return tuple(sorted(names))


def _require_scratch_output(path: Path) -> Path:
    worktree = Path(__file__).resolve().parents[1]
    git_metadata = worktree / ".git"
    if git_metadata.is_file():
        prefix, separator, value = git_metadata.read_text(encoding="utf-8").partition(":")
        if prefix.strip() != "gitdir" or not separator:
            raise ValueError("invalid worktree git metadata")
        main_checkout = Path(value.strip()).resolve().parents[2]
    elif git_metadata.is_dir():
        main_checkout = worktree
    else:
        raise ValueError("cannot locate the main checkout")
    root = main_checkout / ".task-data" / "_scratch"
    resolved = path.resolve(strict=False)
    if root.resolve() not in resolved.parents:
        raise ValueError("output must be beneath project .task-data/_scratch")
    relative = resolved.relative_to(root.resolve())
    if any("b649" in part.casefold() or part.casefold() == "lotterynew" for part in relative.parts):
        raise ValueError("output path contains a disallowed directory name")
    return resolved


def _is_non_empty_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def resolve_removable_replacements(
    connection: sqlite3.Connection,
    *,
    check_cells: bool = True,
) -> tuple[
    dict[ExecutionKey, ExecutionKey],
    set[ExecutionKey],
    dict[CohortKey, list[tuple[str, str]]],
]:
    """Resolve removable retired executions mapped to their unique effective terminal.

    Aligns strictly with ``replay_backfill_lineage._resolve_execution_group``:
    any fork, merge, duplicate edge, missing/multiple activation root, cycle,
    disconnected component, invalid/colliding retirement marker, malformed row,
    or unlinked observed execution causes the entire cohort to be retained.
    """
    if not _table_exists(connection, LINEAGE_TABLE):
        return {}, set(), {}
    rows = connection.execute(
        f"SELECT decision_type,lottery_type,strategy_id,strategy_version,execution_version,"
        f"replacement_execution_version FROM {LINEAGE_TABLE}"
    )
    cohorts: dict[CohortKey, list[tuple[object, object, object]]] = {}
    superseded: dict[CohortKey, list[tuple[str, str]]] = {}
    for kind, lottery, strategy, version, execution, replacement in rows:
        if not (
            _is_non_empty_text(lottery)
            and _is_non_empty_text(strategy)
            and _is_non_empty_text(version)
        ):
            continue
        cohort: CohortKey = (str(lottery), str(strategy), str(version))
        cohorts.setdefault(cohort, []).append((kind, execution, replacement))
        if (
            kind == "SUPERSEDE"
            and _is_non_empty_text(execution)
            and _is_non_empty_text(replacement)
        ):
            superseded.setdefault(cohort, []).append((str(execution), str(replacement)))

    has_cells_table = check_cells and _table_exists(connection, CELL_TABLE)
    replacements: dict[ExecutionKey, ExecutionKey] = {}
    effective: set[ExecutionKey] = set()

    for cohort, cohort_rows in cohorts.items():
        activations: list[str] = []
        chain_edges: list[tuple[str, str]] = []
        retired_markers: set[str] = set()
        valid = True

        for kind, execution, replacement in cohort_rows:
            if not _is_non_empty_text(execution):
                valid = False
                break
            execution_text = str(execution)
            if kind == "ACTIVATE":
                if replacement is not None:
                    valid = False
                    break
                activations.append(execution_text)
            elif kind == "SUPERSEDE":
                if not _is_non_empty_text(replacement):
                    valid = False
                    break
                replacement_text = str(replacement)
                if replacement_text == execution_text:
                    valid = False
                    break
                if replacement_text.startswith(RETIRED_EXECUTION_PREFIX):
                    expected_marker = f"{RETIRED_EXECUTION_PREFIX}{execution_text}"
                    if replacement_text != expected_marker or execution_text in retired_markers:
                        valid = False
                        break
                    retired_markers.add(execution_text)
                else:
                    chain_edges.append((execution_text, replacement_text))
            else:
                valid = False
                break

        if not valid or len(activations) != 1:
            continue

        root = activations[0]
        outgoing: dict[str, str] = {}
        incoming: dict[str, str] = {}
        nodes: set[str] = {root}
        for prior, replacement_text in chain_edges:
            if prior in outgoing or replacement_text in incoming:
                valid = False
                break
            outgoing[prior] = replacement_text
            incoming[replacement_text] = prior
            nodes.update((prior, replacement_text))

        if not valid or root in incoming:
            continue

        chain: list[str] = []
        visited: set[str] = set()
        cursor: str | None = root
        while cursor is not None:
            if cursor in visited:
                valid = False
                break
            visited.add(cursor)
            chain.append(cursor)
            cursor = outgoing.get(cursor)

        if not valid or visited != nodes:
            continue
        if retired_markers & visited:
            continue

        terminal = chain[-1]
        if has_cells_table:
            observed = {
                str(row[0])
                for row in connection.execute(
                    f"SELECT DISTINCT execution_version FROM {CELL_TABLE} "
                    "WHERE lottery_type=? AND strategy_id=? AND strategy_version=?",
                    cohort,
                )
            }
            if observed:
                if not observed.issubset(visited | retired_markers):
                    continue
                if terminal not in observed:
                    continue

        effective_key: ExecutionKey = (*cohort, terminal)
        effective.add(effective_key)
        for prior in (*chain[:-1], *sorted(retired_markers)):
            if prior == terminal:
                raise RuntimeError("refusing to mark effective terminal as removable")
            prior_key: ExecutionKey = (*cohort, prior)
            if prior_key == effective_key:
                raise RuntimeError("refusing to mark effective execution key as removable")
            replacements[prior_key] = effective_key

    if set(replacements) & effective:
        raise RuntimeError("removable candidate set overlaps effective executions")
    return replacements, effective, superseded


def lineage_states(
    connection: sqlite3.Connection,
) -> tuple[
    set[ExecutionKey],
    set[ExecutionKey],
    dict[CohortKey, list[tuple[str, str]]],
]:
    """Return removable retired executions, effective terminals, and supersession edges."""
    replacements, effective, superseded = resolve_removable_replacements(connection)
    return set(replacements), effective, superseded


def _rows(connection: sqlite3.Connection, table: str, cell_ids: list[str]) -> list[tuple[Any, ...]]:
    if not cell_ids:
        return []
    results: list[tuple[Any, ...]] = []
    for offset in range(0, len(cell_ids), 500):
        batch = cell_ids[offset : offset + 500]
        marks = ",".join("?" for _ in batch)
        results.extend(
            connection.execute(
                f"SELECT * FROM {_quote_identifier(table)} WHERE cell_identity IN ({marks})", batch
            )
        )
    return results


def _row_content_expression(connection: sqlite3.Connection, table: str, alias: str) -> str:
    columns = [
        str(row[1]) for row in connection.execute(f"PRAGMA table_info({_quote_identifier(table)})")
    ]
    if not columns:
        raise ValueError(f"table has no columns: {table}")
    return " + ".join(
        f"COALESCE(length(CAST({alias}.{_quote_identifier(column)} AS BLOB)),0)"
        for column in columns
    )


def _selected_rows_and_content_bytes(
    connection: sqlite3.Connection,
    table: str,
    cell_ids: list[str],
) -> tuple[int, int]:
    if not cell_ids:
        return 0, 0
    expression = _row_content_expression(connection, table, "t")
    row_count = 0
    content_bytes = 0
    for offset in range(0, len(cell_ids), 500):
        batch = cell_ids[offset : offset + 500]
        marks = ",".join("?" for _ in batch)
        count, size = connection.execute(
            f"SELECT COUNT(*),COALESCE(SUM({expression}),0) "
            f"FROM {_quote_identifier(table)} AS t WHERE cell_identity IN ({marks})",
            batch,
        ).fetchone()
        row_count += int(count)
        content_bytes += int(size)
    return row_count, content_bytes


def _deletion_footprint(
    connection: sqlite3.Connection,
    candidates: list[tuple[str, str, str, str]],
    child_tables: tuple[str, ...],
) -> tuple[int, int, int]:
    """Return deleted row count, UTF-8/blob payload bytes, and deleted cell count."""
    deleted_rows = 0
    content_bytes = 0
    deleted_cells = 0
    for key in candidates:
        cells = list(
            connection.execute(
                "SELECT * FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? "
                "AND strategy_version=? AND execution_version=? ORDER BY cell_identity",
                key,
            )
        )
        ids = [str(row[0]) for row in cells]
        deleted_cells += len(cells)
        deleted_rows += len(cells)
        for row in cells:
            content_bytes += sum(
                len(value) if isinstance(value, bytes) else len(str(value).encode("utf-8"))
                for value in row
                if value is not None
            )
        for table in child_tables:
            row_count, table_bytes = _selected_rows_and_content_bytes(connection, table, ids)
            deleted_rows += row_count
            content_bytes += table_bytes
    return deleted_rows, content_bytes, deleted_cells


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
    """Write one line per lottery/status with versions, cells, tickets, and stored value bytes."""
    output = _require_scratch_output(output)
    connection = _connect(database, read_only=True)
    try:
        _candidates, effective, superseded = lineage_states(connection)
        child_tables = _cell_child_tables(connection)
        cell_expression = _row_content_expression(connection, CELL_TABLE, "c")
        query = (
            "SELECT lottery_type,strategy_id,strategy_version,execution_version,COUNT(*),"
            f"SUM({cell_expression}) FROM replay_backfill_cells AS c "
            "GROUP BY lottery_type,strategy_id,strategy_version,execution_version"
        )
        aggregates: dict[tuple[str, str], list[int]] = {}
        versions: dict[tuple[str, str], set[tuple[str, str]]] = {}
        execution_versions: dict[
            tuple[str, str], set[tuple[str, str, str, str]]
        ] = {}
        total_versions: set[tuple[str, str, str]] = set()
        total_execution_versions: set[tuple[str, str, str, str]] = set()
        active_methods = {
            (lottery, strategy) for lottery, strategy, _version, _execution in effective
        }
        retired_versions = {
            (*cohort, prior) for cohort, edges in superseded.items() for prior, _target in edges
        }
        execution_totals: dict[tuple[str, str, str, str], list[int]] = {}
        for (
            lottery,
            strategy,
            version,
            execution,
            count,
            content_bytes,
        ) in connection.execute(query):
            identity = (str(lottery), str(strategy), str(version), str(execution))
            execution_totals[identity] = [int(count), 0, int(content_bytes or 0)]
        for table in child_tables:
            expression = _row_content_expression(connection, table, "t")
            ticket_count_expression = "COUNT(*)" if table == "replay_backfill_tickets" else "0"
            rows = connection.execute(
                "SELECT c.lottery_type,c.strategy_id,c.strategy_version,c.execution_version,"
                f"{ticket_count_expression},COALESCE(SUM({expression}),0) "
                f"FROM {_quote_identifier(table)} AS t JOIN replay_backfill_cells AS c "
                "USING(cell_identity) GROUP BY c.lottery_type,c.strategy_id,"
                "c.strategy_version,c.execution_version"
            )
            for lottery, strategy, version, execution, ticket_count, content_bytes in rows:
                totals = execution_totals[
                    (str(lottery), str(strategy), str(version), str(execution))
                ]
                totals[1] += int(ticket_count)
                totals[2] += int(content_bytes)
        for identity, values_for_execution in execution_totals.items():
            lottery, strategy, version, execution = identity
            count, count_tickets, content_bytes = values_for_execution
            state = (
                "retired"
                if identity in retired_versions
                else "active"
                if identity in effective
                else "unactivated_same_method_active"
                if (lottery, strategy) in active_methods
                else "unactivated_no_active_method"
            )
            key = (lottery, state)
            versions.setdefault(key, set()).add((str(strategy), str(version)))
            execution_versions.setdefault(key, set()).add(identity)
            total_versions.add((str(lottery), str(strategy), str(version)))
            total_execution_versions.add(identity)
            values = aggregates.setdefault(key, [0, 0, 0, 0])
            values[0] += count
            values[1] += count_tickets
            values[2] += content_bytes
            values[3] += 1
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_name(f".{output.name}.partial")
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                (
                    "lottery_type",
                    "lineage_state",
                    "strategy_version_count",
                    "execution_version_count",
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
                        len(execution_versions[(lottery, state)]),
                        values[0],
                        values[1],
                        values[2],
                    )
                )
            writer.writerow(
                (
                    "TOTAL",
                    "all_classified",
                    len(total_versions),
                    len(total_execution_versions),
                    sum(values[0] for values in aggregates.values()),
                    sum(values[1] for values in aggregates.values()),
                    sum(values[2] for values in aggregates.values()),
                )
            )
            writer.writerow(("TOTAL", "unclassified", 0, 0, 0, 0, 0))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output)
    finally:
        connection.close()


def _cell_count_for_execution(connection: sqlite3.Connection, key: ExecutionKey) -> int:
    if not _table_exists(connection, CELL_TABLE):
        return 0
    row = connection.execute(
        f"SELECT COUNT(*) FROM {CELL_TABLE} WHERE lottery_type=? "
        "AND strategy_id=? AND strategy_version=? AND execution_version=?",
        key,
    ).fetchone()
    return int(row[0]) if row is not None else 0


def export_candidates(
    database: Path,
    output: Path,
    lottery: str | None = None,
    *,
    include_empty: bool = False,
) -> tuple[int, int]:
    """Write removable retired execution candidates mapped to their effective terminal."""
    output = _require_scratch_output(output)
    connection = _connect(database, read_only=True)
    try:
        replacements, effective, _superseded = resolve_removable_replacements(connection)
        if set(replacements) & effective:
            raise RuntimeError("removable candidate set overlaps effective executions")
        selected = sorted(
            key for key in replacements if lottery is None or key[0] == lottery
        )
        rows_to_write: list[tuple[str, str, str, str, str, int]] = []
        non_empty_count = 0
        for key in selected:
            count = _cell_count_for_execution(connection, key)
            if count > 0:
                non_empty_count += 1
            if count > 0 or include_empty:
                effective_key = replacements[key]
                rows_to_write.append((*key, effective_key[3], count))
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_name(f".{output.name}.partial")
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                (
                    "lottery_type",
                    "strategy_id",
                    "strategy_version",
                    "execution_version",
                    "effective_execution_version",
                    "cell_count",
                )
            )
            writer.writerows(rows_to_write)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output)
        print(
            f"CANDIDATE_EXECUTIONS={len(selected)} "
            f"NON_EMPTY_CANDIDATES={non_empty_count} EFFECTIVE_SELECTED=0"
        )
        return len(selected), non_empty_count
    finally:
        connection.close()


def _archive_execution(
    source: sqlite3.Connection,
    key: ExecutionKey,
    path: Path,
    child_tables: tuple[str, ...],
    *,
    effective_replacement: ExecutionKey | None = None,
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
    metadata: dict[str, Any] = {
        "identity": list(key),
        "cell_count": len(cells),
        "row_count": len(records),
        "row_sha256": hashes,
        "archive_sha256": _file_sha256(path),
        "archive": path.name,
    }
    if effective_replacement is not None:
        metadata["effective_replacement"] = list(effective_replacement)
    return metadata


def slim(
    database: Path,
    output: Path,
    lottery: str | None,
    *,
    vacuum: bool = False,
) -> None:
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
        source = _connect(source_path, read_only=True)
        try:
            replacements, effective, _superseded = resolve_removable_replacements(source)
            candidates_with_cells = {
                key for key in replacements if lottery is None or key[0] == lottery
            }
            if candidates_with_cells & effective:
                raise RuntimeError("removable candidate set overlaps effective executions")
            candidates = {
                key
                for key in candidates_with_cells
                if source.execute(
                    "SELECT 1 FROM replay_backfill_cells WHERE lottery_type=? "
                    "AND strategy_id=? AND strategy_version=? AND execution_version=? LIMIT 1",
                    key,
                ).fetchone()
                is not None
            }
            child_tables = _cell_child_tables(source)
            deleted_rows, content_bytes, deleted_cells = _deletion_footprint(
                source, sorted(candidates), child_tables
            )
            page_size = int(source.execute("PRAGMA page_size").fetchone()[0])
        finally:
            source.close()
        mib = 1024**2
        gib = 1024**3
        # A byte of stored content may be archived and may dirty a COW page;
        # reserve one page per deleted row plus a fixed 64 MiB index/metadata margin.
        delete_bytes = 2 * content_bytes + deleted_rows * page_size + 64 * mib
        vacuum_bytes = source_path.stat().st_size + 2 * gib if vacuum else 0
        minimum_free = delete_bytes + vacuum_bytes
        free_bytes = shutil.disk_usage(output.parent).free
        print(
            "SPACE_PREFLIGHT_ALGORITHM=2*deleted_row_value_bytes "
            "+ deleted_row_count*page_size + 64MiB; "
            "--vacuum adds source_file_bytes + 2GiB"
        )
        print(
            f"SPACE_PREFLIGHT_DELETED_CELLS={deleted_cells} DELETED_ROWS={deleted_rows} "
            f"ROW_VALUE_BYTES={content_bytes} PAGE_SIZE={page_size}"
        )
        print(
            f"SPACE_PREFLIGHT_REQUIRED_BYTES={minimum_free} AVAILABLE_BYTES={free_bytes} "
            f"VACUUM={vacuum}"
        )
        if free_bytes < minimum_free:
            raise OSError(
                f"space preflight needs {minimum_free} bytes for selected deletions; "
                f"only {free_bytes} are available"
            )
        _clone_apfs(source_path, temporary_db)
        os.chmod(temporary_db, 0o644)
        connection = sqlite3.connect(temporary_db)
        try:
            replacements, effective, _superseded = resolve_removable_replacements(connection)
            selected = {key for key in replacements if lottery is None or key[0] == lottery}
            if selected & effective:
                raise RuntimeError("removable candidate set overlaps effective executions")
            candidates = sorted(
                key
                for key in selected
                if connection.execute(
                    "SELECT 1 FROM replay_backfill_cells WHERE lottery_type=? "
                    "AND strategy_id=? AND strategy_version=? AND execution_version=? LIMIT 1",
                    key,
                ).fetchone()
                is not None
            )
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
                item = _archive_execution(
                    connection,
                    key,
                    archive,
                    child_tables,
                    effective_replacement=replacements[key],
                )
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
                            f"DELETE FROM {_quote_identifier(table)} "
                            f"WHERE cell_identity IN ({marks})",
                            batch,
                        )
                    connection.execute(
                        f"DELETE FROM {_quote_identifier(CELL_TABLE)} "
                        f"WHERE cell_identity IN ({marks})",
                        batch,
                    )
                connection.commit()
            if vacuum:
                connection.execute("VACUUM")
            if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise RuntimeError("slim database integrity check failed")
            page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
            freelist_bytes = (
                int(connection.execute("PRAGMA freelist_count").fetchone()[0]) * page_size
            )
            output_bytes = temporary_db.stat().st_size
        finally:
            connection.close()
        manifest_path = bundle / "manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(staging_dir, output)
        print(
            f"SLIMMED_EXECUTIONS={len(candidates)} SLIMMED_CELLS={deleted_cells} "
            f"OUTPUT_BYTES={output_bytes} FREELIST_BYTES={freelist_bytes} VACUUM={vacuum}"
        )
    except BaseException:
        temporary_db.unlink(missing_ok=True)
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def restore(database: Path, bundle: Path, identity: tuple[str, str, str, str]) -> int:
    database = _require_scratch_output(database)
    bundle = _require_scratch_output(bundle)
    if not database.is_file():
        raise FileNotFoundError("restore target database does not exist")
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
        allowed_tables = {CELL_TABLE, *_cell_child_tables(connection)}
        if any(table not in allowed_tables for table in tables):
            raise ValueError("bundle names an unsupported child table")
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
            quoted = _quote_identifier(table)
            columns = [str(row[1]) for row in connection.execute(f"PRAGMA table_info({quoted})")]
            marks = ",".join("?" for _ in columns)
            connection.executemany(f"INSERT INTO {quoted} VALUES ({marks})", table_records)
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
    p_candidates = subparsers.add_parser("candidates")
    p_candidates.add_argument("database", type=Path)
    p_candidates.add_argument("--output", type=Path, required=True)
    p_candidates.add_argument("--lottery")
    p_candidates.add_argument("--include-empty", action="store_true")
    p_slim = subparsers.add_parser("slim")
    p_slim.add_argument("database", type=Path)
    p_slim.add_argument("--output", type=Path, required=True)
    p_slim.add_argument("--lottery")
    p_slim.add_argument("--vacuum", action="store_true")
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
        elif args.action == "candidates":
            export_candidates(
                args.database,
                args.output,
                args.lottery,
                include_empty=args.include_empty,
            )
        elif args.action == "slim":
            slim(args.database, args.output, args.lottery, vacuum=args.vacuum)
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
