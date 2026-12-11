from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO, cast

import pytest
import tools.msa_merge as merge_module
from tools.msa_merge_lineage_decisions import (
    plan_single_version_activations,
    record_single_version_activations,
)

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
            run_id,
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

    monkeypatch.setattr(merge_module, "check_main_freshness", freshness_pass)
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
