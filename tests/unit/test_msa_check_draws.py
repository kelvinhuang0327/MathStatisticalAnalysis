from __future__ import annotations

import hashlib
import json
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


def _run_checker(
    project_database: Path,
    scheduler_database: Path,
    *arguments: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(CHECKER),
            *arguments,
            "--project-db",
            str(project_database),
            "--scheduler-db",
            str(scheduler_database),
        ],
        check=False,
        capture_output=True,
        text=True,
    )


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

    result = _run_checker(
        project_database,
        scheduler_database,
        "BIG_LOTTO",
        "115000102",
        "115000103",
    )

    assert result.returncode == 1, result.stderr
    assert "project_draw_count=1 expected_periods=2" in result.stdout
    assert "PERIOD 115000102 status=MATCH" in result.stdout
    assert "PERIOD 115000103 status=TARGET_MISSING" in result.stdout
    assert "game=DAILY_539 count=1 latest_period=115000050 latest_date=2026-12-01" in result.stdout
    assert _sha256(project_database) == project_hash
    assert _sha256(scheduler_database) == scheduler_hash


def test_default_check_reports_three_lotteries_and_bidirectional_differences(
    tmp_path: Path,
) -> None:
    project_database = tmp_path / "project.sqlite3"
    scheduler_database = tmp_path / "scheduler.sqlite3"
    _create_database(
        project_database,
        [
            ("BIG_LOTTO", "115000102", "2026-12-01", "[1,2]", "[3]"),
            ("BIG_LOTTO", "115000104", "2026-12-08", "[4,5]", "[6]"),
            ("BIG_LOTTO", "115000105", "2026-12-06", "[5,6]", "[7]"),
            ("DAILY_539", "115000050", "2026-12-02", "[1,2,3,4,5]", "[]"),
            ("POWER_LOTTO", "115000020", "2026-12-05", "[1,2]", "[3]"),
        ],
    )
    _create_database(
        scheduler_database,
        [
            ("BIG_LOTTO", "115000102", "2026-12-01", "[2,1]", "[3]"),
            ("BIG_LOTTO", "115000103", "2026-12-03", "[3,4]", "[5]"),
            ("BIG_LOTTO", "115000105", "2026-12-07", "[6,7]", "[8]"),
            ("DAILY_539", "115000050", "2026-12-02", "[5,4,3,2,1]", "[]"),
        ],
    )
    project_hash = _sha256(project_database)
    scheduler_hash = _sha256(scheduler_database)

    result = _run_checker(project_database, scheduler_database)

    assert result.returncode == 1, result.stderr
    summary = json.loads(result.stdout)
    assert summary["status"] == "DIFFERENCES_FOUND"
    assert summary["difference_count"] == 4
    games = {entry["game"]: entry for entry in summary["games"]}
    assert set(games) == {"BIG_LOTTO", "DAILY_539", "POWER_LOTTO"}
    assert games["BIG_LOTTO"] == {
        "difference_count": 3,
        "game": "BIG_LOTTO",
        "mismatched_periods": ["115000105"],
        "project_max_draw_date": "2026-12-08",
        "project_max_period": "115000105",
        "project_only_periods": ["115000104"],
        "project_periods": 3,
        "scheduler_max_draw_date": "2026-12-07",
        "scheduler_max_period": "115000105",
        "scheduler_only_periods": ["115000103"],
        "scheduler_periods": 3,
        "status": "DIFFERENCES_FOUND",
    }
    assert games["DAILY_539"]["status"] == "MATCH"
    assert games["POWER_LOTTO"]["project_only_periods"] == ["115000020"]
    assert games["POWER_LOTTO"]["scheduler_periods"] == 0
    assert _sha256(project_database) == project_hash
    assert _sha256(scheduler_database) == scheduler_hash


def test_default_check_returns_zero_when_all_lotteries_match(tmp_path: Path) -> None:
    project_database = tmp_path / "project.sqlite3"
    scheduler_database = tmp_path / "scheduler.sqlite3"
    matching_rows = [
        ("BIG_LOTTO", "115000102", "2026-12-01", "[1,2]", "[3]"),
        ("DAILY_539", "115000050", "2026-12-02", "[1,2,3,4,5]", "[]"),
        ("POWER_LOTTO", "115000020", "2026-12-05", "[1,2]", "[3]"),
    ]
    _create_database(project_database, matching_rows)
    _create_database(scheduler_database, matching_rows)

    result = _run_checker(project_database, scheduler_database)

    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["status"] == "MATCH"
    assert summary["difference_count"] == 0
    assert len(summary["games"]) == 3
