#!/usr/bin/env python3
# pyright: reportPrivateUsage=false
"""Refuse lineage takeovers that remove a currently ranked strategy.

The stage scan is deliberately narrow: it reads only cell status and saved
ticket positions.  The official target ranking is consulted only when the
stage would make a strategy unrankable.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import cast


@dataclass(frozen=True)
class RankLoss:
    lottery_type: str
    strategy_id: str
    strategy_version: str
    reason: str
    draw_ids: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.lottery_type}|{self.strategy_id}|{self.strategy_version}"


def _readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _stage_losses(
    source: Path, eligible_keys: set[tuple[str, str, str]], *, include_no_evaluation: bool = False
) -> tuple[RankLoss, ...]:
    """Find stage identities that lose a complete, consistent ticket matrix."""
    if not eligible_keys:
        return ()
    predicates = " OR ".join(
        "(c.lottery_type=? AND c.strategy_id=? AND c.strategy_version=?)"
        for _ in eligible_keys
    )
    parameters = tuple(value for key in sorted(eligible_keys) for value in key)
    with closing(_readonly(source)) as connection:
        rows = connection.execute(
            "SELECT c.lottery_type,c.strategy_id,c.strategy_version,c.target_draw_id,"
            "c.execution_status,(SELECT COUNT(t.ticket_position) "
            "FROM replay_backfill_tickets AS t WHERE t.cell_identity=c.cell_identity) "
            "AS ticket_count FROM replay_backfill_cells AS c "
            f"WHERE ({predicates}) AND c.target_draw_id<>'' "
            "AND c.target_draw_id NOT GLOB '*[^0-9]*'",
            parameters,
        ).fetchall()

    grouped: dict[tuple[tuple[str, str, str], str, str], int] = defaultdict(int)
    for row in rows:
        key = (str(row["lottery_type"]), str(row["strategy_id"]), str(row["strategy_version"]))
        grouped[(key, str(row["target_draw_id"]), str(row["execution_status"]))] += int(
            row["ticket_count"]
        )
    cohorts: dict[tuple[str, str, str], list[tuple[int, str, str, int]]] = defaultdict(list)
    for (key, draw, status), ticket_count in sorted(grouped.items()):
        cohorts[key].append(
            (int(draw), draw, status, ticket_count)
        )

    losses: list[RankLoss] = []
    for key, cells in sorted(cohorts.items()):
        cells.sort(key=lambda item: item[0])
        first_evaluated = next(
            (index for index, cell in enumerate(cells) if cell[2] != "NOT_ELIGIBLE"), None
        )
        if first_evaluated is None:
            if include_no_evaluation:
                losses.append(RankLoss(*key, "沒有可評估期", tuple(cell[1] for cell in cells)))
            continue
        evaluated = cells[first_evaluated:]
        incomplete = tuple(cell[1] for cell in evaluated if cell[2] != "COMPLETE")
        counts = {cell[3] for cell in evaluated if cell[2] == "COMPLETE"}
        if incomplete:
            losses.append(RankLoss(*key, "中間缺期", incomplete))
        if len(counts) > 1:
            frequencies = Counter(cell[3] for cell in evaluated if cell[2] == "COMPLETE")
            common = frequencies.most_common()
            baseline = common[0][0] if len(common) == 1 or common[0][1] > common[1][1] else None
            differing = tuple(
                cells_item[1]
                for cells_item in evaluated
                if cells_item[2] == "COMPLETE"
                and (baseline is None or cells_item[3] != baseline)
            )
            losses.append(RankLoss(*key, "票數不一致", differing))
    return tuple(losses)


@lru_cache(maxsize=8)
def _candidate_has_current_rank(
    connection: sqlite3.Connection, candidate: RankLoss
) -> bool:
    """Check one candidate's current effective run through indexed SQLite reads."""
    from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
    from lottolab.application.strategy_dispositions import alias_targets
    from lottolab.application.strategy_parameter_sources import is_confirmed_future_parameter
    from lottolab.infrastructure.persistence.replay_backfill_lineage import (
        _resolve_execution_group,
        verify_execution_lineage_schema,
    )
    from lottolab.infrastructure.persistence.replay_backfill_store import (
        JsonObject,
        saved_ticket_group_details,
    )

    if candidate.strategy_id in alias_targets(candidate.lottery_type):
        return False
    if is_confirmed_future_parameter(
        candidate.lottery_type, candidate.strategy_id, candidate.strategy_version
    ):
        return False
    upper_bound = draw_upper_bound(candidate.lottery_type, DrawReadMode.EXPERIMENT)
    if upper_bound is None:
        raise ValueError(f"no experiment selection end for {candidate.lottery_type}")
    verify_execution_lineage_schema(connection)
    key = (candidate.lottery_type, candidate.strategy_id, candidate.strategy_version)
    observed = {
        str(row[0])
        for row in connection.execute(
            "SELECT DISTINCT execution_version FROM replay_backfill_cells "
            "WHERE lottery_type=? AND strategy_id=? AND strategy_version=? "
            "AND target_draw_id<>'' AND target_draw_id NOT GLOB '*[^0-9]*' "
            "AND CAST(target_draw_id AS INTEGER)<=?",
            (*key, upper_bound),
        )
    }
    decisions = [
        tuple(row)
        for row in connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version,"
            "decision_actor,decision_basis,source_locator,source_sha256 "
            "FROM replay_backfill_execution_lineage "
            "WHERE lottery_type=? AND strategy_id=? AND strategy_version=?",
            key,
        )
    ]
    lineage = _resolve_execution_group(key, observed, decisions)
    execution = lineage.effective_execution_version
    if lineage.lineage_status != "RESOLVED" or execution is None:
        return False

    run_ids = tuple(
        str(row[0])
        for row in connection.execute(
            "SELECT run_id FROM replay_backfill_strategy_inventory "
            "WHERE lottery_type=? AND strategy_id=? AND strategy_version=?",
            key,
        )
    )
    runs: list[sqlite3.Row] = []
    for run_id in run_ids:
        runs.extend(
            connection.execute(
                "SELECT rc.run_id,c.dataset_identity,COUNT(DISTINCT c.cell_identity),"
                "COUNT(DISTINCT c.target_draw_id),"
                "SUM(CASE WHEN c.execution_status NOT IN ('COMPLETE','NOT_ELIGIBLE') "
                "THEN 1 ELSE 0 END),"
                "SUM(CASE WHEN c.execution_status='COMPLETE' AND "
                "json_valid(c.payload_json) AND "
                "json_extract(c.payload_json,'$.source_history_provenance_status')='VERIFIED' "
                "THEN 1 ELSE 0 END),"
                "SUM(CASE WHEN t.target_draw_id IS NOT NULL "
                "AND t.target_draw_date=c.target_draw_date "
                "AND json_valid(t.actual_main_numbers_json) "
                "AND json_type(t.actual_main_numbers_json)='array' "
                "AND json_valid(t.actual_special_numbers_json) "
                "AND json_type(t.actual_special_numbers_json)='array' "
                "THEN 1 ELSE 0 END) "
                "FROM replay_backfill_run_cells rc "
                "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
                "LEFT JOIN replay_backfill_targets t ON t.run_id=rc.run_id "
                "AND t.lottery_type=c.lottery_type AND t.target_draw_id=c.target_draw_id "
                "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
                "AND c.strategy_version=? AND c.execution_version=? "
                "AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
                "AND CAST(c.target_draw_id AS INTEGER)<=? "
                "GROUP BY c.dataset_identity",
                (run_id, *key, execution, upper_bound),
            ).fetchall()
        )
    for row in runs:
        run_id = str(row[0])
        run_manifest_row = connection.execute(
            "SELECT manifest_json,expected_cells FROM replay_backfill_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if run_manifest_row is None:
            continue
        try:
            manifest_value: object = json.loads(str(run_manifest_row[0]))
        except (TypeError, ValueError):
            continue
        if not isinstance(manifest_value, dict):
            continue
        manifest = cast(dict[str, object], manifest_value)
        raw_ids: object = manifest.get("target_draw_ids")
        raw_targets: object = manifest.get("targets")
        if raw_ids is None and isinstance(raw_targets, list):
            target_values = cast(list[object], raw_targets)
            raw_ids = [
                cast(dict[str, object], target).get("draw_number")
                for target in target_values
                if isinstance(target, dict)
            ]
        raw_strategies: object = manifest.get("strategies")
        if not isinstance(raw_ids, list) or not isinstance(raw_strategies, list):
            continue
        raw_id_values = cast(list[object], raw_ids)
        raw_strategy_values = cast(list[object], raw_strategies)
        manifest_ids = [value for value in raw_id_values if isinstance(value, str) and value]
        strategy_pairs: set[tuple[str, str]] = set()
        for raw_strategy in raw_strategy_values:
            if not isinstance(raw_strategy, dict):
                continue
            strategy = cast(dict[str, object], raw_strategy)
            strategy_id = strategy.get("strategy_id")
            strategy_version = strategy.get("strategy_version")
            if isinstance(strategy_id, str) and isinstance(strategy_version, str):
                strategy_pairs.add((strategy_id, strategy_version))
        expected_cells = len(set(manifest_ids)) * len(strategy_pairs)
        if (
            manifest.get("lottery_type") != candidate.lottery_type
            or len(manifest_ids) != len(raw_id_values)
            or not manifest_ids
            or len(set(manifest_ids)) != len(manifest_ids)
            or any(not value.isdigit() or int(value) > upper_bound for value in manifest_ids)
            or manifest.get("execution_version") != execution
            or manifest.get("dataset_identity") != str(row[1])
            or (candidate.strategy_id, candidate.strategy_version) not in strategy_pairs
            or not strategy_pairs
            or len(strategy_pairs) != len(raw_strategy_values)
            or int(run_manifest_row[1]) != expected_cells
            or manifest.get("expected_cells") != expected_cells
        ):
            continue
        inventory_pairs = {
            (str(item[0]), str(item[1]))
            for item in connection.execute(
                "SELECT strategy_id,strategy_version FROM replay_backfill_strategy_inventory "
                "WHERE run_id=? AND lottery_type=?",
                (run_id, candidate.lottery_type),
            )
        }
        if inventory_pairs != strategy_pairs:
            continue
        cell_count = int(row[2])
        target_count = len(manifest_ids)
        if (
            target_count == 0
            or cell_count != target_count
            or int(row[3]) != target_count
            or int(row[4]) != 0
            or int(row[5]) != target_count
            or int(row[6]) != target_count
        ):
            continue
        status_rows = connection.execute(
                "SELECT c.execution_status FROM replay_backfill_run_cells rc "
                "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
                "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
                "AND c.strategy_version=? AND c.execution_version=? "
                "AND c.dataset_identity=? AND c.target_draw_id<>'' "
                "AND c.target_draw_id NOT GLOB '*[^0-9]*' "
                "AND CAST(c.target_draw_id AS INTEGER)<=? "
                "ORDER BY CAST(c.target_draw_id AS INTEGER)",
                (run_id, *key, execution, str(row[1]), upper_bound),
            ).fetchall()
        status_ids = connection.execute(
            "SELECT c.target_draw_id FROM replay_backfill_run_cells rc "
            "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
            "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
            "AND c.strategy_version=? AND c.execution_version=? "
            "AND c.dataset_identity=? AND c.target_draw_id<>'' "
            "AND c.target_draw_id NOT GLOB '*[^0-9]*' "
            "AND CAST(c.target_draw_id AS INTEGER)<=?",
            (run_id, *key, execution, str(row[1]), upper_bound),
        ).fetchall()
        if {str(status_id[0]) for status_id in status_ids} != set(manifest_ids):
            continue
        statuses = [str(status_row[0]) for status_row in status_rows]
        first_complete = next(
            (index for index, status in enumerate(statuses) if status == "COMPLETE"), None
        )
        if first_complete is not None and all(
            status == "NOT_ELIGIBLE" for status in statuses[:first_complete]
        ) and all(status == "COMPLETE" for status in statuses[first_complete:]):
            ticket_cells = connection.execute(
                "SELECT c.payload_json,COALESCE((SELECT json_group_array(json_array("
                "t.ticket_position,t.main_numbers_json,t.special_numbers_json)) "
                "FROM (SELECT ticket_position,main_numbers_json,special_numbers_json "
                "FROM replay_backfill_tickets WHERE cell_identity=c.cell_identity "
                "ORDER BY ticket_position) t),'[]') "
                "FROM replay_backfill_run_cells rc "
                "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
                "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
                "AND c.strategy_version=? AND c.execution_version=? "
                "AND c.dataset_identity=? AND c.execution_status='COMPLETE' "
                "AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
                "AND CAST(c.target_draw_id AS INTEGER)<=?",
                (run_id, *key, execution, str(row[1]), upper_bound),
            )
            tickets_are_valid = True
            ticket_counts: set[int] = set()
            for payload_json, encoded_tickets in ticket_cells:
                try:
                    payload_value: object = json.loads(str(payload_json))
                    raw_tickets: object = json.loads(str(encoded_tickets))
                    if not isinstance(payload_value, dict) or not isinstance(raw_tickets, list):
                        tickets_are_valid = False
                        break
                    payload = cast(JsonObject, payload_value)
                    saved_rows: list[tuple[object, ...]] = []
                    for ticket in cast(list[object], raw_tickets):
                        if not isinstance(ticket, list):
                            tickets_are_valid = False
                            break
                        saved_rows.append(tuple(cast(list[object], ticket)))
                    if not tickets_are_valid:
                        break
                    detail = saved_ticket_group_details(
                        payload, saved_rows, lottery_type=candidate.lottery_type
                    )
                    ticket_counts.add(int(detail["ticket_count"]))
                    expected_count: object = payload.get("expected_native_ticket_count")
                    if (
                        not detail["valid"]
                        or len(ticket_counts) > 1
                        or type(expected_count) is not int
                        or expected_count != detail["ticket_count"]
                    ):
                        tickets_are_valid = False
                        break
                except (TypeError, ValueError, KeyError):
                    tickets_are_valid = False
                    break
            if tickets_are_valid:
                return True
    return False


def _currently_ranked(target: Path, candidates: Iterable[RankLoss]) -> set[tuple[str, str, str]]:
    """Return candidate identities with a complete, effective current ranking run."""
    from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
    from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore

    wanted = tuple(candidates)
    if not wanted:
        return set()
    ranked: set[tuple[str, str, str]] = set()
    store = SQLiteBackfillStore(target, read_only=True, ranking_read_mode=DrawReadMode.EXPERIMENT)
    with store.read_connection() as connection:
        for candidate in wanted:
            upper_bound = draw_upper_bound(candidate.lottery_type, DrawReadMode.EXPERIMENT)
            if upper_bound is None:
                raise ValueError(f"no experiment selection end for {candidate.lottery_type}")
            if _candidate_has_current_rank(connection, candidate):
                ranked.add(
                    (candidate.lottery_type, candidate.strategy_id, candidate.strategy_version)
                )
    return ranked


def check_takeover_rank_loss(target: Path, source: Path) -> None:
    """Raise when a takeover would make a currently ranked strategy unrankable."""
    with closing(_readonly(target)) as connection:
        has_lineage = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='replay_backfill_execution_lineage'"
        ).fetchone()
        if has_lineage is None:
            return
        eligible_keys = {
            (str(row[0]), str(row[1]), str(row[2]))
            for row in connection.execute(
                "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
                "FROM replay_backfill_execution_lineage"
            )
        }
    losses = _stage_losses(source, eligible_keys)
    if not losses:
        return
    try:
        ranked = _currently_ranked(target, losses)
    except Exception as exc:
        raise ValueError(
            "lineage takeover refused: cannot determine current official ranking "
            f"for stage strategies ({type(exc).__name__}: {exc})"
        ) from exc
    blocked = [
        item for item in losses
        if (item.lottery_type, item.strategy_id, item.strategy_version) in ranked
    ]
    if not blocked:
        return
    detail = "; ".join(
        f"{item.label}: {item.reason} {len(item.draw_ids)}期 "
        f"({', '.join(item.draw_ids)})"
        for item in blocked
    )
    raise ValueError(
        "lineage takeover refused: 目前有名次的策略會失去名次："  # noqa: RUF001
        f"{detail}；先移除這些策略再入庫"  # noqa: RUF001
    )
