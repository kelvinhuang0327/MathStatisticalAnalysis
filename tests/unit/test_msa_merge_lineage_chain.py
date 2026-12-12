from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO, cast

import pytest
import tools.msa_merge as merge_module
from tools.msa_merge_lineage_chain import (
    plan_latest_complete_chains,
    record_latest_complete_chains,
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

COHORT = ("DAILY_539", "multi", "v1")


def _at(month: int) -> str:
    return f"2026-{month:02d}-01T00:00:00Z"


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


def _freshness_pass(
    _name: str,
    _argv: Sequence[str] | None = None,
    *,
    repo_path: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    del _name, _argv, repo_path, stdout, stderr
    return 0


def _scratch_target(_path: Path, _root: Path) -> bool:
    return True


def _seed_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    created_at: str,
    execution_version: str,
    statuses: Sequence[str] = ("COMPLETE",),
    strategy_id: str = "multi",
) -> None:
    manifest = {
        "run_id": run_id,
        "lottery_type": "DAILY_539",
        "strategies": [
            {
                "strategy_id": strategy_id,
                "strategy_version": "v1",
                "execution_version": execution_version,
            }
        ],
    }
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
        "VALUES(?,?,?,?)",
        (run_id, json.dumps(manifest, separators=(",", ":")), len(statuses), created_at),
    )
    for index, status in enumerate(statuses):
        cell_identity = f"cell:{run_id}:{index}"
        connection.execute(
            "INSERT INTO replay_backfill_cells("
            "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
            "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
            "payload_json,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
            (
                cell_identity,
                "DAILY_539",
                strategy_id,
                "v1",
                execution_version,
                f"dataset:{run_id}",
                f"draw-{index}",
                "2026-01-01",
                status,
                f"result:{run_id}:{index}",
                "{}",
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
            (run_id, cell_identity),
        )


def test_latest_complete_execution_becomes_effective_and_others_are_superseded(
    tmp_path: Path,
) -> None:
    connection = _connection()
    evidence_directory = tmp_path / "chain-evidence"
    try:
        _seed_run(
            connection,
            run_id="run-a",
            created_at=_at(1),
            execution_version="exec-a",
        )
        _seed_run(
            connection,
            run_id="run-c",
            created_at=_at(3),
            execution_version="exec-c",
        )
        _seed_run(
            connection,
            run_id="run-b",
            created_at=_at(2),
            execution_version="exec-b",
        )
        _seed_run(
            connection,
            run_id="run-single",
            created_at=_at(1),
            execution_version="exec-1",
            strategy_id="single",
        )
        connection.commit()

        plan = plan_latest_complete_chains(connection, evidence_directory)
        assert [item.cohort_key for item in plan.candidates] == [COHORT]
        candidate = plan.candidates[0]
        assert [link.execution_version for link in candidate.links] == [
            "exec-a",
            "exec-b",
            "exec-c",
        ]
        assert candidate.effective_execution_version == "exec-c"
        assert not plan.skipped
        assert not evidence_directory.exists()

        connection.execute("BEGIN IMMEDIATE")
        recorded = record_latest_complete_chains(
            connection, evidence_directory, decision_actor="test-owner"
        )
        connection.commit()
        assert len(recorded.candidates) == 1

        rows = connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version,"
            "source_locator,source_sha256 FROM replay_backfill_execution_lineage "
            "WHERE strategy_id='multi' ORDER BY execution_version"
        ).fetchall()
        assert [(row[0], row[1], row[2]) for row in rows] == [
            ("ACTIVATE", "exec-a", None),
            ("SUPERSEDE", "exec-a", "exec-b"),
            ("SUPERSEDE", "exec-b", "exec-c"),
        ]
        for row in rows:
            source_path = Path(cast(str, row[3]))
            assert source_path.is_file()
            assert hashlib.sha256(source_path.read_bytes()).hexdigest() == row[4]

        resolutions = {
            item.cohort_key: item for item in resolve_execution_lineage_groups(connection)
        }
        assert resolutions[COHORT].lineage_status == "RESOLVED"
        assert resolutions[COHORT].effective_execution_version == "exec-c"
        assert resolutions[("DAILY_539", "single", "v1")].lineage_status != "RESOLVED"

        connection.execute("BEGIN IMMEDIATE")
        repeated = record_latest_complete_chains(
            connection, evidence_directory, decision_actor="test-owner"
        )
        connection.commit()
        assert not repeated.candidates
        assert [item.reason for item in repeated.skipped] == ["EXISTING_LINEAGE_DECISION"]
    finally:
        connection.close()


def test_newer_incomplete_execution_does_not_replace_older_complete_one(
    tmp_path: Path,
) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection,
            run_id="run-old",
            created_at=_at(1),
            execution_version="exec-old",
        )
        _seed_run(
            connection,
            run_id="run-new",
            created_at=_at(2),
            execution_version="exec-new",
            statuses=("COMPLETE", "FAILED"),
        )
        connection.commit()
        plan = plan_latest_complete_chains(connection, tmp_path / "evidence")
        assert len(plan.candidates) == 1
        links = plan.candidates[0].links
        assert [link.execution_version for link in links] == ["exec-new", "exec-old"]
        assert [link.complete for link in links] == [False, True]
        assert plan.candidates[0].effective_execution_version == "exec-old"
    finally:
        connection.close()


def test_cohort_without_any_complete_execution_is_skipped(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection,
            run_id="run-a",
            created_at=_at(1),
            execution_version="exec-a",
            statuses=("PARTIAL",),
        )
        _seed_run(
            connection,
            run_id="run-b",
            created_at=_at(2),
            execution_version="exec-b",
            statuses=("FAILED",),
        )
        connection.commit()
        plan = plan_latest_complete_chains(connection, tmp_path / "evidence")
        assert not plan.candidates
        assert [item.reason for item in plan.skipped] == ["NO_COMPLETE_EXECUTION"]
    finally:
        connection.close()


def test_version_without_matching_manifest_skips_the_cohort(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection,
            run_id="run-a",
            created_at=_at(1),
            execution_version="exec-a",
        )
        _seed_run(
            connection,
            run_id="run-b",
            created_at=_at(2),
            execution_version="exec-b",
        )
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json='{}' WHERE run_id='run-a'"
        )
        connection.commit()
        plan = plan_latest_complete_chains(connection, tmp_path / "evidence")
        assert not plan.candidates
        assert [item.reason for item in plan.skipped] == ["NO_MATCHING_RUN_MANIFEST"]
    finally:
        connection.close()


def test_record_requires_an_open_transaction(tmp_path: Path) -> None:
    connection = _connection()
    try:
        with pytest.raises(ValueError, match="active write transaction"):
            record_latest_complete_chains(connection, tmp_path / "evidence")
    finally:
        connection.close()


def test_msa_merge_chain_mode_defaults_to_read_only_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    connection = _connection()
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    target.parent.mkdir(parents=True)
    _seed_run(connection, run_id="run-a", created_at=_at(1), execution_version="exec-a")
    _seed_run(connection, run_id="run-b", created_at=_at(2), execution_version="exec-b")
    connection.commit()
    destination = sqlite3.connect(target)
    try:
        connection.backup(destination)
    finally:
        destination.close()
        connection.close()

    monkeypatch.setattr(merge_module, "check_main_freshness", _freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", _scratch_target)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )

    result = merge_module.main(["--chain-multi-version-cohorts", "--clone-target", str(target)])

    assert result == 0
    output = capsys.readouterr().out
    assert "SUPERSEDE DAILY_539|multi|v1|exec-a->exec-b" in output
    assert "EFFECTIVE DAILY_539|multi|v1|exec-b" in output
    assert "Preview only; no database or evidence files were written." in output
    assert not (target.parent / "lineage-chain-evidence").exists()
    readback = sqlite3.connect(target)
    try:
        assert readback.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage"
        ).fetchone() == (0,)
    finally:
        readback.close()


def test_install_lineage_schema_then_chain_mode_preview_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    target.parent.mkdir(parents=True)
    connection = sqlite3.connect(target)
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    connection.close()

    monkeypatch.setattr(merge_module, "check_main_freshness", _freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", _scratch_target)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    def approve_input(_prompt: object = "") -> str:
        return "y"

    monkeypatch.setattr("builtins.input", approve_input)

    installed = merge_module.main(["--install-lineage-schema", "--clone-target", str(target)])
    assert installed == 0
    assert "Lineage schema installed" in capsys.readouterr().out

    preview = merge_module.main(
        ["--chain-multi-version-cohorts", "--clone-target", str(target)]
    )

    assert preview == 0
    output = capsys.readouterr().out
    assert "Multi-version lineage chains: 0" in output
    assert "Preview only; no database or evidence files were written." in output


def test_msa_merge_chain_mode_refuses_execute_without_a_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    connection = _connection()
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    target.parent.mkdir(parents=True)
    _seed_run(connection, run_id="run-a", created_at=_at(1), execution_version="exec-a")
    _seed_run(connection, run_id="run-b", created_at=_at(2), execution_version="exec-b")
    connection.commit()
    destination = sqlite3.connect(target)
    try:
        connection.backup(destination)
    finally:
        destination.close()
        connection.close()

    monkeypatch.setattr(merge_module, "check_main_freshness", _freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", _scratch_target)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    result = merge_module.main(
        ["--chain-multi-version-cohorts", "--execute", "--clone-target", str(target)]
    )

    assert result == 1
    assert "interactive terminal confirmation is required" in capsys.readouterr().err
    readback = sqlite3.connect(target)
    try:
        assert readback.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage"
        ).fetchone() == (0,)
    finally:
        readback.close()
