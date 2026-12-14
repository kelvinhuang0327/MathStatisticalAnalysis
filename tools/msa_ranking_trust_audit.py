#!/usr/bin/env python3
"""Read-only trust checks for a replay ranking database.

By default the CLI makes an APFS clone with ``cp -c`` under the project's
ignored ``.task-data/_scratch`` directory, then opens only that clone with
SQLite ``mode=ro`` and ``query_only`` enabled. Pass ``--direct`` only when the
given path is already a safe read-only copy.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast

LOTTERIES = ("BIG_LOTTO", "POWER_LOTTO", "DAILY_539")
LOTTERY_LABELS = {
    "BIG_LOTTO": "大樂透",
    "POWER_LOTTO": "威力彩",
    "DAILY_539": "539",
}
CHECKS = (
    "prize_definition",
    "ticket_sorting",
    "structural_pairing",
    "holdout_zero",
    "numeric_cells",
    "cutoff_verifiable",
    "lottery_data",
)
CHECK_LABELS = {
    "prize_definition": "含普獎定義",
    "ticket_sorting": "票組已排序",
    "structural_pairing": "原版/結構版同期配對",
    "holdout_zero": "holdout 讀取 0",
    "numeric_cells": "每格有數值",
    "cutoff_verifiable": "只納入截止期可驗證策略",
    "lottery_data": "彩種有資料",
}
_DEFINITION_KEYS = {
    "ranking_win_definition",
    "win_definition",
    "success_definition",
    "prize_event",
}
_ANY_PRIZE_DEFINITIONS = {
    "OFFICIAL_ANY_PRIZE",
    "ANY_OFFICIAL_PRIZE",
    "ALL_OFFICIAL_PRIZES",
}
_REQUIRED_TABLES = {
    "replay_backfill_runs",
    "replay_backfill_targets",
    "replay_backfill_strategy_inventory",
    "replay_backfill_cells",
    "replay_backfill_run_cells",
    "replay_backfill_tickets",
}

type Status = Literal["PASS", "FAIL"]
type StrategyKey = tuple[str, str]
type JsonObject = dict[str, Any]


@dataclass(frozen=True, slots=True)
class CheckResult:
    status: Status
    detail: str


@dataclass(slots=True)
class _TicketGroup:
    count: int = 0
    next_position: int = 1
    sorted_numbers: bool = True
    numeric_hits: bool = True


@dataclass(slots=True)
class _StrategyProgress:
    cells: int = 0
    complete_cells: int = 0
    cutoff_invalid: int = 0
    complete_targets: set[str] = field(default_factory=lambda: set[str]())
    ticket_counts_by_target: dict[str, int | None] = field(
        default_factory=lambda: dict[str, int | None]()
    )


@dataclass(slots=True)
class _Run:
    lottery: str
    expected_cells: int
    manifest: dict[str, Any]
    targets: frozenset[str]
    strategies: frozenset[StrategyKey]
    strategy_ticket_counts: dict[StrategyKey, int | None]
    product_matches: bool
    inventory_matches: bool
    target_evidence_matches: bool
    target_evidence_count: int
    actual_cells: int = 0
    unexpected_cells: int = 0
    progress: dict[StrategyKey, _StrategyProgress] = field(
        default_factory=lambda: dict[StrategyKey, _StrategyProgress]()
    )

    @property
    def matrix_matches(self) -> bool:
        return (
            self.product_matches
            and self.target_evidence_matches
            and self.actual_cells == self.expected_cells
            and self.unexpected_cells == 0
            and all(progress.cells == len(self.targets) for progress in self.progress.values())
            and set(self.progress) == set(self.strategies)
        )


@dataclass(slots=True)
class _LotteryStats:
    evaluation_targets: int = 0
    target_evidence: int = 0
    cells: int = 0
    complete_cells: int = 0
    incomplete_cells: int = 0
    numeric_cells: int = 0
    numeric_errors: int = 0
    unsorted_tickets: int = 0
    ticket_groups: int = 0
    structural_variants: int = 0
    unpaired_variants: int = 0
    mismatched_period_pairs: int = 0
    holdout_reads: int = 0
    cutoff_invalid: int = 0
    matrix_invalid_runs: int = 0
    inventory_invalid_runs: int = 0
    verified_strategies: int = 0
    unverifiable_strategies: int = 0
    definition_conflicts: int = 0
    unknown_structural_cells: int = 0


@dataclass(frozen=True, slots=True)
class AuditReport:
    database: Path
    checks: dict[str, dict[str, CheckResult]]
    counts: dict[str, dict[str, int]]
    holdout_source_opens: int

    @property
    def status(self) -> Status:
        return (
            "PASS"
            if all(
                result.status == "PASS"
                for rows in self.checks.values()
                for result in rows.values()
            )
            else "FAIL"
        )

    def render(self) -> str:
        lines = [
            f"DATABASE: {self.database}",
            "READ_MODE: SQLite mode=ro, query_only=ON",
            f"HOLDOUT_SOURCE_OPENS: {self.holdout_source_opens}",
            "",
            (
                "| 彩種 | 含普獎定義 | 票組已排序 | 原版/結構版同期配對 | "
                "holdout 讀取 0 | 每格有數值 | 截止期可驗證 | 有資料 |"
            ),
            "|---|---|---|---|---|---|---|---|",
        ]
        for lottery in LOTTERIES:
            row = self.checks[lottery]
            lines.append(
                "| "
                + LOTTERY_LABELS[lottery]
                + " | "
                + " | ".join(row[key].status for key in CHECKS)
                + " |"
            )
        lines.extend(("", f"OVERALL: {self.status}", "DETAILS:"))
        for lottery in LOTTERIES:
            stats = self.counts[lottery]
            lines.append(
                f"- {LOTTERY_LABELS[lottery]}: manifest_targets={stats['evaluation_targets']}, "
                f"target_evidence={stats['target_evidence']}, "
                f"cells={stats['cells']}, complete={stats['complete_cells']}, "
                f"numeric={stats['numeric_cells']}, numeric_errors={stats['numeric_errors']}, "
                f"unsorted_ticket_groups={stats['unsorted_tickets']}, "
                f"structural_variants={stats['structural_variants']}, "
                f"unpaired={stats['unpaired_variants']}, "
                f"pair_period_mismatches={stats['mismatched_period_pairs']}, "
                f"holdout_reads={stats['holdout_reads']}, "
                f"cutoff_invalid={stats['cutoff_invalid']}, "
                f"matrix_invalid_runs={stats['matrix_invalid_runs']}, "
                f"inventory_invalid_runs={stats['inventory_invalid_runs']}, "
                f"verified_strategies={stats['verified_strategies']}, "
                f"unverifiable_strategies={stats['unverifiable_strategies']}"
            )
            for key in CHECKS:
                result = self.checks[lottery][key]
                if result.status == "FAIL":
                    lines.append(f"  FAIL {CHECK_LABELS[key]}: {result.detail}")
        return "\n".join(lines)


def _draw_number(value: object) -> int | None:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value and value.isdecimal():
        return int(value)
    return None


def _ticket_count(payload: dict[str, Any]) -> int | None:
    for field_name in (
        "ticket_count",
        "native_ticket_count",
        "expected_native_ticket_count",
    ):
        value = payload.get(field_name)
        if type(value) is int and value > 0:
            return value
    predicted = payload.get("predicted_tickets")
    if isinstance(predicted, list) and predicted:
        return len(cast(list[object], predicted))
    return None


def _cutoff(payload: dict[str, Any]) -> int | None:
    for field_name in ("cutoff_draw_id", "cutoff_draw_number"):
        value = _draw_number(payload.get(field_name))
        if value is not None:
            return value
    training = payload.get("training")
    if isinstance(training, dict):
        training_object = cast(JsonObject, training)
        for field_name in ("cutoff_draw_id", "cutoff_draw_number", "cutoff_draw"):
            value = _draw_number(training_object.get(field_name))
            if value is not None:
                return value
    return None


def _has_result_value(payload: dict[str, Any]) -> bool:
    for key in ("official_any_prize", "combination_success", "is_winner"):
        if type(payload.get(key)) is bool:
            return True
    for key in ("hit_details", "ticket_evaluations", "prize_results"):
        value = payload.get(key)
        if isinstance(value, list) and any(
            isinstance(item, dict)
            and any(
                type(cast(JsonObject, item).get(field_name)) in (int, float)
                for field_name in ("zone1_hits", "main_hit_count", "hit_count", "matches")
            )
            for item in cast(list[object], value)
        ):
            return True
    return False


def _holdout_reads(value: object) -> int:
    if isinstance(value, list):
        return sum(_holdout_reads(item) for item in cast(list[object], value))
    if not isinstance(value, dict):
        return 0
    total = 0
    for raw_key, item in cast(dict[object, object], value).items():
        if not isinstance(raw_key, str):
            continue
        key = raw_key
        normalized = key.casefold().replace("-", "_")
        if "holdout" in normalized and any(
            token in normalized for token in ("read", "access", "open", "load")
        ):
            if type(item) is int and item > 0:
                total += item
            elif type(item) is bool and item:
                total += 1
            elif isinstance(item, list):
                total += len(cast(list[object], item))
        total += _holdout_reads(cast(object, item))
    return total


def _definition_values(value: object) -> list[object]:
    if isinstance(value, list):
        return [
            item
            for part in cast(list[object], value)
            for item in _definition_values(part)
        ]
    if not isinstance(value, dict):
        return []
    found: list[object] = []
    for raw_key, item in cast(dict[object, object], value).items():
        if not isinstance(raw_key, str):
            continue
        key = raw_key
        if key.casefold() in _DEFINITION_KEYS:
            found.append(item)
        found.extend(_definition_values(item))
    return found


def _strategy_entries(manifest: dict[str, Any]) -> dict[StrategyKey, int | None]:
    raw = manifest.get("strategies")
    if not isinstance(raw, list):
        return {}
    result: dict[StrategyKey, int | None] = {}
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            continue
        strategy = cast(JsonObject, item)
        strategy_id = strategy.get("strategy_id")
        version = strategy.get("strategy_version")
        if not isinstance(strategy_id, str) or not strategy_id:
            continue
        if not isinstance(version, str) or not version:
            continue
        count = _ticket_count(strategy)
        result[(strategy_id, version)] = count
    return result


def _target_ids(manifest: dict[str, Any]) -> frozenset[str]:
    raw = manifest.get("target_draw_ids")
    if isinstance(raw, list):
        values = cast(list[object], raw)
    else:
        raw_targets = manifest.get("targets")
        values = [
            cast(JsonObject, item).get("draw_number")
            for item in cast(list[object], raw_targets)
            if isinstance(item, dict)
        ] if isinstance(raw_targets, list) else []
    return frozenset(value for value in values if isinstance(value, str) and value)


def _read_runs(
    connection: sqlite3.Connection,
) -> tuple[dict[str, _Run], dict[str, list[object]]]:
    target_records: dict[str, set[str]] = {}
    for run_id, target_id in connection.execute(
        "SELECT run_id,target_draw_id FROM replay_backfill_targets"
    ):
        target_records.setdefault(str(run_id), set()).add(str(target_id))

    inventories: dict[str, set[StrategyKey]] = {}
    for run_id, strategy_id, version in connection.execute(
        "SELECT run_id,strategy_id,strategy_version FROM replay_backfill_strategy_inventory"
    ):
        inventories.setdefault(str(run_id), set()).add((str(strategy_id), str(version)))

    runs: dict[str, _Run] = {}
    definition_values: dict[str, list[object]] = {}
    for run_id, raw_manifest, expected_cells in connection.execute(
        "SELECT run_id,manifest_json,expected_cells FROM replay_backfill_runs"
    ):
        try:
            parsed = json.loads(raw_manifest)
        except (TypeError, ValueError, json.JSONDecodeError):
            parsed = {}
        manifest = cast(JsonObject, parsed) if isinstance(parsed, dict) else {}
        lottery = manifest.get("lottery_type")
        if lottery not in LOTTERIES:
            continue
        targets = _target_ids(manifest)
        strategy_counts = _strategy_entries(manifest)
        product = len(targets) * len(strategy_counts)
        manifest_expected = manifest.get("expected_cells")
        product_matches = (
            type(expected_cells) is int
            and expected_cells == product
            and type(manifest_expected) is int
            and manifest_expected == product
            and len(targets) > 0
            and len(strategy_counts) > 0
        )
        inventory_matches = inventories.get(str(run_id), set()) == set(strategy_counts)
        matched_target_count = len(targets & target_records.get(str(run_id), set()))
        target_evidence_matches = bool(targets) and matched_target_count == len(targets)
        runs[str(run_id)] = _Run(
            lottery=lottery,
            expected_cells=expected_cells if type(expected_cells) is int else -1,
            manifest=manifest,
            targets=targets,
            strategies=frozenset(strategy_counts),
            strategy_ticket_counts=strategy_counts,
            product_matches=product_matches,
            inventory_matches=inventory_matches,
            target_evidence_matches=target_evidence_matches,
            target_evidence_count=matched_target_count,
        )
        definition_values[str(run_id)] = _definition_values(manifest)
    return runs, definition_values


def _ticket_groups(connection: sqlite3.Connection) -> dict[str, _TicketGroup]:
    groups: dict[str, _TicketGroup] = {}
    current_id: str | None = None
    current: _TicketGroup | None = None

    def finish() -> None:
        if current_id is not None and current is not None:
            groups[current_id] = current

    cursor = connection.execute(
        "SELECT cell_identity,ticket_position,main_numbers_json,special_numbers_json,"
        "main_hit_count,special_hit FROM replay_backfill_tickets "
        "ORDER BY cell_identity,ticket_position"
    )
    for cell_id, position, raw_main, raw_special, main_hits, special_hit in cursor:
        cell_key = str(cell_id)
        if cell_key != current_id:
            finish()
            current_id = cell_key
            current = _TicketGroup()
        assert current is not None
        current.count += 1
        if type(position) is not int or position != current.next_position:
            current.sorted_numbers = False
        current.next_position += 1
        try:
            main = json.loads(raw_main)
            special = json.loads(raw_special)
        except (TypeError, ValueError, json.JSONDecodeError):
            main, special = None, None
        if not _sorted_number_list(main):
            current.sorted_numbers = False
        if not _sorted_number_list(special):
            current.sorted_numbers = False
        if type(main_hits) is not int or main_hits < 0:
            current.numeric_hits = False
        if special and (type(special_hit) is not int or special_hit not in (0, 1)):
            current.numeric_hits = False
    finish()
    return groups


def _sorted_number_list(value: object) -> bool:
    if not isinstance(value, list):
        return False
    raw_numbers = cast(list[object], value)
    if any(type(number) is not int for number in raw_numbers):
        return False
    numbers = cast(list[int], raw_numbers)
    return numbers == sorted(numbers) and len(set(numbers)) == len(numbers)


def _contract_includes_general() -> bool:
    from lottolab.application.replay_official_ranking import (
        RANKING_WIN_DEFINITION,
        score_period,
    )

    # Three main matches with no special match are the Big Lotto 普獎 case.
    result = score_period(
        "BIG_LOTTO",
        ((1, 2, 3, 7, 8, 9),),
        (1, 2, 3, 4, 5, 6),
        49,
    )
    return RANKING_WIN_DEFINITION == "OFFICIAL_ANY_PRIZE" and result is True


def audit_database(database: str | Path) -> AuditReport:
    """Audit a replay database using a single read-only SQLite snapshot."""
    path = Path(database).expanduser().resolve(strict=True)
    connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    if connection.execute("PRAGMA query_only").fetchone() != (1,):
        connection.close()
        raise RuntimeError("SQLite query_only could not be enabled")
    connection.execute("BEGIN")
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        missing_tables = sorted(_REQUIRED_TABLES - tables)
        if missing_tables:
            raise ValueError(
                "not a replay-backfill database; missing tables: "
                + ", ".join(missing_tables)
            )

        runs, definition_by_run = _read_runs(connection)
        stats = {lottery: _LotteryStats() for lottery in LOTTERIES}
        for run_id, run in runs.items():
            run_stats = stats[run.lottery]
            run_stats.evaluation_targets += len(run.targets)
            run_stats.target_evidence += run.target_evidence_count
            if not run.inventory_matches:
                run_stats.inventory_invalid_runs += 1
            for value in definition_by_run[run_id]:
                if value not in _ANY_PRIZE_DEFINITIONS:
                    run_stats.definition_conflicts += 1
            run_stats.holdout_reads += _holdout_reads(run.manifest)

        ticket_groups = _ticket_groups(connection)

        pair_keys: dict[str, set[StrategyKey]] = {}
        for run_id, run in runs.items():
            structural = [key for key in run.strategies if key[0].endswith("_layout")]
            if structural:
                parents = {key[0][:-7] for key in structural}
                pair_keys[run_id] = {
                    key for key in run.strategies if key[0] in parents or key in structural
                }
            for key in structural:
                stats[run.lottery].structural_variants += 1
                parent_id = key[0][:-7]
                parent_keys = [
                    candidate for candidate in run.strategies if candidate[0] == parent_id
                ]
                if not parent_keys:
                    stats[run.lottery].unpaired_variants += 1
                    continue
                structural_ticket_count = run.strategy_ticket_counts.get(key)
                if structural_ticket_count is not None and not any(
                    run.strategy_ticket_counts.get(parent_key) in (None, structural_ticket_count)
                    for parent_key in parent_keys
                ):
                    stats[run.lottery].unpaired_variants += 1

        cells_cursor = connection.execute(
            "SELECT rc.run_id,c.cell_identity,c.lottery_type,c.strategy_id,c.strategy_version,"
            "c.target_draw_id,c.execution_status,c.payload_json "
            "FROM replay_backfill_run_cells rc "
            "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity"
        )
        for (
            run_id,
            cell_id,
            lottery,
            strategy_id,
            version,
            target_id,
            execution_status,
            raw_payload,
        ) in cells_cursor:
            run_key = str(run_id)
            run = runs.get(run_key)
            if run is None or lottery not in stats:
                continue
            lottery_stats = stats[lottery]
            lottery_stats.cells += 1
            run.actual_cells += 1
            strategy_key = (str(strategy_id), str(version))
            target_key = str(target_id)
            valid_identity = strategy_key in run.strategies and target_key in run.targets
            if not valid_identity:
                run.unexpected_cells += 1
                if str(strategy_id).endswith("_layout") and strategy_key not in run.strategies:
                    lottery_stats.unknown_structural_cells += 1
                    lottery_stats.structural_variants += 1
                    lottery_stats.unpaired_variants += 1
            progress = run.progress.setdefault(strategy_key, _StrategyProgress())
            progress.cells += 1
            try:
                decoded = json.loads(raw_payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                decoded = {}
            payload = cast(JsonObject, decoded) if isinstance(decoded, dict) else {}
            lottery_stats.holdout_reads += _holdout_reads(payload)
            for value in _definition_values(payload):
                if value not in _ANY_PRIZE_DEFINITIONS:
                    lottery_stats.definition_conflicts += 1
            if execution_status != "COMPLETE":
                lottery_stats.incomplete_cells += 1
                continue

            lottery_stats.complete_cells += 1
            progress.complete_cells += 1
            ticket_group = ticket_groups.get(str(cell_id))
            lottery_stats.ticket_groups += 1
            if ticket_group is not None and not ticket_group.sorted_numbers:
                lottery_stats.unsorted_tickets += 1
            cutoff = _cutoff(payload)
            target_number = _draw_number(target_key)
            cutoff_ok = cutoff is not None and target_number is not None and cutoff < target_number
            if not cutoff_ok:
                lottery_stats.cutoff_invalid += 1
                progress.cutoff_invalid += 1

            expected_tickets = _ticket_count(payload)
            numeric_ok = (
                ticket_group is not None
                and ticket_group.numeric_hits
                and ticket_group.count > 0
                and (expected_tickets is None or ticket_group.count == expected_tickets)
                and _has_result_value(payload)
            )
            if numeric_ok:
                lottery_stats.numeric_cells += 1
            else:
                lottery_stats.numeric_errors += 1

            if strategy_key not in run.strategies or target_key not in run.targets:
                continue
            if run_id in pair_keys and strategy_key in pair_keys[run_id] and cutoff_ok:
                progress.complete_targets.add(target_key)
                progress.ticket_counts_by_target[target_key] = (
                    ticket_group.count if ticket_group is not None else None
                )

        for _run_id, run in runs.items():
            if not run.matrix_matches:
                stats[run.lottery].matrix_invalid_runs += 1
            if not run.matrix_matches or not run.inventory_matches:
                stats[run.lottery].unverifiable_strategies += len(run.strategies)
            elif run.strategies and run.targets:
                for strategy_key in run.strategies:
                    progress = run.progress.get(strategy_key)
                    if (
                        progress is not None
                        and progress.cells == len(run.targets)
                        and progress.complete_cells == len(run.targets)
                        and progress.cutoff_invalid == 0
                    ):
                        stats[run.lottery].verified_strategies += 1
                    else:
                        stats[run.lottery].unverifiable_strategies += 1
            pair_keys_for_run = [key for key in run.strategies if key[0].endswith("_layout")]
            for structural_key in pair_keys_for_run:
                parent_id = structural_key[0][:-7]
                parent_candidates = [key for key in run.strategies if key[0] == parent_id]
                structural_progress = run.progress.get(structural_key)
                paired = False
                for parent_key in parent_candidates:
                    parent_progress = run.progress.get(parent_key)
                    if structural_progress is None or parent_progress is None:
                        continue
                    if (
                        structural_progress.complete_targets == parent_progress.complete_targets
                        and structural_progress.ticket_counts_by_target
                        == parent_progress.ticket_counts_by_target
                        and frozenset(structural_progress.complete_targets) == run.targets
                    ):
                        paired = True
                        break
                if not paired:
                    stats[run.lottery].mismatched_period_pairs += 1

        result_rows: dict[str, dict[str, CheckResult]] = {}
        contract_ok = _contract_includes_general()
        for lottery in LOTTERIES:
            item = stats[lottery]
            target_ids_with_data = (
                item.evaluation_targets > 0
                and item.target_evidence >= item.evaluation_targets
                and item.cells > 0
            )
            result_rows[lottery] = {
                "prize_definition": CheckResult(
                    "PASS" if contract_ok and item.definition_conflicts == 0 else "FAIL",
                    f"event=OFFICIAL_ANY_PRIZE; General probe={'PASS' if contract_ok else 'FAIL'}; "
                    f"conflicting run definitions={item.definition_conflicts}",
                ),
                "ticket_sorting": CheckResult(
                    "PASS" if item.unsorted_tickets == 0 else "FAIL",
                    f"complete ticket groups={item.ticket_groups}; "
                    f"unsorted={item.unsorted_tickets}",
                ),
                "structural_pairing": CheckResult(
                    "PASS"
                    if item.unpaired_variants == 0
                    and item.mismatched_period_pairs == 0
                    and item.unknown_structural_cells == 0
                    else "FAIL",
                    f"variants={item.structural_variants}; unpaired={item.unpaired_variants}; "
                    f"same-period mismatches={item.mismatched_period_pairs}; "
                    f"unmanifested={item.unknown_structural_cells}",
                ),
                "holdout_zero": CheckResult(
                    "PASS" if item.holdout_reads == 0 else "FAIL",
                    f"declared holdout reads={item.holdout_reads}; "
                    f"external holdout sources opened=0",
                ),
                "numeric_cells": CheckResult(
                    "PASS"
                    if item.numeric_errors == 0
                    and item.incomplete_cells == 0
                    and item.matrix_invalid_runs == 0
                    and item.complete_cells > 0
                    else "FAIL",
                    f"numeric complete cells={item.numeric_cells}/{item.complete_cells}; "
                    f"invalid or missing values={item.numeric_errors}; "
                    f"non-complete cells excluded={item.incomplete_cells}",
                ),
                "cutoff_verifiable": CheckResult(
                    "PASS"
                    if item.cutoff_invalid == 0
                    and item.matrix_invalid_runs == 0
                    and item.inventory_invalid_runs == 0
                    and item.verified_strategies > 0
                    else "FAIL",
                    f"verified strategies={item.verified_strategies}; "
                    f"unverifiable strategies={item.unverifiable_strategies}; "
                    f"invalid cutoffs={item.cutoff_invalid}; "
                    f"matrix-invalid runs={item.matrix_invalid_runs}; "
                    f"inventory-mismatch runs={item.inventory_invalid_runs}",
                ),
                "lottery_data": CheckResult(
                    "PASS" if target_ids_with_data else "FAIL",
                    f"manifest targets={item.evaluation_targets}; "
                    f"target evidence={item.target_evidence}; replay cells={item.cells}",
                ),
            }

        counts = {
            lottery: {
                "evaluation_targets": stats[lottery].evaluation_targets,
                "target_evidence": stats[lottery].target_evidence,
                "cells": stats[lottery].cells,
                "complete_cells": stats[lottery].complete_cells,
                "numeric_cells": stats[lottery].numeric_cells,
                "numeric_errors": stats[lottery].numeric_errors,
                "unsorted_tickets": stats[lottery].unsorted_tickets,
                "ticket_groups": stats[lottery].ticket_groups,
                "structural_variants": stats[lottery].structural_variants,
                "unpaired_variants": stats[lottery].unpaired_variants,
                "mismatched_period_pairs": stats[lottery].mismatched_period_pairs,
                "holdout_reads": stats[lottery].holdout_reads,
                "cutoff_invalid": stats[lottery].cutoff_invalid,
                "matrix_invalid_runs": stats[lottery].matrix_invalid_runs,
                "inventory_invalid_runs": stats[lottery].inventory_invalid_runs,
                "verified_strategies": stats[lottery].verified_strategies,
                "unverifiable_strategies": stats[lottery].unverifiable_strategies,
            }
            for lottery in LOTTERIES
        }
        report = AuditReport(path, result_rows, counts, holdout_source_opens=0)
        return report
    finally:
        connection.rollback()
        connection.close()


def _default_database() -> Path:
    from lottolab.infrastructure.persistence.project_database_paths import (
        project_database_environment,
    )

    configured = project_database_environment({}).get("LOTTOLAB_REPLAY_BACKFILL_DB")
    if not configured:
        raise ValueError("LOTTOLAB_REPLAY_BACKFILL_DB is not configured")
    return Path(configured).expanduser().resolve(strict=True)


def _apfs_clone(source: Path) -> Path:
    from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root

    project_root = canonical_project_root()
    scratch = project_root / ".task-data" / "_scratch" / "ranking-trust-audit"
    scratch.mkdir(parents=True, exist_ok=True)
    base = datetime.now().strftime("%Y%m%dT%H%M%S")
    counter = 0
    while True:
        suffix = "" if counter == 0 else f"-{counter}"
        target_dir = scratch / f"{base}{suffix}"
        try:
            target_dir.mkdir()
            break
        except FileExistsError:
            counter += 1
    target = target_dir / f"{source.stem}-readonly{source.suffix}"
    subprocess.run(["cp", "-c", str(source), str(target)], check=True)
    return target


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "Read-only ranking trust audit").splitlines()[0]
    )
    parser.add_argument(
        "--db",
        type=Path,
        help="replay database to audit (default: registered replay-backfill database)",
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help=(
            "read the supplied path directly in SQLite mode=ro; "
            "use only for an existing safe copy"
        ),
    )
    args = parser.parse_args(argv)
    try:
        source = args.db.expanduser().resolve(strict=True) if args.db else _default_database()
        database = source if args.direct else _apfs_clone(source)
        report = audit_database(database)
    except (OSError, RuntimeError, sqlite3.Error, ValueError, subprocess.CalledProcessError) as exc:
        print(f"AUDIT ERROR: {exc}", file=sys.stderr)
        return 2
    print(report.render())
    return 0 if report.status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
