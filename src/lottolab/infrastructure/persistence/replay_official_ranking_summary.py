"""Atomic, fail-closed summaries for official ranking read snapshots.

The summary is derived from a read-only ranking snapshot. Its file token is a
fast guard for the common unchanged-database case; any token, code, mode,
selection-end, or window change makes the entry unusable and the ordinary
reader rebuilds it. Per-strategy fingerprints are kept for audit and for
incremental rebuild reporting.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
import zlib
from collections.abc import Generator, Iterator, Mapping
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    SelectionBoundProjection,
    draw_upper_bound,
    selection_upper_bound,
)

SUMMARY_SCHEMA_VERSION = 1
SUMMARY_DIRECTORY_ENV = "LOTTOLAB_OFFICIAL_RANKING_SUMMARY_DIR"
SUMMARY_DISABLED_ENV = "LOTTOLAB_OFFICIAL_RANKING_SUMMARY_DISABLE"
_WINDOWS = frozenset({"FULL", "RECENT_750", "RECENT_300", "RECENT_50"})
_CELL_FINGERPRINT_BLOCK_ROWS = 300_000
_TICKET_FINGERPRINT_BLOCK_ROWS = 2_000_000
_TICKET_FINGERPRINT_BATCH_ROWS = 500
MAX_FINGERPRINT_WORKERS = 2
_MAX_FINGERPRINT_WORKERS = MAX_FINGERPRINT_WORKERS
_PARALLEL_FINGERPRINT_MIN_BYTES = 512 * 1024 * 1024
_STRATEGY_FINGERPRINT_BLOCKS = 8
_PARENT_WATCHDOG_POLL_SECONDS = 0.2
# Leave headroom below the 20,000-cell case where caching dominated peak memory.
_MAX_MATERIALIZED_SUMMARY_CELLS = 10_000


class RankingLoader(Protocol):
    def __call__(self) -> contextlib.AbstractContextManager[
        tuple[list[dict[str, Any]], Iterator[dict[str, Any]], tuple[Any, ...] | None]
    ]: ...


@dataclass
class SummaryMetrics:
    lottery_type: str
    window: str
    cache_hit: bool = False
    recomputed_versions: int = 0
    reused_versions: int = 0
    read_seconds: float = 0.0
    fingerprint_seconds: float = 0.0
    total_seconds: float = 0.0
    cache_bytes: int = 0
    database_token_changed: bool = False
    maximum_target_draw_id: str | None = None


class SummaryMetricsScope:
    def __init__(self) -> None:
        self.reports: list[SummaryMetrics] = []


_ACTIVE_METRICS: contextvars.ContextVar[SummaryMetricsScope | None] = contextvars.ContextVar(
    "official_ranking_summary_metrics", default=None
)
_ACTIVE_VERSION_FILTER: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar(
    "official_ranking_summary_version_filter", default=None
)


@contextlib.contextmanager
def collect_summary_metrics() -> Generator[SummaryMetricsScope]:
    """Collect cache timings for the current context, including async-safe callers."""
    scope = SummaryMetricsScope()
    token = _ACTIVE_METRICS.set(scope)
    try:
        yield scope
    finally:
        _ACTIVE_METRICS.reset(token)


def active_version_filter() -> frozenset[str] | None:
    """Return the per-version read plan active for the current cache rebuild."""
    return _ACTIVE_VERSION_FILTER.get()


def _json_roundtrip(value: object) -> object:
    """Normalize data through JSON before comparing or hashing persisted values."""
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _canonical_bytes(value: object) -> bytes:
    normalized = _json_roundtrip(value)
    return json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _project_root() -> Path:
    from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root

    return canonical_project_root()


def _summary_directory() -> Path | None:
    root = _project_root()
    scratch = (root / ".task-data" / "_scratch").resolve()
    requested = os.environ.get(SUMMARY_DIRECTORY_ENV)
    path = Path(requested).expanduser() if requested else scratch / "official-ranking-summary"
    try:
        resolved = path.resolve(strict=False)
        if not resolved.is_relative_to(scratch) or resolved == scratch:
            return None
        if "b649" in str(resolved).casefold() or any(
            part.casefold() == "lotterynew" for part in resolved.parts
        ):
            return None
        return resolved
    except (OSError, RuntimeError, ValueError):
        return None


def _is_disabled() -> bool:
    return os.environ.get(SUMMARY_DISABLED_ENV, "").strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _is_disposable_scratch_database(database: Path) -> bool:
    """Disposable copies under .task-data/_scratch never read or write shared summaries."""
    try:
        resolved = database.expanduser().resolve(strict=False)
        scratch = (_project_root() / ".task-data" / "_scratch").resolve(strict=False)
        return resolved.is_relative_to(scratch)
    except (OSError, RuntimeError, ValueError):
        return True


def _install_parent_watchdog(parent_pid: int) -> None:
    """Exit the worker process promptly if its parent dies (SIGTERM or SIGKILL)."""
    if os.getppid() != parent_pid:
        os._exit(1)

    def watch() -> None:
        while True:
            time.sleep(_PARENT_WATCHDOG_POLL_SECONDS)
            if os.getppid() != parent_pid:
                os._exit(1)

    thread = threading.Thread(target=watch, name="ranking-fingerprint-watchdog", daemon=True)
    thread.start()


def _find_cells_cohort_index(connection: sqlite3.Connection) -> str | None:
    """Return an index on replay_backfill_cells starting with (lottery_type, strategy_id)."""
    expected = ("lottery_type", "strategy_id", "strategy_version", "execution_version")
    fallback: str | None = None
    for index_row in connection.execute("PRAGMA index_list(replay_backfill_cells)"):
        index_name = cast(str, index_row[1])
        quoted = index_name.replace('"', '""')
        columns = tuple(
            cast(str, col_row[2])
            for col_row in connection.execute(f'PRAGMA index_info("{quoted}")')
        )
        if columns[:4] == expected:
            return index_name
        if fallback is None and columns[:2] == expected[:2]:
            fallback = index_name
    return fallback


def _distinct_lottery_strategies(
    connection: sqlite3.Connection, lottery_type: str
) -> list[str]:
    """Enumerate distinct strategy_ids for one lottery via equality-prefix index seeks."""
    index_name = _find_cells_cohort_index(connection)
    index_clause = (
        f'INDEXED BY "{index_name.replace(chr(34), chr(34) * 2)}"' if index_name else ""
    )
    found: list[str] = []
    row = connection.execute(
        f"SELECT strategy_id FROM replay_backfill_cells {index_clause} "
        "WHERE lottery_type=? ORDER BY strategy_id LIMIT 1",
        (lottery_type,),
    ).fetchone()
    while row is not None:
        last = cast(str, row[0])
        found.append(last)
        row = connection.execute(
            f"SELECT strategy_id FROM replay_backfill_cells {index_clause} "
            "WHERE lottery_type=? AND strategy_id>? ORDER BY strategy_id LIMIT 1",
            (lottery_type, last),
        ).fetchone()
    return found


def _distinct_run_cell_run_ids(connection: sqlite3.Connection) -> list[str]:
    """Enumerate distinct run_ids in replay_backfill_run_cells via PK skip-scan."""
    found: list[str] = []
    row = connection.execute(
        "SELECT run_id FROM replay_backfill_run_cells ORDER BY run_id LIMIT 1"
    ).fetchone()
    while row is not None:
        last = str(row[0])
        found.append(last)
        row = connection.execute(
            "SELECT run_id FROM replay_backfill_run_cells "
            "WHERE run_id>? ORDER BY run_id LIMIT 1",
            (last,),
        ).fetchone()
    return found


def _own_lottery_run_ids(
    connection: sqlite3.Connection, lottery_type: str, upper_bound: int | None
) -> list[str]:
    """Return run_ids whose manifest belongs to lottery_type (within upper_bound if set)."""
    if upper_bound is not None:
        manifest_query, manifest_params = _safe_manifest_query(lottery_type, upper_bound)
        return [str(row[0]) for row in connection.execute(manifest_query, manifest_params)]
    found: list[str] = []
    for (run_id, raw_manifest) in connection.execute(
        "SELECT run_id,manifest_json FROM replay_backfill_runs ORDER BY run_id"
    ):
        try:
            manifest_value: object = json.loads(raw_manifest)
        except (TypeError, ValueError):
            continue
        if (
            isinstance(manifest_value, dict)
            and cast(dict[str, object], manifest_value).get("lottery_type") == lottery_type
        ):
            found.append(str(run_id))
    return found


def _strategy_ranges(strategies: list[str], max_blocks: int) -> list[tuple[str, str]]:
    if not strategies:
        return []
    blocks = max(1, min(max_blocks, len(strategies)))
    chunk_size = (len(strategies) + blocks - 1) // blocks
    ranges: list[tuple[str, str]] = []
    for start in range(0, len(strategies), chunk_size):
        chunk = strategies[start : start + chunk_size]
        ranges.append((chunk[0], chunk[-1]))
    return ranges


def _source_exceeds_materialized_summary_limit(
    store: Any, lottery_type: str, upper_bound: int | None
) -> bool:
    """Keep large cell streams out of the JSON summary's in-memory cell list."""
    try:
        with contextlib.closing(_open_fingerprint_database(str(store.database))) as connection:
            # A custom snapshot loader can use a token-only SQLite database.
            # In that case there is no replay cell table to measure.
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='replay_backfill_cells'"
            ).fetchone() is None:
                return False
            if upper_bound is None:
                row = connection.execute(
                    "SELECT COUNT(*) FROM (SELECT 1 FROM replay_backfill_cells "
                    "WHERE lottery_type=? LIMIT ?)",
                    (lottery_type, _MAX_MATERIALIZED_SUMMARY_CELLS + 1),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT COUNT(*) FROM (SELECT 1 FROM replay_backfill_cells "
                    "WHERE lottery_type=? AND target_draw_id <> '' "
                    "AND target_draw_id NOT GLOB '*[^0-9]*' "
                    "AND CAST(target_draw_id AS INTEGER) BETWEEN 1 AND ? LIMIT ?)",
                    (lottery_type, upper_bound, _MAX_MATERIALIZED_SUMMARY_CELLS + 1),
                ).fetchone()
    except (AttributeError, OSError, sqlite3.Error, TypeError, ValueError):
        return True
    return row is None or type(row[0]) is not int or row[0] > _MAX_MATERIALIZED_SUMMARY_CELLS


def _file_stat(path: Path) -> tuple[int, int, int, int] | None:
    try:
        metadata = path.stat()
    except OSError:
        return None
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)


def _sqlite_change_counter(path: Path) -> int | None:
    try:
        with path.open("rb") as stream:
            header = stream.read(100)
    except OSError:
        return None
    if len(header) < 28 or header[:16] != b"SQLite format 3\x00":
        return None
    return int.from_bytes(header[24:28], "big")


def database_file_token(database: Path) -> dict[str, object] | None:
    """Return stable path/inode/size/mtime/change-counter and WAL identities."""
    try:
        resolved = database.expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    main_stat = _file_stat(resolved)
    change_counter = _sqlite_change_counter(resolved)
    if main_stat is None or change_counter is None:
        return None
    wal_path = Path(f"{resolved}-wal")
    wal_stat = _file_stat(wal_path)
    return {
        "database_path": str(resolved),
        "database_stat": list(main_stat),
        "sqlite_change_counter": change_counter,
        "wal_stat": None if wal_stat is None else list(wal_stat),
    }


def _reader_digest() -> str:
    source_root = Path(__file__).parent
    sources = (
        source_root / "replay_official_ranking_reads.py",
        source_root / "replay_official_ranking_summary.py",
        source_root / "replay_backfill_store.py",
        source_root / "replay_backfill_lineage.py",
        source_root.parent.parent / "application" / "holdout" / "promotion.py",
    )
    digest = hashlib.sha256()
    digest.update(b"summary-reader-v2\x00")
    for source in sources:
        digest.update(str(source.name).encode("utf-8") + b"\x00")
        digest.update(source.read_bytes())
    return digest.hexdigest()


def _context(
    store: Any,
    lottery_type: str,
    window: str,
    *,
    include_execution_lineage: bool,
    selection_projection: SelectionBoundProjection | None,
) -> dict[str, object]:
    if window not in _WINDOWS:
        raise ValueError("unsupported ranking window")
    try:
        read_mode = DrawReadMode(getattr(store, "ranking_read_mode", None))
    except (TypeError, ValueError) as exc:
        raise ValueError("unsupported ranking read mode") from exc
    if read_mode not in (DrawReadMode.EXPERIMENT, DrawReadMode.STANDARD):
        raise ValueError("ranking cannot use promotion read mode")
    configured_upper_bound = selection_upper_bound(lottery_type)
    if selection_projection is not None:
        if read_mode is not DrawReadMode.EXPERIMENT:
            raise ValueError("selection projection requires experiment read mode")
        upper_bound = selection_projection.verified_upper_bound(lottery_type)
        if upper_bound != configured_upper_bound:
            raise ValueError("selection projection upper bound conflicts with selection end")
    else:
        upper_bound = (
            draw_upper_bound(lottery_type, DrawReadMode.EXPERIMENT)
            if read_mode is DrawReadMode.EXPERIMENT
            else None
        )
    return {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "reader_sha256": _reader_digest(),
        "lottery_type": lottery_type,
        "window": window,
        "read_mode": read_mode.value,
        "selection_end": configured_upper_bound,
        "effective_upper_bound": upper_bound,
        "include_execution_lineage": include_execution_lineage,
    }


def _summary_path(
    directory: Path, context: Mapping[str, object], database_token: Mapping[str, object]
) -> Path:
    database_path = str(database_token["database_path"])
    database_digest = hashlib.sha256(database_path.encode()).hexdigest()[:20]
    lottery = str(context["lottery_type"]).lower()
    window = str(context["window"]).lower()
    mode = str(context["read_mode"]).lower()
    lineage = "lineage" if context["include_execution_lineage"] else "legacy"
    return directory / f"{database_digest}-{lottery}-{window}-{mode}-{lineage}.json"


def _lineage_to_json(lineage: tuple[Any, ...] | None) -> list[dict[str, object]] | None:
    if lineage is None:
        return None
    return [dataclasses.asdict(item) for item in lineage]


def _lineage_from_json(value: object) -> tuple[Any, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError("invalid cached lineage")
    from lottolab.infrastructure.persistence.replay_backfill_lineage import (
        ExecutionLineageResolution,
    )

    restored: list[ExecutionLineageResolution] = []
    for raw in cast(list[object], value):
        if not isinstance(raw, dict):
            raise ValueError("invalid cached lineage row")
        row = cast(dict[str, object], raw)
        cohort_key = row.get("cohort_key")
        observed = row.get("observed_execution_versions")
        lineage_versions = row.get("lineage_execution_versions")
        status = row.get("lineage_status")
        effective = row.get("effective_execution_version")
        reason = row.get("reason")
        cohort_items = cast(list[object], cohort_key) if isinstance(cohort_key, list) else []
        observed_items = cast(list[object], observed) if isinstance(observed, list) else []
        lineage_items = (
            cast(list[object], lineage_versions) if isinstance(lineage_versions, list) else []
        )
        if (
            len(cohort_items) != 3
            or not all(isinstance(part, str) for part in cohort_items)
            or not isinstance(observed, list)
            or not all(isinstance(part, str) for part in observed_items)
            or not isinstance(lineage_versions, list)
            or not all(isinstance(part, str) for part in lineage_items)
            or status not in ("RESOLVED", "AMBIGUOUS")
            or (effective is not None and not isinstance(effective, str))
            or not isinstance(reason, str)
        ):
            raise ValueError("invalid cached lineage fields")
        restored.append(
            ExecutionLineageResolution(
                cohort_key=cast(tuple[str, str, str], tuple(cast(list[str], cohort_key))),
                observed_execution_versions=tuple(cast(list[str], observed)),
                lineage_execution_versions=tuple(cast(list[str], lineage_versions)),
                lineage_status=cast(Any, status),
                effective_execution_version=effective,
                reason=reason,
            )
        )
    return tuple(restored)


def _version_fingerprints(
    targets: list[dict[str, object]],
    cells: list[dict[str, object]],
    lineage: tuple[Any, ...] | None,
) -> dict[str, str]:
    run_versions: dict[str, set[str]] = {}
    grouped_cells: dict[str, list[dict[str, object]]] = {}
    unkeyed: list[dict[str, object]] = []
    for cell in cells:
        strategy_id = cell.get("strategy_id")
        strategy_version = cell.get("strategy_version")
        if isinstance(strategy_id, str) and isinstance(strategy_version, str):
            key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
            grouped_cells.setdefault(key, []).append(cell)
            run_id = cell.get("run_id")
            if isinstance(run_id, str):
                run_versions.setdefault(run_id, set()).add(key)
        else:
            unkeyed.append(cell)
    targets_by_key: dict[str, list[dict[str, object]]] = {}
    for target in targets:
        run_id = target.get("run_id")
        target_keys: set[str] = (
            run_versions.get(run_id, set()) if isinstance(run_id, str) else set()
        )
        if not target_keys:
            target_keys = {"__unattributed_targets__"}
        for key in target_keys:
            targets_by_key.setdefault(key, []).append(target)
    lineage_by_key: dict[str, list[dict[str, object]]] = {}
    if lineage is not None:
        for item in lineage:
            key_value: object = getattr(item, "cohort_key", None)
            if not isinstance(key_value, tuple):
                continue
            cohort_items = cast(tuple[object, ...], key_value)
            if len(cohort_items) != 3 or not all(isinstance(part, str) for part in cohort_items):
                continue
            cohort_key = cast(tuple[str, str, str], cohort_items)
            _, strategy_id, strategy_version = cohort_key
            key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
            lineage_by_key.setdefault(key, []).append(dataclasses.asdict(item))
    keys = set(grouped_cells) | set(targets_by_key) | set(lineage_by_key)
    fingerprints: dict[str, str] = {}
    for key in sorted(keys):
        contribution = {
            "targets": targets_by_key.get(key, []),
            "cells": grouped_cells.get(key, []),
            "lineage": lineage_by_key.get(key, []),
        }
        fingerprints[key] = hashlib.sha256(_canonical_bytes(contribution)).hexdigest()
    if unkeyed:
        fingerprints["__unkeyed__"] = hashlib.sha256(_canonical_bytes(unkeyed)).hexdigest()
    return fingerprints


def _update_fingerprint(
    fingerprints: dict[str, Any], key: str, category: str, row: tuple[object, ...]
) -> None:
    _add_fingerprint_row_hash(fingerprints, key, category, _fingerprint_row_hash(category, row))


def _fingerprint_row_hash(category: str, row: tuple[object, ...]) -> int:
    if any(isinstance(value, (dict, list)) for value in row):
        normalized_row = cast(tuple[object, ...], _json_roundtrip(row))
    else:
        normalized_row = row
    encoded = repr(normalized_row).encode("utf-8")
    return int.from_bytes(
        hashlib.blake2b(category.encode("ascii") + b"\x00" + encoded, digest_size=8).digest(),
        "big",
    )


def _add_fingerprint_row_hash(
    fingerprints: dict[str, Any], key: str, category: str, row_hash: int
) -> None:
    state = fingerprints.setdefault(key, {})
    category_state = state.setdefault(category, [0, 0])
    category_state[0] += 1
    category_state[1] = (category_state[1] + row_hash) & ((1 << 64) - 1)


def _finish_partition_fingerprint(value: object) -> str:
    if hasattr(value, "hexdigest"):
        return cast(Any, value).hexdigest()
    if not isinstance(value, dict):
        raise ValueError("invalid fingerprint accumulator")
    state = cast(dict[str, list[int]], value)
    digest = hashlib.sha256()
    for category in sorted(state):
        count, total = state[category]
        digest.update(category.encode("ascii") + b"\x00")
        digest.update(count.to_bytes(8, "big"))
        digest.update(total.to_bytes(8, "big"))
    return digest.hexdigest()


def _fingerprint_cell_strategy_block(
    connection: sqlite3.Connection,
    lottery_type: str,
    upper_bound: int | None,
    strategy_start: str,
    strategy_end: str,
) -> dict[str, str]:
    bound_clause = (
        " AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?"
        if upper_bound is not None
        else ""
    )
    bound_values: tuple[object, ...] = () if upper_bound is None else (upper_bound,)
    index_name = _find_cells_cohort_index(connection)
    index_clause = (
        f'INDEXED BY "{index_name.replace(chr(34), chr(34) * 2)}"' if index_name else ""
    )
    hashers: dict[str, Any] = {}
    for row in connection.execute(
        "SELECT c.cell_identity,c.lottery_type,c.strategy_id,c.strategy_version,"
        "c.execution_version,c.dataset_identity,c.target_draw_id,c.target_draw_date,"
        "c.execution_status,c.result_identity,c.attempts "
        f"FROM replay_backfill_cells c {index_clause} "
        "WHERE c.lottery_type=? AND c.strategy_id>=? AND c.strategy_id<=?" + bound_clause,
        (lottery_type, strategy_start, strategy_end, *bound_values),
    ):
        _cell_identity, _cell_lottery, strategy_id, strategy_version = row[:4]
        method_key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
        _update_fingerprint(hashers, method_key, "cell", (row[0], row[1], *row[4:]))
    return {key: _finish_partition_fingerprint(value) for key, value in hashers.items()}


def _fingerprint_ticket_strategy_block(
    connection: sqlite3.Connection,
    lottery_type: str,
    upper_bound: int | None,
    strategy_start: str,
    strategy_end: str,
) -> dict[str, str]:
    """Visit each own-lottery cell at most once via its unique index, with no temp sort."""
    bound_clause = (
        " AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?"
        if upper_bound is not None
        else ""
    )
    bound_values: tuple[object, ...] = () if upper_bound is None else (upper_bound,)
    index_name = _find_cells_cohort_index(connection)
    index_clause = (
        f'INDEXED BY "{index_name.replace(chr(34), chr(34) * 2)}"' if index_name else ""
    )
    cursor = connection.execute(
        "SELECT c.strategy_id,c.strategy_version,t.cell_identity,t.ticket_position,"
        "t.main_numbers_json,t.special_numbers_json,t.main_hit_count,t.special_hit,t.prize_tier "
        f"FROM replay_backfill_cells AS c {index_clause} "
        "JOIN replay_backfill_tickets AS t ON t.cell_identity=c.cell_identity "
        "WHERE c.lottery_type=? AND c.strategy_id>=? AND c.strategy_id<=?" + bound_clause,
        (lottery_type, strategy_start, strategy_end, *bound_values),
    )
    hashers: dict[str, Any] = {}
    digests: dict[str, Any] = {}
    pending_rows: dict[str, list[tuple[object, ...]]] = {}

    def flush(key: str) -> None:
        rows = pending_rows[key]
        if rows:
            digests.setdefault(key, hashlib.blake2b(digest_size=16)).update(
                repr(rows).encode("utf-8")
            )
            rows.clear()

    while rows := cursor.fetchmany(5000):
        for row in rows:
            strategy_id, strategy_version = row[:2]
            if not isinstance(strategy_id, str) or not isinstance(strategy_version, str):
                key = "__unlinked__"
            else:
                key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
            method_rows = pending_rows.setdefault(key, [])
            method_rows.append(tuple(row[2:]))
            if len(method_rows) >= _TICKET_FINGERPRINT_BATCH_ROWS:
                flush(key)
    for key in pending_rows:
        flush(key)
    for key, digest in digests.items():
        _update_fingerprint(hashers, key, "ticket_strategy_block", (digest.hexdigest(),))
    return {key: _finish_partition_fingerprint(value) for key, value in hashers.items()}


def _fingerprint_run_cell_runs_block(
    connection: sqlite3.Connection,
    lottery_type: str,
    upper_bound: int | None,
    run_ids: list[str],
) -> dict[str, str]:
    bound_clause = (
        " AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?"
        if upper_bound is not None
        else ""
    )
    bound_values: tuple[object, ...] = () if upper_bound is None else (upper_bound,)
    accumulators: dict[str, list[int]] = {}
    linked_cell_ids: set[object] = set()
    for run_id in run_ids:
        cursor = connection.execute(
            "SELECT r.run_id,r.cell_identity,c.strategy_id,c.strategy_version "
            "FROM replay_backfill_run_cells AS r "
            "JOIN replay_backfill_cells AS c ON c.cell_identity=r.cell_identity "
            "WHERE r.run_id=? AND c.lottery_type=?" + bound_clause + " ORDER BY r.cell_identity",
            (run_id, lottery_type, *bound_values),
        )
        for found_run_id, cell_identity, strategy_id, strategy_version in cursor:
            if isinstance(strategy_id, str) and isinstance(strategy_version, str):
                key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
            else:
                key = "__unkeyed__"
            linked_cell_ids.add(cell_identity)
            row_hash = _fingerprint_row_hash("run_cell", (found_run_id, cell_identity))
            acc = accumulators.setdefault(key, [0, 0])
            acc[0] += 1
            acc[1] = (acc[1] + row_hash) & ((1 << 64) - 1)
    result = {
        key: json.dumps(acc, separators=(",", ":")) for key, acc in accumulators.items()
    }
    result["__linked_cell_ids__"] = json.dumps(list(linked_cell_ids), separators=(",", ":"))
    return result


def _fingerprint_cell_block(
    connection: sqlite3.Connection,
    lottery_type: str,
    upper_bound: int | None,
    rowid_start: int,
    rowid_end: int,
) -> dict[str, str]:
    bound_clause = (
        " AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?"
        if upper_bound is not None
        else ""
    )
    bound_values: tuple[object, ...] = () if upper_bound is None else (upper_bound,)
    hashers: dict[str, Any] = {}
    for row in connection.execute(
        "SELECT c.cell_identity,c.lottery_type,c.strategy_id,c.strategy_version,"
        "c.execution_version,c.dataset_identity,c.target_draw_id,c.target_draw_date,"
        "c.execution_status,c.result_identity,c.attempts "
        "FROM replay_backfill_cells c NOT INDEXED "
        "WHERE c.rowid>=? AND c.rowid<? AND c.lottery_type=?" + bound_clause,
        (rowid_start, rowid_end, lottery_type, *bound_values),
    ):
        _cell_identity, _cell_lottery, strategy_id, strategy_version = row[:4]
        method_key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
        _update_fingerprint(hashers, method_key, "cell", (row[0], row[1], *row[4:]))
    return {key: _finish_partition_fingerprint(value) for key, value in hashers.items()}


def _fingerprint_ticket_block(
    connection: sqlite3.Connection,
    lottery_type: str,
    upper_bound: int | None,
    rowid_start: int,
    rowid_end: int,
) -> dict[str, str]:
    bound_clause = (
        " AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?"
        if upper_bound is not None
        else ""
    )
    bound_values: tuple[object, ...] = () if upper_bound is None else (upper_bound,)
    cursor = connection.execute(
        "SELECT c.strategy_id,c.strategy_version,t.cell_identity,t.ticket_position,"
        "t.main_numbers_json,t.special_numbers_json,t.main_hit_count,t.special_hit,t.prize_tier "
        "FROM replay_backfill_cells AS c "
        "JOIN replay_backfill_tickets AS t ON t.cell_identity=c.cell_identity "
        "WHERE c.lottery_type=? AND t.rowid>=? AND t.rowid<?" + bound_clause + " ORDER BY t.rowid",
        (lottery_type, rowid_start, rowid_end, *bound_values),
    )
    hashers: dict[str, Any] = {}
    digests: dict[str, Any] = {}
    pending_rows: dict[str, list[tuple[object, ...]]] = {}

    def flush(key: str) -> None:
        rows = pending_rows[key]
        if rows:
            digests.setdefault(key, hashlib.blake2b(digest_size=16)).update(
                repr(rows).encode("utf-8")
            )
            rows.clear()

    while rows := cursor.fetchmany(5000):
        for row in rows:
            strategy_id, strategy_version = row[:2]
            if not isinstance(strategy_id, str) or not isinstance(strategy_version, str):
                key = "__unlinked__"
            else:
                key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
            method_rows = pending_rows.setdefault(key, [])
            method_rows.append(tuple(row[2:]))
            if len(method_rows) >= _TICKET_FINGERPRINT_BATCH_ROWS:
                flush(key)
    for key in pending_rows:
        flush(key)
    for key, digest in digests.items():
        _update_fingerprint(
            hashers, key, "ticket_block", (rowid_start, digest.hexdigest())
        )
    return {key: _finish_partition_fingerprint(value) for key, value in hashers.items()}


def _fingerprint_unlinked_cells_and_tickets(
    connection: sqlite3.Connection,
    lottery_type: str,
    upper_bound: int | None,
    linked_cell_ids: set[object],
    own_run_ids: set[str] | None = None,
) -> dict[str, str]:
    bound_clause = (
        " AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?"
        if upper_bound is not None
        else ""
    )
    bound_values: tuple[object, ...] = () if upper_bound is None else (upper_bound,)
    hashers: dict[str, Any] = {}
    candidate_rows: dict[object, tuple[object, ...]] = {}
    sentinel_cell_ids: list[object] = []
    for row in connection.execute(
        "SELECT c.cell_identity,c.lottery_type,c.strategy_id,c.strategy_version,"
        "c.execution_version,c.dataset_identity,c.target_draw_id,c.target_draw_date,"
        "c.execution_status,c.result_identity,c.attempts "
        "FROM replay_backfill_cells c WHERE c.lottery_type=?" + bound_clause,
        (lottery_type, *bound_values),
    ):
        cell_identity, _cell_lottery, strategy_id, strategy_version = row[:4]
        is_unlinked = cell_identity not in linked_cell_ids
        if is_unlinked:
            candidate_rows[cell_identity] = tuple(row)
        elif not isinstance(strategy_id, str) or not isinstance(strategy_version, str):
            sentinel_cell_ids.append(cell_identity)

    if candidate_rows and own_run_ids is not None:
        other_run_ids = [
            run_id
            for run_id in _distinct_run_cell_run_ids(connection)
            if run_id not in own_run_ids
        ]
        if other_run_ids:
            candidate_ids = [str(cid) for cid in candidate_rows]
            for other_run_id in other_run_ids:
                for start in range(0, len(candidate_ids), 500):
                    chunk = candidate_ids[start : start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    for (found_id,) in connection.execute(
                        "SELECT cell_identity FROM replay_backfill_run_cells "
                        f"WHERE run_id=? AND cell_identity IN ({placeholders})",
                        (other_run_id, *chunk),
                    ):
                        linked_cell_ids.add(found_id)
                        row_tuple = candidate_rows.get(found_id)
                        if row_tuple is not None:
                            sid, sv = row_tuple[2], row_tuple[3]
                            key = (
                                json.dumps([sid, sv], separators=(",", ":"))
                                if isinstance(sid, str) and isinstance(sv, str)
                                else "__unkeyed__"
                            )
                            _update_fingerprint(hashers, key, "run_cell", (other_run_id, found_id))
            for found_id in list(candidate_rows):
                if found_id in linked_cell_ids:
                    row_tuple = candidate_rows.pop(found_id)
                    if not isinstance(row_tuple[2], str) or not isinstance(row_tuple[3], str):
                        sentinel_cell_ids.append(found_id)

    for cell_identity, row_tuple in candidate_rows.items():
        _update_fingerprint(hashers, "__unlinked__", "cell", row_tuple)
        sentinel_cell_ids.append(cell_identity)

    ticket_digest = hashlib.blake2b(digest_size=16)
    pending_rows: list[tuple[object, ...]] = []
    for cell_identity in sentinel_cell_ids:
        is_unlinked = int(cell_identity not in linked_cell_ids)
        cursor = connection.execute(
            "SELECT ticket_position,main_numbers_json,special_numbers_json,main_hit_count,"
            "special_hit,prize_tier FROM replay_backfill_tickets "
            "WHERE cell_identity=? ORDER BY ticket_position",
            (cell_identity,),
        )
        while rows := cursor.fetchmany(5000):
            pending_rows.extend((is_unlinked, cell_identity, *row) for row in rows)
            if len(pending_rows) >= _TICKET_FINGERPRINT_BATCH_ROWS:
                ticket_digest.update(repr(pending_rows).encode("utf-8"))
                pending_rows.clear()
    if pending_rows:
        ticket_digest.update(repr(pending_rows).encode("utf-8"))
    if sentinel_cell_ids:
        _update_fingerprint(
            hashers, "__unlinked__", "unlinked_ticket_rows", (ticket_digest.hexdigest(),)
        )
    return {key: _finish_partition_fingerprint(value) for key, value in hashers.items()}


def _fingerprint_run_cell_block(
    connection: sqlite3.Connection,
    lottery_type: str,
    upper_bound: int | None,
    rowid_start: int,
    rowid_end: int,
) -> dict[str, str]:
    bound_clause = (
        " AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?"
        if upper_bound is not None
        else ""
    )
    bound_values: tuple[object, ...] = () if upper_bound is None else (upper_bound,)
    cursor = connection.execute(
        "SELECT r.run_id,r.cell_identity,c.strategy_id,c.strategy_version "
        "FROM replay_backfill_run_cells AS r NOT INDEXED "
        "CROSS JOIN replay_backfill_cells AS c "
        "WHERE r.rowid>=? AND r.rowid<? AND c.cell_identity=r.cell_identity "
        "AND c.lottery_type=?" + bound_clause + " ORDER BY r.rowid",
        (rowid_start, rowid_end, lottery_type, *bound_values),
    )
    hashers: dict[str, Any] = {}
    linked_cell_ids: set[object] = set()
    for run_id, cell_identity, strategy_id, strategy_version in cursor:
        if isinstance(strategy_id, str) and isinstance(strategy_version, str):
            key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
        else:
            key = "__unkeyed__"
        linked_cell_ids.add(cell_identity)
        _update_fingerprint(hashers, key, "run_cell", (run_id, cell_identity))
    result = {key: _finish_partition_fingerprint(value) for key, value in hashers.items()}
    result["__linked_cell_ids__"] = json.dumps(list(linked_cell_ids), separators=(",", ":"))
    return result


def _fingerprint_execution_lineage_block(
    connection: sqlite3.Connection,
    lottery_type: str,
    rowid_start: int,
    rowid_end: int,
) -> dict[str, str]:
    cursor = connection.execute(
        "SELECT strategy_id,strategy_version,decision_type,execution_version,"
        "replacement_execution_version,decision_actor,decision_basis,source_locator,"
        "source_sha256,source_timestamp,recorded_at "
        "FROM replay_backfill_execution_lineage "
        "WHERE rowid>=? AND rowid<? AND lottery_type=? ORDER BY rowid",
        (rowid_start, rowid_end, lottery_type),
    )
    digests: dict[str, Any] = {}
    pending_rows: dict[str, list[tuple[object, ...]]] = {}

    def flush(key: str) -> None:
        rows = pending_rows[key]
        if rows:
            digests.setdefault(key, hashlib.blake2b(digest_size=16)).update(
                repr(rows).encode("utf-8")
            )
            rows.clear()

    while rows := cursor.fetchmany(5000):
        for row in rows:
            strategy_id, strategy_version = row[:2]
            if isinstance(strategy_id, str) and isinstance(strategy_version, str):
                key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
            else:
                key = "__unkeyed__"
            method_rows = pending_rows.setdefault(key, [])
            method_rows.append(tuple(row[2:]))
            if len(method_rows) >= _TICKET_FINGERPRINT_BATCH_ROWS:
                flush(key)
    for key in pending_rows:
        flush(key)
    hashers: dict[str, Any] = {}
    for key, digest in digests.items():
        _update_fingerprint(
            hashers, key, "execution_lineage_block", (rowid_start, digest.hexdigest())
        )
    return {key: _finish_partition_fingerprint(value) for key, value in hashers.items()}


def _open_fingerprint_database(database: str) -> sqlite3.Connection:
    uri = Path(database).resolve(strict=True).as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def _safe_manifest_query(
    lottery_type: str, upper_bound: int | None
) -> tuple[str, tuple[object, ...]]:
    if upper_bound is None:
        return (
            "SELECT run_id,manifest_json,expected_cells,created_at "
            "FROM replay_backfill_runs ORDER BY run_id",
            (),
        )
    return (
        "SELECT run_id,manifest_json,expected_cells,created_at FROM replay_backfill_runs "
        "WHERE CASE WHEN json_valid(manifest_json) THEN "
        "json_extract(manifest_json,'$.lottery_type')=? "
        "AND json_type(manifest_json,'$.target_draw_ids')='array' "
        "AND NOT EXISTS (SELECT 1 FROM json_each(manifest_json,'$.target_draw_ids') "
        "WHERE typeof(value)!='text' OR value='' OR value GLOB '*[^0-9]*' "
        "OR CAST(value AS INTEGER)>?) "
        "AND (json_type(manifest_json,'$.targets') IS NULL OR "
        "json_type(manifest_json,'$.targets')='array') "
        "AND NOT EXISTS (SELECT 1 FROM json_each(manifest_json,'$.targets') "
        "WHERE json_type(value,'$.draw_number') IS NOT 'text' "
        "OR json_extract(value,'$.draw_number')='' "
        "OR json_extract(value,'$.draw_number') GLOB '*[^0-9]*' "
        "OR CAST(json_extract(value,'$.draw_number') AS INTEGER)>?) "
        "AND (json_type(manifest_json,'$.source_targets') IS NULL OR "
        "json_type(manifest_json,'$.source_targets')='array') "
        "AND NOT EXISTS (SELECT 1 FROM json_each(manifest_json,'$.source_targets') "
        "WHERE json_type(value,'$.draw_number') IS NOT 'text' "
        "OR json_extract(value,'$.draw_number')='' "
        "OR json_extract(value,'$.draw_number') GLOB '*[^0-9]*' "
        "OR CAST(json_extract(value,'$.draw_number') AS INTEGER)>?) "
        "ELSE 0 END ORDER BY run_id",
        (lottery_type, upper_bound, upper_bound, upper_bound),
    )


def _fingerprint_partition(
    arguments: tuple[str, str, int | None, str] | tuple[str, str, int | None, str, int | None],
) -> dict[str, str]:
    if len(arguments) == 5:
        database, lottery_type, upper_bound, partition, parent_pid = arguments
    else:
        database, lottery_type, upper_bound, partition = arguments
        parent_pid = None
    if parent_pid is not None and os.getppid() != parent_pid:
        os._exit(1)
    connection = _open_fingerprint_database(database)
    if parent_pid is not None:
        connection.set_progress_handler(lambda: int(os.getppid() != parent_pid), 10_000)
    hashers: dict[str, Any] = {}
    bound_clause = (
        " AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?"
        if upper_bound is not None
        else ""
    )
    bound_values: tuple[object, ...] = () if upper_bound is None else (upper_bound,)
    try:
        if partition.startswith("cell-strategy-block:"):
            strategy_start, strategy_end = cast(
                list[str], json.loads(partition.removeprefix("cell-strategy-block:"))
            )
            return _fingerprint_cell_strategy_block(
                connection, lottery_type, upper_bound, strategy_start, strategy_end
            )
        elif partition.startswith("ticket-strategy-block:"):
            strategy_start, strategy_end = cast(
                list[str], json.loads(partition.removeprefix("ticket-strategy-block:"))
            )
            return _fingerprint_ticket_strategy_block(
                connection, lottery_type, upper_bound, strategy_start, strategy_end
            )
        elif partition.startswith("run-cell-runs-block:"):
            run_ids = cast(
                list[str], json.loads(partition.removeprefix("run-cell-runs-block:"))
            )
            return _fingerprint_run_cell_runs_block(
                connection, lottery_type, upper_bound, run_ids
            )
        elif partition.startswith("cell-block:"):
            _, raw_start, raw_end = partition.split(":", maxsplit=2)
            return _fingerprint_cell_block(
                connection,
                lottery_type,
                upper_bound,
                int(raw_start),
                int(raw_end),
            )
        elif partition.startswith("ticket-block:"):
            _, raw_start, raw_end = partition.split(":", maxsplit=2)
            return _fingerprint_ticket_block(
                connection,
                lottery_type,
                upper_bound,
                int(raw_start),
                int(raw_end),
            )
        elif partition.startswith("run-cell-block:"):
            _, raw_start, raw_end = partition.split(":", maxsplit=2)
            return _fingerprint_run_cell_block(
                connection,
                lottery_type,
                upper_bound,
                int(raw_start),
                int(raw_end),
            )
        elif partition.startswith("execution-lineage-block:"):
            _, raw_start, raw_end = partition.split(":", maxsplit=2)
            return _fingerprint_execution_lineage_block(
                connection, lottery_type, int(raw_start), int(raw_end)
            )
        elif partition == "runs-targets-inventory":
            run_methods: dict[str, set[str]] = {}
            manifest_query, manifest_parameters = _safe_manifest_query(lottery_type, upper_bound)
            safe_runs: set[str] = set()
            run_rows: list[tuple[object, ...]] = []
            for row in connection.execute(manifest_query, manifest_parameters):
                run_id, raw_manifest, expected_cells, created_at = row
                try:
                    manifest_value: object = json.loads(raw_manifest)
                except (TypeError, ValueError):
                    manifest_value = None
                if not isinstance(manifest_value, dict):
                    _update_fingerprint(hashers, "__unkeyed__", "run", tuple(row))
                    continue
                manifest = cast(dict[str, object], manifest_value)
                if manifest.get("lottery_type") != lottery_type:
                    _update_fingerprint(hashers, "__unkeyed__", "run", tuple(row))
                    continue
                safe_runs.add(str(run_id))
                strategies = manifest.get("strategies")
                if isinstance(strategies, list):
                    for strategy_value in cast(list[object], strategies):
                        if not isinstance(strategy_value, dict):
                            continue
                        strategy = cast(dict[str, object], strategy_value)
                        strategy_id = strategy.get("strategy_id")
                        strategy_version = strategy.get("strategy_version")
                        if isinstance(strategy_id, str) and isinstance(strategy_version, str):
                            key = json.dumps(
                                [strategy_id, strategy_version], separators=(",", ":")
                            )
                            run_methods.setdefault(str(run_id), set()).add(key)
                        else:
                            _update_fingerprint(
                                hashers,
                                "__unkeyed__",
                                "manifest_strategy",
                                (cast(object, strategy_value),),
                            )
                run_rows.append((str(run_id), raw_manifest, expected_cells, created_at))
            inventory_rows: dict[str, list[tuple[object, ...]]] = {}
            for row in connection.execute(
                "SELECT run_id,strategy_id,strategy_version,display_name,lifecycle_status,"
                "data_status,source_kind,executable,available_target_count,training_status,"
                "source_identity FROM replay_backfill_strategy_inventory WHERE lottery_type=? "
                "ORDER BY run_id,strategy_id,strategy_version",
                (lottery_type,),
            ):
                run_id, strategy_id, strategy_version, *inventory_values = row
                key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
                if isinstance(strategy_id, str) and isinstance(strategy_version, str):
                    run_methods.setdefault(str(run_id), set()).add(key)
                    inventory_rows.setdefault(key, []).append((str(run_id), *inventory_values))
                else:
                    _update_fingerprint(
                        hashers,
                        "__unkeyed__",
                        "inventory",
                        (str(run_id), strategy_id, strategy_version, *inventory_values),
                    )
            membership_query = (
                "SELECT r.run_id,c.strategy_id,c.strategy_version "
                "FROM replay_backfill_run_cells AS r "
                "JOIN replay_backfill_cells AS c ON c.cell_identity=r.cell_identity "
                "WHERE r.run_id=? AND c.lottery_type=?" + bound_clause
            )
            for safe_run_id in sorted(safe_runs):
                for run_id, strategy_id, strategy_version in connection.execute(
                    membership_query, (safe_run_id, lottery_type, *bound_values)
                ):
                    key = json.dumps([strategy_id, strategy_version], separators=(",", ":"))
                    run_methods.setdefault(str(run_id), set()).add(key)
            for key, rows in inventory_rows.items():
                for row in rows:
                    _update_fingerprint(hashers, key, "inventory", row)
            for row in run_rows:
                run_id = str(row[0])
                method_keys = run_methods.get(run_id, set())
                if not method_keys:
                    _update_fingerprint(hashers, "__unkeyed__", "run", row)
                for key in method_keys:
                    _update_fingerprint(hashers, key, "run", row)
            target_query = (
                "SELECT run_id,lottery_type,target_draw_id,target_draw_date,"
                "actual_main_numbers_json,actual_special_numbers_json,source_identity "
                "FROM replay_backfill_targets WHERE lottery_type=?"
            )
            target_parameters: tuple[object, ...] = (lottery_type,)
            if upper_bound is not None:
                target_query += (
                    " AND target_draw_id<>'' AND target_draw_id NOT GLOB '*[^0-9]*' "
                    "AND CAST(target_draw_id AS INTEGER)<=?"
                )
                target_parameters += (upper_bound,)
            for row in connection.execute(target_query, target_parameters):
                run_id, *target_values = row
                if str(run_id) not in safe_runs:
                    _update_fingerprint(hashers, "__unkeyed__", "target", tuple(row))
                    continue
                method_keys = run_methods.get(str(run_id), set())
                if not method_keys:
                    _update_fingerprint(hashers, "__unkeyed__", "target", tuple(row))
                for key in method_keys:
                    _update_fingerprint(hashers, key, "target", tuple(target_values))
        elif partition == "lineage-schema":
            schema_digest = hashlib.sha256()
            for name, sql in connection.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ):
                encoded = json.dumps((name, sql), ensure_ascii=False, separators=(",", ":"))
                schema_digest.update(encoded.encode("utf-8"))
            for table_name in (
                "replay_backfill_schema",
                "replay_backfill_lineage_schema",
                "replay_backfill_execution_lineage_schema",
            ):
                exists = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,),
                ).fetchone()
                if exists is None:
                    continue
                for schema_row in connection.execute(f"SELECT * FROM {table_name}"):
                    schema_values = tuple(schema_row)
                    schema_digest.update(
                        json.dumps(
                            schema_values, ensure_ascii=False, separators=(",", ":")
                        ).encode("utf-8")
                    )
                    _update_fingerprint(
                        hashers, "__unkeyed__", "schema_row", schema_values
                    )
            hashers["__schema__"] = schema_digest
            _update_fingerprint(
                hashers, "__unkeyed__", "schema_ddl", (schema_digest.hexdigest(),)
            )
        else:
            raise ValueError("unsupported ranking fingerprint partition")
        return {key: _finish_partition_fingerprint(value) for key, value in hashers.items()}
    finally:
        connection.close()


def _terminate_executor_workers(workers: ProcessPoolExecutor) -> None:
    processes = getattr(workers, "_processes", None)
    if isinstance(processes, dict):
        for process in list(cast(dict[object, Any], processes).values()):
            with contextlib.suppress(OSError, ProcessLookupError, ValueError):
                if process.is_alive():
                    process.terminate()
        deadline = time.monotonic() + 2.0
        for process in list(cast(dict[object, Any], processes).values()):
            remaining = max(0.0, deadline - time.monotonic())
            with contextlib.suppress(OSError, ProcessLookupError, ValueError):
                process.join(timeout=remaining)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=1.0)
    with contextlib.suppress(Exception):
        workers.shutdown(wait=False, cancel_futures=True)


def source_version_fingerprints(
    database: Path, lottery_type: str, upper_bound: int | None
) -> dict[str, str] | None:
    """Hash the bounded read-layer source tables independently by strategy version."""
    partitions = [
        "runs-targets-inventory",
        "lineage-schema",
    ]
    try:
        resolved = str(database.expanduser().resolve(strict=True))
        fingerprint_connection = _open_fingerprint_database(resolved)
        try:
            strategies = _distinct_lottery_strategies(fingerprint_connection, lottery_type)
            own_runs = _own_lottery_run_ids(fingerprint_connection, lottery_type, upper_bound)
            lineage_exists = fingerprint_connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='replay_backfill_execution_lineage'"
            ).fetchone()
            max_lineage_rowid_row = (
                fingerprint_connection.execute(
                    "SELECT max(rowid) FROM replay_backfill_execution_lineage "
                    "WHERE lottery_type=?",
                    (lottery_type,),
                ).fetchone()
                if lineage_exists is not None
                else None
            )
        finally:
            fingerprint_connection.close()
        for strategy_start, strategy_end in _strategy_ranges(
            strategies, _STRATEGY_FINGERPRINT_BLOCKS
        ):
            bounds_json = json.dumps([strategy_start, strategy_end], separators=(",", ":"))
            partitions.append(f"cell-strategy-block:{bounds_json}")
            partitions.append(f"ticket-strategy-block:{bounds_json}")
        if own_runs:
            run_blocks = max(1, min(_MAX_FINGERPRINT_WORKERS, len(own_runs)))
            run_chunk_size = (len(own_runs) + run_blocks - 1) // run_blocks
            for start in range(0, len(own_runs), run_chunk_size):
                chunk = own_runs[start : start + run_chunk_size]
                partitions.append(
                    "run-cell-runs-block:" + json.dumps(chunk, separators=(",", ":"))
                )
        max_lineage_rowid = (
            0 if max_lineage_rowid_row is None or max_lineage_rowid_row[0] is None
            else int(max_lineage_rowid_row[0])
        )
        if lineage_exists is not None:
            for rowid_start in range(0, max_lineage_rowid + 1, 200_000):
                rowid_end = rowid_start + 200_000
                partitions.append(f"execution-lineage-block:{rowid_start}:{rowid_end}")
        if Path(resolved).stat().st_size >= _PARALLEL_FINGERPRINT_MIN_BYTES:
            parent_pid = os.getpid()
            parallel_arguments = [
                (resolved, lottery_type, upper_bound, partition, parent_pid)
                for partition in partitions
            ]
            workers = ProcessPoolExecutor(
                max_workers=_MAX_FINGERPRINT_WORKERS,
                initializer=_install_parent_watchdog,
                initargs=(parent_pid,),
            )
            try:
                outputs: list[dict[str, str]] = list(
                    workers.map(_fingerprint_partition, parallel_arguments)
                )
            except BaseException:
                _terminate_executor_workers(workers)
                raise
            else:
                workers.shutdown(wait=True)
        else:
            serial_arguments = [
                (resolved, lottery_type, upper_bound, partition, None)
                for partition in partitions
            ]
            outputs = [_fingerprint_partition(argument) for argument in serial_arguments]
        linked_cell_ids: set[object] = set()
        for partition, output in zip(partitions, outputs, strict=True):
            if not partition.startswith(("run-cell-block:", "run-cell-runs-block:")):
                continue
            raw_linked_cell_ids = output.pop("__linked_cell_ids__", "[]")
            linked_value: object = json.loads(raw_linked_cell_ids)
            if not isinstance(linked_value, list):
                raise ValueError("invalid run-cell linked identity output")
            linked_cell_ids.update(cast(list[object], linked_value))
        connection = _open_fingerprint_database(resolved)
        try:
            unlinked_output = _fingerprint_unlinked_cells_and_tickets(
                connection, lottery_type, upper_bound, linked_cell_ids, set(own_runs)
            )
        finally:
            connection.close()
        partitions.append("unlinked-cells-and-tickets")
        outputs.append(unlinked_output)
    except (OSError, sqlite3.Error, TypeError, ValueError, RuntimeError):
        return None
    # Merge run-cell-runs-block accumulators so per-strategy hashes are invariant to chunking.
    merged_run_cells: dict[str, list[int]] = {}
    normalized_partitions: list[tuple[str, dict[str, str]]] = []
    for partition, output in zip(partitions, outputs, strict=True):
        if partition.startswith("run-cell-runs-block:"):
            for key, raw_acc in output.items():
                count, total = cast(list[int], json.loads(raw_acc))
                acc = merged_run_cells.setdefault(key, [0, 0])
                acc[0] += count
                acc[1] = (acc[1] + total) & ((1 << 64) - 1)
            continue
        label = (
            "cell-strategy-block"
            if partition.startswith("cell-strategy-block:")
            else (
                "ticket-strategy-block"
                if partition.startswith("ticket-strategy-block:")
                else partition
            )
        )
        normalized_partitions.append((label, output))
    if merged_run_cells:
        normalized_partitions.append(
            (
                "run-cell-runs-block",
                {
                    key: _finish_partition_fingerprint({"run_cell": acc})
                    for key, acc in merged_run_cells.items()
                },
            )
        )
    keys: set[str] = set()
    schema_hash = ""
    for _label, output in normalized_partitions:
        keys.update(output)
        candidate = output.get("__schema__")
        if candidate is not None:
            schema_hash = candidate
    fingerprints: dict[str, str] = {}
    for key in sorted(keys - {"__schema__"}):
        digest = hashlib.sha256()
        digest.update(b"schema\x00" + schema_hash.encode("ascii") + b"\x00")
        for label, output in normalized_partitions:
            partition_fingerprint = output.get(key)
            if partition_fingerprint is None:
                continue
            digest.update(label.encode("ascii") + b"\x00")
            digest.update(partition_fingerprint.encode("ascii") + b"\x00")
        fingerprints[key] = digest.hexdigest()
    return fingerprints


def _unpack_payload(payload: object) -> tuple[
    list[dict[str, object]],
    list[dict[str, object]],
    tuple[Any, ...] | None,
    dict[str, str],
    dict[str, str],
]:
    if not isinstance(payload, dict):
        raise ValueError("invalid cached summary payload")
    data = cast(dict[str, object], payload)
    targets = data.get("targets")
    cells = data.get("cells")
    fingerprints = data.get("version_fingerprints")
    source_fingerprints = data.get("source_fingerprints")
    if (
        not isinstance(targets, list)
        or not isinstance(cells, list)
        or not isinstance(fingerprints, dict)
        or not isinstance(source_fingerprints, dict)
    ):
        raise ValueError("invalid cached summary rows")
    target_items = cast(list[object], targets)
    cell_items = cast(list[object], cells)
    fingerprint_items = cast(dict[object, object], fingerprints)
    source_fingerprint_items = cast(dict[object, object], source_fingerprints)
    if (
        not all(isinstance(item, dict) for item in target_items)
        or not all(isinstance(item, dict) for item in cell_items)
        or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in fingerprint_items.items()
        )
        or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in source_fingerprint_items.items()
        )
    ):
        raise ValueError("invalid cached summary rows")
    lineage = _lineage_from_json(data.get("lineage"))
    return (
        cast(list[dict[str, object]], target_items),
        cast(list[dict[str, object]], cell_items),
        lineage,
        cast(dict[str, str], fingerprints),
        cast(dict[str, str], source_fingerprints),
    )


def read_valid_summary(path: Path) -> tuple[dict[str, object], object] | None:
    try:
        encoded = path.read_bytes()
        try:
            decoded = zlib.decompress(encoded)
        except zlib.error:
            decoded = encoded
        raw: object = json.loads(decoded.decode("utf-8"))
        if not isinstance(raw, dict):
            return None
        envelope = cast(dict[str, object], raw)
        metadata = envelope.get("metadata")
        payload = envelope.get("payload")
        digest = envelope.get("sha256")
        metadata_object = cast(dict[str, object], metadata) if isinstance(metadata, dict) else {}
        if (
            not isinstance(metadata, dict)
            or not isinstance(digest, str)
            or hashlib.sha256(
                _canonical_bytes({"metadata": metadata_object, "payload": payload})
            ).hexdigest()
            != digest
        ):
            return None
        return (cast(dict[str, object], metadata), payload)
    except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError):
        return None


def write_summary_atomically(
    path: Path, metadata: dict[str, object], payload: dict[str, object]
) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"metadata": metadata, "payload": payload}
    envelope = {**body, "sha256": hashlib.sha256(_canonical_bytes(body)).hexdigest()}
    encoded = zlib.compress(_canonical_bytes(envelope), level=3)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        try:
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()
    return len(encoded)


def _cached_summary(
    store: Any,
    lottery_type: str,
    window: str,
    *,
    include_execution_lineage: bool,
    selection_projection: SelectionBoundProjection | None,
    loader: RankingLoader,
) -> contextlib.AbstractContextManager[
    tuple[list[dict[str, object]], Iterator[dict[str, object]], tuple[Any, ...] | None]
]:
    @contextlib.contextmanager
    def run() -> Generator[
        tuple[list[dict[str, object]], Iterator[dict[str, object]], tuple[Any, ...] | None]
    ]:
        started = time.perf_counter()
        scope = _ACTIVE_METRICS.get()
        metrics = SummaryMetrics(lottery_type, window)
        if scope is not None:
            scope.reports.append(metrics)
        if _is_disabled():
            read_started = time.perf_counter()
            with loader() as snapshot:
                yield snapshot
                metrics.read_seconds = time.perf_counter() - read_started
                metrics.total_seconds = time.perf_counter() - started
            return

        database_path: object = getattr(store, "database", None)
        if isinstance(database_path, (str, os.PathLike)):
            resolved_path = Path(os.fspath(cast(str | os.PathLike[str], database_path)))
            if _is_disposable_scratch_database(resolved_path):
                read_started = time.perf_counter()
                with loader() as snapshot:
                    yield snapshot
                    metrics.read_seconds = time.perf_counter() - read_started
                    metrics.maximum_target_draw_id = _maximum_target_id(snapshot[0])
                    metrics.total_seconds = time.perf_counter() - started
                return

        try:
            context = _context(
                store,
                lottery_type,
                window,
                include_execution_lineage=include_execution_lineage,
                selection_projection=selection_projection,
            )
            directory = _summary_directory()
            token_before = database_file_token(Path(store.database))
            if directory is None or token_before is None:
                raise ValueError("ranking summary path or database identity is unavailable")
            path = _summary_path(directory, context, token_before)
        except (AttributeError, OSError, TypeError, ValueError, RuntimeError):
            read_started = time.perf_counter()
            with loader() as snapshot:
                yield snapshot
                metrics.read_seconds = time.perf_counter() - read_started
                metrics.total_seconds = time.perf_counter() - started
            return

        upper_bound_value = context.get("effective_upper_bound")
        upper_bound = upper_bound_value if type(upper_bound_value) is int else None
        if _source_exceeds_materialized_summary_limit(store, lottery_type, upper_bound):
            read_started = time.perf_counter()
            with loader() as snapshot:
                yield snapshot
                metrics.read_seconds = time.perf_counter() - read_started
                metrics.maximum_target_draw_id = _maximum_target_id(snapshot[0])
                metrics.total_seconds = time.perf_counter() - started
            return

        old_fingerprints: dict[str, str] = {}
        old_source_fingerprints: dict[str, str] = {}
        old_cached_cells: list[dict[str, object]] | None = None
        version_filter: frozenset[str] | None = None
        old_context_matches = False
        envelope = read_valid_summary(path)
        if envelope is not None:
            old_metadata, old_payload = envelope
            old_context = {
                key: value for key, value in old_metadata.items() if key != "database_token"
            }
            old_context_matches = old_context == context
            if old_context == context:
                try:
                    _, old_cached_cells, _, old_fingerprints, old_source_fingerprints = (
                        _unpack_payload(old_payload)
                    )
                except (TypeError, ValueError):
                    old_fingerprints = {}
                    old_source_fingerprints = {}
            if old_metadata == {**context, "database_token": token_before}:
                try:
                    targets, cells, lineage, fingerprints, source_fingerprints = _unpack_payload(
                        old_payload
                    )
                    token_after = database_file_token(Path(store.database))
                    if token_after == token_before:
                        metrics.cache_hit = True
                        metrics.reused_versions = len(source_fingerprints or fingerprints)
                        metrics.cache_bytes = path.stat().st_size
                        metrics.total_seconds = time.perf_counter() - started
                        metrics.maximum_target_draw_id = _maximum_target_id(targets)
                        yield targets, iter(cells), lineage
                        return
                except (OSError, TypeError, ValueError, RuntimeError):
                    pass

        current_source_fingerprints: dict[str, str] | None = None
        if envelope is not None and old_context_matches:
            fingerprint_started = time.perf_counter()
            upper_bound_value = context.get("effective_upper_bound")
            upper_bound = upper_bound_value if type(upper_bound_value) is int else None
            current_source_fingerprints = source_version_fingerprints(
                Path(store.database), lottery_type, upper_bound
            )
            metrics.fingerprint_seconds = time.perf_counter() - fingerprint_started
            token_after_scan = database_file_token(Path(store.database))
            if token_after_scan != token_before:
                current_source_fingerprints = None
            if (
                current_source_fingerprints is not None
                and current_source_fingerprints == old_source_fingerprints
            ):
                try:
                    targets, cells, lineage, fingerprints, source_fingerprints = _unpack_payload(
                        envelope[1]
                    )
                    updated_metadata = {**context, "database_token": token_before}
                    metrics.cache_bytes = write_summary_atomically(
                        path, updated_metadata, cast(dict[str, object], envelope[1])
                    )
                    metrics.cache_hit = True
                    metrics.reused_versions = len(source_fingerprints or fingerprints)
                    metrics.database_token_changed = True
                    metrics.maximum_target_draw_id = _maximum_target_id(targets)
                    metrics.total_seconds = time.perf_counter() - started
                    yield targets, iter(cells), lineage
                    return
                except (OSError, TypeError, ValueError, RuntimeError):
                    current_source_fingerprints = None
            if current_source_fingerprints is not None:
                metrics.database_token_changed = True
                changed_source_keys = {
                    key
                    for key in set(old_source_fingerprints) | set(current_source_fingerprints)
                    if old_source_fingerprints.get(key) != current_source_fingerprints.get(key)
                }
                if not changed_source_keys.intersection({"__unlinked__", "__unkeyed__"}):
                    method_keys = changed_source_keys - {"__schema__"}
                    if all(_is_method_fingerprint_key(key) for key in method_keys):
                        version_filter = frozenset(method_keys)

        read_started = time.perf_counter()
        version_filter_token = _ACTIVE_VERSION_FILTER.set(version_filter)
        try:
            with loader() as (targets, cells, lineage):
                cell_list = list(cells)
        finally:
            _ACTIVE_VERSION_FILTER.reset(version_filter_token)
        if (
            version_filter is not None
            and old_cached_cells is not None
            and current_source_fingerprints is not None
        ):
            cell_list = _merge_cached_cells(
                old_cached_cells,
                cell_list,
                targets,
                old_source_fingerprints,
                current_source_fingerprints,
                version_filter,
            )
        metrics.read_seconds = time.perf_counter() - read_started
        fingerprint_started = time.perf_counter()
        fingerprints = _version_fingerprints(targets, cell_list, lineage)
        output_fingerprint_seconds = time.perf_counter() - fingerprint_started
        if current_source_fingerprints is None:
            source_started = time.perf_counter()
            upper_bound_value = context.get("effective_upper_bound")
            upper_bound = upper_bound_value if type(upper_bound_value) is int else None
            current_source_fingerprints = source_version_fingerprints(
                Path(store.database), lottery_type, upper_bound
            )
            metrics.fingerprint_seconds += time.perf_counter() - source_started
        report_fingerprints = current_source_fingerprints or fingerprints
        previous_fingerprints = old_source_fingerprints or old_fingerprints
        metric_keys = {
            key
            for key in set(previous_fingerprints) | set(report_fingerprints)
            if _is_method_fingerprint_key(key)
        }
        metrics.recomputed_versions = sum(
            1
            for key in metric_keys
            if previous_fingerprints.get(key) != report_fingerprints.get(key)
        )
        metrics.reused_versions = sum(
            1
            for key in metric_keys
            if previous_fingerprints.get(key) == report_fingerprints.get(key)
        )
        if current_source_fingerprints is None:
            metrics.fingerprint_seconds += output_fingerprint_seconds
        metadata = {**context, "database_token": token_before}
        payload: dict[str, object] = {
            "targets": targets,
            "cells": cell_list,
            "lineage": _lineage_to_json(lineage),
            "version_fingerprints": fingerprints,
            "source_fingerprints": current_source_fingerprints or {},
        }
        token_after = database_file_token(Path(store.database))
        if token_after == token_before:
            try:
                metrics.cache_bytes = write_summary_atomically(path, metadata, payload)
            except (OSError, TypeError, ValueError):
                metrics.cache_bytes = 0
        metrics.maximum_target_draw_id = _maximum_target_id(targets)
        metrics.total_seconds = time.perf_counter() - started
        yield targets, iter(cell_list), lineage

    return run()


def _maximum_target_id(targets: list[dict[str, object]]) -> str | None:
    maximum: tuple[int, str] | None = None
    for target in targets:
        raw = target.get("target_draw_id")
        if not isinstance(raw, str) or not raw.isdigit():
            continue
        candidate = (int(raw), raw)
        if maximum is None or candidate[0] > maximum[0]:
            maximum = candidate
    return None if maximum is None else maximum[1]


def _is_method_fingerprint_key(key: str) -> bool:
    try:
        value: object = json.loads(key)
    except (TypeError, ValueError):
        return False
    if not isinstance(value, list):
        return False
    values = cast(list[object], value)
    return len(values) == 2 and all(isinstance(part, str) for part in values)


def _merge_cached_cells(
    cached_cells: list[dict[str, object]],
    changed_cells: list[dict[str, object]],
    targets: list[dict[str, object]],
    old_fingerprints: dict[str, str],
    current_fingerprints: dict[str, str],
    version_filter: frozenset[str],
) -> list[dict[str, object]]:
    def version_key(cell: dict[str, object]) -> str | None:
        strategy_id = cell.get("strategy_id")
        strategy_version = cell.get("strategy_version")
        if isinstance(strategy_id, str) and isinstance(strategy_version, str):
            return json.dumps([strategy_id, strategy_version], separators=(",", ":"))
        return None

    retained = [
        cell
        for cell in cached_cells
        if (key := version_key(cell)) not in version_filter
        and (key is None or old_fingerprints.get(key) == current_fingerprints.get(key))
    ]
    combined = [*retained, *changed_cells]
    target_chunks: dict[str, dict[str, int]] = {}
    next_target_index: dict[str, int] = {}
    for target in targets:
        run_id = target.get("run_id")
        draw_id = target.get("target_draw_id")
        if isinstance(run_id, str) and isinstance(draw_id, str):
            index = next_target_index.get(run_id, 0)
            target_chunks.setdefault(run_id, {})[draw_id] = index // 700
            next_target_index[run_id] = index + 1

    def sort_key(cell: dict[str, object]) -> tuple[object, ...]:
        run_id_value = cell.get("run_id")
        run_id = run_id_value if isinstance(run_id_value, str) else ""
        cell_id_value = cell.get("cell_identity")
        cell_id = cell_id_value if isinstance(cell_id_value, str) else ""
        if run_id == "UNLINKED":
            return (0, "", cell_id)
        scope_status = cell.get("scope_status")
        if scope_status in ("WINDOW_UNDETERMINED", "OUTSIDE_MANIFEST"):
            return (1, run_id, 0, cell_id)
        if cell.get("manifest_expected") is True or scope_status == "MANIFEST":
            return (
                1,
                run_id,
                1,
                str(cell.get("strategy_id", "")),
                str(cell.get("strategy_version", "")),
                str(cell.get("execution_version", "")),
                str(cell.get("dataset_identity", "")),
            )
        if "run_diagnostic" in cell:
            return (1, run_id, 2, str(cell.get("run_diagnostic", "")))
        draw_id_value = cell.get("target_draw_id")
        draw_id = draw_id_value if isinstance(draw_id_value, str) else ""
        chunk = target_chunks.get(run_id, {}).get(draw_id, 2**31)
        return (1, run_id, 3, chunk, cell_id)

    unlinked = [cell for cell in combined if cell.get("run_id") == "UNLINKED"]
    linked = [cell for cell in combined if cell.get("run_id") != "UNLINKED"]
    linked.sort(key=sort_key)
    return [*unlinked, *linked]


def cached_official_ranking_snapshot(
    store: Any,
    lottery_type: str,
    window: str,
    *,
    include_execution_lineage: bool,
    selection_projection: SelectionBoundProjection | None,
    loader: RankingLoader,
) -> contextlib.AbstractContextManager[
    tuple[list[dict[str, object]], Iterator[dict[str, object]], tuple[Any, ...] | None]
]:
    """Return a verified cached snapshot or materialize the original reader once."""
    return _cached_summary(
        store,
        lottery_type,
        window,
        include_execution_lineage=include_execution_lineage,
        selection_projection=selection_projection,
        loader=loader,
    )


__all__ = [
    "MAX_FINGERPRINT_WORKERS",
    "SUMMARY_DIRECTORY_ENV",
    "SUMMARY_DISABLED_ENV",
    "SummaryMetrics",
    "SummaryMetricsScope",
    "cached_official_ranking_snapshot",
    "collect_summary_metrics",
    "database_file_token",
    "read_valid_summary",
    "write_summary_atomically",
]
