#!/usr/bin/env python3
"""Build a read-only import plan from replay stage databases.

The planner opens each database with SQLite ``mode=ro`` and ``query_only``.
It refuses databases with writer or journal sidecars, excludes incomplete and
overlapping stage files from suggested merge commands, and never runs a merge.
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound

SAFE_DRAW_MAX: dict[str, str] = {
    "BIG_LOTTO": "115000011",
    "DAILY_539": "115000102",
    "POWER_LOTTO": "114000065",
}
SIDECAR_SUFFIXES = (".writer.lock", "-journal", "-wal", "-shm")
CELL_TABLE = "replay_backfill_cells"
INVENTORY_TABLE = "replay_backfill_strategy_inventory"
TARGET_TABLE = "replay_backfill_targets"
RUN_CELL_TABLE = "replay_backfill_run_cells"

Identity = tuple[str, str, str]
CellKey = tuple[str, str, str, str, str, str]


@dataclass
class StrategyObservation:
    lottery_type: str
    strategy_id: str
    strategy_version: str
    classification: str
    in_policy_denominator: bool
    complete_cells: int = 0
    not_eligible_cells: int = 0
    typed_closure_cells: int = 0
    failed_cells: int = 0
    other_cells: int = 0
    leading_warmup_cells: int = 0
    gaps_after_warmup: int = 0
    expected_targets: int = 0
    unique_targets: int = 0
    full_history: bool = False
    deferred_activation: bool = False
    source_order_v1: bool = False


@dataclass
class SourceObservation:
    label: str
    path: str
    kind: str
    status: str
    reasons: list[str] = field(default_factory=list[str])
    size_bytes_before: int | None = None
    size_bytes_after: int | None = None
    mtime_ns_before: int | None = None
    mtime_ns_after: int | None = None
    strategy_count: int = 0
    cell_count: int = 0
    expected_cells: int = 0
    linked_cells: int = 0
    unlinked_cells: int = 0
    status_counts: dict[str, int] = field(default_factory=dict[str, int])
    execution_versions: list[str] = field(default_factory=list[str])
    strategy_rows: list[StrategyObservation] = field(default_factory=list[StrategyObservation])
    overlap_count: int = 0
    overlapped_sources: list[str] = field(default_factory=list[str])
    ready_for_merge: bool = False
    merge_order: str | None = None
    command: str | None = None
    cell_keys: set[CellKey] = field(default_factory=set[CellKey], repr=False)


def _parse_label_path(value: str) -> tuple[str, Path]:
    label, separator, raw_path = value.partition("=")
    label = label.strip()
    raw_path = raw_path.strip()
    if not separator or not label or not raw_path:
        raise ValueError(f"expected LABEL=ABSOLUTE_PATH, got {value!r}")
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        raise ValueError(f"database path must be absolute: {raw_path}")
    return label, path


def _parse_pair(value: str) -> tuple[str, str]:
    left, separator, right = value.partition(",")
    if not separator or not left.strip() or not right.strip():
        raise ValueError("comparison pair must be LABEL_A,LABEL_B")
    return left.strip(), right.strip()


def _parse_filter(value: str) -> tuple[str, str]:
    label, separator, strategy_id = value.partition("=")
    if not separator or not label.strip() or not strategy_id.strip():
        raise ValueError(f"expected LABEL=STRATEGY_ID, got {value!r}")
    return label.strip(), strategy_id.strip()


def _coverage_context(
    coverage: dict[str, Any],
) -> tuple[set[Identity], set[Identity], set[Identity], dict[str, int], int, int]:
    covered: set[Identity] = set()
    in_scope: set[Identity] = set()
    full: set[Identity] = set()
    visible: dict[str, int] = {}
    lotteries_raw = coverage.get("lotteries", {})
    if isinstance(lotteries_raw, dict):
        lotteries = cast(dict[str, Any], lotteries_raw)
        for lottery, raw in lotteries.items():
            if not isinstance(raw, dict):
                continue
            lottery_data = cast(dict[str, Any], raw)
            history_raw = lottery_data.get("history_depth")
            if isinstance(history_raw, dict):
                history = cast(dict[str, Any], history_raw)
                visible_draws = history.get("visible_draws")
                if type(visible_draws) is int:
                    visible[str(lottery)] = visible_draws
            dispositions_raw = lottery_data.get("identity_dispositions", [])
            if not isinstance(dispositions_raw, list):
                continue
            dispositions = cast(list[Any], dispositions_raw)
            for row in dispositions:
                if not isinstance(row, dict):
                    continue
                disposition = cast(dict[str, Any], row)
                sid = disposition.get("strategy_id")
                version = disposition.get("strategy_version")
                row_lottery = disposition.get("lottery_type", lottery)
                if not all(isinstance(v, str) and v for v in (sid, version, row_lottery)):
                    continue
                identity = (str(row_lottery), str(sid), str(version))
                in_scope.add(identity)
                if disposition.get("disposition") == "COVERED":
                    covered.add(identity)
                row_history_raw = disposition.get("history_depth")
                if isinstance(row_history_raw, dict):
                    row_history = cast(dict[str, Any], row_history_raw)
                    if row_history.get("fully_covered_by_any_row") is True:
                        full.add(identity)
        totals_raw = coverage.get("totals", {})
        if isinstance(totals_raw, dict):
            totals = cast(dict[str, Any], totals_raw)
            history_raw = totals.get("history_depth", {})
            if isinstance(history_raw, dict):
                history = cast(dict[str, Any], history_raw)
                visible_by_lottery_raw = history.get("visible_draws_by_lottery")
            else:
                visible_by_lottery_raw = None
            if isinstance(visible_by_lottery_raw, dict):
                visible_by_lottery = cast(dict[str, Any], visible_by_lottery_raw)
                visible.update(
                    {
                        str(key): value
                        for key, value in visible_by_lottery.items()
                        if type(value) is int
                    }
                )
            denominator = int(totals.get("policy_denominator", 0) or 0)
            valid_covered = int(totals.get("valid_covered_identities", 0) or 0)
            return covered, in_scope, full, visible, denominator, valid_covered
    return covered, in_scope, full, visible, 0, 0


def _sidecars(path: Path) -> list[Path]:
    return [
        Path(str(path) + suffix) for suffix in SIDECAR_SUFFIXES if Path(str(path) + suffix).exists()
    ]


def _safe_where(lotteries: set[str] | None = None) -> str:
    return " OR ".join(
        f"(lottery_type='{lottery}' AND CAST(target_draw_id AS INTEGER)<={int(draw_id)})"
        for lottery, draw_id in SAFE_DRAW_MAX.items()
        if lotteries is None or lottery in lotteries
    )


def _analyse_source(
    label: str,
    path: Path,
    kind: str,
    covered: set[Identity],
    in_scope: set[Identity],
    deferred: set[str],
    visible_draws: dict[str, int],
    strategy_filter: set[str] | None = None,
) -> SourceObservation:
    result = SourceObservation(label=label, path=str(path), kind=kind, status="UNREAD")
    if not path.is_file():
        result.status = "MISSING"
        result.reasons.append("database path does not exist")
        return result
    before = path.stat()
    result.size_bytes_before = before.st_size
    result.mtime_ns_before = before.st_mtime_ns
    sidecars = _sidecars(path)
    if sidecars:
        result.status = "BUSY_OR_JOURNALED"
        result.reasons.append(
            "writer or SQLite journal sidecar present: " + ", ".join(p.name for p in sidecars)
        )
        result.size_bytes_after = before.st_size
        result.mtime_ns_after = before.st_mtime_ns
        return result
    if before.st_size == 0:
        result.status = "EMPTY"
        result.reasons.append("database file is empty")
        result.size_bytes_after = before.st_size
        result.mtime_ns_after = before.st_mtime_ns
        return result
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=2.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if CELL_TABLE not in tables:
            connection.close()
            result.status = "EMPTY"
            result.reasons.append("replay cell table is absent")
            return _finish_stat(result, path, before)

        where = _safe_where()
        if strategy_filter and INVENTORY_TABLE in tables:
            placeholders = ",".join("?" for _ in strategy_filter)
            filter_lotteries = {
                str(row[0])
                for row in connection.execute(
                    f"SELECT DISTINCT lottery_type FROM {INVENTORY_TABLE} "
                    f"WHERE strategy_id IN ({placeholders})",
                    tuple(sorted(strategy_filter)),
                )
            }
            where = _safe_where(filter_lotteries) if filter_lotteries else "0"
        parameters: tuple[str, ...] = ()
        if strategy_filter:
            placeholders = ",".join("?" for _ in strategy_filter)
            where += f" AND strategy_id IN ({placeholders})"
            parameters = tuple(sorted(strategy_filter))
        index_names = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?",
                (CELL_TABLE,),
            )
        }
        index_clause = (
            " INDEXED BY replay_backfill_filter"
            if strategy_filter and "replay_backfill_filter" in index_names
            else ""
        )
        cell_rows = connection.execute(
            f"SELECT cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
            f"dataset_identity,target_draw_id,execution_status FROM {CELL_TABLE}"
            f"{index_clause} WHERE {where}",
            parameters,
        )
        groups: dict[Identity, StrategyObservation] = {}
        group_statuses: dict[Identity, Counter[str]] = defaultdict(Counter)
        group_targets: dict[Identity, set[str]] = defaultdict(set)
        group_target_statuses: dict[Identity, dict[str, str]] = defaultdict(dict)
        cell_ids_by_identity: dict[Identity, set[str]] = defaultdict(set)
        versions: set[str] = set()
        status_counts: Counter[str] = Counter()
        for row in cell_rows:
            cell_id = str(row["cell_identity"])
            lottery = str(row["lottery_type"])
            sid = str(row["strategy_id"])
            version = str(row["strategy_version"])
            execution_version = str(row["execution_version"] or "")
            dataset_identity = str(row["dataset_identity"] or "")
            target = str(row["target_draw_id"])
            cell_status = str(row["execution_status"])
            identity = (lottery, sid, version)
            key: CellKey = (lottery, sid, version, execution_version, dataset_identity, target)
            result.cell_keys.add(key)
            cell_ids_by_identity[identity].add(cell_id)
            status_counts[cell_status] += 1
            group_statuses[identity][cell_status] += 1
            group_targets[identity].add(target)
            group_target_statuses[identity][target] = cell_status
            versions.add(execution_version)
            groups.setdefault(
                identity,
                StrategyObservation(
                    lottery_type=lottery,
                    strategy_id=sid,
                    strategy_version=version,
                    classification="接替" if identity in covered else "新策略",
                    in_policy_denominator=identity in in_scope,
                    deferred_activation=sid in deferred,
                    source_order_v1=sid.endswith("__source_order_v1"),
                ),
            )

        run_inventory: dict[str, set[Identity]] = defaultdict(set)
        if INVENTORY_TABLE in tables:
            inventory_filter = ""
            inventory_parameters: tuple[str, ...] = ()
            if strategy_filter:
                placeholders = ",".join("?" for _ in strategy_filter)
                inventory_filter = f" WHERE strategy_id IN ({placeholders})"
                inventory_parameters = tuple(sorted(strategy_filter))
            inv_rows = connection.execute(
                f"SELECT DISTINCT run_id,lottery_type,strategy_id,strategy_version "
                f"FROM {INVENTORY_TABLE}"
                f"{inventory_filter}",
                inventory_parameters,
            )
            for row in inv_rows:
                run_id = str(row["run_id"])
                lottery = str(row["lottery_type"])
                sid = str(row["strategy_id"])
                version = str(row["strategy_version"])
                identity = (lottery, sid, version)
                run_inventory[run_id].add(identity)
                groups.setdefault(
                    identity,
                    StrategyObservation(
                        lottery_type=lottery,
                        strategy_id=sid,
                        strategy_version=version,
                        classification="接替" if identity in covered else "新策略",
                        in_policy_denominator=identity in in_scope,
                        deferred_activation=sid in deferred,
                        source_order_v1=sid.endswith("__source_order_v1"),
                    ),
                )

        targets_by_run_lottery: dict[tuple[str, str], set[str]] = defaultdict(set)
        if TARGET_TABLE in tables:
            for lottery, pinned_draw_id in SAFE_DRAW_MAX.items():
                draw_bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
                if draw_bound is None or draw_bound != int(pinned_draw_id):
                    raise ValueError(
                        f"experiment draw bound mismatch for {lottery}: "
                        f"expected {pinned_draw_id}, got {draw_bound}"
                    )
                for row in connection.execute(
                    f"SELECT DISTINCT run_id,lottery_type,target_draw_id FROM {TARGET_TABLE} "
                    "WHERE lottery_type=? AND CAST(target_draw_id AS INTEGER)<=?",
                    (lottery, draw_bound),
                ):
                    targets_by_run_lottery[(str(row["run_id"]), str(row["lottery_type"]))].add(
                        str(row["target_draw_id"])
                    )

        targets_by_identity: dict[Identity, set[str]] = defaultdict(set)
        result.expected_cells = 0
        for run_id, identities in run_inventory.items():
            for identity in identities:
                run_targets = targets_by_run_lottery.get((run_id, identity[0]), set())
                targets_by_identity[identity].update(run_targets)
                result.expected_cells += len(run_targets)
        if not run_inventory:
            for identity, observed_targets in group_targets.items():
                targets_by_identity[identity].update(observed_targets)
                result.expected_cells += len(observed_targets)

        # Verify links only for safe-window cell IDs. The run_id prefix matches
        # the replay table's composite index and avoids scanning out-of-window
        # links or joining the full cell payload table.
        linked_pairs: set[tuple[str, str]] = set()
        if RUN_CELL_TABLE in tables:
            for run_id, identities in run_inventory.items():
                safe_cell_ids = sorted(
                    {
                        cell_id
                        for identity in identities
                        for cell_id in cell_ids_by_identity.get(identity, set())
                    }
                )
                for start in range(0, len(safe_cell_ids), 500):
                    chunk = safe_cell_ids[start : start + 500]
                    if not chunk:
                        continue
                    placeholders = ",".join("?" for _ in chunk)
                    linked_pairs.update(
                        (run_id, str(row[0]))
                        for row in connection.execute(
                            f"SELECT cell_identity FROM {RUN_CELL_TABLE} "
                            f"WHERE run_id=? AND cell_identity IN ({placeholders})",
                            (run_id, *chunk),
                        )
                    )
        result.linked_cells = len(linked_pairs)
        result.unlinked_cells = max(0, result.expected_cells - result.linked_cells)

        for identity, strategy in groups.items():
            statuses = group_statuses.get(identity, Counter())
            strategy.complete_cells = statuses.get("COMPLETE", 0)
            strategy.not_eligible_cells = statuses.get("NOT_ELIGIBLE", 0)
            strategy.typed_closure_cells = statuses.get("TYPED_CLOSURE", 0)
            strategy.failed_cells = statuses.get("FAILED", 0)
            strategy.other_cells = sum(
                count
                for status, count in statuses.items()
                if status not in {"COMPLETE", "NOT_ELIGIBLE", "TYPED_CLOSURE", "FAILED"}
            )
            expected = len(targets_by_identity.get(identity, group_targets.get(identity, set())))
            statuses_by_target = group_target_statuses.get(identity, {})
            strategy.expected_targets = expected
            strategy.unique_targets = len(group_targets.get(identity, set()))
            leading = True
            for target in sorted(statuses_by_target):
                if leading and statuses_by_target[target] == "NOT_ELIGIBLE":
                    strategy.leading_warmup_cells += 1
                    continue
                leading = False
            missing = max(0, expected - strategy.unique_targets)
            strategy.gaps_after_warmup = missing + strategy.failed_cells

        for identity, strategy in groups.items():
            visible = visible_draws.get(identity[0])
            strategy.full_history = (
                visible is not None
                and strategy.expected_targets == visible
                and strategy.gaps_after_warmup == 0
                and strategy.failed_cells == 0
            )

        connection.close()
        after = path.stat()
        if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
            result.status = "CHANGED_DURING_READ"
            result.reasons.append("database size or modification time changed during read")
            return _finish_stat(result, path, before, after)
        if _sidecars(path):
            result.status = "BUSY_OR_JOURNALED"
            result.reasons.append("writer or SQLite journal sidecar appeared during read")
            return _finish_stat(result, path, before, after)
        result.size_bytes_after = after.st_size
        result.mtime_ns_after = after.st_mtime_ns
        result.strategy_count = len(groups)
        result.cell_count = sum(status_counts.values())
        result.status_counts = dict(sorted(status_counts.items()))
        result.execution_versions = sorted(v for v in versions if v)
        result.strategy_rows = sorted(
            groups.values(),
            key=lambda item: (item.lottery_type, item.strategy_id, item.strategy_version),
        )
        if not groups:
            result.status = "EMPTY"
            result.reasons.append("no in-scope strategy cells")
        elif (
            status_counts.get("FAILED", 0)
            or result.unlinked_cells
            or any(s.gaps_after_warmup for s in groups.values())
        ):
            result.status = "INCOMPLETE"
            result.reasons.append("FAILED or post-warmup missing cells are present")
        else:
            result.status = "READY"
    except (OSError, sqlite3.Error, ValueError) as exc:
        result.status = "UNREADABLE"
        result.reasons.append(f"read-only SQLite analysis failed: {type(exc).__name__}: {exc}")
        return _finish_stat(result, path, before)
    return result


def _finish_stat(
    result: SourceObservation,
    path: Path,
    before: Any,
    after: Any | None = None,
) -> SourceObservation:
    try:
        current = after or path.stat()
    except OSError:
        current = None
    if current is not None:
        result.size_bytes_after = current.st_size
        result.mtime_ns_after = current.st_mtime_ns
    result.size_bytes_before = before.st_size
    result.mtime_ns_before = before.st_mtime_ns
    return result


def _compare_sources(left: SourceObservation, right: SourceObservation) -> dict[str, Any]:
    overlap = left.cell_keys & right.cell_keys
    left_pairs = {(key[0], key[1], key[5]) for key in left.cell_keys}
    right_pairs = {(key[0], key[1], key[5]) for key in right.cell_keys}
    shared_pairs = left_pairs & right_pairs
    left_only = sorted(left_pairs - right_pairs)
    right_only = sorted(right_pairs - left_pairs)

    def group_rows(rows: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, str], list[str]] = defaultdict(list)
        for lottery, strategy_id, draw_id in rows:
            grouped[(lottery, strategy_id)].append(draw_id)
        return [
            {
                "lottery_type": lottery,
                "strategy_id": strategy_id,
                "draw_ids": sorted(draw_ids),
                "strategy_draw_count": len(draw_ids),
            }
            for (lottery, strategy_id), draw_ids in sorted(grouped.items())
        ]

    return {
        "left": left.label,
        "right": right.label,
        "overlapping_exact_cells": len(overlap),
        "overlapping_strategy_draw_count": len(shared_pairs),
        "left_only_strategy_draw_count": len(left_only),
        "right_only_strategy_draw_count": len(right_only),
        "left_only_by_strategy": group_rows(left_only),
        "right_only_by_strategy": group_rows(right_only),
    }


def _quote(path: str) -> str:
    return shlex.quote(path)


def render_markdown(plan: dict[str, Any]) -> str:
    lines = [
        "# 入庫總表",
        "",
        f"範圍:coverage policy denominator {plan['coverage']['policy_denominator']};",
        "策略x期安全上限依 BIG_LOTTO 115000011、DAILY_539 115000102、POWER_LOTTO 114000065 過濾。",
        "",
        "## 暫存庫",
        "",
        (
            "| 標籤 | 彩種 | 策略數 | 格數 | 來源 MiB | 狀態數 | 執行版本 | "
            "缺格/FAILED | 分類 | 入庫 | 原因 |"
        ),
        "|---|---|---:|---:|---:|---|---|---:|---|---|---|",
    ]
    for source in plan["sources"]:
        games = ", ".join(sorted({row["lottery_type"] for row in source["strategies"]})) or "未讀"
        classifications = (
            ", ".join(sorted({row["classification"] for row in source["strategies"]})) or "—"
        )
        statuses = (
            ", ".join(f"{key} {value}" for key, value in sorted(source["status_counts"].items()))
            or "未讀"
        )
        gap_total = sum(row["gaps_after_warmup"] for row in source["strategies"])
        reason = "; ".join(source["reasons"]) or "—"
        size_bytes = source["size_bytes_before"]
        size_mib = f"{size_bytes / (1024**2):.1f}" if size_bytes is not None else "—"
        lines.append(
            f"| {source['label']} | {games} | {source['strategy_count']} | "
            f"{source['cell_count']} | {size_mib} | {statuses} | "
            f"{', '.join(source['execution_versions']) or '未讀'} | {gap_total} | "
            f"{classifications} | "
            f"{'可列指令' if source['ready_for_merge'] else '排除'} | {reason} |"
        )
    lines.extend(["", "## 跨庫重疊與缺口", ""])
    lines.append(f"- 可列入指令的暫存庫:{plan['summary']['ready_stage_count']} 庫。")
    lines.append(
        f"- 有重疊的來源配對:{plan['summary']['overlap_pair_count']};"
        f"重疊精確 cell 合計 {plan['summary']['overlap_cell_count']}。"
    )
    lines.append(
        f"- 分母以外策略:{plan['summary']['outside_denominator_count']} 個;"
        "詳見 JSON 的 `outside_denominator_strategies`。"
    )
    lines.append(
        f"- 目前可用 coverage:{plan['coverage']['valid_covered_identities']}/"
        f"{plan['coverage']['policy_denominator']}。"
    )
    projected = plan["projection"]
    lines.append(
        f"- 僅按目前可列入來源估算:coverage {projected['coverage_after_ready_stages']}/"
        f"{plan['coverage']['policy_denominator']};"
        f"完整歷史 {projected['full_history_after_ready_stages']}/"
        f"{projected['policy_denominator']}。仍在寫入或未完成來源未納入估算。"
    )
    space = plan["space_check"]
    lines.append(
        f"- 空間快照:{space['available_bytes'] / (1024**3):.2f} GiB 可用;"
        f"通過完整性與重疊檢核的來源合計 "
        f"{plan['summary']['ready_stage_bytes'] / (1024**2):.2f} MiB。"
    )
    if plan["source_comparisons"]:
        lines.extend(["", "## 參考庫逐策略差異", ""])
        for comparison in plan["source_comparisons"]:
            left_count = comparison["left_only_strategy_draw_count"]
            right_count = comparison["right_only_strategy_draw_count"]
            overlap_count = comparison["overlapping_exact_cells"]
            strategy_draw_count = comparison["overlapping_strategy_draw_count"]
            lines.append(
                f"- {comparison['left']} only:{left_count} 策略x期;"
                f"{comparison['right']} only:{right_count} 策略x期;"
                f"策略x期重疊 {strategy_draw_count};精確 cell 重疊 {overlap_count}。"
                "詳細 draw ID 分組寫在 JSON。"
            )
    lines.extend(["", "## Owner 檢核指令", ""])
    lines.append("所有命令只做 `--check`;未加入 `--execute`。先接替、後新策略;啟用預覽只在最後。")
    lines.extend(["", "```sh"])
    for command in plan["commands"]:
        lines.append(command)
    if not plan["commands"]:
        lines.append("# 沒有暫存庫同時通過唯讀、完整性與重疊檢核。")
    lines.extend(["```", ""])
    if plan["deferred_activation"]:
        lines.append("暫不啟用名單非空;本報告不產生任何啟用指令,避免一併啟用被延後的策略。")
    return "\n".join(lines)


def build_plan(args: argparse.Namespace) -> dict[str, Any]:
    coverage_path = Path(args.coverage_json)
    coverage_value: Any = json.loads(coverage_path.read_text(encoding="utf-8"))
    if not isinstance(coverage_value, dict):
        raise ValueError("coverage JSON root must be an object")
    coverage_raw = cast(dict[str, Any], coverage_value)
    covered, in_scope, full, visible, denominator, valid_covered = _coverage_context(coverage_raw)
    deferred = set(args.do_not_activate)
    requested_pairs = [set(_parse_pair(raw)) for raw in args.compare_pair]
    filters: dict[str, set[str]] = defaultdict(set)
    for raw in args.strategy_filter:
        label, strategy_id = _parse_filter(raw)
        filters[label].add(strategy_id)

    specs: list[tuple[str, Path, str]] = []
    labels: set[str] = set()
    for kind, raw_items in (("stage", args.stage), ("reference", args.reference)):
        for raw in raw_items:
            label, path = _parse_label_path(raw)
            if label in labels:
                raise ValueError(f"duplicate source label: {label}")
            labels.add(label)
            specs.append((label, path, kind))

    unavailable_labels: set[str] = set()
    for label, path, _ in specs:
        if not path.is_file() or _sidecars(path):
            unavailable_labels.add(label)
    skip_reference_labels: set[str] = set()
    for raw_pair in args.compare_pair:
        left_label, right_label = _parse_pair(raw_pair)
        if left_label in unavailable_labels and right_label not in unavailable_labels:
            skip_reference_labels.add(right_label)
        if right_label in unavailable_labels and left_label not in unavailable_labels:
            skip_reference_labels.add(left_label)

    sources: list[SourceObservation] = []
    for label, path, kind in specs:
        if label in skip_reference_labels and kind == "reference" and path.is_file():
            stat = path.stat()
            sources.append(
                SourceObservation(
                    label=label,
                    path=str(path),
                    kind=kind,
                    status="SKIPPED_PARTNER_BUSY",
                    reasons=[
                        "comparison partner has a writer or journal sidecar; "
                        "no paired read performed"
                    ],
                    size_bytes_before=stat.st_size,
                    size_bytes_after=stat.st_size,
                    mtime_ns_before=stat.st_mtime_ns,
                    mtime_ns_after=stat.st_mtime_ns,
                )
            )
            continue
        sources.append(
            _analyse_source(
                label,
                path,
                kind,
                covered,
                in_scope,
                deferred,
                visible,
                filters.get(label),
            )
        )
    comparisons: list[dict[str, Any]] = []
    overlap_pairs = 0
    overlap_cells = 0
    for index, left in enumerate(sources):
        if left.status in {
            "UNREAD",
            "MISSING",
            "EMPTY",
            "BUSY_OR_JOURNALED",
            "SKIPPED_PARTNER_BUSY",
            "UNREADABLE",
            "CHANGED_DURING_READ",
        }:
            continue
        for right in sources[index + 1 :]:
            if right.status in {
                "UNREAD",
                "MISSING",
                "EMPTY",
                "BUSY_OR_JOURNALED",
                "SKIPPED_PARTNER_BUSY",
                "UNREADABLE",
                "CHANGED_DURING_READ",
            }:
                continue
            comparison = _compare_sources(left, right)
            overlap = int(comparison["overlapping_exact_cells"])
            if overlap:
                overlap_pairs += 1
                overlap_cells += overlap
                left.overlap_count += overlap
                right.overlap_count += overlap
                left.overlapped_sources.append(right.label)
                right.overlapped_sources.append(left.label)
            if {left.label, right.label} in requested_pairs:
                comparisons.append(comparison)

    command_rows: list[SourceObservation] = []
    for source in sources:
        if source.kind != "stage":
            continue
        if source.status == "READY" and source.overlap_count == 0:
            source.ready_for_merge = True
            source.merge_order = (
                "takeover"
                if any(
                    (row.lottery_type, row.strategy_id, row.strategy_version) in covered
                    for row in source.strategy_rows
                )
                else "new"
            )
            command_rows.append(source)
        elif source.overlap_count:
            source.status = "OVERLAP"
            source.reasons.append(
                "overlaps another supplied stage or reference; do not merge this file "
                "without rebuilding a disjoint source"
            )

    command_rows.sort(
        key=lambda source: (0 if source.merge_order == "takeover" else 1, source.label)
    )
    commands: list[str] = []
    project_root = str(Path(args.project_root).resolve())
    merge_tool = str(Path(project_root) / "tools/msa_merge.py")
    for source in command_rows:
        flags = " --take-over-lineage" if source.merge_order == "takeover" else ""
        commands.append(
            f"cd {_quote(project_root)} && {shlex.quote(sys.executable)} {_quote(merge_tool)} "
            f"--source {_quote(source.path)}{flags} --check"
        )
        source.command = commands[-1]
    if not deferred and command_rows:
        commands.append(
            f"cd {_quote(project_root)} && {shlex.quote(sys.executable)} {_quote(merge_tool)} "
            "--activate-single-version-cohorts --check"
        )

    outside: list[dict[str, str]] = []
    all_stage_identities: set[Identity] = set()
    all_stage_full: set[Identity] = set()
    for source in sources:
        for strategy in source.strategy_rows:
            identity = (strategy.lottery_type, strategy.strategy_id, strategy.strategy_version)
            all_stage_identities.add(identity)
            if strategy.full_history:
                all_stage_full.add(identity)
            if not strategy.in_policy_denominator:
                outside.append(
                    {
                        "source": source.label,
                        "lottery_type": strategy.lottery_type,
                        "strategy_id": strategy.strategy_id,
                        "strategy_version": strategy.strategy_version,
                    }
                )
    imported_identities: set[Identity] = {
        (row.lottery_type, row.strategy_id, row.strategy_version)
        for source in command_rows
        for row in source.strategy_rows
    }
    coverage_after = min(
        denominator, valid_covered + len((imported_identities & in_scope) - covered)
    )
    full_after = len(full | (all_stage_full & imported_identities & in_scope))
    output_dir = Path(args.json_out).expanduser().resolve().parent
    space_path = output_dir
    while not space_path.exists() and space_path != space_path.parent:
        space_path = space_path.parent
    disk_space = shutil.disk_usage(space_path)
    return {
        "schema": "msa-import-plan/1",
        "coverage_path": str(coverage_path.resolve()),
        "coverage": {
            "policy_denominator": denominator,
            "valid_covered_identities": valid_covered,
            "full_history_count": len(full),
            "visible_draws_by_lottery": visible,
        },
        "safe_draw_max": SAFE_DRAW_MAX,
        "deferred_activation": sorted(deferred),
        "sources": [
            {
                **{key: value for key, value in asdict(source).items() if key != "cell_keys"},
                "strategies": [asdict(strategy) for strategy in source.strategy_rows],
            }
            for source in sources
        ],
        "source_comparisons": comparisons,
        "outside_denominator_strategies": outside,
        "summary": {
            "ready_stage_count": len(command_rows),
            "overlap_pair_count": overlap_pairs,
            "overlap_cell_count": overlap_cells,
            "outside_denominator_count": len(
                {(r["lottery_type"], r["strategy_id"], r["strategy_version"]) for r in outside}
            ),
            "strategy_count_in_all_read_sources": len(all_stage_identities),
            "ready_stage_bytes": sum(source.size_bytes_before or 0 for source in command_rows),
        },
        "projection": {
            "basis": "ready stage databases only; busy or incomplete sources excluded",
            "coverage_after_ready_stages": coverage_after,
            "full_history_after_ready_stages": full_after,
            "policy_denominator": denominator,
        },
        "space_check": {
            "path": str(space_path),
            "total_bytes": disk_space.total,
            "used_bytes": disk_space.used,
            "available_bytes": disk_space.free,
        },
        "commands": commands,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--coverage-json", required=True, help="existing ranking coverage JSON")
    parser.add_argument(
        "--stage",
        action="append",
        default=[],
        metavar="LABEL=PATH",
        help="stage eligible for merge planning",
    )
    parser.add_argument(
        "--reference",
        action="append",
        default=[],
        metavar="LABEL=PATH",
        help="read-only comparison database",
    )
    parser.add_argument(
        "--compare-pair", default=[], action="append", help="reference labels to diff, e.g. m2,bl77"
    )
    parser.add_argument(
        "--strategy-filter",
        default=[],
        action="append",
        metavar="LABEL=STRATEGY_ID",
        help="limit one reference database to selected strategies",
    )
    parser.add_argument("--do-not-activate", default=[], action="append", metavar="STRATEGY_ID")
    parser.add_argument("--project-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--json-out", required=True, help="write JSON plan")
    parser.add_argument("--markdown-out", required=True, help="write Markdown plan")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        plan = build_plan(args)
        # JSON roundtrip before serializing any report data, as required by project rules.
        serializable = json.loads(json.dumps(plan, ensure_ascii=False, sort_keys=True))
        json_path = Path(args.json_out)
        markdown_path = Path(args.markdown_out)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(
            json.dumps(serializable, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        markdown_path.write_text(render_markdown(serializable), encoding="utf-8")
        print(
            f"PASS sources={len(serializable['sources'])} "
            f"ready={serializable['summary']['ready_stage_count']} "
            f"overlap_pairs={serializable['summary']['overlap_pair_count']} "
            f"json={json_path} markdown={markdown_path}"
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
