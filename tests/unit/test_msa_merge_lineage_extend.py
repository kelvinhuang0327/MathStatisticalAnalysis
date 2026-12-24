# pyright: reportPrivateUsage=false
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

import pytest
import tools.msa_merge as merge_module
import tools.msa_merge_lineage_extend as extend_module
from tests.msa_tool_version_support import stub_official_tool_version
from tools.msa_merge_lineage_chain import record_latest_complete_chains
from tools.msa_merge_lineage_extend import (
    plan_existing_chain_extensions,
    record_existing_chain_extensions,
)

from lottolab.application.holdout import promotion
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionLineageDecision,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    record_execution_lineage_decision,
    resolve_execution_lineage_groups,
    retired_execution_marker,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)

COHORT = ("DAILY_539", "multi", "v1")


@pytest.fixture(autouse=True)
def synthetic_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, merge_module)
    monkeypatch.setattr(
        promotion,
        "load_boundaries",
        lambda: {"DAILY_539": {"selection_end": "115000102"}},
    )


def _connection(database: str | Path = ":memory:") -> sqlite3.Connection:
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    for install in (install_cell_lineage_schema, install_execution_lineage_schema):
        connection.execute("BEGIN IMMEDIATE")
        assert install(connection)
        connection.commit()
    return connection


def _seed_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    created_at: str,
    execution_version: str,
    status: str = "COMPLETE",
    valid_manifest: bool = True,
) -> None:
    manifest = (
        {
            "run_id": run_id,
            "lottery_type": COHORT[0],
            "target_draw_ids": ["115000001"],
            "strategies": [
                {
                    "strategy_id": COHORT[1],
                    "strategy_version": COHORT[2],
                    "execution_version": execution_version,
                }
            ],
        }
        if valid_manifest
        else {}
    )
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
        "VALUES(?,?,1,?)",
        (run_id, json.dumps(manifest, separators=(",", ":")), created_at),
    )
    identity = f"cell:{run_id}"
    connection.execute(
        "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
        "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
        "execution_status,result_identity,payload_json,attempts) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
        (
            identity,
            *COHORT,
            execution_version,
            f"dataset:{run_id}",
            "115000001",
            "2026-01-01",
            status,
            f"result:{run_id}",
            "{}",
        ),
    )
    connection.execute(
        "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
        (run_id, identity),
    )


def _seed_multi_cell_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    created_at: str,
    execution_version: str,
    statuses: Sequence[str],
    targets: Sequence[str],
    valid_manifest: bool = True,
) -> None:
    assert len(statuses) == len(targets)
    manifest: dict[str, object] = (
        {
            "run_id": run_id,
            "lottery_type": COHORT[0],
            "target_draw_ids": list(targets),
            "strategies": [
                {
                    "strategy_id": COHORT[1],
                    "strategy_version": COHORT[2],
                    "execution_version": execution_version,
                }
            ],
        }
        if valid_manifest
        else {}
    )
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
        "VALUES(?,?,?,?)",
        (run_id, json.dumps(manifest, separators=(",", ":")), len(statuses), created_at),
    )
    cell_rows = [
        (
            f"cell:{run_id}:{index}",
            *COHORT,
            execution_version,
            f"dataset:{run_id}",
            targets[index],
            "2026-01-01",
            status,
            f"result:{run_id}:{index}",
            "{}",
        )
        for index, status in enumerate(statuses)
    ]
    run_cell_rows = [(run_id, f"cell:{run_id}:{index}") for index in range(len(statuses))]
    connection.executemany(
        "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
        "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
        "execution_status,result_identity,payload_json,attempts) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
        cell_rows,
    )
    connection.executemany(
        "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
        run_cell_rows,
    )


def _seed_chain(connection: sqlite3.Connection, evidence: Path) -> None:
    _seed_run(
        connection,
        run_id="run-a",
        created_at="2026-01-01T00:00:00Z",
        execution_version="A",
    )
    _seed_run(
        connection,
        run_id="run-b",
        created_at="2026-02-01T00:00:00Z",
        execution_version="B",
    )
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    record_latest_complete_chains(connection, evidence, decision_actor="test-owner")
    connection.commit()


def _record_plan(
    connection: sqlite3.Connection,
    evidence: Path,
    *,
    allow_leading_warmup: bool = False,
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    record_existing_chain_extensions(
        connection,
        evidence,
        decision_actor="test-owner",
        allow_leading_warmup=allow_leading_warmup,
    )
    connection.commit()


def _resolution(connection: sqlite3.Connection):
    return next(
        item for item in resolve_execution_lineage_groups(connection) if item.cohort_key == COHORT
    )


def test_newer_complete_outside_version_extends_existing_chain(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        _seed_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="C",
        )
        connection.commit()

        plan = plan_existing_chain_extensions(connection, evidence)
        assert len(plan.candidates) == 1
        decision = plan.candidates[0].decisions[0]
        assert (decision.chain_tip, decision.action, decision.execution_version) == (
            "B",
            "SUPERSEDE",
            "C",
        )

        _record_plan(connection, evidence)
        resolution = _resolution(connection)
        assert resolution.lineage_status == "RESOLVED"
        assert resolution.effective_execution_version == "C"
    finally:
        connection.close()


def test_incomplete_outside_version_is_retired_and_keeps_chain_tip(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        _seed_run(
            connection,
            run_id="run-d",
            created_at="2026-03-01T00:00:00Z",
            execution_version="D",
            status="FAILED",
        )
        connection.commit()

        plan = plan_existing_chain_extensions(connection, evidence)
        assert plan.candidates[0].decisions[0].action == "RETIRE"
        assert plan.candidates[0].decisions[0].reason == "VERSION_HAS_NON_COMPLETE_CELLS"
        _record_plan(connection, evidence)
        resolution = _resolution(connection)
        assert resolution.lineage_status == "RESOLVED"
        assert resolution.effective_execution_version == "B"
        assert connection.execute(
            "SELECT replacement_execution_version FROM replay_backfill_execution_lineage "
            "WHERE execution_version='D'"
        ).fetchone() == (retired_execution_marker("D"),)
    finally:
        connection.close()


def test_outside_version_without_selection_manifest_is_retired(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        _seed_run(
            connection,
            run_id="run-without-manifest",
            created_at="2026-03-01T00:00:00Z",
            execution_version="C",
            valid_manifest=False,
        )
        connection.commit()

        plan = plan_existing_chain_extensions(connection, evidence)
        decision = plan.candidates[0].decisions[0]
        assert decision.action == "RETIRE"
        assert decision.reason == "NO_SELECTION_WINDOW_MANIFEST"
        _record_plan(connection, evidence)
        assert _resolution(connection).effective_execution_version == "B"
    finally:
        connection.close()


def test_complete_and_incomplete_outside_versions_advance_and_retire(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        _seed_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="C",
        )
        _seed_run(
            connection,
            run_id="run-d",
            created_at="2026-04-01T00:00:00Z",
            execution_version="D",
            status="FAILED",
        )
        connection.commit()

        plan = plan_existing_chain_extensions(connection, evidence)
        actions = {item.execution_version: item.action for item in plan.candidates[0].decisions}
        assert actions == {"C": "SUPERSEDE", "D": "RETIRE"}
        _record_plan(connection, evidence)
        resolution = _resolution(connection)
        assert resolution.lineage_status == "RESOLVED"
        assert resolution.effective_execution_version == "C"
    finally:
        connection.close()


def test_outside_version_older_than_chain_tip_is_retired(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        _seed_run(
            connection,
            run_id="run-d",
            created_at="2026-01-15T00:00:00Z",
            execution_version="D",
        )
        connection.commit()

        plan = plan_existing_chain_extensions(connection, evidence)
        assert plan.candidates[0].decisions[0].action == "RETIRE"
        assert plan.candidates[0].decisions[0].reason == "NOT_NEWER_THAN_CHAIN_TIP"
        _record_plan(connection, evidence)
        assert _resolution(connection).effective_execution_version == "B"
    finally:
        connection.close()


def test_invalid_existing_lineage_is_skipped_with_resolver_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection, run_id="run-a", created_at="2026-01-01T00:00:00Z", execution_version="A"
        )
        _seed_run(
            connection, run_id="run-b", created_at="2026-02-01T00:00:00Z", execution_version="B"
        )
        digest = hashlib.sha256(b"synthetic evidence").hexdigest()
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DROP INDEX replay_backfill_execution_lineage_one_activation")
        for version in ("A", "B"):
            connection.execute(
                "INSERT INTO replay_backfill_execution_lineage(decision_id,decision_type,"
                "lottery_type,strategy_id,strategy_version,execution_version,"
                "replacement_execution_version,decision_actor,decision_basis,source_locator,"
                "source_sha256) VALUES(?, 'ACTIVATE', ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
                (
                    f"activate-{version}",
                    *COHORT,
                    version,
                    "test-owner",
                    "synthetic invalid pair",
                    f"synthetic://{version}",
                    digest,
                ),
            )
        connection.commit()

        def skip_schema_verify(_connection: sqlite3.Connection) -> None:
            return None

        monkeypatch.setattr(extend_module, "verify_execution_lineage_schema", skip_schema_verify)

        plan = plan_existing_chain_extensions(connection, tmp_path / "evidence")
        assert not plan.candidates
        assert [(item.reason) for item in plan.skipped] == ["MULTIPLE_ACTIVATION_ROOTS"]
    finally:
        connection.close()


def test_cohort_without_lineage_decisions_is_ignored(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection, run_id="run-a", created_at="2026-01-01T00:00:00Z", execution_version="A"
        )
        _seed_run(
            connection, run_id="run-b", created_at="2026-02-01T00:00:00Z", execution_version="B"
        )
        connection.commit()
        plan = plan_existing_chain_extensions(connection, tmp_path / "evidence")
        assert not plan.candidates
        assert not plan.skipped
    finally:
        connection.close()


def test_second_plan_after_extension_has_no_candidates(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        _seed_run(
            connection, run_id="run-c", created_at="2026-03-01T00:00:00Z", execution_version="C"
        )
        connection.commit()
        _record_plan(connection, evidence)
        repeated = plan_existing_chain_extensions(connection, evidence)
        assert not repeated.candidates
        assert not repeated.skipped
    finally:
        connection.close()


def _make_cli_clone(target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    connection = _connection()
    try:
        _seed_chain(connection, target.parent / "prior-evidence")
        _seed_run(
            connection, run_id="run-c", created_at="2026-03-01T00:00:00Z", execution_version="C"
        )
        connection.commit()
        destination = sqlite3.connect(target)
        try:
            connection.backup(destination)
        finally:
            destination.close()
    finally:
        connection.close()


def _configure_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def freshness_pass(
        _name: str,
        _argv: Sequence[str] | None = None,
        *,
        repo_path: Path | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        del _name, _argv, repo_path, stdout, stderr
        return 0

    monkeypatch.setattr(merge_module, "check_main_freshness", freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )

    def allow_scratch(_path: Path, _root: Path) -> bool:
        return True

    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", allow_scratch)


def test_cli_clone_preview_and_execute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / ".task-data" / "_scratch" / "clone.sqlite3"
    _make_cli_clone(target)
    _configure_cli(monkeypatch, tmp_path)
    args = ["--extend-existing-chains", "--clone-target", str(target)]

    assert merge_module.main(args) == 0
    preview = capsys.readouterr().out
    assert "SUPERSEDE->C DAILY_539|multi|v1|old_tip=B|outside=C" in preview
    assert "Preview only; no database or evidence files were written." in preview
    assert not (target.parent / "lineage-extension-evidence").exists()

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    def no_space_reservation(_workload_bytes: int) -> int:
        return 0

    monkeypatch.setattr(merge_module, "clone_space_requirement", no_space_reservation)
    before_hash = merge_module._sha256(target)
    assert merge_module.main([*args, "--execute"]) == 0
    after_hash = merge_module._sha256(target)
    changelog = json.loads(
        (target.parent / "clone-merge-changelog.jsonl").read_text().splitlines()[-1]
    )
    assert changelog["operation"] == "extend_existing_lineage_chains"
    assert changelog["before_sha256"] == before_hash
    assert changelog["after_sha256"] == after_hash
    with sqlite3.connect(target) as connection:
        assert (
            next(
                item
                for item in resolve_execution_lineage_groups(connection)
                if item.cohort_key == COHORT
            ).effective_execution_version
            == "C"
        )


def test_cli_non_tty_rejects_execute_without_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / ".task-data" / "_scratch" / "clone.sqlite3"
    _make_cli_clone(target)
    _configure_cli(monkeypatch, tmp_path)
    before = target.read_bytes()
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))

    result = merge_module.main(
        ["--extend-existing-chains", "--execute", "--clone-target", str(target)]
    )
    assert result == 1
    assert "interactive terminal confirmation is required" in capsys.readouterr().err
    assert target.read_bytes() == before
    assert not (target.parent / "lineage-extension-evidence").exists()
    assert not (target.parent / "clone-merge-changelog.jsonl").exists()


def test_cli_lineage_modes_are_mutually_exclusive() -> None:
    with pytest.raises(SystemExit) as error:
        merge_module.main(["--extend-existing-chains", "--chain-multi-version-cohorts"])
    assert error.value.code == 2


@pytest.mark.parametrize(
    ("warmup_count", "complete_count"),
    [(1, 2092), (300, 1793)],
)
def test_leading_warmup_version_requires_opt_in_and_advances_when_enabled(
    tmp_path: Path, warmup_count: int, complete_count: int
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        total = warmup_count + complete_count
        statuses = ("NOT_ELIGIBLE",) * warmup_count + ("COMPLETE",) * complete_count
        # The last target is the draw the chain tip evaluates.
        targets = (*(str(110000001 + i) for i in range(total - 1)), "115000001")
        _seed_multi_cell_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="C",
            statuses=statuses,
            targets=targets,
        )
        connection.commit()

        default_plan = plan_existing_chain_extensions(connection, evidence)
        assert len(default_plan.candidates) == 1
        default_decision = default_plan.candidates[0].decisions[0]
        assert default_decision.action == "RETIRE"
        assert default_decision.reason == "VERSION_HAS_NON_COMPLETE_CELLS"

        opt_in_plan = plan_existing_chain_extensions(
            connection, evidence, allow_leading_warmup=True
        )
        assert len(opt_in_plan.candidates) == 1
        opt_in_decision = opt_in_plan.candidates[0].decisions[0]
        assert (
            opt_in_decision.chain_tip,
            opt_in_decision.action,
            opt_in_decision.execution_version,
        ) == ("B", "SUPERSEDE", "C")

        _record_plan(connection, evidence, allow_leading_warmup=True)
        resolution = _resolution(connection)
        assert resolution.lineage_status == "RESOLVED"
        assert resolution.effective_execution_version == "C"
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("statuses", "targets"),
    [
        (
            ("COMPLETE", "NOT_ELIGIBLE", "COMPLETE"),
            ("110000001", "110000002", "110000003"),
        ),
        (
            ("NOT_ELIGIBLE", "COMPLETE", "NOT_ELIGIBLE", "COMPLETE"),
            ("110000001", "110000002", "110000003", "110000004"),
        ),
        (
            ("COMPLETE", "COMPLETE", "NOT_ELIGIBLE"),
            ("110000001", "110000002", "110000003"),
        ),
    ],
)
def test_non_leading_not_eligible_still_retires_with_opt_in(
    tmp_path: Path, statuses: tuple[str, ...], targets: tuple[str, ...]
) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        _seed_multi_cell_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="C",
            statuses=statuses,
            targets=targets,
        )
        connection.commit()

        plan = plan_existing_chain_extensions(connection, evidence, allow_leading_warmup=True)
        assert len(plan.candidates) == 1
        decision = plan.candidates[0].decisions[0]
        assert decision.action == "RETIRE"
        assert decision.reason == "VERSION_HAS_NON_COMPLETE_CELLS"

        _record_plan(connection, evidence, allow_leading_warmup=True)
        assert _resolution(connection).effective_execution_version == "B"
    finally:
        connection.close()


@pytest.mark.parametrize("bad_status", ["FAILED", "TYPED_CLOSURE"])
def test_failed_or_typed_closure_still_retires_with_opt_in(tmp_path: Path, bad_status: str) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        _seed_multi_cell_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="C",
            statuses=("NOT_ELIGIBLE", "COMPLETE", bad_status),
            targets=("110000001", "110000002", "110000003"),
        )
        connection.commit()

        plan = plan_existing_chain_extensions(connection, evidence, allow_leading_warmup=True)
        decision = plan.candidates[0].decisions[0]
        assert decision.action == "RETIRE"
        assert decision.reason == "VERSION_HAS_NON_COMPLETE_CELLS"

        _record_plan(connection, evidence, allow_leading_warmup=True)
        assert _resolution(connection).effective_execution_version == "B"
    finally:
        connection.close()


def test_zero_complete_all_not_eligible_still_retires_with_opt_in(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        _seed_multi_cell_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="C",
            statuses=("NOT_ELIGIBLE", "NOT_ELIGIBLE", "NOT_ELIGIBLE"),
            targets=("110000001", "110000002", "110000003"),
        )
        connection.commit()

        plan = plan_existing_chain_extensions(connection, evidence, allow_leading_warmup=True)
        decision = plan.candidates[0].decisions[0]
        assert decision.action == "RETIRE"
        assert decision.reason == "VERSION_HAS_NON_COMPLETE_CELLS"

        _record_plan(connection, evidence, allow_leading_warmup=True)
        assert _resolution(connection).effective_execution_version == "B"
    finally:
        connection.close()


def test_leading_warmup_numeric_draw_order_and_chain_tip_ordering(tmp_path: Path) -> None:
    connection = _connection()
    evidence = tmp_path / "evidence"
    try:
        _seed_chain(connection, evidence)
        # 8-digit 99000001 < 9-digit 100000001 numerically (lexically "99..." > "10...").
        _seed_multi_cell_run(
            connection,
            run_id="run-c",
            created_at="2026-03-01T00:00:00Z",
            execution_version="C",
            statuses=("NOT_ELIGIBLE", "COMPLETE", "COMPLETE"),
            # 115000001 is the draw the chain tip evaluates.
            targets=("99000001", "100000001", "115000001"),
        )
        connection.commit()

        _record_plan(connection, evidence, allow_leading_warmup=True)
        assert _resolution(connection).effective_execution_version == "C"

        # An older COMPLETE version arriving after C became tip must not beat C.
        _seed_run(
            connection,
            run_id="run-d-older",
            created_at="2026-02-15T00:00:00Z",
            execution_version="D",
        )
        connection.commit()
        plan = plan_existing_chain_extensions(connection, evidence, allow_leading_warmup=True)
        decision = plan.candidates[0].decisions[0]
        assert decision.action == "RETIRE"
        assert decision.reason == "NOT_NEWER_THAN_CHAIN_TIP"
    finally:
        connection.close()


def _activate(connection: sqlite3.Connection, execution_version: str) -> None:
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    record_execution_lineage_decision(
        connection,
        ExecutionLineageDecision(
            decision_id=f"activate-{execution_version}",
            decision_type="ACTIVATE",
            lottery_type=COHORT[0],
            strategy_id=COHORT[1],
            strategy_version=COHORT[2],
            execution_version=execution_version,
            replacement_execution_version=None,
            decision_actor="test-owner",
            decision_basis="test chain root",
            source_locator="test",
            source_sha256="0" * 64,
            source_timestamp="2026-01-01T00:00:00Z",
        ),
    )
    connection.commit()


def _seed_window(
    connection: sqlite3.Connection,
    execution_version: str,
    created_at: str,
    draws: Sequence[int],
    warmup: int = 0,
) -> None:
    _seed_multi_cell_run(
        connection,
        run_id=f"run-{execution_version}",
        created_at=created_at,
        execution_version=execution_version,
        statuses=["NOT_ELIGIBLE"] * warmup + ["COMPLETE"] * (len(draws) - warmup),
        targets=[str(115000000 + draw) for draw in draws],
    )


def _lineage_rows(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return connection.execute(
        "SELECT * FROM replay_backfill_execution_lineage ORDER BY decision_id"
    ).fetchall()


@pytest.mark.parametrize(
    ("draws", "blocked"),
    [
        ((1, 2), "current=3,new=2,missing=1"),
        ((2, 3, 4), "current=3,new=3,missing=1"),
        ((1, 2, 3), None),
        ((1, 2, 3, 4), None),
    ],
    ids=["shorter", "same-count-other-draws", "same-draws", "longer"],
)
def test_chain_advances_only_when_new_version_keeps_every_evaluated_draw(
    tmp_path: Path, draws: tuple[int, ...], blocked: str | None
) -> None:
    connection = _connection()
    try:
        _seed_window(connection, "A", "2026-01-01T00:00:00Z", (1, 2, 3))
        _activate(connection, "A")
        _seed_window(connection, "B", "2026-02-01T00:00:00Z", draws)
        connection.commit()
        before = _lineage_rows(connection)

        plan = plan_existing_chain_extensions(connection, tmp_path / "evidence")
        _record_plan(connection, tmp_path / "evidence")

        if blocked is None:
            assert not plan.skipped
            assert _resolution(connection).effective_execution_version == "B"
        else:
            assert not plan.candidates
            assert [(item.cohort_key, item.reason) for item in plan.skipped] == [
                (COHORT, f"SHORTER_EVALUATION_WINDOW({blocked})")
            ]
            assert _lineage_rows(connection) == before
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("warmup", "blocked"),
    [(1, None), (3, "current=2,new=1,missing=1")],
    ids=["shorter-warmup-keeps-all", "longer-warmup-drops-one"],
)
def test_warmup_may_differ_while_evaluated_draws_are_kept(
    tmp_path: Path, warmup: int, blocked: str | None
) -> None:
    connection = _connection()
    try:
        # The tip evaluates draws 3 and 4; both versions name draws 1 to 4.
        _seed_window(connection, "A", "2026-01-01T00:00:00Z", (1, 2, 3, 4), warmup=2)
        _activate(connection, "A")
        _seed_window(connection, "B", "2026-02-01T00:00:00Z", (1, 2, 3, 4), warmup=warmup)
        connection.commit()

        plan = plan_existing_chain_extensions(
            connection, tmp_path / "evidence", allow_leading_warmup=True
        )

        if blocked is None:
            assert not plan.skipped
            assert [item.action for item in plan.candidates[0].decisions] == ["SUPERSEDE"]
        else:
            assert not plan.candidates
            assert [item.reason for item in plan.skipped] == [
                f"SHORTER_EVALUATION_WINDOW({blocked})"
            ]
    finally:
        connection.close()


def test_blocked_cohort_retires_nothing_and_stays_withheld(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_window(connection, "A", "2026-01-01T00:00:00Z", (1, 2, 3))
        _activate(connection, "A")
        _seed_window(connection, "LONG", "2026-02-01T00:00:00Z", (1, 2, 3, 4))
        _seed_window(connection, "SHORT", "2026-03-01T00:00:00Z", (1,))
        connection.commit()
        before = _lineage_rows(connection)

        plan = plan_existing_chain_extensions(connection, tmp_path / "evidence")
        _record_plan(connection, tmp_path / "evidence")

        assert not plan.candidates
        assert [item.reason for item in plan.skipped] == [
            "SHORTER_EVALUATION_WINDOW(current=3,new=1,missing=2)"
        ]
        assert _lineage_rows(connection) == before
        assert _resolution(connection).reason == "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"
    finally:
        connection.close()
