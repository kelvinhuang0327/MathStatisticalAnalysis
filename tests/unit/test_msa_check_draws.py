from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import sys
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[2] / "tools" / "msa_check_draws.py"


def _create_database(path: Path, rows: list[tuple[str, str, str, str, str]]) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE draws ("
            "lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
            "main_numbers_json TEXT, special_numbers_json TEXT)"
        )
        connection.executemany("INSERT INTO draws VALUES (?, ?, ?, ?, ?)", rows)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_check_draws_reports_counts_comparison_and_latest_without_writing(
    tmp_path: Path,
) -> None:
    project_database = tmp_path / "project.sqlite3"
    scheduler_database = tmp_path / "scheduler.sqlite3"
    _create_database(
        project_database,
        [
            ("BIG_LOTTO", "115000102", "2026-12-01", "[2,1]", "[3]"),
            ("DAILY_539", "115000050", "2026-12-01", "[5,4,3,2,1]", "[]"),
        ],
    )
    _create_database(
        scheduler_database,
        [
            ("BIG_LOTTO", "115000102", "2026-12-01", "[1,2]", "[3]"),
            ("BIG_LOTTO", "115000103", "2026-12-03", "[6,7]", "[8]"),
            ("DAILY_539", "115000050", "2026-12-01", "[5,4,3,2,1]", "[]"),
        ],
    )
    project_hash = _sha256(project_database)
    scheduler_hash = _sha256(scheduler_database)

    result = subprocess.run(
        [
            sys.executable,
            str(CHECKER),
            "BIG_LOTTO",
            "115000102",
            "115000103",
            "--project-db",
            str(project_database),
            "--scheduler-db",
            str(scheduler_database),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "project_draw_count=1 expected_periods=2" in result.stdout
    assert "PERIOD 115000102 status=MATCH" in result.stdout
    assert "PERIOD 115000103 status=TARGET_MISSING" in result.stdout
    assert "game=DAILY_539 count=1 latest_period=115000050 latest_date=2026-12-01" in result.stdout
    assert _sha256(project_database) == project_hash
    assert _sha256(scheduler_database) == scheduler_hash
