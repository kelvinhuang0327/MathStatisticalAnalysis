# pyright: reportPrivateUsage=false
"""msa_merge refuses, unless accepted, a stage that would hold activated cohorts.

On 2026-12-14 a stage gave already ACTIVATEd Big Lotto cohorts a second
execution version. The lineage resolver then reported
OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN and the official ranking held every
one of them, without any warning at merge time. These synthetic cases pin the
merge-time WOULD_HOLD listing and the explicit --accept-activated-holds flag.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tools import msa_merge

from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    ReplayStrategyBinding,
)
from lottolab.application.use_cases.replay_backfill import BackfillSelection, ReplayBackfill
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior, ReplayDraw, ReplayStrategy
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    DecisionType,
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
def allow_synthetic_cli_version_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, msa_merge)

HELD = ReplayStrategy("held", "held", "v1", ReplayBehavior.DETERMINISTIC, 1, 1)
FREE = ReplayStrategy("free", "free", "v1", ReplayBehavior.DETERMINISTIC, 1, 1)
DRAWS = tuple(
    ReplayDraw(
        LotteryType.BIG_LOTTO,
        str(114000001 + index),
        date(2025, 1, index + 1),
        (1, 2, 3, 4, 5, 6),
        7,
    )
    for index in range(3)
)
FLAG = "--accept-activated-holds"
PRE_EXISTING_CHECKS = [
    "registry",
    "manifest",
    "schema",
    "manifest contents",
    "store commit",
    "cell provenance",
    "six-column key overlap",
    "space",
]
PRE_EXISTING_LOG_KEYS = {
    "time_utc",
    "task_id",
    "target",
    "before_sha256",
    "after_sha256",
    "backup",
    "backup_kind",
    "stage",
    "stage_sha256",
    "stage_size",
    "manifest",
    "manifest_sha256",
    "manifest_size",
    "run_ids",
    "counts",
    "identical_overlap_allowed",
    "overlap_summary",
    "authorization",
}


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


def _create_schema(connection: sqlite3.Connection, *, lineage: bool) -> None:
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    if lineage:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        install_cell_lineage_schema(connection)
        install_execution_lineage_schema(connection)
        connection.commit()


def _empty_database(database: Path, *, lineage: bool) -> None:
    connection = sqlite3.connect(database)
    try:
        _create_schema(connection, lineage=lineage)
    finally:
        connection.close()


def _stage(
    directory: Path,
    execution_version: str,
    strategies: tuple[ReplayStrategy, ...] = (HELD,),
    *,
    draws: tuple[ReplayDraw, ...] = DRAWS,
) -> Path:
    """Replay the latest draw; the seed uses fewer draws so its cells never overlap."""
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
    ).execute(BackfillSelection(latest=1))
    write_stage_merge_manifest(
        stage, directory / "MERGE_PENDING.json", task_id="hold-test", store_commit="a" * 40
    )
    return stage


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
    """A lineage target whose `held` cohort is ACTIVATEd on execution `exec-a`."""
    target = tmp_path / "target.sqlite3"
    _empty_database(target, lineage=True)
    seed = _stage(tmp_path / "seed", "exec-a", draws=DRAWS[:2])
    import_stage_database(seed, target, manifest_path=seed.parent / "MERGE_PENDING.json")
    _activate(target, HELD, "exec-a")

    def resolve_source(path: Path) -> Path:
        return path

    def is_scratch(path: Path, root: Path) -> bool:
        return path.is_relative_to(root)

    def freshness(*_args: object) -> int:
        return 0

    def verify_commit(_commit: str) -> None:
        return None

    def registry(_root: Path) -> SimpleNamespace:
        return SimpleNamespace(status="OK", registry_sha256="x")

    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(msa_merge, "_registered_backfill_database", lambda: target)
    monkeypatch.setattr(msa_merge, "_resolve_stage_source", resolve_source)
    monkeypatch.setattr(msa_merge, "is_project_scratch_database_boundary", is_scratch)
    monkeypatch.setattr(msa_merge, "check_main_freshness", freshness)
    monkeypatch.setattr(msa_merge, "_verify_store_commit", verify_commit)
    monkeypatch.setattr(msa_merge, "verify_registry", registry)
    database_dir = tmp_path / "data" / "databases"
    database_dir.mkdir(parents=True)
    return World(tmp_path, target, database_dir)


def _merge(monkeypatch: pytest.MonkeyPatch, *argv: str, answer: str = "y") -> int:
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", _Terminal(answer + "\n"))
        return msa_merge.main(list(argv))


def _resolution(target: Path, strategy: ReplayStrategy) -> tuple[str, str]:
    connection = sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)
    try:
        for item in resolve_execution_lineage_groups(connection):
            if item.cohort_key == ("BIG_LOTTO", strategy.strategy_id, "v1"):
                return item.lineage_status, item.reason
    finally:
        connection.close()
    raise AssertionError("cohort is missing")


def _untouched(world: World, before: str) -> None:
    assert _sha256(world.target) == before
    assert not (world.database_dir / "backups").exists()
    assert not (world.database_dir / "locks").exists()
    assert not (world.database_dir / "MERGE_CHANGELOG.jsonl").exists()


def test_outside_explicit_chain_uses_only_decision_versions() -> None:
    without_lineage = sqlite3.connect(":memory:")
    try:
        _create_schema(without_lineage, lineage=False)
        assert msa_merge._decided_execution_versions(without_lineage) == {}
    finally:
        without_lineage.close()
    decisions: tuple[tuple[DecisionType, str, str | None], ...] = (
        ("ACTIVATE", "a", None),
        ("SUPERSEDE", "a", "b"),
    )
    connection = sqlite3.connect(":memory:")
    try:
        _create_schema(connection, lineage=True)
        connection.execute("BEGIN IMMEDIATE")
        for kind, version, replacement in decisions:
            record_execution_lineage_decision(
                connection,
                ExecutionLineageDecision(
                    decision_id=f"{kind}:{version}",
                    decision_type=kind,
                    lottery_type="BIG_LOTTO",
                    strategy_id="s",
                    strategy_version="v1",
                    execution_version=version,
                    replacement_execution_version=replacement,
                    decision_actor="test",
                    decision_basis="synthetic",
                    source_locator="synthetic",
                    source_sha256="c" * 64,
                ),
            )
        observed = [
            ("BIG_LOTTO", "s", "v1", "a"),
            ("BIG_LOTTO", "s", "v1", "b"),
            ("BIG_LOTTO", "s", "v1", "c"),
            ("BIG_LOTTO", "s", "v2", "c"),
            ("DAILY_539", "s", "v1", "c"),
        ]
        decided = msa_merge._decided_execution_versions(connection)
        assert decided == {("BIG_LOTTO", "s", "v1"): {"a", "b"}}
        assert msa_merge._outside_explicit_chain(decided, observed) == (
            ("BIG_LOTTO", "s", "v1", "c"),
        )
    finally:
        connection.close()


def test_check_lists_would_hold_rows_and_blocks_without_the_flag(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = _stage(world.root / "stage", "exec-b", (HELD, FREE))
    before = _sha256(world.target)

    assert msa_merge.main(["--source", str(stage), "--check"]) == 1

    output = capsys.readouterr().out.splitlines()
    assert (
        "FAIL activated cohort holds: 1 cohorts with lineage decisions would be held from "
        f"the official ranking; the merge refuses without {FLAG}"
    ) in output
    assert [line for line in output if line.startswith("WOULD_HOLD")] == [
        "WOULD_HOLD BIG_LOTTO|held|v1|exec-b",
        "WOULD_HOLD total: 1 cohorts, 1 execution versions",
    ]
    assert "Preflight: blocked" in output
    assert not any(line.startswith("Owner command") for line in output)
    _untouched(world, before)


def test_check_with_the_flag_passes_and_hands_the_flag_to_the_owner(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = _stage(world.root / "stage", "exec-b")
    before = _sha256(world.target)

    assert msa_merge.main(["--source", str(stage), "--check", FLAG,
                           "--allow-zero-rank-strategy", "held"]) == 0

    output = capsys.readouterr().out.splitlines()
    assert (
        "PASS activated cohort holds: 1 cohorts with lineage decisions would be held from "
        f"the official ranking; accepted with {FLAG}"
    ) in output
    assert "WOULD_HOLD BIG_LOTTO|held|v1|exec-b" in output
    prefix = "Owner command (interactive; review it and type y yourself to confirm): "
    command = next(line for line in output if line.startswith(prefix))
    assert shlex.split(command.removeprefix(prefix))[-5:] == [
        "--source", str(stage), FLAG, "--allow-zero-rank-strategy", "held"
    ]
    _untouched(world, before)


def test_merge_refuses_without_the_flag_and_leaves_the_target_hash(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = _stage(world.root / "stage", "exec-b")
    manifest = stage.parent / "MERGE_PENDING.json"
    before = _sha256(world.target)

    assert _merge(monkeypatch, "--source", str(stage)) == 1

    captured = capsys.readouterr()
    assert "WOULD_HOLD BIG_LOTTO|held|v1|exec-b" in captured.out.splitlines()
    assert "WOULD_HOLD total: 1 cohorts, 1 execution versions" in captured.out.splitlines()
    assert "Continue?" not in captured.out
    assert "refusing to merge: 1 cohorts" in captured.err
    assert FLAG in captured.err
    _untouched(world, before)
    assert stage.exists() and manifest.exists()
    assert _resolution(world.target, HELD) == (
        "RESOLVED",
        "EXPLICIT_SINGLE_ROOT_UNBRANCHED_CHAIN_COVERS_OBSERVED_EXECUTIONS",
    )


def test_merge_with_the_flag_imports_and_records_the_accepted_holds(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = _stage(world.root / "stage", "exec-b")

    assert _merge(monkeypatch, "--source", str(stage), FLAG,
                  "--allow-zero-rank-strategy", "held") == 0

    output = capsys.readouterr().out
    assert "WOULD_HOLD BIG_LOTTO|held|v1|exec-b" in output.splitlines()
    assert f"{FLAG}: these 1 cohorts will be held" in output
    assert "Merged successfully" in output
    log = json.loads((world.database_dir / "MERGE_CHANGELOG.jsonl").read_text())
    assert log["accepted_activated_holds"] == ["BIG_LOTTO|held|v1|exec-b"]
    assert log["accepted_zero_rank_strategies"] == ["BIG_LOTTO|held|v1"]
    assert log["counts"]["added_rows"]["replay_backfill_cells"] == 1
    # The flag only removes the refusal; the ranking hold it warned about is real.
    assert _resolution(world.target, HELD) == (
        "AMBIGUOUS",
        "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN",
    )


def test_clone_merge_applies_the_same_refusal_and_flag(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = _stage(world.root / "stage", "exec-b")
    clone = world.root / "clone" / "clone.sqlite3"
    clone.parent.mkdir()
    shutil.copyfile(world.target, clone)
    formal_before = _sha256(world.target)
    clone_before = _sha256(clone)

    assert _merge(monkeypatch, "--source", str(stage), "--clone-target", str(clone)) == 1
    captured = capsys.readouterr()
    assert "WOULD_HOLD BIG_LOTTO|held|v1|exec-b" in captured.out.splitlines()
    assert "refusing to merge" in captured.err
    assert _sha256(clone) == clone_before
    assert sorted(path.name for path in clone.parent.iterdir()) == ["clone.sqlite3"]

    assert _merge(monkeypatch, "--source", str(stage), "--clone-target", str(clone), FLAG,
                  "--allow-zero-rank-strategy", "held") == 0
    assert "Merged successfully" in capsys.readouterr().out
    log = json.loads((clone.parent / "clone-merge-changelog.jsonl").read_text())
    assert log["accepted_activated_holds"] == ["BIG_LOTTO|held|v1|exec-b"]
    assert log["accepted_zero_rank_strategies"] == ["BIG_LOTTO|held|v1"]
    assert _resolution(clone, HELD)[1] == "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"
    assert _sha256(world.target) == formal_before


def test_holds_that_change_after_confirmation_abort_before_backup(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stage = _stage(world.root / "stage", "exec-a")
    before = _sha256(world.target)
    original = msa_merge._activated_holds
    calls = 0

    def appears_after_confirmation(
        target: Path, source: Path
    ) -> tuple[tuple[str, str, str, str], ...]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return original(target, source)
        return (("BIG_LOTTO", "held", "v1", "exec-late"),)

    monkeypatch.setattr(msa_merge, "_activated_holds", appears_after_confirmation)

    assert _merge(monkeypatch, "--source", str(stage)) == 1

    assert "activated cohort holds changed after confirmation" in capsys.readouterr().err
    assert calls == 2
    assert _sha256(world.target) == before
    assert not (world.database_dir / "backups").exists()
    assert not (world.database_dir / "MERGE_CHANGELOG.jsonl").exists()


def test_flag_requires_a_source_merge(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        msa_merge.main(["--install-lineage-schema", FLAG])
    assert f"{FLAG} applies only to --source merges" in capsys.readouterr().err


@pytest.mark.parametrize(
    "case",
    ["activated cohort, chain version", "cohorts without decisions", "target without lineage"],
)
def test_stage_without_holds_keeps_check_and_merge_output_unchanged(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
) -> None:
    if case == "activated cohort, chain version":
        # Another draw of the ACTIVATEd version: the chain still covers every version.
        stage = _stage(world.root / "stage", "exec-a", (HELD, FREE))
    elif case == "cohorts without decisions":
        stage = _stage(world.root / "stage", "exec-b", (FREE,))
    else:
        world.target.unlink()
        _empty_database(world.target, lineage=False)
        stage = _stage(world.root / "stage", "exec-b", (HELD, FREE))

    def plenty(_path: Path) -> SimpleNamespace:
        return SimpleNamespace(total=1 << 50, used=0, free=1 << 50)

    monkeypatch.setattr(msa_merge.shutil, "disk_usage", plenty)

    assert msa_merge.main(["--source", str(stage), "--check"]) == 0
    check = capsys.readouterr().out.splitlines()
    assert [line.split(":", 1)[0].split(" ", 1)[1] for line in check[:8]] == (
        PRE_EXISTING_CHECKS
    )
    assert all(line.startswith("PASS ") for line in check[:8])
    assert [line.split(":", 1)[0] for line in check[8:]] == [
        "PASS full rank",
        "  BIG_LOTTO|free|v1",
        *([] if case == "cohorts without decisions" else ["  BIG_LOTTO|held|v1"]),
        "Preflight",
        "Verified stage path",
        "Verified stage SHA-256",
        "Verified stage cells",
        "Acceptance",
        "Owner command (interactive; review it and type y yourself to confirm)",
    ]
    argv = shlex.split(check[-1].split(": ", 1)[1])
    assert argv[2:] == ["--source", str(stage)]

    manifest = json.loads((stage.parent / "MERGE_PENDING.json").read_text())
    stage_size = stage.stat().st_size
    target_size = world.target.stat().st_size
    assert _merge(monkeypatch, "--source", str(stage)) == 0
    output = capsys.readouterr().out
    backup = re.search(r"^Backup: (.+)$", output, re.MULTILINE)
    assert backup is not None
    log = json.loads((world.database_dir / "MERGE_CHANGELOG.jsonl").read_text())
    merged = re.search(r"added: (\{.*?\}); skipped identical: (\{.*?\}); overlap", output)
    assert merged is not None
    assert json.loads(merged.group(1)) == log["counts"]["added_rows"]
    assert json.loads(merged.group(2)) == log["counts"]["skipped_rows"]
    # Every line below is the merge output that origin/main printed before this check,
    # plus the measured-space estimate, the space lease, the kept-space note and the
    # whole-database read summary.
    estimate_line = re.search(r"^Space estimate: .+$", output, re.MULTILINE)
    assert estimate_line is not None
    estimate_line = estimate_line.group(0)
    assert f"required {msa_merge.clone_space_requirement(stage_size)} bytes" in estimate_line
    assert "short 0 bytes" in estimate_line
    need_gib = math.ceil(msa_merge.clone_space_requirement(stage_size) / 1024**3 * 1000) / 1000
    kept_line = re.search(r"^Space kept after import: .+$", output, re.MULTILINE)
    assert kept_line is not None
    kept_line = kept_line.group(0)
    rank_count = 1 if case == "cohorts without decisions" else 2
    rank_lines = (
        f"會有全期名次 {rank_count}/{rank_count}; 無法判定 0\n"
        "  BIG_LOTTO|free|v1: 共 3 期; 請與同彩種完整期數比較\n"
        + ("" if rank_count == 1 else "  BIG_LOTTO|held|v1: 共 3 期; 請與同彩種完整期數比較\n")
    )
    reads = re.search(r"^Whole-DB read summary: .+\n(?:  \[.+\n)+", output, re.MULTILINE)
    assert reads is not None
    assert output == (
        f"ACQUIRED msa-merge-import-{os.getpid()} need_gib={need_gib}\n"
        f"Target: {world.target}\nStage: {stage}\n"
        f"Rows: {json.dumps(manifest['table_rows'])}\n"
        f"Backup: {backup.group(1)}\n"
        f"Space requirement: available >= ({stage_size} bytes * 2) + 2 GiB "
        f"= {msa_merge.clone_space_requirement(stage_size)} bytes; "
        f"available {1 << 50} bytes\n"
        "Full-copy fallback if clonefile is unavailable: "
        f"{target_size} bytes * 2 = {msa_merge.full_copy_space_requirement(target_size)} bytes\n"
        f"Provenance: {json.dumps(manifest['strategies'], ensure_ascii=False)}\n"
        f"{estimate_line}\n"
        f"{rank_lines}"
        "Continue? [y/N] "
        f"Merged successfully; backup: {backup.group(1)}; "
        f"added: {merged.group(1)}; skipped identical: {merged.group(2)}"
        f"; overlap: {log['overlap_summary']}\n"
        f"{kept_line}\n"
        f"{reads.group(0)}"
        "舊的寫入前備份可用 tools/msa_backup_retention.py 預覽（只留最新 1 份）\n"  # noqa: RUF001
        f"RELEASED msa-merge-import-{os.getpid()}\n"
    )
    assert set(log) == PRE_EXISTING_LOG_KEYS | {"accepted_zero_rank_strategies"}
    assert log["accepted_zero_rank_strategies"] == []
