# pyright: reportPrivateUsage=false
"""Move resolved lineage chains to staged runs, all or nothing.

``tools/msa_merge.py --source STAGE --take-over-lineage`` uses this to import a
stage and advance the chain of every cohort the stage would otherwise hold, in
one transaction. Each strategy version must belong to exactly one run. It is
the only path that lets an execution with a leading warm-up take over a chain.

Every strategy of the run must pass every rule, or nothing is written:

* the run's manifest names no draw after the experiment selection end and its
  stored cell links match it;
* the targets have no hole: draw numbers are consecutive within a year, each new
  year starts at 1, and the database holds no draw inside that span that the run
  does not name;
* the cohort has one resolved explicit chain, and the run's execution is the
  only version outside it;
* the execution has exactly one cell per target: an unbroken run of COMPLETE
  cells, preceded only by NOT_ELIGIBLE cells carrying the controller's
  insufficient-history reason;
* the run evaluates every draw the current chain tip evaluates, and is newer
  than the newest run of that tip.

Only one SUPERSEDE edge per cohort is written. Nothing is retired, so a refusal
leaves every decision as it was. Draw results and winning numbers are not read.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Protocol, cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionCohortKey,
    ExecutionLineageDecision,
    RawExecutionDecisionRow,
    _resolve_execution_group,
    record_execution_lineage_decision,
    resolve_execution_lineage_groups,
    retired_execution_marker,
    verify_execution_lineage_schema,
)
from tools.msa_merge_lineage_chain import ChainLink, _materialize
from tools.msa_merge_lineage_decisions import (
    _prepare_evidence_directory,
    _selection_manifest_filter,
)
from tools.msa_merge_preflight import _trusted_insufficient_history_reason

DECISION_BASIS_TAKEOVER = (
    "Rule (run take-over): every strategy of the named run has a gapless selection-window "
    "record with only leading warm-up incomplete, evaluates every draw of the previous chain "
    "tip, and is newer than it; source is the exact stored run manifest."
)
_DRAWS_PER_YEAR_SPAN = 1_000_000  # draw number = year * 1,000,000 + sequence


class _LotteryDrawCache(Protocol):
    def draws_for(self, lottery_type: str, selection_end: int) -> tuple[int, ...]: ...


def _scan_lottery_draws(
    chains: sqlite3.Connection,
    lottery_type: str,
    selection_end: int,
) -> tuple[int, ...]:
    """Return sorted unique integer draw ids held for one lottery up to selection_end."""
    return tuple(
        sorted(
            {
                number
                for (draw_id,) in chains.execute(
                    "SELECT DISTINCT target_draw_id FROM replay_backfill_cells "
                    "WHERE lottery_type=? AND target_draw_id<>'' "
                    "AND target_draw_id NOT GLOB '*[^0-9]*' "
                    "AND CAST(target_draw_id AS INTEGER)<=?",
                    (lottery_type, selection_end),
                )
                if isinstance(draw_id, str)
                and draw_id.isascii()
                and draw_id.isdigit()
                and (number := int(draw_id)) <= selection_end
            }
        )
    )


class _MemoryLotteryDrawCache:
    """Single-call in-memory draw cache for read-only ``plan_stage_takeover``."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._draws: dict[str, tuple[int, tuple[int, ...]]] = {}

    def draws_for(self, lottery_type: str, selection_end: int) -> tuple[int, ...]:
        cached = self._draws.get(lottery_type)
        if cached is not None and cached[0] >= selection_end:
            return cached[1][:bisect_right(cached[1], selection_end)]
        draws = _scan_lottery_draws(self._connection, lottery_type, selection_end)
        self._draws[lottery_type] = (selection_end, draws)
        return draws


class _TempLotteryDrawCache:
    """Per-transaction draw cache stored in SQLite temp storage.

    Triggers on ``main.replay_backfill_cells`` clear the cache on any insert, update,
    or delete. Each instance gets private temp names, so another transaction cannot
    reuse rows even when it uses the same SQLite connection.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._table = f"_msa_takeover_lottery_draws_{uuid.uuid4().hex}"
        connection.execute(
            f"CREATE TEMP TABLE {self._table} ("
            "lottery_type TEXT PRIMARY KEY,"
            "data_version INTEGER NOT NULL,"
            "selection_end INTEGER NOT NULL,"
            "draws_json TEXT NOT NULL)"
        )
        # SQLite trigger bodies require unqualified DML targets. A TEMP
        # trigger resolves this connection's private temp table first.
        for action in ("INSERT", "UPDATE", "DELETE"):
            connection.execute(
                f"CREATE TEMP TRIGGER {self._table}_{action.lower()} "
                f"AFTER {action} ON main.replay_backfill_cells "
                f"BEGIN DELETE FROM {self._table}; END"
            )
        self._data_version = int(
            connection.execute("PRAGMA main.data_version").fetchone()[0]
        )

    def draws_for(self, lottery_type: str, selection_end: int) -> tuple[int, ...]:
        row = self._connection.execute(
            f"SELECT data_version,selection_end,draws_json "
            f"FROM temp.{self._table} WHERE lottery_type=?",
            (lottery_type,),
        ).fetchone()
        if (
            row is not None
            and int(row[0]) == self._data_version
            and int(row[1]) >= selection_end
        ):
            parsed: object = json.loads(str(row[2]))
            if isinstance(parsed, list):
                return tuple(
                    number for item in cast(list[object], parsed)
                    if isinstance(number := item, int) and number <= selection_end
                )
        draws = _scan_lottery_draws(self._connection, lottery_type, selection_end)
        self._connection.execute(
            f"INSERT OR REPLACE INTO temp.{self._table}"
            "(lottery_type,data_version,selection_end,draws_json) VALUES(?,?,?,?)",
            (lottery_type, self._data_version, selection_end, json.dumps(draws)),
        )
        return draws


def transaction_draw_cache(connection: sqlite3.Connection) -> _LotteryDrawCache:
    """Create a draw cache whose lifetime belongs to one active transaction."""
    if not connection.in_transaction:
        raise ValueError("draw caches require an active write transaction")
    return _TempLotteryDrawCache(connection)


@dataclass(frozen=True)
class TakeoverCohort:
    cohort_key: ExecutionCohortKey
    chain_tip: str
    evaluated: int
    warmup: int
    tip_evaluated: int


@dataclass(frozen=True)
class TakeoverPlan:
    run_id: str
    execution_version: str
    manifest_bytes: bytes
    source_path: Path
    source_sha256: str
    first_target: str
    last_target: str
    target_count: int
    cohorts: tuple[TakeoverCohort, ...]
    lottery_type: str = ""
    selection_end: int = 0

    @property
    def held_versions(self) -> tuple[tuple[str, str, str, str], ...]:
        """The stage versions this plan puts on their cohort's chain."""
        return tuple((*item.cohort_key, self.execution_version) for item in self.cohorts)


@dataclass(frozen=True)
class TakeoverBatchPlan:
    """All run plans for one stage, approved together."""

    runs: tuple[TakeoverPlan, ...]

    @property
    def held_versions(self) -> tuple[tuple[str, str, str, str], ...]:
        return tuple(held for run in self.runs for held in run.held_versions)

    @property
    def cohort_count(self) -> int:
        return sum(len(run.cohorts) for run in self.runs)


@dataclass(frozen=True)
class _Run:
    run_id: str
    created_at: str
    lottery_type: str
    selection_end: int
    execution_version: str
    manifest_text: str
    targets: tuple[str, ...]  # in draw-number order
    cohorts: tuple[ExecutionCohortKey, ...]


def _refuse(reason: str) -> ValueError:
    return ValueError(f"lineage takeover refused: {reason}")


def _load_run(connection: sqlite3.Connection, run_id: str) -> _Run:
    """Read one run's identity, only after SQLite has bounded every draw it names."""
    row = connection.execute(
        "SELECT created_at,expected_cells,CASE WHEN json_valid(manifest_json) "
        "THEN json_extract(manifest_json,'$.lottery_type') END "
        "FROM replay_backfill_runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if row is None or not isinstance(row[2], str):
        raise _refuse("the run is missing or has no lottery type")
    created_at, stored_expected_cells, lottery_type = str(row[0]), row[1], row[2]
    bound = draw_upper_bound(lottery_type, DrawReadMode.EXPERIMENT)
    if bound is None:
        raise _refuse(f"no selection end is configured for {lottery_type}")
    manifest_row = connection.execute(
        "SELECT r.manifest_json FROM replay_backfill_runs r WHERE r.run_id=?"
        + _selection_manifest_filter(),
        (run_id, bound, bound, bound),
    ).fetchone()
    if manifest_row is None or not isinstance(manifest_row[0], str):
        raise _refuse("the run manifest is malformed or names draws after the selection end")
    manifest_text = manifest_row[0]
    parsed: object = json.loads(manifest_text)
    if not isinstance(parsed, dict):
        raise _refuse("the run manifest is not an object")
    manifest = cast(dict[str, object], parsed)
    execution = manifest.get("execution_version")
    strategies = manifest.get("strategies")
    targets = manifest.get("target_draw_ids")
    if manifest.get("run_id") != run_id or not isinstance(execution, str) or not execution:
        raise _refuse("the run manifest does not identify this run and one execution version")
    if not isinstance(strategies, list) or not strategies:
        raise _refuse("the run manifest names no strategy")
    if not isinstance(targets, list) or not targets:
        raise _refuse("the run manifest names no target draw")
    target_ids = cast(list[str], targets)  # the selection filter allows digit strings only
    if len({int(item) for item in target_ids}) != len(target_ids):
        raise _refuse("the run manifest repeats a target draw")

    cohorts: list[ExecutionCohortKey] = []
    for raw in cast(list[object], strategies):
        if not isinstance(raw, dict):
            raise _refuse("the run manifest has an invalid strategy entry")
        strategy = cast(dict[str, object], raw)
        strategy_id = strategy.get("strategy_id")
        version = strategy.get("strategy_version")
        if not isinstance(strategy_id, str) or not isinstance(version, str):
            raise _refuse("the run manifest has a strategy without identity")
        if strategy.get("execution_version", execution) != execution:
            raise _refuse("the run manifest mixes execution versions")
        cohorts.append((lottery_type, strategy_id, version))
    if len(set(cohorts)) != len(cohorts):
        raise _refuse("the run manifest repeats a strategy")
    inventory = {
        (lottery_type, str(strategy_id), str(version))
        for strategy_id, version in connection.execute(
            "SELECT strategy_id,strategy_version FROM replay_backfill_strategy_inventory "
            "WHERE run_id=? AND lottery_type=?",
            (run_id, lottery_type),
        )
    }
    if inventory != set(cohorts):
        raise _refuse("the run's strategy inventory differs from its manifest")

    expected = len(target_ids) * len(cohorts)
    linked = connection.execute(
        "SELECT COUNT(*) FROM replay_backfill_run_cells AS rc "
        "JOIN replay_backfill_cells AS c ON c.cell_identity=rc.cell_identity "
        "WHERE rc.run_id=? AND c.target_draw_id<>'' "
        "AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?",
        (run_id, bound),
    ).fetchone()[0]
    if stored_expected_cells != expected or manifest.get("expected_cells") != expected:
        raise _refuse(f"expected cell count differs from {expected}")
    if linked != expected:
        raise _refuse(f"the run links {linked} cells but its manifest needs {expected}")
    return _Run(
        run_id=run_id,
        created_at=created_at,
        lottery_type=lottery_type,
        selection_end=bound,
        execution_version=execution,
        manifest_text=manifest_text,
        targets=tuple(sorted(target_ids, key=int)),
        cohorts=tuple(sorted(cohorts)),
    )


def _target_gaps(
    chains: sqlite3.Connection,
    run: _Run,
    *,
    draw_cache: _LotteryDrawCache | None = None,
) -> list[str]:
    """Name holes in the run's targets; reads draw identities only."""
    numbers = [int(item) for item in run.targets]
    problems: list[str] = []
    jumps = [
        f"{previous}->{current}"
        for previous, current in pairwise(numbers)
        if not (
            current == previous + 1
            or (
                current // _DRAWS_PER_YEAR_SPAN == previous // _DRAWS_PER_YEAR_SPAN + 1
                and current % _DRAWS_PER_YEAR_SPAN == 1
            )
        )
    ]
    if jumps:
        problems.append(f"target draws are not consecutive: {', '.join(jumps[:3])}")
    named = set(numbers)
    lottery_draws = (
        draw_cache.draws_for(run.lottery_type, run.selection_end)
        if draw_cache is not None
        else _scan_lottery_draws(chains, run.lottery_type, run.selection_end)
    )
    start = bisect_left(lottery_draws, numbers[0])
    stop = bisect_right(lottery_draws, numbers[-1])
    absent = [number for number in lottery_draws[start:stop] if number not in named]
    if absent:
        problems.append(
            f"{len(absent)} draws the database holds inside the span are not targets, "
            f"first {absent[0]}"
        )
    return problems


def _count_version_cells(
    connection: sqlite3.Connection,
    key: ExecutionCohortKey,
    execution_version: str,
    selection_end: int,
) -> int:
    return int(
        connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_cells WHERE lottery_type=? "
            "AND strategy_id=? AND strategy_version=? AND execution_version=? "
            "AND target_draw_id<>'' AND target_draw_id NOT GLOB '*[^0-9]*' "
            "AND CAST(target_draw_id AS INTEGER)<=?",
            (*key, execution_version, selection_end),
        ).fetchone()[0]
    )


def _tip_created_at(
    chains: sqlite3.Connection,
    key: ExecutionCohortKey,
    execution_version: str,
    selection_end: int,
) -> str | None:
    """Newest creation time of a run that holds cells of this cohort version.

    Starts from the runs, because run cells are indexed by run and not by cell.
    """
    for run_id, created_at in chains.execute(
        "SELECT r.run_id,r.created_at FROM replay_backfill_strategy_inventory AS i "
        "JOIN replay_backfill_runs AS r ON r.run_id=i.run_id "
        "WHERE i.lottery_type=? AND i.strategy_id=? AND i.strategy_version=? "
        "AND EXISTS (SELECT 1 FROM replay_backfill_run_cells AS rc "
        "JOIN replay_backfill_cells AS c ON c.cell_identity=rc.cell_identity "
        "WHERE rc.run_id=r.run_id AND c.lottery_type=? AND c.strategy_id=? "
        "AND c.strategy_version=? AND c.execution_version=? "
        "AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?) "
        "ORDER BY r.created_at DESC",
        (*key, *key, execution_version, selection_end),
    ).fetchall():
        if chains.execute(
            "SELECT 1 FROM replay_backfill_run_cells AS rc "
            "CROSS JOIN replay_backfill_cells AS c ON c.cell_identity=rc.cell_identity "
            "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
            "AND c.strategy_version=? AND c.execution_version=? "
            "AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
            "AND CAST(c.target_draw_id AS INTEGER)<=? LIMIT 1",
            (run_id, *key, execution_version, selection_end),
        ).fetchone():
            return str(created_at)
    return None


def _check_cohort(
    run_database: sqlite3.Connection,
    chains: sqlite3.Connection,
    run: _Run,
    key: ExecutionCohortKey,
) -> TakeoverCohort | str:
    """Return the cohort's take-over, or why it must not happen."""
    execution = run.execution_version
    decisions: list[RawExecutionDecisionRow] = [
        tuple(row)
        for row in chains.execute(
            "SELECT decision_type,execution_version,replacement_execution_version,"
            "decision_actor,decision_basis,source_locator,source_sha256 "
            "FROM replay_backfill_execution_lineage "
            "WHERE lottery_type=? AND strategy_id=? AND strategy_version=?",
            key,
        )
    ]
    if not decisions:
        return "has no explicit lineage chain to take over"
    chain = _resolve_execution_group(key, set(), decisions)
    tip = chain.effective_execution_version
    if chain.lineage_status != "RESOLVED" or tip is None:
        return f"existing chain is not resolved ({chain.reason})"
    retired = {
        str(row[1])
        for row in decisions
        if row[0] == "SUPERSEDE" and row[2] == retired_execution_marker(str(row[1]))
    }
    if execution in chain.lineage_execution_versions or execution in retired:
        return "the run's execution already has a lineage decision"
    observed = {
        str(row[0])
        for row in chains.execute(
            "SELECT DISTINCT execution_version FROM replay_backfill_cells "
            "WHERE lottery_type=? AND strategy_id=? AND strategy_version=? "
            "AND target_draw_id<>'' AND target_draw_id NOT GLOB '*[^0-9]*' "
            "AND CAST(target_draw_id AS INTEGER)<=?",
            (*key, run.selection_end),
        )
    }
    others = observed - set(chain.lineage_execution_versions) - retired - {execution}
    if others:
        return f"{len(others)} other execution versions are also outside the chain"

    # The payload is fetched for warm-up cells only; it holds no result for them.
    cells = run_database.execute(
        "SELECT c.target_draw_id,c.execution_status,"
        "CASE WHEN c.execution_status='NOT_ELIGIBLE' THEN c.payload_json END "
        "FROM replay_backfill_run_cells AS rc "
        "CROSS JOIN replay_backfill_cells AS c ON c.cell_identity=rc.cell_identity "
        "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
        "AND c.strategy_version=? AND c.execution_version=? "
        "AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=?",
        (run.run_id, *key, execution, run.selection_end),
    ).fetchall()
    draws = [str(row[0]) for row in cells]
    if len(draws) != len(run.targets) or set(draws) != set(run.targets):
        return (
            f"incomplete roster: {len(set(draws) & set(run.targets))} of "
            f"{len(run.targets)} targets have one cell"
        )
    if _count_version_cells(run_database, key, execution, run.selection_end) != len(cells) or (
        _count_version_cells(chains, key, execution, run.selection_end) not in (0, len(cells))
    ):
        return "the execution version has cells outside this run"

    cells.sort(key=lambda row: int(str(row[0])))
    statuses = [str(row[1]) for row in cells]
    warmup = next((i for i, status in enumerate(statuses) if status != "NOT_ELIGIBLE"), None)
    if warmup is None:
        return "no draw is evaluated"
    broken = [status for status in statuses[warmup:] if status != "COMPLETE"]
    if broken:
        counts = ", ".join(f"{broken.count(name)} {name}" for name in sorted(set(broken)))
        return f"only a leading warm-up may be incomplete: {counts} after it"
    if not all(_trusted_insufficient_history_reason(row[2]) for row in cells[:warmup]):
        return "a warm-up cell lacks the insufficient-history reason"

    evaluated = {str(row[0]) for row in cells[warmup:]}
    tip_evaluated = {
        str(row[0])
        for row in chains.execute(
            "SELECT target_draw_id FROM replay_backfill_cells WHERE lottery_type=? "
            "AND strategy_id=? AND strategy_version=? AND execution_version=? "
            "AND execution_status='COMPLETE' AND target_draw_id<>'' "
            "AND target_draw_id NOT GLOB '*[^0-9]*' AND CAST(target_draw_id AS INTEGER)<=?",
            (*key, tip, run.selection_end),
        )
    }
    dropped = tip_evaluated - evaluated
    if dropped:
        return f"does not evaluate {len(dropped)} draws the current chain tip evaluates"
    tip_created_at = _tip_created_at(chains, key, tip, run.selection_end)
    if tip_created_at is None:
        return "the current chain tip has no run to compare against"
    if run.created_at <= tip_created_at:
        return "the run is not newer than the current chain tip"
    return TakeoverCohort(
        cohort_key=key,
        chain_tip=tip,
        evaluated=len(evaluated),
        warmup=warmup,
        tip_evaluated=len(tip_evaluated),
    )


def _plan_run_takeover(
    run_database: sqlite3.Connection,
    chains: sqlite3.Connection,
    evidence_directory: Path,
    *,
    run_id: str,
    draw_cache: _LotteryDrawCache,
) -> TakeoverPlan:
    verify_execution_lineage_schema(chains)
    run = _load_run(run_database, run_id)
    problems = _target_gaps(chains, run, draw_cache=draw_cache)
    cohorts: list[TakeoverCohort] = []
    for key in run.cohorts:
        checked = _check_cohort(run_database, chains, run, key)
        if isinstance(checked, str):
            problems.append(f"{key[1]} {checked}")
        else:
            cohorts.append(checked)
    if problems:
        raise _refuse("; ".join(problems))
    manifest_bytes = run.manifest_text.encode("utf-8")
    run_digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
    return TakeoverPlan(
        run_id=run_id,
        execution_version=run.execution_version,
        lottery_type=run.lottery_type,
        manifest_bytes=manifest_bytes,
        source_path=evidence_directory / f"run-manifest-{run_digest}.json",
        source_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        selection_end=run.selection_end,
        first_target=run.targets[0],
        last_target=run.targets[-1],
        target_count=len(run.targets),
        cohorts=tuple(cohorts),
    )


def plan_run_takeover(
    run_database: sqlite3.Connection,
    chains: sqlite3.Connection,
    evidence_directory: Path,
    *,
    run_id: str,
) -> TakeoverPlan:
    """Plan the take-over, or raise ``ValueError`` naming every strategy that fails.

    ``run_database`` holds the run and ``chains`` the decisions; before a merge
    they are the stage and the target, and inside the merge the same connection.
    """
    return _plan_run_takeover(
        run_database,
        chains,
        evidence_directory,
        run_id=run_id,
        draw_cache=_MemoryLotteryDrawCache(chains),
    )


def verify_stage_selection_bounds(run_database: sqlite3.Connection) -> tuple[str, ...]:
    """Filter every run manifest by its lottery boundary before any is returned."""
    rows = tuple(
        (str(run_id), lottery_type)
        for run_id, lottery_type in run_database.execute(
            "SELECT run_id,CASE WHEN json_valid(manifest_json) "
            "THEN json_extract(manifest_json,'$.lottery_type') END "
            "FROM replay_backfill_runs ORDER BY run_id"
        )
    )
    if not rows:
        raise _refuse("the stage has no runs")
    for run_id, raw_lottery_type in rows:
        if not isinstance(raw_lottery_type, str):
            raise _refuse(f"run {run_id} has no lottery type")
        bound = draw_upper_bound(raw_lottery_type, DrawReadMode.EXPERIMENT)
        if bound is None:
            raise _refuse(f"no selection end is configured for {raw_lottery_type}")
        bounded = run_database.execute(
            "SELECT 1 FROM replay_backfill_runs AS r WHERE r.run_id=?"
            + _selection_manifest_filter(),
            (run_id, bound, bound, bound),
        ).fetchone()
        if bounded is None:
            raise _refuse(
                f"run {run_id} manifest is malformed or names draws after the selection end"
            )
    return tuple(run_id for run_id, _lottery_type in rows)


def plan_stage_takeover(
    run_database: sqlite3.Connection,
    chains: sqlite3.Connection,
    evidence_directory: Path,
) -> TakeoverBatchPlan:
    """Plan every run in a stage and reject strategy versions split across runs."""
    run_ids = verify_stage_selection_bounds(run_database)

    duplicate = run_database.execute(
        "SELECT lottery_type,strategy_id,strategy_version "
        "FROM replay_backfill_strategy_inventory "
        "GROUP BY lottery_type,strategy_id,strategy_version "
        "HAVING COUNT(DISTINCT run_id)>1 LIMIT 1"
    ).fetchone()
    if duplicate is not None:
        raise _refuse(
            "strategy version belongs to more than one run: "
            f"{duplicate[0]}|{duplicate[1]}|{duplicate[2]}"
        )

    loaded_runs = tuple(_load_run(run_database, run_id) for run_id in run_ids)
    draw_cache = _MemoryLotteryDrawCache(chains)
    selection_ends: dict[str, int] = {}
    for run in loaded_runs:
        selection_ends[run.lottery_type] = max(
            selection_ends.get(run.lottery_type, run.selection_end), run.selection_end
        )
    for lottery_type, selection_end in selection_ends.items():
        draw_cache.draws_for(lottery_type, selection_end)
    plans = tuple(
        _plan_run_takeover(
            run_database,
            chains,
            evidence_directory,
            run_id=run_id,
            draw_cache=draw_cache,
        )
        for run_id in run_ids
    )
    held_versions = tuple(held for plan in plans for held in plan.held_versions)
    if len(set(held_versions)) != len(held_versions):
        raise _refuse("the stage repeats a strategy version across runs")
    return TakeoverBatchPlan(runs=plans)


def record_run_takeover(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    run_id: str,
    decision_actor: str = "msa_merge",
    draw_cache: _LotteryDrawCache | None = None,
) -> TakeoverPlan:
    """Append one SUPERSEDE edge per cohort in the caller's transaction and read it back."""
    if not connection.in_transaction:
        raise ValueError("cohort decisions require an active write transaction")
    plan = _plan_run_takeover(
        connection,
        connection,
        evidence_directory,
        run_id=run_id,
        draw_cache=draw_cache or _TempLotteryDrawCache(connection),
    )
    _prepare_evidence_directory(evidence_directory)
    _materialize(
        ChainLink(
            execution_version=plan.execution_version,
            run_id=plan.run_id,
            run_created_at="",
            complete=True,
            manifest_bytes=plan.manifest_bytes,
            source_path=plan.source_path,
            source_sha256=plan.source_sha256,
        )
    )
    timestamp = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    for item in plan.cohorts:
        lottery_type, strategy_id, strategy_version = item.cohort_key
        identity = "\0".join(
            (*item.cohort_key, item.chain_tip, plan.execution_version, "run-takeover")
        )
        record_execution_lineage_decision(
            connection,
            ExecutionLineageDecision(
                decision_id=str(uuid.uuid5(uuid.NAMESPACE_URL, identity)),
                decision_type="SUPERSEDE",
                lottery_type=lottery_type,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                execution_version=item.chain_tip,
                replacement_execution_version=plan.execution_version,
                decision_actor=decision_actor,
                decision_basis=DECISION_BASIS_TAKEOVER,
                source_locator=str(plan.source_path),
                source_sha256=plan.source_sha256,
                source_timestamp=timestamp,
            ),
        )
    resolved = {item.cohort_key: item for item in resolve_execution_lineage_groups(connection)}
    for item in plan.cohorts:
        resolution = resolved.get(item.cohort_key)
        if (
            resolution is None
            or resolution.lineage_status != "RESOLVED"
            or resolution.effective_execution_version != plan.execution_version
        ):
            raise ValueError(f"takeover readback did not resolve {item.cohort_key}")
    return plan
