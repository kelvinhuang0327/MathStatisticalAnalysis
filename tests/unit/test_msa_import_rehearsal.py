from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from tools import msa_import_rehearsal as rehearsal


def test_validate_rehearsal_paths_accepts_isolated_sandbox(tmp_path: Path) -> None:
    forbidden = tmp_path / "main-repo"
    forbidden.mkdir()
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    mini = sandbox / "happy-path"
    db = mini / "data" / "databases" / "replay-backfill.sqlite3"
    rehearsal.validate_rehearsal_paths(
        mini_root=mini,
        db_path=db,
        sandbox_root=sandbox,
        forbidden_roots=(forbidden,),
    )


def test_validate_rehearsal_paths_rejects_root_is_main(tmp_path: Path) -> None:
    forbidden = tmp_path / "main-repo"
    forbidden.mkdir()
    db = forbidden / "data" / "databases" / "replay-backfill.sqlite3"
    with pytest.raises(rehearsal.RehearsalSafetyError, match="forbidden root"):
        rehearsal.validate_rehearsal_paths(
            mini_root=forbidden,
            db_path=db,
            sandbox_root=forbidden,
            forbidden_roots=(forbidden,),
        )


def test_validate_rehearsal_paths_rejects_sandbox_inside_main_scratch(tmp_path: Path) -> None:
    forbidden = tmp_path / "main-repo"
    sandbox = forbidden / ".task-data" / "_scratch" / "irh1"
    mini = sandbox / "mini"
    db = mini / "data" / "databases" / "replay-backfill.sqlite3"
    with pytest.raises(rehearsal.RehearsalSafetyError, match="forbidden root"):
        rehearsal.validate_rehearsal_paths(
            mini_root=mini,
            db_path=db,
            sandbox_root=sandbox,
            forbidden_roots=(forbidden,),
        )


def test_validate_rehearsal_paths_rejects_db_symlink_to_main(tmp_path: Path) -> None:
    forbidden = tmp_path / "main-repo"
    real_db_dir = forbidden / "data" / "databases"
    real_db_dir.mkdir(parents=True)
    real_db = real_db_dir / "replay-backfill.sqlite3"
    real_db.write_bytes(b"real")

    sandbox = tmp_path / "sandbox"
    mini = sandbox / "mini"
    db_dir = mini / "data" / "databases"
    db_dir.mkdir(parents=True)
    db_link = db_dir / "replay-backfill.sqlite3"
    db_link.symlink_to(real_db)

    with pytest.raises(rehearsal.RehearsalSafetyError, match="symlink"):
        rehearsal.validate_rehearsal_paths(
            mini_root=mini,
            db_path=db_link,
            sandbox_root=sandbox,
            forbidden_roots=(forbidden,),
        )


def test_validate_rehearsal_paths_rejects_db_parent_symlink_to_main(tmp_path: Path) -> None:
    forbidden = tmp_path / "main-repo"
    real_db_dir = forbidden / "data" / "databases"
    real_db_dir.mkdir(parents=True)

    sandbox = tmp_path / "sandbox"
    mini = sandbox / "mini"
    (mini / "data").mkdir(parents=True)
    (mini / "data" / "databases").symlink_to(real_db_dir)
    db = mini / "data" / "databases" / "replay-backfill.sqlite3"

    with pytest.raises(rehearsal.RehearsalSafetyError, match="symlink"):
        rehearsal.validate_rehearsal_paths(
            mini_root=mini,
            db_path=db,
            sandbox_root=sandbox,
            forbidden_roots=(forbidden,),
        )


def test_dump_normalized_tables_ignores_only_timestamps(tmp_path: Path) -> None:
    db_a = tmp_path / "a.sqlite3"
    db_b = tmp_path / "b.sqlite3"
    for path, recorded_at, payload in (
        (db_a, "2026-01-01T00:00:01Z", "same"),
        (db_b, "2026-01-02T00:00:02Z", "same"),
    ):
        with sqlite3.connect(path) as conn:
            conn.execute("CREATE TABLE t (id TEXT, payload TEXT, recorded_at TEXT)")
            conn.execute("INSERT INTO t VALUES ('1', ?, ?)", (payload, recorded_at))
    assert rehearsal.dump_normalized_tables(db_a) == rehearsal.dump_normalized_tables(db_b)

    db_c = tmp_path / "c.sqlite3"
    with sqlite3.connect(db_c) as conn:
        conn.execute("CREATE TABLE t (id TEXT, payload TEXT, recorded_at TEXT)")
        conn.execute("INSERT INTO t VALUES ('1', 'different', '2026-01-01T00:00:01Z')")
    assert rehearsal.dump_normalized_tables(db_a) != rehearsal.dump_normalized_tables(db_c)


def test_format_report_ends_with_pass_or_fail(tmp_path: Path) -> None:
    ok_report = rehearsal.format_report(
        commit="a" * 40,
        sandbox_root=tmp_path,
        results=[rehearsal.ScenarioResult("happy-path", "PASS", 1.25, 64 * 1024**2, "ok")],
    )
    assert ok_report.splitlines()[-1] == "PASS"
    assert "happy-path | PASS | 1.25 | 64.0 | 0.0 | real | ok" in ok_report

    fail_report = rehearsal.format_report(
        commit="a" * 40,
        sandbox_root=tmp_path,
        results=[rehearsal.ScenarioResult("happy-path", "FAIL", 0.5, 0, "boom")],
    )
    assert fail_report.splitlines()[-1] == "FAIL"
    assert "happy-path | FAIL | 0.50 | 0.0 | 0.0 | real | boom" in fail_report


def test_test_space_environment_only_overrides_paths_inside_mini_project(
    tmp_path: Path,
) -> None:
    sandbox = tmp_path / "sandbox"
    mini = sandbox / "mini"
    mini.mkdir(parents=True)
    external = tmp_path / "external"
    external.mkdir()
    env = rehearsal.test_space_environment(mini, 8 * 1024**3)
    script = (
        "import json, shutil, sys; "
        "print(json.dumps({'mini': shutil.disk_usage(sys.argv[1]).free, "
        "'external': shutil.disk_usage(sys.argv[2]).free}))"
    )
    original_external_free = shutil.disk_usage(external).free
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, str(mini), str(external)],
        cwd=mini,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    measured = json.loads(json.dumps(json.loads(result.stdout)))
    assert measured["mini"] == 8 * 1024**3
    assert measured["external"] == original_external_free


def test_test_space_environment_rejects_nonpositive_values(tmp_path: Path) -> None:
    mini = tmp_path / "mini"
    mini.mkdir()
    with pytest.raises(ValueError, match="must be positive"):
        rehearsal.test_space_environment(mini, 0)
