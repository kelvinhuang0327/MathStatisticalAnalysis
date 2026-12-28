"""Official ranking reads over the replay backfill store.

These reads live outside ``replay_backfill_store.py`` on purpose:
``execution_source_identity()`` hashes that store because replay writes,
cell computation and manifests run through it. Ranking reads never change what
a replay persists, so keeping them here lets ranking-only changes ship without
changing the execution identity of new or resumable replays.
"""

from __future__ import annotations

import json
import sqlite3
from array import array
from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import date
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    SelectionBoundProjection,
    draw_upper_bound,
    selection_upper_bound,
)
from lottolab.application.replay_official_ranking import ranking_target_sort_key
from lottolab.domain.historical_replay import (
    SourceHistoryProvenanceStatus,
    parse_source_history_provenance_status,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    JsonObject,
    saved_ticket_group_details,
)

if TYPE_CHECKING:
    from lottolab.infrastructure.persistence.replay_backfill_lineage import (
        ExecutionLineageResolution,
    )
    from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore

# Read tuning only: neither value changes which cells are read or their order.
_ROWIDS_PER_STATEMENT = 500
_CELLS_PER_BATCH = 20_000

# Column order matches ``columns`` in ``cells()``; run_id is filled in there.
_CELL_COLUMNS = (
    "c.cell_identity,NULL,c.strategy_id,c.strategy_version,c.execution_version,"
    "c.dataset_identity,c.target_draw_id,c.target_draw_date,c.execution_status,"
    "c.payload_json"
)
_TICKET_COUNT = (
    "(SELECT COUNT(*) FROM replay_backfill_tickets t WHERE t.cell_identity=c.cell_identity)"
)
_TICKET_ROWS = (
    "COALESCE((SELECT json_group_array(json_array("
    "ticket_data.ticket_position,ticket_data.main_numbers_json,"
    "ticket_data.special_numbers_json)) FROM (SELECT t.ticket_position,"
    "t.main_numbers_json,t.special_numbers_json "
    "FROM replay_backfill_tickets t WHERE t.cell_identity=c.cell_identity "
    "ORDER BY t.ticket_position) AS ticket_data),'[]')"
)


def _cells_by_rowid(
    connection: sqlite3.Connection,
    columns: str,
    rowids: Sequence[int],
    condition: str,
    parameters: tuple[object, ...],
) -> Generator[tuple[Any, ...]]:
    """Yield ``(rowid, *columns)`` for these cells in physical table order.

    A run's cells are appended together, so ascending rowid reads them as one
    forward pass. Reading them in ``cell_identity`` (hash) order instead seeks
    across the whole file once per cell.
    """
    ordered = sorted(rowids)
    for start in range(0, len(ordered), _ROWIDS_PER_STATEMENT):
        chunk = ordered[start : start + _ROWIDS_PER_STATEMENT]
        placeholders = ",".join("?" for _ in chunk)
        yield from connection.execute(
            f"SELECT c.rowid,{columns} FROM replay_backfill_cells c NOT INDEXED "
            f"WHERE c.rowid IN ({placeholders})" + condition,
            (*chunk, *parameters),
        )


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


_MAX_CACHED_RUN_ROWIDS = 1_000_000


def _all_lottery_run_ids(connection: sqlite3.Connection, lottery_type: str) -> list[str]:
    """Return all run_ids whose manifest targets lottery_type (metadata only, no draw reads)."""
    return [
        str(row[0])
        for row in connection.execute(
            "SELECT run_id FROM replay_backfill_runs "
            "WHERE json_valid(manifest_json) "
            "AND json_extract(manifest_json,'$.lottery_type')=? "
            "ORDER BY run_id",
            (lottery_type,),
        )
    ]


def _unlinked_lottery_cell_rowids(
    connection: sqlite3.Connection,
    lottery_type: str,
    cell_bound: str,
    cell_parameters: tuple[object, ...],
    own_run_ids: Sequence[str],
    all_run_cell_run_ids: Sequence[str] | None = None,
    cached_run_rowids: dict[str, array[int]] | None = None,
    cache_run_ids: set[str] | None = None,
) -> Generator[int]:
    """Yield ascending rowids of lottery cells not linked to any run, in bounded memory."""
    max_row = connection.execute(
        "SELECT MAX(c.rowid) FROM replay_backfill_cells c WHERE c.lottery_type=?" + cell_bound,
        cell_parameters,
    ).fetchone()
    if max_row is None or max_row[0] is None:
        return
    max_rowid = int(max_row[0])
    if max_rowid <= 0:
        return
    # Fast O(1)-memory path when no run links exist at all.
    if connection.execute("SELECT 1 FROM replay_backfill_run_cells LIMIT 1").fetchone() is None:
        last_rowid = 0
        while True:
            batch = [
                int(row[0])
                for row in connection.execute(
                    "SELECT c.rowid FROM replay_backfill_cells c "
                    "WHERE c.rowid>? AND c.lottery_type=?" + cell_bound + " "
                    "ORDER BY c.rowid LIMIT ?",
                    (last_rowid, *cell_parameters, _ROWIDS_PER_STATEMENT),
                )
            ]
            if not batch:
                return
            yield from batch
            last_rowid = batch[-1]

    # Compact bitset: 1 bit per rowid (~326 KiB for 2.6M cells, ~1 KiB for 8K cells).
    bits = bytearray((max_rowid >> 3) + 1)
    remaining_count = 0
    for (rowid,) in connection.execute(
        "SELECT c.rowid FROM replay_backfill_cells c WHERE c.lottery_type=?" + cell_bound,
        cell_parameters,
    ):
        r = int(rowid)
        idx = r >> 3
        mask = 1 << (r & 7)
        if not (bits[idx] & mask):
            bits[idx] |= mask
            remaining_count += 1
    if remaining_count == 0:
        return
    cached_total = 0
    for run_id in own_run_ids:
        should_cache = (
            cached_run_rowids is not None
            and cache_run_ids is not None
            and run_id in cache_run_ids
            and cached_total < _MAX_CACHED_RUN_ROWIDS
        )
        run_buffer: array[int] | None = array("q") if should_cache else None
        for (rowid,) in connection.execute(
            "SELECT c.rowid FROM replay_backfill_run_cells r "
            "JOIN replay_backfill_cells c ON c.cell_identity=r.cell_identity "
            "WHERE r.run_id=? ORDER BY r.cell_identity",
            (run_id,),
        ):
            r = int(rowid)
            if run_buffer is not None:
                run_buffer.append(r)
                cached_total += 1
                if cached_total > _MAX_CACHED_RUN_ROWIDS:
                    run_buffer = None
            if r <= max_rowid:
                idx = r >> 3
                mask = 1 << (r & 7)
                if bits[idx] & mask:
                    bits[idx] &= ~mask
                    remaining_count -= 1
        if run_buffer is not None and cached_run_rowids is not None:
            cached_run_rowids[run_id] = run_buffer
        if remaining_count == 0:
            return

    own_run_set = set(own_run_ids)
    distinct_runs = (
        list(all_run_cell_run_ids)
        if all_run_cell_run_ids is not None
        else _distinct_run_cell_run_ids(connection)
    )
    other_run_ids = [run_id for run_id in distinct_runs if run_id not in own_run_set]

    batch_rowids: list[int] = []
    for byte_index, byte_value in enumerate(bits):
        if not byte_value:
            continue
        base = byte_index << 3
        for bit in range(8):
            if byte_value & (1 << bit):
                batch_rowids.append(base + bit)
                if len(batch_rowids) >= _ROWIDS_PER_STATEMENT:
                    yield from _filter_unlinked_batch(connection, batch_rowids, other_run_ids)
                    batch_rowids = []
    if batch_rowids:
        yield from _filter_unlinked_batch(connection, batch_rowids, other_run_ids)


def _filter_unlinked_batch(
    connection: sqlite3.Connection,
    batch_rowids: list[int],
    other_run_ids: Sequence[str],
) -> Generator[int]:
    if not other_run_ids:
        yield from batch_rowids
        return
    candidate_by_id: dict[str, int] = {
        str(row[1]): int(row[0])
        for row in _cells_by_rowid(connection, "c.cell_identity", batch_rowids, "", ())
    }
    if not candidate_by_id:
        return
    for other_run_id in other_run_ids:
        chunk = list(candidate_by_id)
        if not chunk:
            return
        placeholders = ",".join("?" for _ in chunk)
        for (linked_id,) in connection.execute(
            "SELECT cell_identity FROM replay_backfill_run_cells "
            f"WHERE run_id=? AND cell_identity IN ({placeholders})",
            (other_run_id, *chunk),
        ):
            candidate_by_id.pop(str(linked_id), None)
    yield from sorted(candidate_by_id.values())


def _cells_in_order[T](
    connection: sqlite3.Connection,
    columns: str,
    order: Sequence[int],
    condition: str,
    parameters: tuple[object, ...],
    build: Callable[[tuple[Any, ...]], T],
    *,
    skip_missing: bool = False,
) -> Generator[T]:
    """Read one batch at a time in physical order and hand it out in ``order``."""
    for start in range(0, len(order), _CELLS_PER_BATCH):
        batch = order[start : start + _CELLS_PER_BATCH]
        built = {
            row[0]: build(row[1:])
            for row in _cells_by_rowid(connection, columns, batch, condition, parameters)
        }
        for rowid in batch:
            if skip_missing and rowid not in built:
                continue
            yield built.pop(rowid)


def _as_json_object(value: object) -> JsonObject | None:
    if type(value) is not dict:
        return None
    entries = cast(dict[object, object], value)
    normalized: JsonObject = {}
    for key, item in entries.items():
        if not isinstance(key, str):
            return None
        normalized[key] = item
    return normalized


@contextmanager
def official_ranking_data(
    store: SQLiteBackfillStore,
    lottery_type: str,
    window: str = "FULL",
    *,
    selection_projection: SelectionBoundProjection | None = None,
) -> Generator[tuple[list[JsonObject], Generator[JsonObject]]]:
    """Retain the legacy two-value ranking-data view for existing callers.

    Rule 13 consumers must use ``official_ranking_snapshot`` so execution
    lineage is present and validated rather than inferred from these rows.
    """
    with _official_ranking_snapshot(
        store,
        lottery_type,
        window,
        include_execution_lineage=False,
        selection_projection=selection_projection,
    ) as (targets, cells, _lineage_resolutions):
        yield targets, cells


@contextmanager
def official_ranking_snapshot(
    store: SQLiteBackfillStore,
    lottery_type: str,
    window: str = "FULL",
    *,
    selection_projection: SelectionBoundProjection | None = None,
) -> Generator[
    tuple[
        list[JsonObject],
        Generator[JsonObject],
        tuple[ExecutionLineageResolution, ...],
    ]
]:
    """Read ranking rows and Rule 13 resolutions from one fail-closed snapshot.

    The returned values come from one read-only transaction or a verified
    summary tied to the same database file token and reader identity. Missing
    or invalid execution-lineage schema raises instead of returning a
    permissive result when the source reader is used.
    """
    with _official_ranking_snapshot(
        store,
        lottery_type,
        window,
        include_execution_lineage=True,
        selection_projection=selection_projection,
    ) as (targets, cells, lineage_resolutions):
        if lineage_resolutions is None:
            raise RuntimeError("execution lineage snapshot was not resolved")
        yield targets, cells, lineage_resolutions


@contextmanager
def _official_ranking_snapshot(
    store: SQLiteBackfillStore,
    lottery_type: str,
    window: str,
    *,
    include_execution_lineage: bool,
    selection_projection: SelectionBoundProjection | None = None,
) -> Generator[
    tuple[
        list[JsonObject],
        Generator[JsonObject],
        tuple[ExecutionLineageResolution, ...] | None,
    ]
]:
    """Use a verified derived summary when the source snapshot is unchanged."""
    from lottolab.infrastructure.persistence.replay_official_ranking_summary import (
        active_version_filter,
        cached_official_ranking_snapshot,
    )

    def load_database_snapshot() -> AbstractContextManager[
        tuple[
            list[JsonObject],
            Generator[JsonObject],
            tuple[ExecutionLineageResolution, ...] | None,
        ]
    ]:
        return _database_official_ranking_snapshot(
            store,
            lottery_type,
            window,
            include_execution_lineage=include_execution_lineage,
            selection_projection=selection_projection,
            version_filter=active_version_filter(),
        )

    with cached_official_ranking_snapshot(
        store,
        lottery_type,
        window,
        include_execution_lineage=include_execution_lineage,
        selection_projection=selection_projection,
        loader=load_database_snapshot,
    ) as (targets, cells, lineage_resolutions):
        yield cast(list[JsonObject], targets), cast(Generator[JsonObject], cells), cast(
            Any, lineage_resolutions
        )


@contextmanager
def _database_official_ranking_snapshot(
    store: SQLiteBackfillStore,
    lottery_type: str,
    window: str,
    *,
    include_execution_lineage: bool,
    selection_projection: object | None = None,
    version_filter: frozenset[str] | None = None,
) -> Generator[
    tuple[
        list[JsonObject],
        Generator[JsonObject],
        tuple[ExecutionLineageResolution, ...] | None,
    ]
]:
    """Share the ranking read transaction between legacy and Rule 13 views."""
    window_sizes = {"FULL": None, "RECENT_750": 750, "RECENT_300": 300, "RECENT_50": 50}
    if window not in window_sizes:
        raise ValueError("unsupported ranking window")
    try:
        read_mode = DrawReadMode(getattr(store, "ranking_read_mode", None))
    except (TypeError, ValueError) as exc:
        raise ValueError("unsupported ranking read mode") from exc
    if read_mode not in (DrawReadMode.EXPERIMENT, DrawReadMode.STANDARD):
        raise ValueError("ranking cannot use promotion read mode")
    if selection_projection is not None:
        if read_mode is not DrawReadMode.EXPERIMENT:
            raise ValueError("selection projection requires experiment read mode")
        if not isinstance(selection_projection, SelectionBoundProjection):
            raise ValueError("selection projection is invalid")
        projection = selection_projection
        upper_bound = projection.verified_upper_bound(lottery_type)
        configured_upper_bound = selection_upper_bound(lottery_type)
        if upper_bound != configured_upper_bound:
            raise ValueError("selection projection upper bound conflicts with selection end")
    else:
        upper_bound = (
            draw_upper_bound(lottery_type, DrawReadMode.EXPERIMENT)
            if read_mode is DrawReadMode.EXPERIMENT
            else None
        )
    with store.read_connection() as connection:
        # Unlinked-cell membership builds an ephemeral B-tree over run_cells.
        # Keep that index file-backed with a small private-connection cache.
        connection.execute("PRAGMA temp_store=FILE")
        connection.execute("PRAGMA temp.cache_size=-1024")
        connection.execute("BEGIN")
        try:
            safe_run_ids: set[str] | None = None
            if upper_bound is not None:
                # Check identities inside SQLite before fetching a manifest:
                # manifests can embed both target and history outcomes.
                safe_run_ids = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT run_id FROM replay_backfill_runs WHERE "
                        "CASE WHEN json_valid(manifest_json) THEN "
                        "json_extract(manifest_json,'$.lottery_type')=? "
                        "AND json_type(manifest_json,'$.target_draw_ids')='array' "
                        "AND NOT EXISTS (SELECT 1 FROM json_each(manifest_json,"
                        "'$.target_draw_ids') WHERE typeof(value)!='text' OR value='' "
                        "OR value GLOB '*[^0-9]*' OR CAST(value AS INTEGER)>?) "
                        "AND (json_type(manifest_json,'$.targets') IS NULL OR "
                        "json_type(manifest_json,'$.targets')='array') "
                        "AND NOT EXISTS (SELECT 1 FROM json_each(manifest_json,'$.targets') "
                        "WHERE json_type(value,'$.draw_number') IS NOT 'text' OR "
                        "json_extract(value,'$.draw_number')='' OR "
                        "json_extract(value,'$.draw_number') GLOB '*[^0-9]*' OR "
                        "CAST(json_extract(value,'$.draw_number') AS INTEGER)>?) "
                        "AND (json_type(manifest_json,'$.source_targets') IS NULL OR "
                        "json_type(manifest_json,'$.source_targets')='array') "
                        "AND NOT EXISTS (SELECT 1 FROM json_each(manifest_json,"
                        "'$.source_targets') WHERE "
                        "json_type(value,'$.draw_number') IS NOT 'text' "
                        "OR json_extract(value,'$.draw_number')='' OR "
                        "json_extract(value,'$.draw_number') GLOB '*[^0-9]*' OR "
                        "CAST(json_extract(value,'$.draw_number') AS INTEGER)>?) "
                        "ELSE 0 END",
                        (lottery_type, upper_bound, upper_bound, upper_bound),
                    )
                }
            # A run can store source history in targets; its manifest defines
            # the actual evaluation IDs. Never treat source history as missing.
            manifest_ids: dict[str, set[str]] = {}
            invalid_runs: set[str] = set()
            manifest_dates: dict[tuple[str, str], str] = {}
            manifest_targets: dict[tuple[str, str], JsonObject] = {}
            manifest_expected_identities: dict[str, set[tuple[str, str, str, str]]] = {}
            manifest_matrix_errors: dict[str, list[str]] = {}
            manifest_scoring_metadata: dict[str, JsonObject] = {}
            run_expected_cells: dict[str, int] = {}
            inventory_identities: dict[str, set[tuple[str, str]]] = {}
            for run_id, strategy_id, strategy_version in connection.execute(
                "SELECT run_id,strategy_id,strategy_version "
                "FROM replay_backfill_strategy_inventory WHERE lottery_type=?",
                (lottery_type,),
            ):
                inventory_identities.setdefault(run_id, set()).add((strategy_id, strategy_version))

            def matrix_error(run_id: str, reason: str) -> None:
                errors = manifest_matrix_errors.setdefault(run_id, [])
                if reason not in errors:
                    errors.append(reason)

            if safe_run_ids is None:
                manifest_rows = connection.execute(
                    "SELECT run_id,manifest_json,expected_cells FROM replay_backfill_runs"
                )
            else:
                manifest_rows = (
                    row
                    for safe_id in sorted(safe_run_ids)
                    for row in connection.execute(
                        "SELECT run_id,manifest_json,expected_cells "
                        "FROM replay_backfill_runs WHERE run_id=?",
                        (safe_id,),
                    )
                )
            for run_id, raw_manifest, stored_expected_cells in manifest_rows:
                try:
                    manifest: JsonObject = json.loads(raw_manifest)
                    if manifest.get("lottery_type") != lottery_type:
                        continue
                    run_expected_cells[run_id] = stored_expected_cells
                    manifest_scoring_metadata[run_id] = {
                        "manifest_rule": manifest.get("rule"),
                        "manifest_rule_boundary_exclusive": manifest.get("rule_boundary_exclusive"),
                        "manifest_scorer_identity": manifest.get("scorer_sha256"),
                        "manifest_prize_rule_version": manifest.get("prize_rule_version"),
                    }
                    raw_ids: Any = manifest.get("target_draw_ids")
                    raw_targets: Any = manifest.get("targets")
                    target_values: list[Any] = (
                        cast(list[Any], raw_targets) if isinstance(raw_targets, list) else []
                    )
                    if "target_draw_ids" not in manifest and isinstance(raw_targets, list):
                        raw_ids = [
                            cast(JsonObject, t).get("draw_number")
                            for t in target_values
                            if isinstance(t, dict)
                        ]
                    if not isinstance(raw_ids, list) or not raw_ids:
                        invalid_runs.add(run_id)
                        manifest_ids[run_id] = set()
                        matrix_error(run_id, "invalid_target_ids")
                        id_values: list[Any] = []
                    else:
                        id_values = cast(list[Any], raw_ids)
                    valid_ids = [v for v in id_values if isinstance(v, str) and v]
                    if len(valid_ids) != len(id_values):
                        invalid_runs.add(run_id)
                        matrix_error(run_id, "invalid_target_identity")
                    if len(set(valid_ids)) != len(valid_ids):
                        invalid_runs.add(run_id)
                        matrix_error(run_id, "duplicate_target_identity")
                    manifest_ids[run_id] = set(valid_ids)
                    if "targets" in manifest:
                        if not isinstance(raw_targets, list):
                            invalid_runs.add(run_id)
                            matrix_error(run_id, "invalid_manifest_targets")
                        else:
                            listed: list[Any] = [
                                cast(JsonObject, t).get("draw_number")
                                if isinstance(t, dict)
                                else None
                                for t in target_values
                            ]
                            if (
                                len(listed) != len(set(v for v in listed if isinstance(v, str)))
                                or set(v for v in listed if isinstance(v, str)) != set(valid_ids)
                                or any(
                                    not isinstance(t, dict)
                                    or not isinstance(cast(JsonObject, t).get("draw_date"), str)
                                    for t in target_values
                                )
                            ):
                                invalid_runs.add(run_id)
                                matrix_error(run_id, "manifest_target_records_mismatch")
                    for target_value in target_values:
                        if isinstance(target_value, dict):
                            target = cast(JsonObject, target_value)
                            if isinstance(target.get("draw_date"), str):
                                key = (run_id, str(target.get("draw_number")))
                                manifest_dates[key] = target["draw_date"]
                                manifest_targets[key] = target

                    raw_strategies: Any = manifest.get("strategies")
                    strategy_pairs: set[tuple[str, str]] = set()
                    if not isinstance(raw_strategies, list) or not raw_strategies:
                        matrix_error(run_id, "invalid_manifest_strategies")
                        strategies: list[Any] = []
                    else:
                        strategies = cast(list[Any], raw_strategies)
                    execution_version = manifest.get("execution_version")
                    dataset_identity = manifest.get("dataset_identity")
                    if not isinstance(execution_version, str) or not execution_version:
                        matrix_error(run_id, "invalid_execution_version")
                        execution_version = "UNKNOWN"
                    if not isinstance(dataset_identity, str) or not dataset_identity:
                        matrix_error(run_id, "invalid_dataset_identity")
                        dataset_identity = "UNKNOWN"
                    expected_identities: set[tuple[str, str, str, str]] = set()
                    for strategy_value in strategies:
                        if not isinstance(strategy_value, dict):
                            matrix_error(run_id, "invalid_manifest_strategy_identity")
                            continue
                        strategy = cast(JsonObject, strategy_value)
                        strategy_id = strategy.get("strategy_id")
                        strategy_version = strategy.get("strategy_version")
                        if (
                            not isinstance(strategy_id, str)
                            or not strategy_id
                            or not isinstance(strategy_version, str)
                            or not strategy_version
                        ):
                            matrix_error(run_id, "invalid_manifest_strategy_identity")
                            continue
                        pair = (strategy_id, strategy_version)
                        if pair in strategy_pairs:
                            matrix_error(run_id, "duplicate_strategy_identity")
                        strategy_pairs.add(pair)
                        expected_identities.add(
                            (strategy_id, strategy_version, execution_version, dataset_identity)
                        )
                    manifest_expected_identities[run_id] = expected_identities
                    if inventory_identities.get(run_id, set()) != strategy_pairs:
                        matrix_error(run_id, "strategy_inventory_mismatch")

                    expected_count = len(set(valid_ids)) * len(strategy_pairs)
                    manifest_expected_count = manifest.get("expected_cells")
                    if (
                        type(stored_expected_cells) is not int
                        or stored_expected_cells != expected_count
                        or type(manifest_expected_count) is not int
                        or manifest_expected_count != expected_count
                    ):
                        matrix_error(run_id, "expected_cells_mismatch")
                except (ValueError, TypeError, AttributeError):
                    invalid_runs.add(run_id)
                    manifest_ids.setdefault(run_id, set())
                    manifest_expected_identities.setdefault(run_id, set())
                    matrix_error(run_id, "invalid_manifest_json")
                    continue
            source: dict[tuple[str, str], JsonObject] = {}
            target_bound = (
                " AND target_draw_id<>'' AND target_draw_id NOT GLOB '*[^0-9]*' "
                "AND CAST(target_draw_id AS INTEGER)<=?"
                if upper_bound is not None
                else ""
            )
            for row in connection.execute(
                "SELECT run_id,target_draw_id,target_draw_date,actual_main_numbers_json,"
                "actual_special_numbers_json,source_identity FROM replay_backfill_targets "
                "WHERE lottery_type=?" + target_bound,
                (lottery_type,) if upper_bound is None else (lottery_type, upper_bound),
            ):
                run_id, draw_id, draw_date, main, special, source_identity = row
                if draw_id in manifest_ids.get(run_id, set()):
                    source[(run_id, draw_id)] = {
                        "run_id": run_id,
                        "target_draw_id": draw_id,
                        "target_draw_date": draw_date,
                        "main": main,
                        "special": special,
                        "source_identity": source_identity,
                    }
            # Verify target rows against every manifest field that exists.
            # A dated manifest need not duplicate the draw numbers if the
            # formal target row has complete, source-bound evidence.
            for (run_id, draw_id), manifest_target in manifest_targets.items():
                if draw_id not in manifest_ids.get(run_id, set()):
                    continue
                old = source.get((run_id, draw_id))
                candidate = {
                    "run_id": run_id,
                    "target_draw_id": draw_id,
                    "target_draw_date": manifest_target["draw_date"],
                    "main": None,
                    "special": None,
                    "target_unverified": True,
                }
                if old is not None:
                    try:
                        date.fromisoformat(manifest_target["draw_date"])
                        main: Any = json.loads(old["main"])
                        special: Any = json.loads(old["special"])
                        main_items: list[Any] = (
                            cast(list[Any], main) if isinstance(main, list) else []
                        )
                        special_items: list[Any] = (
                            cast(list[Any], special) if isinstance(special, list) else []
                        )
                        limit, count = (
                            (39, 5)
                            if lottery_type == "DAILY_539"
                            else ((49, 6) if lottery_type == "BIG_LOTTO" else (38, 6))
                        )
                        valid = (
                            isinstance(main, list)
                            and len(main_items) == count
                            and all(type(n) is int and 1 <= n <= limit for n in main_items)
                            and len(set(main_items)) == count
                            and isinstance(special, list)
                            and all(type(n) is int for n in special_items)
                            and old["target_draw_date"] == manifest_target["draw_date"]
                            and isinstance(old["source_identity"], str)
                            and bool(old["source_identity"])
                        )
                        if lottery_type == "DAILY_539":
                            valid = valid and special_items == []
                        elif lottery_type == "BIG_LOTTO":
                            valid = (
                                valid
                                and len(special_items) == 1
                                and 1 <= special_items[0] <= 49
                                and special_items[0] not in main_items
                            )
                        else:
                            valid = valid and len(special_items) == 1 and 1 <= special_items[0] <= 8
                        if "main_numbers" in manifest_target:
                            valid = valid and sorted(manifest_target["main_numbers"]) == sorted(
                                main_items
                            )
                        if "special_numbers" in manifest_target:
                            valid = valid and sorted(manifest_target["special_numbers"]) == sorted(
                                special_items
                            )
                        if "source_identity" in manifest_target:
                            valid = (
                                valid
                                and manifest_target["source_identity"] == old["source_identity"]
                            )
                        if valid:
                            candidate.update(
                                {
                                    "main": json.dumps(main),
                                    "special": json.dumps(special),
                                    "target_unverified": False,
                                }
                            )
                    except (ValueError, TypeError, KeyError, IndexError):
                        pass
                source[(run_id, draw_id)] = candidate
            # A target row without a matching manifest draw record is not
            # independently source-bound. Do not infer validity from IDs alone.
            for key, value in source.items():
                if key not in manifest_targets:
                    value.update({"main": None, "special": None, "target_unverified": True})
            # Missing target evidence stays UNKNOWN. Dates from persisted cells
            # let old manifests with IDs only participate in window selection.
            draws_by_run: dict[str, set[str]] = {}
            for source_run_id, source_draw_id in source:
                draws_by_run.setdefault(source_run_id, set()).add(source_draw_id)
            for run_id, ids in manifest_ids.items():
                missing_ids = ids - draws_by_run.get(run_id, set())
                undated = {draw for draw in missing_ids if (run_id, draw) not in manifest_dates}
                if undated:
                    for draw_id, draw_date in connection.execute(
                        "SELECT c.target_draw_id,c.target_draw_date "
                        "FROM replay_backfill_run_cells r "
                        "JOIN replay_backfill_cells c USING(cell_identity) "
                        "WHERE r.run_id=? AND c.lottery_type=?",
                        (run_id, lottery_type),
                    ):
                        if draw_id in undated:
                            manifest_dates[(run_id, draw_id)] = draw_date
                for draw_id in missing_ids:
                    source[(run_id, draw_id)] = {
                        "run_id": run_id,
                        "target_draw_id": draw_id,
                        "target_draw_date": manifest_dates.get((run_id, draw_id), ""),
                        "main": None,
                        "special": None,
                        "target_unverified": True,
                    }
            targets: list[JsonObject] = []
            unresolved_runs: set[str] = set(invalid_runs)
            rows_by_run: dict[str, list[JsonObject]] = {}
            for (source_run_id, _), value in source.items():
                rows_by_run.setdefault(source_run_id, []).append(value)
            for run_id in manifest_ids:
                rows = rows_by_run.get(run_id, [])
                for target in rows:
                    try:
                        date.fromisoformat(target["target_draw_date"])
                    except (TypeError, ValueError):
                        unresolved_runs.add(run_id)
                rows.sort(
                    key=lambda t: ranking_target_sort_key(
                        t["target_draw_date"], t["target_draw_id"]
                    )
                )
                size = window_sizes[window]
                if run_id in unresolved_runs:
                    selected = rows if size is None else rows[-size:]
                    for target in selected:
                        target["window_unresolved"] = True
                    targets.extend(selected)
                else:
                    targets.extend(rows if size is None else rows[-size:])
            target_ids_by_run_lists: dict[str, list[str]] = {}
            for target in targets:
                target_ids_by_run_lists.setdefault(target["run_id"], []).append(
                    target["target_draw_id"]
                )
            target_ids_by_run = {
                run_id: tuple(target_ids) for run_id, target_ids in target_ids_by_run_lists.items()
            }

            del source, manifest_targets, manifest_dates, draws_by_run, rows_by_run

            def cells() -> Generator[JsonObject]:
                columns = (
                    "cell_identity",
                    "run_id",
                    "strategy_id",
                    "strategy_version",
                    "execution_version",
                    "dataset_identity",
                    "target_draw_id",
                    "target_draw_date",
                    "execution_status",
                )

                def source_history_provenance_value(payload_value: object) -> str:
                    try:
                        payload = _as_json_object(payload_value)
                        if payload is None:
                            return SourceHistoryProvenanceStatus.UNKNOWN.value
                        payload_fields = cast(dict[str, object], payload)
                        return parse_source_history_provenance_status(
                            payload_fields.get(
                                "source_history_provenance_status",
                                SourceHistoryProvenanceStatus.UNKNOWN.value,
                            )
                        ).value
                    except (ValueError, TypeError, AttributeError):
                        return SourceHistoryProvenanceStatus.UNKNOWN.value

                def source_history_provenance(payload_json: object) -> str:
                    try:
                        return source_history_provenance_value(json.loads(cast(str, payload_json)))
                    except (ValueError, TypeError, AttributeError):
                        return SourceHistoryProvenanceStatus.UNKNOWN.value

                def finish(cell: JsonObject, saved: list[tuple[object, ...]]) -> JsonObject:
                    try:
                        payload_value = json.loads(cell.pop("payload_json"))
                        payload = _as_json_object(payload_value)
                        if payload is None:
                            raise ValueError("invalid persisted cell payload")
                        payload_fields = cast(dict[str, object], payload)
                        cell["source_history_provenance_status"] = source_history_provenance_value(
                            payload_fields
                        )
                        expected: object = payload_fields.get("expected_native_ticket_count")
                        cell["payload_winning_present"] = "winning_numbers" in payload_fields
                        cell["payload_winning_numbers"] = payload_fields.get("winning_numbers")
                        details = saved_ticket_group_details(
                            cast(JsonObject, payload_fields),
                            saved,
                            lottery_type=lottery_type,
                        )
                        cell["ticket_evidence_valid"] = (
                            details["valid"]
                            and type(expected) is int
                            and expected > 0
                            and expected == len(saved)
                        )
                    except (ValueError, TypeError, AttributeError, KeyError):
                        cell["source_history_provenance_status"] = (
                            SourceHistoryProvenanceStatus.UNKNOWN.value
                        )
                        cell["ticket_evidence_valid"] = False
                    cell["tickets"] = saved
                    cell["ranking_window_included"] = True
                    cell.update(manifest_scoring_metadata.get(cell["run_id"], {}))
                    return cell

                def joined_cell(
                    run_id: str,
                    expected_identities: set[tuple[str, str, str, str]],
                    row: tuple[Any, ...],
                ) -> JsonObject | None:
                    if include_execution_lineage and tuple(row[2:6]) not in expected_identities:
                        return None
                    cell: JsonObject = dict(zip(columns, row[:9], strict=True))
                    cell["run_id"] = run_id
                    if run_id in unresolved_runs:
                        cell["scope_status"] = "WINDOW_UNDETERMINED"
                    cell["payload_json"] = row[9]
                    ticket_value: object = json.loads(cast(str, row[10]))
                    if not isinstance(ticket_value, list):
                        raise ValueError("invalid saved ticket aggregate")
                    ticket_rows = cast(list[object], ticket_value)
                    tickets: list[tuple[object, ...]] = []
                    for ticket in ticket_rows:
                        if not isinstance(ticket, list):
                            raise ValueError("invalid saved ticket row")
                        tickets.append(tuple(cast(list[object], ticket)))
                    return finish(cell, tickets)

                def scoped_cell(
                    run_id: str,
                    expected_identities: set[tuple[str, str, str, str]],
                    run_manifest_ids: set[str],
                    window_undetermined: bool,
                    row: tuple[Any, ...],
                ) -> JsonObject:
                    draw_id = row[6]
                    identity = tuple(row[2:6])
                    if window_undetermined:
                        scope_status = "WINDOW_UNDETERMINED"
                    elif draw_id not in run_manifest_ids or identity not in expected_identities:
                        scope_status = "OUTSIDE_MANIFEST"
                    else:
                        raise ValueError("scope row unexpectedly belongs to the manifest")
                    item: JsonObject = dict(zip(columns, row[: len(columns)], strict=True))
                    item.update(
                        {
                            "run_id": run_id,
                            "scope_status": scope_status,
                            "tickets": [],
                            "ticket_count": row[10],
                            "ranking_window_included": True,
                        }
                    )
                    if include_execution_lineage:
                        try:
                            payload_value = json.loads(row[len(columns)])
                            payload = _as_json_object(payload_value)
                            item["payload_winning_present"] = (
                                payload is not None and "winning_numbers" in payload
                            )
                            item["payload_winning_numbers"] = (
                                None if payload is None else payload.get("winning_numbers")
                            )
                        except (ValueError, TypeError, AttributeError):
                            item["payload_winning_present"] = False
                            item["payload_winning_numbers"] = None
                    item.update(manifest_scoring_metadata.get(run_id, {}))
                    item["source_history_provenance_status"] = source_history_provenance(
                        row[len(columns)]
                    )
                    return item

                # One pass over each covering index replaces a lookup per link:
                # hash identities looked up one at a time read the index page
                # by page. A run's members keep cell_identity order.
                run_ids: set[str] = set()
                cell_bound = (
                    " AND c.target_draw_id<>'' "
                    "AND c.target_draw_id NOT GLOB '*[^0-9]*' "
                    "AND CAST(c.target_draw_id AS INTEGER)<=?"
                    if upper_bound is not None
                    else ""
                )
                cell_parameters = (
                    (lottery_type,) if upper_bound is None else (lottery_type, upper_bound)
                )
                method_filter = ""
                method_parameters: tuple[object, ...] = ()
                cached_run_rowids: dict[str, array[int]] = {}
                unlinked_filter = " AND c.lottery_type=?" + cell_bound
                if version_filter is None:
                    all_run_cell_run_ids: list[str] | None = None
                    if safe_run_ids is None:
                        all_run_cell_run_ids = _distinct_run_cell_run_ids(connection)
                        run_ids.update(all_run_cell_run_ids)
                    else:
                        for safe_run_id in safe_run_ids:
                            if (
                                safe_run_id in manifest_ids
                                or connection.execute(
                                    "SELECT 1 FROM replay_backfill_run_cells "
                                    "WHERE run_id=? LIMIT 1",
                                    (safe_run_id,),
                                ).fetchone()
                                is not None
                            ):
                                run_ids.add(safe_run_id)
                    run_ids.update(manifest_ids)
                    all_own_runs = sorted(
                        set(manifest_ids) | set(_all_lottery_run_ids(connection, lottery_type))
                    )
                    unlinked_batch: list[int] = []
                    for unlinked_rowid in _unlinked_lottery_cell_rowids(
                        connection,
                        lottery_type,
                        cell_bound,
                        cell_parameters,
                        all_own_runs,
                        all_run_cell_run_ids,
                        cached_run_rowids=cached_run_rowids,
                        cache_run_ids=set(manifest_ids),
                    ):
                        unlinked_batch.append(unlinked_rowid)
                        if len(unlinked_batch) >= _ROWIDS_PER_STATEMENT:
                            for row in _cells_by_rowid(
                                connection,
                                f"{_CELL_COLUMNS},{_TICKET_COUNT}",
                                unlinked_batch,
                                unlinked_filter,
                                cell_parameters,
                            ):
                                item: JsonObject = dict(
                                    zip(columns, row[1 : 1 + len(columns)], strict=True)
                                )
                                item.update(
                                    {
                                        "run_id": "UNLINKED",
                                        "scope_status": "UNLINKED",
                                        "tickets": [],
                                        "ticket_count": row[11],
                                        "ranking_window_included": True,
                                    }
                                )
                                item["source_history_provenance_status"] = (
                                    source_history_provenance(row[1 + len(columns)])
                                )
                                yield item
                            unlinked_batch = []
                    if unlinked_batch:
                        for row in _cells_by_rowid(
                            connection,
                            f"{_CELL_COLUMNS},{_TICKET_COUNT}",
                            unlinked_batch,
                            unlinked_filter,
                            cell_parameters,
                        ):
                            item = dict(zip(columns, row[1 : 1 + len(columns)], strict=True))
                            item.update(
                                {
                                    "run_id": "UNLINKED",
                                    "scope_status": "UNLINKED",
                                    "tickets": [],
                                    "ticket_count": row[11],
                                    "ranking_window_included": True,
                                }
                            )
                            item["source_history_provenance_status"] = source_history_provenance(
                                row[1 + len(columns)]
                            )
                            yield item
                else:
                    method_pairs: list[tuple[str, str]] = []
                    for raw_key in sorted(version_filter):
                        key_value: object = json.loads(raw_key)
                        key_parts_value = (
                            cast(list[object], key_value) if isinstance(key_value, list) else []
                        )
                        if (
                            len(key_parts_value) == 2
                            and all(isinstance(part, str) for part in key_parts_value)
                        ):
                            key_parts = cast(list[str], key_parts_value)
                            method_pairs.append((key_parts[0], key_parts[1]))
                    if method_pairs:
                        method_filter = " AND (" + " OR ".join(
                            "(c.strategy_id=? AND c.strategy_version=?)"
                            for _ in method_pairs
                        ) + ")"
                        method_parameters: tuple[object, ...] = tuple(
                            part for method_pair in method_pairs for part in method_pair
                        )
                    else:
                        method_filter = " AND 0"
                        method_parameters = ()
                    for (run_id,) in connection.execute(
                        "SELECT DISTINCT r.run_id FROM replay_backfill_run_cells r "
                        "JOIN replay_backfill_cells c ON c.cell_identity=r.cell_identity "
                        "WHERE c.lottery_type=?" + cell_bound + method_filter,
                        (*cell_parameters, *method_parameters),
                    ):
                        if safe_run_ids is not None and run_id not in safe_run_ids:
                            continue
                        run_ids.add(run_id)
                    for run_id, expected in manifest_expected_identities.items():
                        if any(
                            json.dumps([strategy, version], separators=(",", ":"))
                            in version_filter
                            for strategy, version, _execution, _dataset in expected
                        ):
                            run_ids.add(run_id)
                # Run groups are contiguous, allowing aggregation to release
                # period objects as soon as each run finishes.
                cell_filter = " AND c.lottery_type=?" + cell_bound + method_filter
                for run_id in sorted(run_ids):
                    all_expected_identities = manifest_expected_identities.get(run_id, set())
                    expected_identities = (
                        all_expected_identities
                        if version_filter is None
                        else {
                            identity
                            for identity in all_expected_identities
                            if json.dumps([identity[0], identity[1]], separators=(",", ":"))
                            in version_filter
                        }
                    )
                    matrix_errors = manifest_matrix_errors.get(run_id, [])
                    matrix_valid = not matrix_errors
                    matrix_reason = "; ".join(matrix_errors) or None
                    target_ids = target_ids_by_run.get(run_id, ())
                    run_manifest_ids = manifest_ids.get(run_id, set())
                    window_undetermined = run_id not in manifest_ids or (
                        run_id in invalid_runs and not run_manifest_ids
                    )
                    use_index_scoped_run_read = (
                        version_filter is None and not window_undetermined
                    )
                    if use_index_scoped_run_read:
                        target_draw_to_chunk: dict[str, int] = {
                            draw_id: idx // 700 for idx, draw_id in enumerate(target_ids)
                        }
                        chunk_count = (len(target_ids) + 699) // 700
                        chunk_rowids: list[array[int]] = [
                            array("q") for _ in range(chunk_count)
                        ]
                        in_manifest_rowids: set[int] = set()
                        window_rowid_to_chunk: dict[int, int] = {}
                        for strategy, version, execution, dataset in expected_identities:
                            for rowid, draw_id in connection.execute(
                                "SELECT c.rowid,c.target_draw_id FROM replay_backfill_cells c "
                                "WHERE c.lottery_type=? AND c.strategy_id=? "
                                "AND c.strategy_version=? AND c.execution_version=? "
                                "AND c.dataset_identity=?" + cell_bound,
                                (
                                    lottery_type,
                                    strategy,
                                    version,
                                    execution,
                                    dataset,
                                    *cell_parameters[1:],
                                ),
                            ):
                                if draw_id in run_manifest_ids:
                                    in_manifest_rowids.add(rowid)
                                    chunk_index = target_draw_to_chunk.get(draw_id)
                                    if chunk_index is not None:
                                        window_rowid_to_chunk[rowid] = chunk_index
                        non_manifest_rowids = array("q")
                        cached_rowids = cached_run_rowids.pop(run_id, None)
                        run_rowid_iter = (
                            iter(cached_rowids)
                            if cached_rowids is not None
                            else (
                                int(row[0])
                                for row in connection.execute(
                                    "SELECT c.rowid FROM replay_backfill_run_cells r "
                                    "JOIN replay_backfill_cells c "
                                    "ON c.cell_identity=r.cell_identity "
                                    "WHERE r.run_id=? ORDER BY r.cell_identity",
                                    (run_id,),
                                )
                            )
                        )
                        for rowid in run_rowid_iter:
                            if rowid in in_manifest_rowids:
                                chunk_index = window_rowid_to_chunk.get(rowid)
                                if chunk_index is not None:
                                    chunk_rowids[chunk_index].append(rowid)
                            else:
                                non_manifest_rowids.append(rowid)
                        if non_manifest_rowids:
                            yield from _cells_in_order(
                                connection,
                                f"{_CELL_COLUMNS},{_TICKET_COUNT}",
                                non_manifest_rowids,
                                cell_filter,
                                (*cell_parameters, *method_parameters),
                                partial(
                                    scoped_cell,
                                    run_id,
                                    expected_identities,
                                    run_manifest_ids,
                                    False,
                                ),
                                skip_missing=True,
                            )
                            if not include_execution_lineage and target_draw_to_chunk:
                                extra_by_chunk: dict[int, set[int]] = {}
                                for row in _cells_by_rowid(
                                    connection,
                                    "c.target_draw_id",
                                    non_manifest_rowids,
                                    cell_filter,
                                    (*cell_parameters, *method_parameters),
                                ):
                                    chunk_index = target_draw_to_chunk.get(row[1])
                                    if chunk_index is not None:
                                        extra_by_chunk.setdefault(chunk_index, set()).add(
                                            int(row[0])
                                        )
                                if extra_by_chunk:
                                    # Rebuild affected chunks in exact r.cell_identity order.
                                    rebuilt_chunks: dict[int, array[int]] = {
                                        idx: array("q") for idx in extra_by_chunk
                                    }
                                    for (rowid,) in connection.execute(
                                        "SELECT c.rowid FROM replay_backfill_run_cells r "
                                        "JOIN replay_backfill_cells c "
                                        "ON c.cell_identity=r.cell_identity "
                                        "WHERE r.run_id=? ORDER BY r.cell_identity",
                                        (run_id,),
                                    ):
                                        chunk_index = window_rowid_to_chunk.get(rowid)
                                        if chunk_index in rebuilt_chunks:
                                            rebuilt_chunks[chunk_index].append(rowid)
                                        else:
                                            for idx, extras in extra_by_chunk.items():
                                                if rowid in extras:
                                                    rebuilt_chunks[idx].append(rowid)
                                    for idx, merged in rebuilt_chunks.items():
                                        chunk_rowids[idx] = merged
                        for strategy, version, execution, dataset in sorted(
                            expected_identities
                        ):
                            yield {
                                "cell_identity": (
                                    f"MANIFEST_EXPECTED:{run_id}:{strategy}:{version}:"
                                    f"{execution}:{dataset}"
                                ),
                                "run_id": run_id,
                                "scope_status": (
                                    "WINDOW_UNDETERMINED"
                                    if run_id in unresolved_runs
                                    else "MANIFEST"
                                ),
                                "strategy_id": strategy,
                                "strategy_version": version,
                                "execution_version": execution,
                                "dataset_identity": dataset,
                                "target_draw_id": "",
                                "target_draw_date": "",
                                "execution_status": "MISSING",
                                "tickets": [],
                                "ranking_window_included": False,
                                "manifest_expected": True,
                                "manifest_matrix_valid": matrix_valid,
                                "manifest_matrix_reason": matrix_reason,
                                "manifest_expected_cells": run_expected_cells.get(run_id),
                                **manifest_scoring_metadata.get(run_id, {}),
                            }
                        if not all_expected_identities and matrix_errors:
                            yield {
                                "run_id": run_id,
                                "run_diagnostic": "INVALID_MANIFEST_NO_STRATEGY_IDENTITY",
                                "manifest_matrix_reason": matrix_reason or "unknown reason",
                            }
                        for chunk in chunk_rowids:
                            if not chunk:
                                continue
                            for cell in _cells_in_order(
                                connection,
                                f"{_CELL_COLUMNS},{_TICKET_ROWS}",
                                chunk,
                                cell_filter,
                                (*cell_parameters, *method_parameters),
                                partial(joined_cell, run_id, expected_identities),
                                skip_missing=True,
                            ):
                                if cell is not None:
                                    yield cell
                        continue
                    run_cell_query = (
                        "SELECT c.rowid,c.cell_identity,c.strategy_id,c.strategy_version,"
                        "c.execution_version,c.dataset_identity,c.target_draw_id "
                        "FROM replay_backfill_run_cells r "
                        "JOIN replay_backfill_cells c ON c.cell_identity=r.cell_identity "
                        "WHERE r.run_id=?" + cell_filter + " ORDER BY r.cell_identity"
                    )
                    scope_rowids = array("q")
                    for (
                        rowid,
                        _cell_id,
                        strategy_id,
                        strategy_version,
                        execution_version,
                        dataset_identity,
                        draw_id,
                    ) in connection.execute(
                        run_cell_query,
                        (run_id, *cell_parameters, *method_parameters),
                    ):
                        identity = (
                            strategy_id,
                            strategy_version,
                            execution_version,
                            dataset_identity,
                        )
                        if (
                            run_id not in manifest_ids
                            or (run_id in invalid_runs and not manifest_ids[run_id])
                            or draw_id not in run_manifest_ids
                            or identity not in expected_identities
                        ):
                            scope_rowids.append(rowid)
                            if len(scope_rowids) >= _CELLS_PER_BATCH:
                                yield from _cells_in_order(
                                    connection,
                                    f"{_CELL_COLUMNS},{_TICKET_COUNT}",
                                    scope_rowids,
                                    cell_filter,
                                    (*cell_parameters, *method_parameters),
                                    partial(
                                        scoped_cell,
                                        run_id,
                                        expected_identities,
                                        run_manifest_ids,
                                        run_id not in manifest_ids
                                        or (run_id in invalid_runs and not run_manifest_ids),
                                    ),
                                )
                                scope_rowids = array("q")
                    yield from _cells_in_order(
                        connection,
                        f"{_CELL_COLUMNS},{_TICKET_COUNT}",
                        scope_rowids,
                        cell_filter,
                        (*cell_parameters, *method_parameters),
                        partial(
                            scoped_cell,
                            run_id,
                            expected_identities,
                            run_manifest_ids,
                            run_id not in manifest_ids
                            or (run_id in invalid_runs and not run_manifest_ids),
                        ),
                    )
                    for strategy, version, execution, dataset in sorted(expected_identities):
                        yield {
                            "cell_identity": (
                                f"MANIFEST_EXPECTED:{run_id}:{strategy}:{version}:"
                                f"{execution}:{dataset}"
                            ),
                            "run_id": run_id,
                            "scope_status": (
                                "WINDOW_UNDETERMINED" if run_id in unresolved_runs else "MANIFEST"
                            ),
                            "strategy_id": strategy,
                            "strategy_version": version,
                            "execution_version": execution,
                            "dataset_identity": dataset,
                            "target_draw_id": "",
                            "target_draw_date": "",
                            "execution_status": "MISSING",
                            "tickets": [],
                            "ranking_window_included": False,
                            "manifest_expected": True,
                            "manifest_matrix_valid": matrix_valid,
                            "manifest_matrix_reason": matrix_reason,
                            "manifest_expected_cells": run_expected_cells.get(run_id),
                            **manifest_scoring_metadata.get(run_id, {}),
                        }
                    if not all_expected_identities and matrix_errors:
                        yield {
                            "run_id": run_id,
                            "run_diagnostic": "INVALID_MANIFEST_NO_STRATEGY_IDENTITY",
                            "manifest_matrix_reason": matrix_reason or "unknown reason",
                        }
                    # Each 700-target chunk streams in the former cell-identity order.
                    for start in range(0, len(target_ids), 700):
                        target_chunk = target_ids[start : start + 700]
                        target_chunk_json = json.dumps(list(target_chunk), separators=(",", ":"))
                        for row in connection.execute(
                            f"SELECT {_CELL_COLUMNS},{_TICKET_ROWS} "
                            "FROM replay_backfill_run_cells r "
                            "JOIN replay_backfill_cells c ON c.cell_identity=r.cell_identity "
                            "WHERE r.run_id=?" + cell_filter + " "
                            "AND c.target_draw_id IN (SELECT value FROM json_each(?)) "
                            "ORDER BY r.cell_identity",
                            (
                                run_id,
                                *cell_parameters,
                                *method_parameters,
                                target_chunk_json,
                            ),
                        ):
                            cell = joined_cell(run_id, expected_identities, row)
                            if cell is not None:
                                yield cell

            lineage_resolutions: tuple[ExecutionLineageResolution, ...] | None = None
            if include_execution_lineage:
                from lottolab.infrastructure.persistence.replay_backfill_lineage import (
                    resolve_execution_lineage_groups,
                )

                lineage_resolutions = resolve_execution_lineage_groups(connection)
            yield targets, cells(), lineage_resolutions
        finally:
            connection.rollback()
