# pyright: reportPrivateUsage=false
"""``msa_merge --take-over-lineage`` moves held chains to a warmed-up full run, or nothing.

On 2026-12-19 a complete selection-window stage could only be merged by holding
both of its cohorts out of the official ranking: their chains ended on an older
750-draw execution, and no command let an execution with a leading warm-up take
over. These synthetic cases pin the take-over and every way it must refuse.
"""

from __future__ import annotations

import hashlib
import io
import json
import shlex
import shutil
import sqlite3
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tools import msa_import_queue, msa_merge, msa_merge_lineage_takeover, msa_space_lease
from tools.msa_ranking_acceptance import ranking_items

from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    ReplayStrategyBinding,
)
from lottolab.application.use_cases.replay_backfill import BackfillSelection, ReplayBackfill
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior, ReplayDraw, ReplayStrategy
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionLineageDecision,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    record_execution_lineage_decision,
    resolve_execution_lineage_groups,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    SQLiteBackfillStore,
)
from lottolab.interfaces.cli.replay_backfill import (
    import_stage_database,
    write_stage_merge_manifest,
)
from lottolab.strategies.adapters.base import CausalDrawRow

pytestmark = pytest.mark.synthetic


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stub_official_tool_version(monkeypatch, msa_merge)
    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))

FLAG = "--take-over-lineage"
# Warm-ups of three and one draws, as the two Big Lotto K=10 candidates have 300 and 1.
ALPHA = ReplayStrategy("alpha", "alpha", "v1", ReplayBehavior.DETERMINISTIC, 1, 3)
BETA = ReplayStrategy("beta", "beta", "v1", ReplayBehavior.DETERMINISTIC, 1, 1)
OTHER = ReplayStrategy("other", "other", "v1", ReplayBehavior.DETERMINISTIC, 1, 0)


def _draw(draw_id: str, day: int) -> ReplayDraw:
    return ReplayDraw(
        LotteryType.BIG_LOTTO, draw_id, date(2025, 1, day), (1, 2, 3, 4, 5, 6), 7
    )


# Consecutive within a year, and across one year boundary.
DRAWS = tuple(
    _draw(draw_id, day)
    for day, draw_id in enumerate(
        (
            "113000115",
            "113000116",
            "113000117",
            "114000001",
            "114000002",
            "114000003",
            "114000004",
            "114000005",
        ),
        start=1,
    )
)


class _Producer:
    def __init__(self, strategy_id: str) -> None:
        self.strategy_id = strategy_id

    def get_bets(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        return ((1, 2, 3, 4, 5, 6),)


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@dataclass(frozen=True)
class World:
    root: Path
    target: Path
    database_dir: Path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _noop_rank_gate(_target: Path, _source: Path) -> None:
    return None


def _raise_rank_gate(_target: Path, _source: Path) -> None:
    raise ValueError("rank gate refusal")


def _empty_database(database: Path) -> None:
    connection = sqlite3.connect(database)
    try:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )
        connection.commit()
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        install_cell_lineage_schema(connection)
        install_execution_lineage_schema(connection)
        connection.commit()
    finally:
        connection.close()


def _stage(
    directory: Path,
    execution_version: str,
    strategies: tuple[ReplayStrategy, ...] = (ALPHA, BETA),
    *,
    draws: tuple[ReplayDraw, ...] = DRAWS,
    latest: int | None = None,
    tamper: Callable[[sqlite3.Connection], None] | None = None,
) -> Path:
    directory.mkdir(parents=True)
    stage = directory / "stage.sqlite3"
    adapter = BigLottoReplayAdapter(
        tuple(ReplayStrategyBinding(item, _Producer(item.strategy_id)) for item in strategies)
    )
    ReplayBackfill(
        adapter=adapter,
        strategies=strategies,
        draws=draws,
        source_identity="synthetic",
        source_hash="a" * 64,
        store=SQLiteBackfillStore(stage),
        execution_version=execution_version,
        source_history_provenance_status="VERIFIED",
    ).execute(
        BackfillSelection(all_draws=True) if latest is None else BackfillSelection(latest=latest)
    )
    if tamper is not None:
        connection = sqlite3.connect(stage)
        try:
            tamper(connection)
            connection.commit()
        finally:
            connection.close()
    write_stage_merge_manifest(
        stage, directory / "MERGE_PENDING.json", task_id="takeover-test", store_commit="a" * 40
    )
    return stage


def _combine_stages(directory: Path, parts: tuple[Path, ...]) -> Path:
    """Build one importable stage from disjoint strategy runs."""
    directory.mkdir(parents=True)
    stage = directory / "stage.sqlite3"
    shutil.copyfile(parts[0], stage)
    for part in parts[1:]:
        import_stage_database(part, stage, manifest_path=part.parent / "MERGE_PENDING.json")
    write_stage_merge_manifest(
        stage,
        directory / "MERGE_PENDING.json",
        task_id="multi-run-takeover-test",
        store_commit="a" * 40,
    )
    return stage


def _import(target: Path, stage: Path) -> None:
    import_stage_database(stage, target, manifest_path=stage.parent / "MERGE_PENDING.json")


def _activate(target: Path, strategy: ReplayStrategy, execution_version: str) -> None:
    connection = sqlite3.connect(target)
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        record_execution_lineage_decision(
            connection,
            ExecutionLineageDecision(
                decision_id=f"activate:{strategy.strategy_id}:{execution_version}",
                decision_type="ACTIVATE",
                lottery_type="BIG_LOTTO",
                strategy_id=strategy.strategy_id,
                strategy_version=strategy.strategy_version,
                execution_version=execution_version,
                replacement_execution_version=None,
                decision_actor="test",
                decision_basis="synthetic activation",
                source_locator="synthetic",
                source_sha256="b" * 64,
            ),
        )
        connection.commit()
    finally:
        connection.close()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """A lineage target whose two cohorts are ACTIVATEd on a two-draw execution."""
    target = tmp_path / "target.sqlite3"
    _empty_database(target)
    _import(target, _stage(tmp_path / "seed", "exec-a", latest=2))
    _activate(target, ALPHA, "exec-a")
    _activate(target, BETA, "exec-a")

    def resolve_stage_source(path: Path) -> Path:
        return path

    def check_freshness(_tool_name: str, _args: Sequence[str] | None = None) -> int:
        return 0

    def verify_store_commit(_commit: str) -> None:
        return None

    def verify_registry(_root: Path) -> SimpleNamespace:
        return SimpleNamespace(status="OK", registry_sha256="x")

    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(msa_merge, "_registered_backfill_database", lambda: target)
    monkeypatch.setattr(msa_merge, "_resolve_stage_source", resolve_stage_source)
    monkeypatch.setattr(msa_merge, "check_main_freshness", check_freshness)
    monkeypatch.setattr(msa_merge, "_verify_store_commit", verify_store_commit)
    monkeypatch.setattr(msa_merge, "verify_registry", verify_registry)
    database_dir = tmp_path / "data" / "databases"
    database_dir.mkdir(parents=True)
    return World(tmp_path, target, database_dir)


def _merge(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", _Terminal("y\n"))
        return msa_merge.main(list(argv))


def _effective(target: Path) -> dict[str, tuple[str, str | None]]:
    connection = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)
    try:
        return {
            item.cohort_key[1]: (item.lineage_status, item.effective_execution_version)
            for item in resolve_execution_lineage_groups(connection)
        }
    finally:
        connection.close()


def _ranking(target: Path, window: str = "FULL") -> dict[str, dict[str, Any]]:
    store = SQLiteBackfillStore(target, read_only=True)
    return {item["strategy_id"]: item for item in ranking_items(store, "BIG_LOTTO", window)}


def _takeover_counts(target: Path) -> tuple[int, int, int]:
    connection = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)
    try:
        cells = int(connection.execute("SELECT COUNT(*) FROM replay_backfill_cells").fetchone()[0])
        run_cells = int(
            connection.execute("SELECT COUNT(*) FROM replay_backfill_run_cells").fetchone()[0]
        )
        decisions = int(
            connection.execute("SELECT COUNT(*) FROM replay_backfill_execution_lineage")
            .fetchone()[0]
        )
        return cells, run_cells, decisions
    finally:
        connection.close()


def test_takeover_keeps_both_cohorts_ranked_and_can_be_restored(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = _stage(world.root / "stage", "exec-b")
    before_bytes = _sha256(world.target)
    before_ranking = _ranking(world.target)

    assert msa_merge.main(["--source", str(stage), "--check", FLAG]) == 0
    check = capsys.readouterr().out.splitlines()
    assert "PASS lineage takeover: every held cohort moves to the stage's execution" in check
    assert (
        "TAKEOVER BIG_LOTTO|alpha|v1 exec-a -> exec-b evaluated=5 warmup_excluded=3 "
        "previous_evaluated=2"
    ) in check
    assert "Preflight: ready" in check
    assert shlex.split(check[-1].split(": ", 1)[1])[-3:] == ["--source", str(stage), FLAG]
    assert _sha256(world.target) == before_bytes

    assert _merge(monkeypatch, "--source", str(stage), FLAG) == 0
    output = capsys.readouterr().out
    assert "Lineage takeover recorded: 2 cohorts across 1 run" in output
    assert _effective(world.target) == {
        "alpha": ("RESOLVED", "exec-b"),
        "beta": ("RESOLVED", "exec-b"),
    }
    full = _ranking(world.target)
    assert {
        name: (row["successes"], row["evaluated"], row["warmup_excluded_count"])
        for name, row in full.items()
    } == {"alpha": (5, 5, 3), "beta": (7, 7, 1)}
    assert all(row["rate"] is not None for row in _ranking(world.target, "RECENT_50").values())
    log = json.loads((world.database_dir / "MERGE_CHANGELOG.jsonl").read_text())
    run = log["lineage_takeover"]["runs"][0]
    assert run["superseded"] == [
        "BIG_LOTTO|alpha|v1|exec-a",
        "BIG_LOTTO|beta|v1|exec-a",
    ]
    assert "accepted_activated_holds" not in log
    evidence = Path(run["evidence"])
    assert _sha256(evidence) == run["evidence_sha256"]

    # The one backup holds the state before both the import and the decisions.
    backup = Path(log["backup"])
    assert _sha256(backup) == before_bytes
    world.target.write_bytes(backup.read_bytes())
    assert _ranking(world.target) == before_ranking


def test_takeover_accepts_multiple_disjoint_runs(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = _stage(world.root / "alpha-run", "exec-b", (ALPHA,))
    beta = _stage(world.root / "beta-run", "exec-b", (BETA,))
    stage = _combine_stages(world.root / "stage", (alpha, beta))
    before = _sha256(world.target)

    assert msa_merge.main(["--source", str(stage), "--check", FLAG]) == 0
    check = capsys.readouterr().out
    assert "TAKEOVER total: 2 cohorts across 2 runs" in check
    assert "Preflight: ready" in check
    assert _sha256(world.target) == before

    assert _merge(monkeypatch, "--source", str(stage), FLAG) == 0
    assert _effective(world.target) == {
        "alpha": ("RESOLVED", "exec-b"),
        "beta": ("RESOLVED", "exec-b"),
    }
    lineage_takeover = json.loads(
        (world.database_dir / "MERGE_CHANGELOG.jsonl").read_text()
    )["lineage_takeover"]
    assert len(lineage_takeover["runs"]) == 2
    assert sum(len(run["superseded"]) for run in lineage_takeover["runs"]) == 2


def test_import_queue_mixes_plain_and_lineage_takeover_sources(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def no_check(*_args: Any, **_kwargs: Any) -> int:
        return 0

    def no_state_write(*_args: Any, **_kwargs: Any) -> None:
        return None

    def use_clone(path: Path, _root: Path) -> Path:
        return path

    def connected_power() -> bool:
        return False

    def prevent_sleep(_pid: int) -> bool:
        return True

    def confirm_yes(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        return "y"

    def test_backup(
        target_path: Path,
        backup_path: Path,
        *,
        workload_bytes: int = 0,
        preserve_failed: bool = False,
        require_clone: bool = False,
        integrity_evidence: object | None = None,
    ) -> Any:
        del workload_bytes, preserve_failed, require_clone, integrity_evidence
        original_sha256 = _sha256(target_path)
        shutil.copyfile(target_path, backup_path)
        return cast(Any, SimpleNamespace(original_sha256=original_sha256, kind="atomic_exchange"))

    def test_clone(source: Path, destination: Path) -> None:
        shutil.copy2(source, destination)

    def fake_private_size(path: Path) -> int:
        return path.stat().st_size

    monkeypatch.setattr(msa_merge, "check_takeover_rank_loss", _noop_rank_gate)
    monkeypatch.setattr(msa_import_queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr(msa_import_queue, "_low_battery", connected_power)
    monkeypatch.setattr(msa_import_queue, "prevent_idle_sleep", prevent_sleep)
    monkeypatch.setattr(msa_import_queue, "confirm_owner_write", confirm_yes)
    monkeypatch.setattr(sys, "stdin", _Terminal("y\n"))
    monkeypatch.setattr(msa_import_queue.merge, "check_official_tool_version", no_check)
    monkeypatch.setattr(msa_import_queue.merge, "check_main_freshness", no_check)
    monkeypatch.setattr(
        msa_import_queue.backup_retention, "check_official_tool_version", no_check
    )
    monkeypatch.setattr(
        msa_import_queue.backup_retention, "check_main_freshness", no_check
    )
    monkeypatch.setattr(
        msa_import_queue.backup_retention,
        "private_size_for_path",
        fake_private_size,
    )
    monkeypatch.setattr(msa_import_queue, "_write_state", no_state_write)
    monkeypatch.setattr(msa_import_queue, "_write_run_state", no_state_write)
    monkeypatch.setattr(msa_import_queue.merge, "_validated_clone_target", use_clone)
    monkeypatch.setattr(msa_import_queue.merge, "_clonefile", test_clone)
    monkeypatch.setattr(msa_import_queue.merge, "_backup", test_backup)

    ordinary = _stage(world.root / "ordinary", "exec-other", (OTHER,))
    takeover_stage = _stage(world.root / "takeover", "exec-b")
    clone = world.root / ".task-data" / "_scratch" / "clone.sqlite3"
    clone.parent.mkdir(parents=True)
    shutil.copyfile(world.target, clone)
    (clone.parent / "clone-merge-changelog.jsonl").touch()
    before = _sha256(clone)
    args = [
        "run",
        "--clone-target",
        str(clone),
        "--source",
        str(ordinary),
        "--source",
        str(takeover_stage),
        "--take-over-lineage-source",
        str(takeover_stage),
    ]
    assert msa_import_queue.main(args) == 0
    output = capsys.readouterr().out
    assert "Lineage takeover recorded: 2 cohorts across 1 runs" in output
    assert "BATCH_INTEGRITY_OK: verified 2 written source(s)" in output
    assert _effective(clone) == {
        "alpha": ("RESOLVED", "exec-b"),
        "beta": ("RESOLVED", "exec-b"),
        "other": ("RESOLVED", "exec-other"),
    }
    assert _sha256(clone) != before


@pytest.mark.parametrize("failure", ("rank-loss", "mid-run-hole", "duplicate-strategy"))
def test_import_queue_rejects_invalid_takeover_before_confirmation(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def use_clone(path: Path, _root: Path) -> Path:
        return path

    clone = world.root / ".task-data" / "_scratch" / "clone.sqlite3"
    clone.parent.mkdir(parents=True)
    shutil.copyfile(world.target, clone)
    (clone.parent / "clone-merge-changelog.jsonl").touch()
    ordinary = _stage(world.root / "ordinary", "exec-other", (OTHER,))
    if failure == "mid-run-hole":
        takeover_stage = _stage(
            world.root / "takeover", "exec-b", tamper=_remove_cell("114000004")
        )
    else:
        takeover_stage = _stage(world.root / "takeover", "exec-b")
    sources = [ordinary, takeover_stage]
    if failure == "duplicate-strategy":
        duplicate = _stage(world.root / "duplicate", "exec-c", (ALPHA,))
        sources.append(duplicate)
        monkeypatch.setattr(msa_merge, "check_takeover_rank_loss", _noop_rank_gate)
    elif failure == "rank-loss":
        monkeypatch.setattr(msa_merge, "check_takeover_rank_loss", _raise_rank_gate)
    else:
        monkeypatch.setattr(msa_merge, "check_takeover_rank_loss", _noop_rank_gate)
    monkeypatch.setattr(msa_import_queue.merge, "_validated_clone_target", use_clone)
    before = _sha256(clone)
    args = ["plan", "--clone-target", str(clone)]
    for source in sources:
        args.extend(("--source", str(source)))
    args.extend(("--take-over-lineage-source", str(takeover_stage)))
    if failure == "duplicate-strategy":
        args.extend(("--take-over-lineage-source", str(sources[-1])))
    assert msa_import_queue.main(args) == 1
    output = capsys.readouterr()
    assert "Continue?" not in output.out
    assert _sha256(clone) == before


def test_takeover_scans_each_lottery_once_for_five_runs(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    strategies = (
        ALPHA,
        BETA,
        OTHER,
        ReplayStrategy("delta", "delta", "v1", ReplayBehavior.DETERMINISTIC, 1, 0),
        ReplayStrategy("epsilon", "epsilon", "v1", ReplayBehavior.DETERMINISTIC, 1, 0),
    )
    for strategy in strategies[2:]:
        seed = _stage(world.root / f"seed-{strategy.strategy_id}", "exec-a", (strategy,), latest=2)
        _import(world.target, seed)
        _activate(world.target, strategy, "exec-a")

    runs = tuple(
        _stage(world.root / f"run-{strategy.strategy_id}", "exec-b", (strategy,))
        for strategy in strategies
    )
    stage = _combine_stages(world.root / "five-run-stage", runs)
    original_scan = msa_merge_lineage_takeover._scan_lottery_draws
    calls: list[str] = []

    def counted_scan(
        connection: sqlite3.Connection, lottery_type: str, selection_end: int
    ) -> tuple[int, ...]:
        calls.append(lottery_type)
        return original_scan(connection, lottery_type, selection_end)

    monkeypatch.setattr(msa_merge_lineage_takeover, "_scan_lottery_draws", counted_scan)
    monkeypatch.setattr(msa_merge, "check_takeover_rank_loss", _noop_rank_gate)

    assert msa_merge.main(["--source", str(stage), "--check", FLAG]) == 0
    assert calls == ["BIG_LOTTO"]
    capsys.readouterr()

    calls.clear()
    assert _merge(monkeypatch, "--source", str(stage), FLAG) == 0
    assert calls == ["BIG_LOTTO", "BIG_LOTTO", "BIG_LOTTO"]


def test_transaction_draw_cache_scopes_by_lottery_connection_and_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = sqlite3.connect(":memory:")
    second = sqlite3.connect(":memory:")
    try:
        for connection in (first, second):
            connection.execute("CREATE TABLE replay_backfill_cells(target_draw_id TEXT)")
            connection.execute("INSERT INTO replay_backfill_cells VALUES('1')")
            connection.commit()
            connection.execute("BEGIN")

        calls: list[tuple[int, str, int]] = []

        def counted_scan(
            connection: sqlite3.Connection, lottery_type: str, selection_end: int
        ) -> tuple[int, ...]:
            calls.append((id(connection), lottery_type, selection_end))
            return (1,)

        monkeypatch.setattr(msa_merge_lineage_takeover, "_scan_lottery_draws", counted_scan)
        first_cache = msa_merge_lineage_takeover.transaction_draw_cache(first)
        assert first_cache.draws_for("BIG_LOTTO", 10) == (1,)
        assert first_cache.draws_for("BIG_LOTTO", 10) == (1,)
        assert first_cache.draws_for("DAILY_539", 10) == (1,)
        assert len(calls) == 2

        first.execute("UPDATE replay_backfill_cells SET target_draw_id=target_draw_id")
        first_cache.draws_for("BIG_LOTTO", 10)
        assert len(calls) == 3

        first.commit()
        first.execute("BEGIN")
        second_cache = msa_merge_lineage_takeover.transaction_draw_cache(first)
        second_cache.draws_for("BIG_LOTTO", 10)
        third_cache = msa_merge_lineage_takeover.transaction_draw_cache(second)
        third_cache.draws_for("BIG_LOTTO", 10)
        assert len(calls) == 5
        assert calls[-2][0] == id(first)
        assert calls[-1][0] == id(second)
    finally:
        first.close()
        second.close()


def test_cache_bounds_and_portable_temp_trigger_invalidation() -> None:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(
            "CREATE TABLE replay_backfill_cells(lottery_type TEXT, target_draw_id TEXT)"
        )
        connection.executemany(
            "INSERT INTO replay_backfill_cells VALUES('BIG_LOTTO', ?)", [("1",), ("5",), ("9",)]
        )
        connection.commit()
        connection.execute("BEGIN")
        memory = msa_merge_lineage_takeover._MemoryLotteryDrawCache(connection)
        cache = msa_merge_lineage_takeover.transaction_draw_cache(connection)
        for reader in (memory, cache):
            assert reader.draws_for("BIG_LOTTO", 10) == (1, 5, 9)
            assert reader.draws_for("BIG_LOTTO", 5) == (1, 5)
            assert reader.draws_for("BIG_LOTTO", 0) == ()
            assert reader.draws_for("BIG_LOTTO", 10) == (1, 5, 9)

        # Older SQLite releases reject a qualified table in the trigger body.
        definitions = connection.execute(
            "SELECT sql FROM sqlite_temp_master WHERE type='trigger'"
        ).fetchall()
        assert len(definitions) == 3
        assert all("DELETE FROM TEMP." not in sql.upper() for (sql,) in definitions)
        connection.execute("SAVEPOINT before_change")
        connection.execute("INSERT INTO replay_backfill_cells VALUES('BIG_LOTTO', '6')")
        assert cache.draws_for("BIG_LOTTO", 10) == (1, 5, 6, 9)
        connection.execute(
            "UPDATE replay_backfill_cells SET target_draw_id='7' WHERE target_draw_id='6'"
        )
        assert cache.draws_for("BIG_LOTTO", 10) == (1, 5, 7, 9)
        connection.execute("DELETE FROM replay_backfill_cells WHERE target_draw_id='1'")
        assert cache.draws_for("BIG_LOTTO", 10) == (5, 7, 9)
        connection.execute("ROLLBACK TO before_change")
        assert cache.draws_for("BIG_LOTTO", 10) == (1, 5, 9)
        connection.rollback()
    finally:
        connection.close()


def test_one_ineligible_strategy_in_one_run_refuses_the_whole_stage(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # This case pins the lineage planner's diagnostic; rank-loss behavior has
    # dedicated tests in test_msa_takeover_rank_gate.py.
    monkeypatch.setattr(msa_merge, "check_takeover_rank_loss", _noop_rank_gate)
    alpha = _stage(world.root / "alpha-run", "exec-b", (ALPHA,))
    beta = _stage(
        world.root / "beta-run",
        "exec-b",
        (BETA,),
        tamper=_status("beta", "114000004", "FAILED"),
    )
    stage = _combine_stages(world.root / "stage", (alpha, beta))
    before_hash = _sha256(world.target)
    before_counts = _takeover_counts(world.target)

    assert msa_merge.main(["--source", str(stage), "--check", FLAG]) == 1
    assert (
        "beta only a leading warm-up may be incomplete: 1 FAILED after it"
        in capsys.readouterr().out
    )
    assert _merge(monkeypatch, "--source", str(stage), FLAG) == 1
    assert (
        "beta only a leading warm-up may be incomplete: 1 FAILED after it"
        in capsys.readouterr().err
    )
    assert _sha256(world.target) == before_hash
    assert _takeover_counts(world.target) == before_counts
    assert not (world.database_dir / "backups").exists()
    assert not (world.database_dir / "MERGE_CHANGELOG.jsonl").exists()


def test_same_strategy_version_cannot_be_split_across_runs(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _stage(world.root / "first-run", "exec-b", (ALPHA,))
    second = _stage(world.root / "second-run", "exec-c", (ALPHA,))
    stage = _combine_stages(world.root / "stage", (first, second))

    assert msa_merge.main(["--source", str(stage), "--check", FLAG]) == 1

    assert (
        "strategy version belongs to more than one run: BIG_LOTTO|alpha|v1"
        in capsys.readouterr().out
    )


def test_takeover_without_flag_keeps_existing_hold_refusal(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = _stage(world.root / "stage", "exec-b")

    assert msa_merge.main(["--source", str(stage), "--check"]) == 1

    output = capsys.readouterr().out
    assert (
        "FAIL activated cohort holds: 2 cohorts with lineage decisions would be held from the "
        in output
    )
    assert "the merge refuses without --accept-activated-holds" in output
    assert "lineage takeover" not in output
    assert "TAKEOVER" not in output


def _not_eligible(draw_id: str, *, trusted: bool = True) -> Callable[[sqlite3.Connection], None]:
    def tamper(connection: sqlite3.Connection) -> None:
        reason = "INSUFFICIENT_CAUSAL_HISTORY_REQUIRED_9_GOT_1" if trusted else "SKIPPED"
        payload = json.dumps(
            {"source_history_provenance_status": "VERIFIED", "error_reason": reason}
        )
        connection.execute(
            "UPDATE replay_backfill_cells SET execution_status='NOT_ELIGIBLE',payload_json=? "
            "WHERE strategy_id='alpha' AND target_draw_id=?",
            (payload, draw_id),
        )

    return tamper


def _status(strategy_id: str, draw_id: str, value: str) -> Callable[[sqlite3.Connection], None]:
    def tamper(connection: sqlite3.Connection) -> None:
        connection.execute(
            "UPDATE replay_backfill_cells SET execution_status=? "
            "WHERE strategy_id=? AND target_draw_id=?",
            (value, strategy_id, draw_id),
        )

    return tamper


def _remove_cell(draw_id: str) -> Callable[[sqlite3.Connection], None]:
    def tamper(connection: sqlite3.Connection) -> None:
        cell = connection.execute(
            "SELECT cell_identity FROM replay_backfill_cells "
            "WHERE strategy_id='alpha' AND target_draw_id=?",
            (draw_id,),
        ).fetchone()
        for table in (
            "replay_backfill_tickets",
            "replay_backfill_training",
            "replay_backfill_run_cells",
            "replay_backfill_cells",
        ):
            connection.execute(f"DELETE FROM {table} WHERE cell_identity=?", cell)

    return tamper


def _duplicate_manifest_target(connection: sqlite3.Connection) -> None:
    run_id, manifest_text = connection.execute(
        "SELECT run_id,manifest_json FROM replay_backfill_runs"
    ).fetchone()
    manifest = json.loads(manifest_text)
    manifest["target_draw_ids"][1] = manifest["target_draw_ids"][0]
    connection.execute(
        "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
        (json.dumps(manifest), run_id),
    )


def _older_run(connection: sqlite3.Connection) -> None:
    connection.execute("UPDATE replay_backfill_runs SET created_at='2000-01-01T00:00:00.000Z'")


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        (
            {"tamper": _not_eligible("114000002")},
            "alpha only a leading warm-up may be incomplete: 1 NOT_ELIGIBLE after it",
        ),
        (
            {"tamper": _status("alpha", "113000116", "FAILED")},
            "alpha only a leading warm-up may be incomplete: 1 FAILED",
        ),
        (
            {"tamper": _remove_cell("113000116")},
            "the run links 15 cells but its manifest needs 16",
        ),
        (
            {"tamper": _remove_cell("114000004")},
            "the run links 15 cells but its manifest needs 16",
        ),
        (
            {"draws": DRAWS[:4] + DRAWS[5:]},
            "target draws are not consecutive: 114000001->114000003",
        ),
        (
            {"tamper": _not_eligible("113000115", trusted=False)},
            "alpha a warm-up cell lacks the insufficient-history reason",
        ),
        (
            {"tamper": _status("beta", "114000004", "FAILED")},
            "beta only a leading warm-up may be incomplete: 1 FAILED after it",
        ),
        (
            {"strategies": (ALPHA, BETA, OTHER)},
            "other has no explicit lineage chain to take over",
        ),
        (
            {"strategies": (ALPHA,), "draws": DRAWS[:-1]},
            "alpha does not evaluate 1 draws the current chain tip evaluates",
        ),
        ({"tamper": _older_run}, "alpha the run is not newer than the current chain tip"),
    ],
    ids=[
        "mid-run warm-up",
        "failure inside the warm-up",
        "hole inside the warm-up",
        "incomplete roster",
        "non-consecutive draws",
        "untrusted warm-up reason",
        "only one strategy qualifies",
        "a strategy without a chain",
        "drops a draw of the tip",
        "older than the tip",
    ],
)
def test_takeover_refuses_and_writes_nothing(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: dict[str, Any],
    expected: str,
) -> None:
    # Keep this suite focused on lineage validation; rank-loss refusal is tested
    # independently against its read-only target contract.
    monkeypatch.setattr(msa_merge, "check_takeover_rank_loss", _noop_rank_gate)
    stage = _stage(world.root / "stage", "exec-b", **case)
    before = _sha256(world.target)

    assert msa_merge.main(["--source", str(stage), "--check", FLAG]) == 1
    check = capsys.readouterr().out
    assert "FAIL lineage takeover: lineage takeover refused: " in check
    assert expected in check
    assert "Owner command" not in check

    assert _merge(monkeypatch, "--source", str(stage), FLAG) == 1
    captured = capsys.readouterr()
    assert expected in captured.err
    assert "Continue?" not in captured.out
    assert _sha256(world.target) == before
    assert stage.exists() and (stage.parent / "MERGE_PENDING.json").exists()
    assert not (world.database_dir / "backups").exists()
    assert not (world.database_dir / "MERGE_CHANGELOG.jsonl").exists()
    assert not (world.root / ".task-data").exists()


def test_takeover_refuses_a_year_end_hole_the_database_can_see(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """113000117 -> 114000001 looks consecutive without it only to the numbering rule."""
    _import(world.target, _stage(world.root / "other", "exec-o", (OTHER,)))
    stage = _stage(world.root / "stage", "exec-b", draws=DRAWS[:2] + DRAWS[3:])

    assert msa_merge.main(["--source", str(stage), "--check", FLAG]) == 1

    assert (
        "1 draws the database holds inside the span are not targets, first 113000117"
        in capsys.readouterr().out
    )


def test_takeover_plan_runs_rank_gate_before_any_target_write(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = _stage(world.root / "stage", "exec-b")
    before = _sha256(world.target)
    monkeypatch.setattr(msa_merge, "check_takeover_rank_loss", _raise_rank_gate)

    with pytest.raises(ValueError, match="rank gate refusal"):
        msa_merge._plan_takeover(world.target, stage, world.root / "evidence")

    assert _sha256(world.target) == before


def test_takeover_refuses_repeated_target_draws(
    world: World,
) -> None:
    stage = _stage(world.root / "stage", "exec-b")
    connection = sqlite3.connect(stage)
    try:
        _duplicate_manifest_target(connection)
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(ValueError, match="the run manifest repeats a target draw"):
        msa_merge._plan_takeover(world.target, stage, world.root / "evidence")


def test_takeover_refuses_draws_after_the_experiment_selection_end(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    draws = (*DRAWS[:-1], _draw("115000012", 8))
    stage = _stage(world.root / "stage", "exec-b", draws=draws)

    assert msa_merge.main(["--source", str(stage), "--check", FLAG]) == 1

    output = capsys.readouterr().out
    assert "FAIL selection draw boundary: lineage takeover refused: run " in output
    assert "manifest is malformed or names draws after the selection end" in output
    assert "FAIL manifest contents: blocked by selection draw boundary validation" in output


def test_takeover_refuses_while_another_version_is_unaccounted(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    _import(world.target, _stage(world.root / "loose", "exec-x"))
    stage = _stage(world.root / "stage", "exec-b")

    assert msa_merge.main(["--source", str(stage), "--check", FLAG]) == 1

    assert (
        "alpha 1 other execution versions are also outside the chain" in capsys.readouterr().out
    )


def test_failure_while_recording_rolls_the_import_back(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = _stage(world.root / "stage", "exec-b")
    before = _sha256(world.target)
    record = msa_merge.record_run_takeover

    def fails_after_writing(connection: sqlite3.Connection, directory: Path, **kwargs: Any) -> None:
        record(connection, directory, **kwargs)
        raise ValueError("injected failure after the decisions")

    monkeypatch.setattr(msa_merge, "record_run_takeover", fails_after_writing)

    assert _merge(monkeypatch, "--source", str(stage), FLAG) == 1

    assert "injected failure after the decisions" in capsys.readouterr().err
    assert _sha256(world.target) == before
    assert _effective(world.target)["alpha"] == ("RESOLVED", "exec-a")
    assert stage.exists() and (stage.parent / "MERGE_PENDING.json").exists()
    assert not (world.database_dir / "MERGE_CHANGELOG.jsonl").exists()
    assert not list(world.root.glob(".task-data/**/*.json"))


def test_failure_after_a_later_run_rolls_back_all_imports_and_decisions(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    alpha = _stage(world.root / "alpha-run", "exec-b", (ALPHA,))
    beta = _stage(world.root / "beta-run", "exec-b", (BETA,))
    stage = _combine_stages(world.root / "stage", (alpha, beta))
    before_hash = _sha256(world.target)
    before_counts = _takeover_counts(world.target)
    record = msa_merge.record_run_takeover
    calls = 0

    def fails_after_second_run(
        connection: sqlite3.Connection, directory: Path, **kwargs: Any
    ) -> Any:
        nonlocal calls
        calls += 1
        result = record(connection, directory, **kwargs)
        if calls == 2:
            raise ValueError("injected failure after a later run's decisions")
        return result

    monkeypatch.setattr(msa_merge, "record_run_takeover", fails_after_second_run)

    assert _merge(monkeypatch, "--source", str(stage), FLAG) == 1

    assert "injected failure after a later run's decisions" in capsys.readouterr().err
    assert calls == 2
    assert _sha256(world.target) == before_hash
    assert _takeover_counts(world.target) == before_counts
    assert _effective(world.target) == {
        "alpha": ("RESOLVED", "exec-a"),
        "beta": ("RESOLVED", "exec-a"),
    }
    assert stage.exists() and (stage.parent / "MERGE_PENDING.json").exists()
    assert not (world.database_dir / "MERGE_CHANGELOG.jsonl").exists()
    assert not list(world.root.glob(".task-data/**/*.json"))


def test_takeover_that_changes_after_confirmation_aborts_before_backup(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = _stage(world.root / "stage", "exec-b")
    before = _sha256(world.target)
    plan = msa_merge._plan_takeover
    calls = 0

    def changes_under_the_lock(target: Path, source: Path, directory: Path) -> object:
        nonlocal calls
        calls += 1
        return plan(target, source, directory) if calls == 1 else object()

    monkeypatch.setattr(msa_merge, "_plan_takeover", changes_under_the_lock)

    assert _merge(monkeypatch, "--source", str(stage), FLAG) == 1

    assert "lineage takeover changed after confirmation" in capsys.readouterr().err
    assert calls == 2
    assert _sha256(world.target) == before
    assert not (world.database_dir / "backups").exists()


def test_takeover_refuses_a_new_target_draw_after_writer_lock(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    stage = _stage(world.root / "stage", "exec-b")
    original_plan = msa_merge._plan_takeover
    calls = 0

    def add_draw_after_confirmation(target: Path, source: Path, directory: Path) -> object:
        nonlocal calls
        calls += 1
        if calls == 2:
            with sqlite3.connect(target) as connection:
                connection.execute(
                    "UPDATE replay_backfill_cells SET target_draw_id='113000118' "
                    "WHERE strategy_id='alpha' AND execution_version='exec-a' "
                    "AND target_draw_id='114000004'"
                )
        return original_plan(target, source, directory)

    monkeypatch.setattr(msa_merge, "check_takeover_rank_loss", _noop_rank_gate)
    monkeypatch.setattr(msa_merge, "_plan_takeover", add_draw_after_confirmation)

    assert _merge(monkeypatch, "--source", str(stage), FLAG) == 1

    error = capsys.readouterr().err
    assert "draws the database holds inside the span are not targets" in error
    assert "first 113000118" in error
    assert calls == 2
    assert not (world.database_dir / "backups").exists()
    assert not (world.database_dir / "MERGE_CHANGELOG.jsonl").exists()


@pytest.mark.parametrize(
    "extra",
    [
        "--accept-activated-holds",
        "--allow-identical-overlap",
        "--and-activate-single-version-cohorts",
    ],
)
def test_takeover_flag_rejects_flags_that_would_weaken_it(
    extra: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        msa_merge.main(["--source", "stage.sqlite3", FLAG, extra])
    assert f"{FLAG} cannot be combined with" in capsys.readouterr().err


def test_takeover_flag_requires_a_source_merge(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        msa_merge.main(["--install-lineage-schema", FLAG])
    assert f"{FLAG} applies only to --source merges" in capsys.readouterr().err


@pytest.mark.parametrize("difference", ["one hold more", "one hold fewer"])
def test_takeover_refuses_when_its_versions_differ_from_the_holds(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    difference: str,
) -> None:
    holds_of = msa_merge._activated_holds

    def other_holds(target: Path, source: Path) -> tuple[tuple[str, str, str, str], ...]:
        holds = holds_of(target, source)
        if difference == "one hold fewer":
            return holds[1:]
        return (*holds, ("BIG_LOTTO", "unplanned", "v1", "exec-b"))

    monkeypatch.setattr(msa_merge, "check_takeover_rank_loss", _noop_rank_gate)
    monkeypatch.setattr(msa_merge, "_activated_holds", other_holds)
    stage = _stage(world.root / "stage", "exec-b")
    before = _sha256(world.target)
    expected = "lineage takeover refused: it does not match the versions the stage would hold"

    assert msa_merge.main(["--source", str(stage), "--check", FLAG]) == 1
    check = capsys.readouterr().out
    assert f"FAIL lineage takeover: {expected}" in check
    assert "Owner command" not in check

    assert _merge(monkeypatch, "--source", str(stage), FLAG) == 1
    captured = capsys.readouterr()
    assert expected in captured.err
    assert "Continue?" not in captured.out
    assert _sha256(world.target) == before
    assert not (world.database_dir / "backups").exists()
