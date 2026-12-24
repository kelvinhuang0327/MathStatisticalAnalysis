"""Resolve one default replay Run per strategy version without scanning cells."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    RETIRED_EXECUTION_PREFIX,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore

ACTIVE_RULE = "ACTIVE_EXECUTION_VERSION"
NEWEST_RULE = "NEWEST_RUN_WITHOUT_DECISION"
UNRESOLVED_RULE = "UNRESOLVED_EXECUTION_LINEAGE"
type Identity = tuple[str, str]
type Candidate = tuple[str, str, str, str, str]
type Decision = tuple[str, str, str, str, str | None]
type DefaultRun = tuple[str, str]


def resolve_default_runs(
    candidates: Sequence[Candidate], decisions: Sequence[Decision]
) -> dict[Identity, DefaultRun]:
    """Choose the active execution run, or the latest run if no decision exists."""
    activated: dict[Identity, set[str]] = defaultdict(set)
    superseded: dict[Identity, dict[str, str | None]] = defaultdict(dict)
    for strategy_id, strategy_version, kind, execution, replacement in decisions:
        key = (strategy_id, strategy_version)
        if kind == "ACTIVATE":
            activated[key].add(execution)
        elif kind == "SUPERSEDE":
            superseded[key][execution] = replacement

    runs_by_key: dict[Identity, list[tuple[str, str, str]]] = defaultdict(list)
    for run_id, strategy_id, strategy_version, created_at, execution in candidates:
        runs_by_key[(strategy_id, strategy_version)].append((created_at, run_id, execution))

    result: dict[Identity, DefaultRun] = {}
    for key, runs in runs_by_key.items():
        retired = superseded.get(key, {})
        known = activated.get(key, set()) | {
            replacement
            for replacement in retired.values()
            if replacement and not replacement.startswith(RETIRED_EXECUTION_PREFIX)
        }
        current = known - set(retired)
        # A Run executed by a version that no decision mentions means the formal resolver
        # cannot name the effective version; the Run is still shown, but labelled as such.
        decided = key in activated or key in superseded
        unresolved = decided and any(run[2] and run[2] not in known | set(retired) for run in runs)
        newest = sorted(runs, key=lambda run: run[1])
        newest.sort(key=lambda run: run[0], reverse=True)
        active = [run for run in newest if run[2] in current]
        if active:
            result[key] = (active[0][1], UNRESOLVED_RULE if unresolved else ACTIVE_RULE)
        elif not decided:
            result[key] = (newest[0][1], NEWEST_RULE)
    return result


def default_runs(store: SQLiteBackfillStore, lottery_type: str) -> dict[Identity, DefaultRun]:
    """Read inventory, run manifests, and lineage decisions; never read cell rows."""
    with store.read_connection() as connection:
        has_lineage = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='replay_backfill_execution_lineage'"
        ).fetchone()
        decisions = (
            cast(
                list[Decision],
                connection.execute(
                    "SELECT strategy_id,strategy_version,decision_type,execution_version,"
                    "replacement_execution_version FROM replay_backfill_execution_lineage "
                    "WHERE lottery_type=?",
                    (lottery_type,),
                ).fetchall(),
            )
            if has_lineage is not None
            else []
        )
        candidates = cast(
            list[Candidate],
            connection.execute(
                "WITH inventory_runs AS MATERIALIZED ("
                "SELECT DISTINCT run_id FROM replay_backfill_strategy_inventory "
                "WHERE lottery_type=?), run_manifests AS MATERIALIZED ("
                "SELECT r.run_id,r.created_at,r.manifest_json FROM inventory_runs i "
                "JOIN replay_backfill_runs r USING(run_id)) "
                "SELECT r.run_id,i.strategy_id,i.strategy_version,r.created_at,"
                "json_extract(r.manifest_json,'$.execution_version') "
                "FROM run_manifests r JOIN replay_backfill_strategy_inventory i "
                "ON i.run_id=r.run_id AND i.lottery_type=? "
                "WHERE json_extract(r.manifest_json,'$.reference_projection') IS NULL",
                (lottery_type, lottery_type),
            ).fetchall(),
        )
    return resolve_default_runs(candidates, decisions)


def strategy_history_counts(
    store: SQLiteBackfillStore,
    lottery_type: str,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
) -> dict[str, object] | None:
    """Count one exact strategy version in one Run up to the experiment cutoff.

    Zero counts are a real answer for a version the Run lists; None means it lists none.
    """
    upper_bound = draw_upper_bound(lottery_type, DrawReadMode.EXPERIMENT)
    if upper_bound is None:
        raise ValueError("experiment selection end is required")
    with store.read_connection() as connection:
        rows = connection.execute(
            "SELECT c.execution_status,COUNT(DISTINCT c.cell_identity),"
            "COUNT(t.ticket_position) "
            "FROM replay_backfill_cells c "
            "JOIN replay_backfill_run_cells r USING(cell_identity) "
            "LEFT JOIN replay_backfill_tickets t USING(cell_identity) "
            "WHERE r.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
            "AND c.strategy_version=? AND CAST(c.target_draw_id AS INTEGER)<=? "
            "GROUP BY c.execution_status ORDER BY c.execution_status",
            (run_id, lottery_type, strategy_id, strategy_version, upper_bound),
        ).fetchall()
    statuses: dict[str, int] = {}
    persisted = 0
    tickets = 0
    for status, cells, ticket_count in rows:
        statuses[str(status)] = int(cells)
        persisted += int(cells)
        tickets += int(ticket_count)
    with store.read_connection() as connection:
        target_row = connection.execute(
            "SELECT COUNT(DISTINCT c.target_draw_id) FROM replay_backfill_cells c "
            "JOIN replay_backfill_run_cells r USING(cell_identity) "
            "WHERE r.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
            "AND c.strategy_version=? AND CAST(c.target_draw_id AS INTEGER)<=?",
            (run_id, lottery_type, strategy_id, strategy_version, upper_bound),
        ).fetchone()
    evaluated = int(target_row[0]) if target_row is not None else 0
    if persisted == 0:
        with store.read_connection() as connection:
            listed = connection.execute(
                "SELECT 1 FROM replay_backfill_strategy_inventory WHERE run_id=? "
                "AND lottery_type=? AND strategy_id=? AND strategy_version=?",
                (run_id, lottery_type, strategy_id, strategy_version),
            ).fetchone()
        if listed is None:
            return None
    return {
        "run_id": run_id,
        "lottery_type": lottery_type,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "evaluated_target_count": evaluated,
        "persisted_cell_count": persisted,
        "saved_ticket_count": tickets,
        "execution_status_counts": statuses,
    }
