from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO, cast

import pytest
import tools.msa_merge as merge_module
from tests.msa_tool_version_support import stub_official_tool_version
from tools.msa_merge_lineage_decisions import (
    plan_explicit_run_activations,
    plan_single_version_activations,
    record_explicit_run_activations,
    record_single_version_activations,
)

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    resolve_execution_lineage_groups,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, merge_module)


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    assert install_cell_lineage_schema(connection)
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    assert install_execution_lineage_schema(connection)
    connection.commit()
    return connection


def _target_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _seed_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    execution_version: str,
    lottery_type: str = "DAILY_539",
) -> None:
    manifest = {
        "run_id": run_id,
        "lottery_type": lottery_type,
        "execution_version": execution_version,
        "target_draw_ids": ["115000001"],
        "expected_cells": 1,
        "strategies": [
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "execution_version": execution_version,
            }
        ],
    }
    manifest_text = json.dumps(manifest, separators=(",", ":"))
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES(?,?,1)",
        (run_id, manifest_text),
    )
    cell_identity = f"cell:{run_id}"
    connection.execute(
        "INSERT INTO replay_backfill_cells("
        "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
        "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
        "payload_json,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
        (
            cell_identity,
            lottery_type,
            strategy_id,
            strategy_version,
            execution_version,
            f"dataset:{run_id}",
            "115000001",
            "2026-01-01",
            "COMPLETE",
            f"result:{run_id}",
            "{}",
        ),
    )
    connection.execute(
        "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
        (run_id, cell_identity),
    )
    connection.execute(
        "INSERT INTO replay_backfill_strategy_inventory "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, lottery_type, strategy_id, strategy_version, strategy_id, "ONLINE",
         "REBUILDABLE", "NATIVE_REPLAY", 1, 1, "UNKNOWN", "synthetic"),
    )


def test_records_only_single_version_cohorts_and_hashes_stored_manifest(
    tmp_path: Path,
) -> None:
    connection = _connection()
    evidence_directory = tmp_path / "lineage-evidence"
    try:
        _seed_run(
            connection,
            run_id="single-run",
            strategy_id="single",
            strategy_version="v1",
            execution_version="exec-1",
        )
        _seed_run(
            connection,
            run_id="multi-run-a",
            strategy_id="multi",
            strategy_version="v1",
            execution_version="exec-a",
        )
        _seed_run(
            connection,
            run_id="multi-run-b",
            strategy_id="multi",
            strategy_version="v1",
            execution_version="exec-b",
        )
        connection.commit()

        connection.execute("BEGIN IMMEDIATE")
        plan = plan_single_version_activations(connection, evidence_directory)
        assert len(plan.candidates) == 1
        assert plan.candidates[0].cohort_key == ("DAILY_539", "single", "v1")
        assert len(plan.multi_version_cohorts) == 1
        assert plan.multi_version_cohorts[0].execution_versions == ("exec-a", "exec-b")
        assert not plan.skipped
        connection.rollback()

        connection.execute("BEGIN IMMEDIATE")
        recorded = record_single_version_activations(
            connection, evidence_directory, decision_actor="test-owner"
        )
        connection.commit()

        assert len(recorded.candidates) == 1
        decision = connection.execute(
            "SELECT decision_type,execution_version,source_locator,source_sha256 "
            "FROM replay_backfill_execution_lineage WHERE lottery_type='DAILY_539' "
            "AND strategy_id='single' AND strategy_version='v1'"
        ).fetchone()
        assert decision is not None
        kind, execution_version, source_locator, source_sha256 = cast(tuple[str, ...], decision)
        source_path = Path(source_locator)
        assert kind == "ACTIVATE"
        assert execution_version == "exec-1"
        assert source_path.is_file()
        assert hashlib.sha256(source_path.read_bytes()).hexdigest() == source_sha256

        resolutions = {
            item.cohort_key: item for item in resolve_execution_lineage_groups(connection)
        }
        assert resolutions[("DAILY_539", "single", "v1")].effective_execution_version == "exec-1"
        assert resolutions[("DAILY_539", "multi", "v1")].lineage_status == "AMBIGUOUS"
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage "
            "WHERE strategy_id='multi' AND decision_type='ACTIVATE'"
        ).fetchone() == (0,)

        connection.execute("BEGIN IMMEDIATE")
        repeated = record_single_version_activations(
            connection, evidence_directory, decision_actor="test-owner"
        )
        connection.commit()
        assert not repeated.candidates
        assert len(repeated.multi_version_cohorts) == 1
    finally:
        connection.close()


def test_single_version_without_matching_manifest_is_not_activated(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection,
            run_id="run-with-manifest",
            strategy_id="strategy-a",
            strategy_version="v1",
            execution_version="exec-1",
        )
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json='{}' WHERE run_id='run-with-manifest'"
        )
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        plan = plan_single_version_activations(connection, tmp_path / "evidence")
        assert not plan.candidates
        assert len(plan.skipped) == 1
        assert plan.skipped[0].reason == "NO_MATCHING_RUN_MANIFEST"
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage"
        ).fetchone() == (0,)
    finally:
        connection.close()


def test_experiment_plan_does_not_read_manifests_with_reserved_outcomes(tmp_path: Path) -> None:
    connection = _connection()
    try:
        for name in ("safe", "reserved-target", "reserved-history"):
            _seed_run(
                connection,
                run_id=name,
                strategy_id=name,
                strategy_version="v1",
                execution_version="v1",
            )
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=json_set(manifest_json, "
            "'$.target_draw_ids',json('[\"115000103\"]')) WHERE run_id='reserved-target'"
        )
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=json_set(manifest_json, "
            "'$.source_targets',json('[{\"draw_number\":\"115000103\","
            "\"main_numbers\":[1,2,3,4,5]}]')) WHERE run_id='reserved-history'"
        )
        connection.commit()
        plan = plan_single_version_activations(
            connection, tmp_path / "evidence", selection_bounds={"DAILY_539": 115000102}
        )
        assert [candidate.cohort_key[1] for candidate in plan.candidates] == ["safe"]
        assert {item.cohort_key[1] for item in plan.skipped} == {
            "reserved-target", "reserved-history"
        }
    finally:
        connection.close()


def test_explicit_run_refuses_to_invent_a_multi_version_lineage(tmp_path: Path) -> None:
    connection = _connection()
    try:
        for run_id, execution in (("old", "old-exec"), ("new", "new-exec")):
            _seed_run(
                connection, run_id=run_id, strategy_id="multi", strategy_version="v1",
                execution_version=execution,
            )
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="requires an explicit supersession chain"):
            record_explicit_run_activations(
                connection, tmp_path / "evidence", run_id="new", lottery_type="DAILY_539",
                selection_end=115000102,
            )
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage"
        ).fetchone() == (0,)
        assert not (tmp_path / "evidence").exists()
        connection.rollback()
    finally:
        connection.close()


def test_explicit_run_rejects_unverified_matrix_and_reserved_targets(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection, run_id="run", strategy_id="strategy", strategy_version="v1",
            execution_version="exec",
        )
        connection.execute(
            "UPDATE replay_backfill_runs SET expected_cells=2 WHERE run_id='run'"
        )
        with pytest.raises(ValueError, match="expected cell count"):
            plan_explicit_run_activations(
                connection, tmp_path, run_id="run", lottery_type="DAILY_539",
                selection_end=115000102,
            )
        connection.execute(
            "UPDATE replay_backfill_runs SET expected_cells=1, "
            "manifest_json=json_set(manifest_json,'$.target_draw_ids',"
            "json('[\"115000103\"]')) WHERE run_id='run'"
        )
        with pytest.raises(ValueError, match="selection boundary"):
            plan_explicit_run_activations(
                connection, tmp_path, run_id="run", lottery_type="DAILY_539",
                selection_end=115000102,
            )
    finally:
        connection.close()


def test_explicit_run_activates_its_only_observed_version(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection, run_id="run", strategy_id="strategy", strategy_version="v1",
            execution_version="exec",
        )
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        recorded = record_explicit_run_activations(
            connection, tmp_path / "evidence", run_id="run", lottery_type="DAILY_539",
            selection_end=115000102,
        )
        connection.commit()
        assert len(recorded) == 1
        assert resolve_execution_lineage_groups(connection)[0].effective_execution_version == "exec"
    finally:
        connection.close()


def test_msa_merge_clone_option_defaults_to_read_only_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    connection = _connection()
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    target.parent.mkdir(parents=True)
    _seed_run(
        connection,
        run_id="preview-run",
        strategy_id="preview-strategy",
        strategy_version="v1",
        execution_version="exec-1",
    )
    connection.commit()
    destination = sqlite3.connect(target)
    try:
        connection.backup(destination)
    finally:
        destination.close()
        connection.close()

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

    def scratch_target(_path: Path, _root: Path) -> bool:
        return True

    def selection_end(_lottery: str, _mode: DrawReadMode) -> int:
        return 115000102

    monkeypatch.setattr(merge_module, "check_main_freshness", freshness_pass)
    monkeypatch.setattr(merge_module, "draw_upper_bound", selection_end)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(
        merge_module,
        "is_project_scratch_database_boundary",
        scratch_target,
    )
    monkeypatch.setattr(
        merge_module,
        "_registered_backfill_database",
        lambda: tmp_path / "formal.sqlite3",
    )

    result = merge_module.main(
        ["--activate-single-version-cohorts", "--clone-target", str(target)]
    )

    assert result == 0
    assert "Preview only; no database or evidence files were written." in capsys.readouterr().out
    assert not (target.parent / "lineage-evidence").exists()
    readback = sqlite3.connect(target)
    try:
        assert readback.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage"
        ).fetchone() == (0,)
    finally:
        readback.close()

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    def no_space_reservation(_workload_bytes: int) -> int:
        return 0

    monkeypatch.setattr(merge_module, "clone_space_requirement", no_space_reservation)
    before_hash = _target_sha256(target)
    assert merge_module.main(
        [
            "--activate-single-version-cohorts",
            "--execute",
            "--clone-target",
            str(target),
        ]
    ) == 0
    after_single_hash = _target_sha256(target)
    single_record = json.loads(
        (target.parent / "clone-merge-changelog.jsonl").read_text().splitlines()[-1]
    )
    assert single_record["operation"] == "activate_single_version_cohorts"
    assert single_record["before_sha256"] == before_hash
    assert single_record["after_sha256"] == after_single_hash

    connection = sqlite3.connect(target)
    try:
        _seed_run(
            connection,
            run_id="explicit-run",
            strategy_id="explicit-strategy",
            strategy_version="v1",
            execution_version="exec-explicit",
        )
        connection.commit()
    finally:
        connection.close()
    before_explicit_hash = _target_sha256(target)
    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    assert merge_module.main(
        [
            "--activate-run",
            "explicit-run",
            "--lottery-type",
            "DAILY_539",
            "--execute",
            "--clone-target",
            str(target),
        ]
    ) == 0
    after_explicit_hash = _target_sha256(target)
    records = [
        json.loads(line)
        for line in (target.parent / "clone-merge-changelog.jsonl").read_text().splitlines()
    ]
    assert records[-1]["operation"] == "activate_explicit_run"
    assert records[-1]["before_sha256"] == before_explicit_hash
    assert records[-1]["after_sha256"] == after_explicit_hash
