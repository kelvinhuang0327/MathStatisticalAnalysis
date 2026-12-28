"""Read-only, sampled comparison of staged replay cells with current strategy code."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast
from urllib.parse import quote

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.use_cases.historical_replay_controller import (
    HistoricalReplayAdapter,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    ReplayDraw,
    ReplayEvaluation,
    ReplayStrategy,
    ReplayTicket,
)
from lottolab.interfaces.cli.replay_backfill import build_adapter, execution_source_identity

try:
    from .msa_job_inputs_check import CheckResult, JobInputChecker
except ImportError:
    from msa_job_inputs_check import CheckResult, JobInputChecker

StrategyKey = tuple[str, str, str]
CellKey = tuple[str, str, str, str]
SampleGenerator = Callable[
    [tuple[ReplayDraw, ...], ReplayDraw], tuple[ReplayTicket, ...]
]
SampleEvaluator = Callable[[ReplayTicket, ReplayDraw], ReplayEvaluation]

STATUS_NO_RERUN = "NO_RERUN"
STATUS_RERUN = "RERUN"
STATUS_UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class StrategyRuntime:
    strategy_id: str
    strategy_version: str
    source_identity: str
    generate: SampleGenerator
    evaluate: SampleEvaluator


@dataclass(frozen=True, slots=True)
class StoredCell:
    cell_identity: str
    lottery_type: str
    strategy_id: str
    strategy_version: str
    target_draw_id: str
    dataset_identity: str
    execution_status: str
    execution_version: str

    @property
    def strategy_key(self) -> StrategyKey:
        return (self.lottery_type, self.strategy_id, self.strategy_version)


@dataclass(slots=True)
class StageSnapshot:
    path: Path
    sha256_before: str
    sha256_after: str = ""
    cells: dict[StrategyKey, dict[str, StoredCell]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    targets: dict[str, dict[str, ReplayDraw]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    source_identities: dict[StrategyKey, set[str]] = field(
        default_factory=lambda: defaultdict(set)
    )
    ambiguous_groups: set[StrategyKey] = field(
        default_factory=lambda: set[StrategyKey]()
    )
    cutoffs: dict[str, int] = field(default_factory=lambda: dict[str, int]())


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _connect_read_only(path: Path) -> sqlite3.Connection:
    encoded = quote(path.as_posix(), safe="/")
    return sqlite3.connect(f"file:{encoded}?mode=ro&immutable=1", uri=True)


def _parse_number_list(raw: object, label: str) -> tuple[int, ...]:
    if not isinstance(raw, str):
        raise ValueError(f"{label} is not JSON text")
    value: object = json.loads(raw)
    if type(value) is not list:
        raise ValueError(f"{label} is not a JSON list")
    numbers = cast(list[object], value)
    if not all(type(number) is int for number in numbers):
        raise ValueError(f"{label} contains a non-integer")
    return tuple(cast(list[int], numbers))


def _target_from_row(
    lottery_type: LotteryType,
    draw_id: object,
    draw_date: object,
    main_numbers_json: object,
    special_numbers_json: object,
) -> ReplayDraw:
    if not isinstance(draw_id, str) or not draw_id.isdigit():
        raise ValueError("target has an invalid draw id")
    if not isinstance(draw_date, str):
        raise ValueError("target has an invalid draw date")
    from datetime import date

    main_numbers = _parse_number_list(main_numbers_json, "actual_main_numbers_json")
    special_numbers = _parse_number_list(
        special_numbers_json, "actual_special_numbers_json"
    )
    if len(special_numbers) > 1:
        raise ValueError(f"target {draw_id} has more than one special number")
    return ReplayDraw(
        lottery_type=lottery_type,
        draw_number=draw_id,
        draw_date=date.fromisoformat(draw_date),
        main_numbers=main_numbers,
        special_number=special_numbers[0] if special_numbers else None,
    )


def _load_snapshot(path: Path) -> StageSnapshot:
    before = _sha256_file(path)
    snapshot = StageSnapshot(path=path, sha256_before=before)
    if Path(f"{path}-wal").exists():
        raise ValueError("WAL sidecar exists; refusing an immutable partial view")

    with closing(_connect_read_only(path)) as connection:
        connection.execute("PRAGMA query_only=ON")
        table_names = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        required = {
            "replay_backfill_cells",
            "replay_backfill_targets",
            "replay_backfill_strategy_inventory",
            "replay_backfill_tickets",
        }
        missing = sorted(required - table_names)
        if missing:
            raise ValueError(f"missing replay tables: {', '.join(missing)}")

        lottery_values = [
            str(row[0])
            for row in connection.execute(
                "SELECT DISTINCT lottery_type FROM replay_backfill_cells"
            )
        ]
        for lottery_value in lottery_values:
            lottery_type = LotteryType(lottery_value)
            upper_bound = draw_upper_bound(
                lottery_value, DrawReadMode.EXPERIMENT
            )
            if upper_bound is None:
                raise ValueError(f"no experiment cutoff for {lottery_value}")
            snapshot.cutoffs[lottery_value] = upper_bound

            # Every query that reads draw rows has the experiment cutoff in SQL.
            cell_rows = connection.execute(
                "SELECT cell_identity,strategy_id,strategy_version,target_draw_id,"
                "dataset_identity,execution_status,execution_version "
                "FROM replay_backfill_cells WHERE lottery_type=? "
                "AND CAST(target_draw_id AS INTEGER)<=?",
                (lottery_value, upper_bound),
            )
            for row in cell_rows:
                cell = StoredCell(
                    cell_identity=str(row[0]),
                    lottery_type=lottery_value,
                    strategy_id=str(row[1]),
                    strategy_version=str(row[2]),
                    target_draw_id=str(row[3]),
                    dataset_identity=str(row[4]),
                    execution_status=str(row[5]),
                    execution_version=str(row[6]),
                )
                group = cell.strategy_key
                existing = snapshot.cells[group].get(cell.target_draw_id)
                if existing is not None and (
                    existing.cell_identity != cell.cell_identity
                    or existing.dataset_identity != cell.dataset_identity
                    or existing.execution_status != cell.execution_status
                    or existing.execution_version != cell.execution_version
                ):
                    snapshot.ambiguous_groups.add(group)
                elif existing is None:
                    snapshot.cells[group][cell.target_draw_id] = cell

            inventory_rows = connection.execute(
                "SELECT strategy_id,strategy_version,source_identity "
                "FROM replay_backfill_strategy_inventory WHERE lottery_type=?",
                (lottery_value,),
            )
            for strategy_id, strategy_version, source_identity in inventory_rows:
                if isinstance(source_identity, str) and source_identity:
                    snapshot.source_identities[
                        (lottery_value, str(strategy_id), str(strategy_version))
                    ].add(source_identity)

            target_rows = connection.execute(
                "SELECT target_draw_id,target_draw_date,actual_main_numbers_json,"
                "actual_special_numbers_json FROM replay_backfill_targets "
                "WHERE lottery_type=? AND CAST(target_draw_id AS INTEGER)<=? "
                "ORDER BY CAST(target_draw_id AS INTEGER)",
                (lottery_value, upper_bound),
            )
            for row in target_rows:
                target = _target_from_row(lottery_type, *row)
                existing_target = snapshot.targets[lottery_value].get(
                    target.draw_number
                )
                if existing_target is not None and existing_target != target:
                    raise ValueError(
                        f"conflicting stored target rows for {target.draw_number}"
                    )
                snapshot.targets[lottery_value][target.draw_number] = target

    snapshot.sha256_after = _sha256_file(path)
    if snapshot.sha256_before != snapshot.sha256_after:
        raise ValueError("database bytes changed during read-only inspection")
    if not snapshot.cells:
        raise ValueError("database has no replay cells within the experiment cutoff")
    return snapshot


def _load_current_runtimes(
    lottery_type: LotteryType,
) -> dict[str, StrategyRuntime]:
    bindings, accounts = native_strategy_inventory(
        lottery_type, include_explicit_k5_research=True
    )
    adapter: HistoricalReplayAdapter = build_adapter(lottery_type, bindings)
    runtimes: dict[str, StrategyRuntime] = {}
    for binding in bindings:
        raw_account = accounts.get(binding.strategy.strategy_id)
        account = cast(dict[str, object], raw_account) if isinstance(raw_account, dict) else {}
        source_identity = account.get("source_identity")
        if not isinstance(source_identity, str):
            source_identity = ""
        strategy = binding.strategy

        def generate(
            history: tuple[ReplayDraw, ...],
            target: ReplayDraw,
            selected_strategy: ReplayStrategy = strategy,
        ) -> tuple[ReplayTicket, ...]:
            return adapter.generate(selected_strategy, history, target)

        def evaluate(
            ticket: ReplayTicket,
            target: ReplayDraw,
            selected_strategy: ReplayStrategy = strategy,
        ) -> ReplayEvaluation:
            return adapter.evaluate(selected_strategy, ticket, target)

        runtimes[binding.strategy.strategy_id] = StrategyRuntime(
            strategy_id=binding.strategy.strategy_id,
            strategy_version=binding.strategy.strategy_version,
            source_identity=source_identity,
            generate=generate,
            evaluate=evaluate,
        )
    return runtimes


def _sample_ids(cells: dict[str, StoredCell]) -> tuple[str, ...]:
    eligible = sorted(
        (cell.target_draw_id for cell in cells.values() if cell.execution_status == "COMPLETE"),
        key=int,
    )
    if not eligible:
        return ()
    indexes = (0, len(eligible) // 2, len(eligible) - 1)
    return tuple(dict.fromkeys(eligible[index] for index in indexes))


def _json_digest(value: object) -> str:
    normalized = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    payload = json.dumps(
        normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _stored_ticket_rows(
    database: Path, cell_identity: str
) -> tuple[tuple[int, tuple[int, ...], tuple[int, ...], int | None, int | None, str | None], ...]:
    with closing(_connect_read_only(database)) as connection:
        connection.execute("PRAGMA query_only=ON")
        rows = connection.execute(
            "SELECT ticket_position,main_numbers_json,special_numbers_json,"
            "main_hit_count,special_hit,prize_tier FROM replay_backfill_tickets "
            "WHERE cell_identity=? ORDER BY ticket_position",
            (cell_identity,),
        )
        result: list[
            tuple[int, tuple[int, ...], tuple[int, ...], int | None, int | None, str | None]
        ] = []
        for row in rows:
            main_numbers = _parse_number_list(row[1], "main_numbers_json")
            special_numbers = _parse_number_list(row[2], "special_numbers_json")
            main_hits = int(row[3]) if row[3] is not None else None
            special_hit = int(row[4]) if row[4] is not None else None
            prize_tier = str(row[5]) if row[5] is not None else None
            result.append(
                (
                    int(row[0]),
                    main_numbers,
                    special_numbers,
                    main_hits,
                    special_hit,
                    prize_tier,
                )
            )
        return tuple(result)


def _recompute_sample(
    snapshot: StageSnapshot,
    cell: StoredCell,
    runtime: StrategyRuntime,
) -> dict[str, object]:
    target_pool = snapshot.targets.get(cell.lottery_type, {})
    target = target_pool.get(cell.target_draw_id)
    if target is None:
        raise ValueError("sample target draw is absent from the stored target snapshot")
    history = tuple(
        sorted(
            (
                draw
                for draw_id, draw in target_pool.items()
                if int(draw_id) < int(target.draw_number)
            ),
            key=lambda draw: (draw.draw_date, int(draw.draw_number)),
        )
    )
    tickets = runtime.generate(history, target)
    generated_rows: list[tuple[int, tuple[int, ...], tuple[int, ...], int, int, str | None]] = []
    for ticket in tickets:
        evaluation = runtime.evaluate(ticket, target)
        generated_rows.append(
            (
                ticket.ticket_position,
                ticket.main_numbers,
                () if ticket.special_number is None else (ticket.special_number,),
                evaluation.zone1_hits,
                int(evaluation.zone2_hit),
                evaluation.prize_tier,
            )
        )
    stored_rows = _stored_ticket_rows(snapshot.path, cell.cell_identity)
    ticket_shape_equal = tuple(
        (row[0], row[1], row[2]) for row in generated_rows
    ) == tuple((row[0], row[1], row[2]) for row in stored_rows)
    score_equal = tuple(
        (row[3], row[4], row[5]) for row in generated_rows
    ) == tuple((row[3], row[4], row[5]) for row in stored_rows)
    current_hash = _json_digest(generated_rows)
    stored_hash = _json_digest(stored_rows)
    return {
        "draw_id": cell.target_draw_id,
        "stored_status": cell.execution_status,
        "recomputed_status": "COMPLETE" if tickets else "EMPTY",
        "ticket_match": ticket_shape_equal,
        "score_match": score_equal,
        "match": ticket_shape_equal and score_equal and bool(tickets),
        "stored_result_sha256": stored_hash,
        "recomputed_result_sha256": current_hash,
    }


def _strategy_result(
    snapshot: StageSnapshot,
    strategy_key: StrategyKey,
    runtime: StrategyRuntime | None,
    current_execution_version: str,
) -> dict[str, object]:
    cells = snapshot.cells.get(strategy_key, {})
    stored_identity_values = sorted(snapshot.source_identities.get(strategy_key, set()))
    execution_versions = sorted(
        {cell.execution_version for cell in cells.values() if cell.execution_version}
    )
    evidence: dict[str, object] = {
        "lottery_type": strategy_key[0],
        "strategy_id": strategy_key[1],
        "strategy_version": strategy_key[2],
        "stored_execution_versions": execution_versions,
        "current_execution_version": current_execution_version,
        "execution_version_changed": any(
            version != current_execution_version for version in execution_versions
        ),
        "stored_strategy_source_identities": stored_identity_values,
        "sample_rule": "COMPLETE cells sorted by numeric draw id; first, lower-middle, last",
        "samples": [],
    }
    if runtime is None:
        evidence.update(
            status=STATUS_UNKNOWN,
            status_zh="無法判斷",
            reason="strategy is absent from the current native replay inventory",
        )
        return evidence

    if runtime.strategy_version != strategy_key[2]:
        evidence.update(
            status=STATUS_UNKNOWN,
            status_zh="無法判斷",
            reason=(
                "stored strategy version does not match the current native inventory: "
                f"stored={strategy_key[2]}, current={runtime.strategy_version}"
            ),
        )
        return evidence

    if strategy_key in snapshot.ambiguous_groups:
        evidence.update(
            status=STATUS_UNKNOWN,
            status_zh="無法判斷",
            reason="multiple stored datasets disagree for this strategy and target",
        )
        return evidence

    sample_ids = _sample_ids(cells)
    evidence["sample_draw_ids"] = list(sample_ids)
    if not sample_ids:
        evidence.update(
            status=STATUS_UNKNOWN,
            status_zh="無法判斷",
            reason="no COMPLETE cell is available for an actual recomputation sample",
        )
        return evidence

    sample_results: list[dict[str, object]] = []
    try:
        for draw_id in sample_ids:
            sample_results.append(
                _recompute_sample(snapshot, cells[draw_id], runtime)
            )
    except Exception as exc:
        evidence.update(
            status=STATUS_UNKNOWN,
            status_zh="無法判斷",
            reason=f"sample recomputation failed: {type(exc).__name__}: {exc}",
            samples=sample_results,
        )
        return evidence
    evidence["samples"] = sample_results
    mismatches = [
        str(sample["draw_id"]) for sample in sample_results if sample["match"] is not True
    ]
    source_identity_matches = (
        bool(runtime.source_identity)
        and stored_identity_values == [runtime.source_identity]
    )
    evidence["current_strategy_source_identity"] = runtime.source_identity
    evidence["strategy_source_identity_matches"] = source_identity_matches
    if mismatches:
        evidence.update(
            status=STATUS_RERUN,
            status_zh="要重跑",
            reason="actual sampled ticket or score output changed",
            mismatched_sample_draw_ids=mismatches,
        )
    elif not source_identity_matches:
        evidence.update(
            status=STATUS_UNKNOWN,
            status_zh="無法判斷",
            reason=(
                "sample outputs match, but the stored strategy source identity is "
                "missing or differs from current source"
            ),
        )
    else:
        evidence.update(
            status=STATUS_NO_RERUN,
            status_zh="不必重跑",
            reason=(
                f"{len(sample_results)} actual samples match ticket and score outputs; "
                "strategy source identity matches. Global execution-version changes "
                "alone do not require a rerun."
            ),
        )
    return evidence


def analyze_stage_databases(
    database_paths: list[Path],
    *,
    runtime_loader: Callable[[LotteryType], dict[str, StrategyRuntime]] | None = None,
    execution_version_loader: Callable[[], str] | None = None,
) -> dict[str, object]:
    started = time.perf_counter()
    load_runtimes = runtime_loader or _load_current_runtimes
    load_execution_version = execution_version_loader or execution_source_identity
    try:
        current_execution_version = load_execution_version()
    except Exception:
        current_execution_version = ""
    snapshots: list[StageSnapshot] = []
    database_reports: list[dict[str, object]] = []
    for supplied_path in database_paths:
        path = supplied_path.expanduser().resolve()
        try:
            snapshot = _load_snapshot(path)
        except Exception as exc:
            database_reports.append(
                {
                    "path": str(path),
                    "status": STATUS_UNKNOWN,
                    "status_zh": "無法判斷",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        snapshots.append(snapshot)

    group_unions: dict[StrategyKey, set[str]] = defaultdict(set)
    for snapshot in snapshots:
        for strategy_key, cells in snapshot.cells.items():
            group_unions[strategy_key].update(cells)

    runtime_cache: dict[str, dict[str, StrategyRuntime]] = {}
    runtime_errors: dict[str, str] = {}
    for snapshot in snapshots:
        by_strategy: list[dict[str, object]] = []
        local_keys = set(snapshot.cells) | set(snapshot.source_identities)
        all_keys = sorted(local_keys)
        for strategy_key in all_keys:
            lottery, strategy_id, _version = strategy_key
            if lottery not in runtime_cache:
                try:
                    runtime_cache[lottery] = load_runtimes(LotteryType(lottery))
                except Exception as exc:
                    runtime_cache[lottery] = {}
                    runtime_errors[lottery] = f"{type(exc).__name__}: {exc}"
            runtime = runtime_cache[lottery].get(strategy_id)
            if strategy_key not in snapshot.cells:
                synthetic = _strategy_result(
                    snapshot,
                    strategy_key,
                    runtime,
                    current_execution_version,
                )
                synthetic["status"] = STATUS_UNKNOWN
                synthetic["status_zh"] = "無法判斷"
                synthetic["reason"] = (
                    runtime_errors.get(lottery)
                    or "strategy has no stored cells in this database"
                )
                by_strategy.append(synthetic)
                continue
            by_strategy.append(
                _strategy_result(
                    snapshot,
                    strategy_key,
                    runtime,
                    current_execution_version,
                )
            )
        database_reports.append(
            {
                "path": str(snapshot.path),
                "sha256_before": snapshot.sha256_before,
                "sha256_after": snapshot.sha256_after,
                "draw_read_cutoffs": snapshot.cutoffs,
                "strategy_count": len(by_strategy),
                "strategies": by_strategy,
            }
        )

    for snapshot in snapshots:
        final_hash = _sha256_file(snapshot.path)
        snapshot.sha256_after = final_hash
        for report in database_reports:
            if report.get("path") == str(snapshot.path):
                report["sha256_after"] = final_hash
                if final_hash != snapshot.sha256_before:
                    report["status"] = STATUS_UNKNOWN
                    report["status_zh"] = "無法判斷"
                    report["error"] = "database bytes changed during inspection"
                break

    coverage_gaps: list[dict[str, object]] = []
    for report in database_reports:
        path_text = report.get("path")
        matching = next(
            (snapshot for snapshot in snapshots if str(snapshot.path) == path_text), None
        )
        if matching is None:
            continue
        local_keys = set(matching.cells) | set(matching.source_identities)
        for strategy_key in sorted(local_keys):
            expected_ids = group_unions[strategy_key]
            actual_cells = matching.cells.get(strategy_key, {})
            missing_draw_ids = sorted(
                expected_ids - set(actual_cells), key=int
            )
            if missing_draw_ids:
                coverage_gaps.append(
                    {
                        "database": str(matching.path),
                        "lottery_type": strategy_key[0],
                        "strategy_id": strategy_key[1],
                        "strategy_version": strategy_key[2],
                        "missing_draw_ids": missing_draw_ids,
                        "missing_cell_count": len(missing_draw_ids),
                        "reason": "draw cells exist in another supplied stage database",
                    }
                )
    for report in database_reports:
        path_text = report.get("path")
        database_gaps = [gap for gap in coverage_gaps if gap["database"] == path_text]
        if database_gaps:
            report["coverage_gaps"] = database_gaps

    aggregate: dict[StrategyKey, set[str]] = defaultdict(set)
    database_errors = 0
    for report in database_reports:
        if report.get("status") == STATUS_UNKNOWN:
            database_errors += 1
        strategies = report.get("strategies")
        if not isinstance(strategies, list):
            continue
        strategy_items = cast(list[object], strategies)
        for raw in strategy_items:
            if not isinstance(raw, dict):
                continue
            item = cast(dict[str, object], raw)
            key = (
                str(item.get("lottery_type")),
                str(item.get("strategy_id")),
                str(item.get("strategy_version")),
            )
            aggregate[key].add(str(item.get("status")))
    counts = {STATUS_NO_RERUN: 0, STATUS_RERUN: 0, STATUS_UNKNOWN: database_errors}
    aggregate_statuses: list[dict[str, object]] = []
    for key, statuses in sorted(aggregate.items()):
        if STATUS_RERUN in statuses:
            status = STATUS_RERUN
        elif STATUS_UNKNOWN in statuses:
            status = STATUS_UNKNOWN
        else:
            status = STATUS_NO_RERUN
        counts[status] += 1
        aggregate_statuses.append(
            {
                "lottery_type": key[0],
                "strategy_id": key[1],
                "strategy_version": key[2],
                "status": status,
                "status_zh": {
                    STATUS_NO_RERUN: "不必重跑",
                    STATUS_RERUN: "要重跑",
                    STATUS_UNKNOWN: "無法判斷",
                }[status],
            }
        )
    if counts[STATUS_UNKNOWN]:
        exit_code = 2
    elif counts[STATUS_RERUN]:
        exit_code = 1
    else:
        exit_code = 0
    report_object: dict[str, object] = {
        "tool": "msa_stage_rerun_check",
        "current_execution_version": current_execution_version,
        "summary": {
            "no_rerun": counts[STATUS_NO_RERUN],
            "rerun": counts[STATUS_RERUN],
            "unknown": counts[STATUS_UNKNOWN],
            "database_errors": database_errors,
            "coverage_gap_count": len(coverage_gaps),
            "missing_cell_count": sum(
                cast(int, gap["missing_cell_count"]) for gap in coverage_gaps
            ),
        },
        "aggregate_strategies": aggregate_statuses,
        "coverage_gaps": coverage_gaps,
        "databases": database_reports,
        "sample_policy": (
            "For each strategy, recompute up to three COMPLETE cells chosen by numeric "
            "draw id at first, lower-middle, and last positions. This is sampled evidence, "
            "not a full replay."
        ),
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "exit_code": exit_code,
    }
    return cast(dict[str, object], json.loads(json.dumps(report_object)))


def local_head_and_origin_main(root: Path) -> tuple[str, str] | None:
    command = ["git", "-C", str(root), "rev-parse", "HEAD", "refs/remotes/origin/main"]
    try:
        environment = os.environ.copy()
        environment["GIT_CONFIG_NOSYSTEM"] = "1"
        environment["GIT_CONFIG_GLOBAL"] = os.devnull
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    values = result.stdout.splitlines()
    return (values[0], values[1]) if len(values) == 2 else None


def head_matches_origin_main(root: Path) -> tuple[bool, str]:
    commits = local_head_and_origin_main(root)
    if commits is None:
        return False, "could not read HEAD and locally observed origin/main commits"
    working_commit, origin_main_commit = commits
    if working_commit != origin_main_commit:
        return (
            False,
            f"working commit {working_commit} does not equal locally observed "
            f"origin/main {origin_main_commit}",
        )
    return True, origin_main_commit


def check_stage_tool_inputs(root: Path, computed_at: str, compared_to: str) -> CheckResult:
    return JobInputChecker(root).check(
        computed_at,
        compared_to,
        ["tools/msa_stage_rerun_check.py"],
    )


def _format_text(report: dict[str, object]) -> str:
    summary = cast(dict[str, object], report["summary"])
    lines = [
        "回放暫存庫重跑檢查",
        f"計算提交: {report.get('computed_at_commit', 'unknown')}",
        f"比對提交: {report.get('compared_to_commit', 'unknown')}",
        (
            f"策略: 不必重跑 {summary['no_rerun']}、要重跑 {summary['rerun']}、"
            f"無法判斷 {summary['unknown']}"
        ),
        (
            f"缺期: {summary['missing_cell_count']} 格 "
            f"({summary['coverage_gap_count']} 個策略/資料庫缺口); "
            "缺期與內容變更分開列示"
        ),
        f"抽樣規則: {report['sample_policy']}",
    ]
    gaps = cast(list[dict[str, object]], report["coverage_gaps"])
    input_check_value = report.get("job_input_check")
    if isinstance(input_check_value, dict):
        lines.append("主線已前進。沿用原計算版本 (UNAFFECTED).")
    for gap in gaps:
        ids = cast(list[str], gap["missing_draw_ids"])
        lines.append(
            f"缺期 {Path(str(gap['database'])).name} {gap['strategy_id']}: "
            f"{len(ids)} 期 / {gap['missing_cell_count']} 格, draw_id={','.join(ids)}"
        )
    for database in cast(list[dict[str, object]], report["databases"]):
        lines.append(f"資料庫 {database['path']}")
        if database.get("error"):
            lines.append(f"  無法判斷: {database['error']}")
            continue
        for item in cast(list[dict[str, object]], database.get("strategies", [])):
            samples = cast(list[dict[str, object]], item.get("samples", []))
            sample_summary = ",".join(
                f"{sample['draw_id']}={'OK' if sample.get('match') else 'DIFF'}"
                for sample in samples
            ) or "none"
            lines.append(
                f"  {item['status_zh']} {item['strategy_id']}@{item['strategy_version']} "
                f"samples=[{sample_summary}] — {item.get('reason', '')}"
            )
    lines.append(f"耗時: {report['elapsed_seconds']} 秒; exit={report['exit_code']}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read stage replay databases and report whether stored strategy outputs "
            "need rerunning against current origin/main."
        )
    )
    parser.add_argument("databases", nargs="+", type=Path, help="stage SQLite databases")
    parser.add_argument("--json", action="store_true", help="print structured JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(__file__).resolve().parents[1]
    current, commit_or_error = head_matches_origin_main(root)
    working_commit: str | None = None
    comparison_commit: str | None = None
    input_check: CheckResult | None = None
    if not current:
        commits = local_head_and_origin_main(root)
        if commits is None:
            report: dict[str, object] = {
                "tool": "msa_stage_rerun_check",
                "summary": {"no_rerun": 0, "rerun": 0, "unknown": 1},
                "error": commit_or_error,
                "exit_code": 2,
            }
            print(
                json.dumps(report, ensure_ascii=False, indent=2)
                if args.json
                else f"無法判斷: {commit_or_error}"
            )
            return 2
        working_commit, comparison_commit = commits
        input_check = check_stage_tool_inputs(root, working_commit, comparison_commit)
        if input_check.exit_code != 0:
            report = {
                "tool": "msa_stage_rerun_check",
                "summary": {"no_rerun": 0, "rerun": 0, "unknown": 1},
                "computed_at_commit": working_commit,
                "compared_to_commit": comparison_commit,
                "job_input_check": input_check.as_json(),
                "error": (
                    "stage rerun checker inputs changed or could not be proven unchanged; "
                    f"{commit_or_error}"
                ),
                "exit_code": 2,
            }
            print(
                json.dumps(report, ensure_ascii=False, indent=2)
                if args.json
                else f"無法判斷: {report['error']}"
            )
            return 2
    else:
        working_commit = commit_or_error
        comparison_commit = commit_or_error
    try:
        report = analyze_stage_databases(args.databases)
        report["origin_main_commit"] = comparison_commit
        report["computed_at_commit"] = working_commit
        report["compared_to_commit"] = comparison_commit
        if input_check is not None:
            report["job_input_check"] = input_check.as_json()
    except Exception as exc:
        report = {
            "tool": "msa_stage_rerun_check",
            "summary": {"no_rerun": 0, "rerun": 0, "unknown": 1},
            "error": f"{type(exc).__name__}: {exc}",
            "exit_code": 2,
        }
    print(
        json.dumps(report, ensure_ascii=False, indent=2)
        if args.json
        else _format_text(report)
    )
    return cast(int, report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
