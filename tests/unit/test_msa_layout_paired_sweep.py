from __future__ import annotations

import json
import random
import sqlite3
from fractions import Fraction
from pathlib import Path

import pytest
from tools import msa_layout_paired_sweep as sweep

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    exact_win_probability,
    random_win_probability,
)
from lottolab.application.layout_paired_backtest import PairedPeriod

_TABLES = """
CREATE TABLE replay_backfill_runs (run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL);
CREATE TABLE replay_backfill_targets (
    run_id TEXT, target_draw_id TEXT, actual_main_numbers_json TEXT,
    actual_special_numbers_json TEXT
);
CREATE TABLE replay_backfill_cells (
    cell_identity TEXT PRIMARY KEY, lottery_type TEXT, strategy_id TEXT,
    strategy_version TEXT, target_draw_id TEXT, target_draw_date TEXT, execution_status TEXT
);
CREATE TABLE replay_backfill_run_cells (run_id TEXT, cell_identity TEXT);
CREATE TABLE replay_backfill_tickets (
    cell_identity TEXT, ticket_position INTEGER, main_numbers_json TEXT
);
"""


def _draw(rng: random.Random) -> tuple[list[int], int]:
    numbers = rng.sample(range(1, 50), 7)
    return sorted(numbers[:6]), numbers[6]


def _database(
    path: Path,
    *,
    strategies: dict[str, int],
    periods: int,
    runs: dict[str, int] | None = None,
    seed: int = 7,
) -> Path:
    rng = random.Random(seed)
    connection = sqlite3.connect(path)
    connection.executescript(_TABLES)
    runs = runs or {"run-a": periods}
    for index, run in enumerate(runs):
        connection.execute(
            "INSERT INTO replay_backfill_runs VALUES (?, ?)", (run, f"2026-01-0{index + 1}")
        )
    draws = [_draw(rng) for _ in range(periods)]
    for run, run_periods in runs.items():
        for number in range(run_periods):
            main, special = draws[number]
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES (?, ?, ?, ?)",
                (run, str(number), json.dumps(main), json.dumps([special])),
            )
    for strategy, ticket_count in strategies.items():
        for run, run_periods in runs.items():
            for number in range(run_periods):
                cell = f"{run}-{strategy}-{number}"
                connection.execute(
                    "INSERT INTO replay_backfill_cells VALUES (?, 'BIG_LOTTO', ?, 'v1', ?, ?, "
                    "'COMPLETE')",
                    (cell, strategy, str(number), f"2025-{number:05d}"),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_run_cells VALUES (?, ?)", (run, cell)
                )
                for position in range(ticket_count):
                    connection.execute(
                        "INSERT INTO replay_backfill_tickets VALUES (?, ?, ?)",
                        (cell, position, json.dumps(sorted(rng.sample(range(1, 50), 6)))),
                    )
    connection.commit()
    connection.close()
    return path


def test_exact_any_prize_matches_the_catalog() -> None:
    tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10), (11, 12, 13, 14, 15, 16))
    assert sweep.exact_any_prize(tickets) == exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)


def test_row_checks_on_synthetic_history(tmp_path: Path) -> None:
    database = _database(tmp_path / "db.sqlite", strategies={"s3": 3}, periods=40)
    with sweep.open_read_only(database) as connection:
        rows, skipped = sweep.sweep(connection)
    assert skipped == []
    (row,) = rows
    assert (row.strategy_id, row.ticket_count, row.periods, row.skipped_short) == ("s3", 3, 40, 0)
    assert row.structural_ok
    assert row.random_probability == random_win_probability(OFFICIAL_ANY_PRIZE, 3)
    assert row.original_won - row.only_original_won == row.structural_won - row.only_structural_won


def test_out_of_range_ticket_counts_are_skipped(tmp_path: Path) -> None:
    database = _database(tmp_path / "db.sqlite", strategies={"big": 11, "one": 1}, periods=5)
    with sweep.open_read_only(database) as connection:
        rows, skipped = sweep.sweep(connection)
    assert [row.strategy_id for row in rows] == ["one"]
    assert [(run.strategy_id, reason) for run, reason in skipped] == [
        ("big", "11 注,超出 1 到 10 注")
    ]


def test_run_with_most_cells_is_used(tmp_path: Path) -> None:
    database = _database(
        tmp_path / "db.sqlite",
        strategies={"s2": 2},
        periods=12,
        runs={"short": 4, "long": 12},
    )
    with sweep.open_read_only(database) as connection:
        (run,) = sweep.strategy_runs(connection)
    assert (run.run_id, run.cells) == ("long", 12)


def _row(**changes: object) -> sweep.SweepRow:
    values: dict[str, object] = {
        "strategy_id": "s",
        "strategy_version": "v1",
        "run_id": "r",
        "ticket_count": 2,
        "periods": 400,
        "skipped_short": 0,
        "original_won": 40,
        "structural_won": 44,
        "only_original_won": 2,
        "only_structural_won": 6,
        "original_expected": Fraction(1, 10),
        "structural_expected": Fraction(11, 100),
        "random_probability": Fraction(6, 100),
    }
    values.update(changes)
    return sweep.SweepRow(**values)  # pyright: ignore[reportArgumentType]


def test_checks_flag_lower_structure_and_inconsistent_rates() -> None:
    assert _row().passed
    assert not _row(structural_expected=Fraction(9, 100)).structural_ok
    inconsistent = _row(structural_won=100)
    assert inconsistent.consistency_z > 3
    assert not inconsistent.passed


def test_table_and_json_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    database = _database(tmp_path / "db.sqlite", strategies={"s2": 2}, periods=10)
    code = sweep.main(["--database", str(database), "--table"])
    out = capsys.readouterr().out
    assert code in (0, 1)
    assert out.startswith("大樂透結構版成對驗收(含普獎):策略 1")
    sweep.main(["--database", str(database)])
    payload = json.loads(capsys.readouterr().out)
    assert payload["definition"] == OFFICIAL_ANY_PRIZE
    assert payload["rows"][0]["strategy_id"] == "s2"


def test_short_periods_are_counted(tmp_path: Path) -> None:
    run = sweep.StrategyRun("s", "v1", "r", 3)
    periods = [
        PairedPeriod("1", ((1, 2, 3, 4, 5, 6),), (1, 2, 3, 7, 8, 9), 10),
    ]
    row = sweep.sweep_row(run, periods, skipped=2)
    assert (row.periods, row.skipped_short, row.original_won) == (1, 2, 1)


def test_dominated_needs_never_lower_and_once_higher() -> None:
    assert _row(periods_structural_higher=3).dominated
    assert not _row(periods_structural_higher=3, periods_structural_lower=1).dominated
    assert not _row().dominated


def test_period_by_period_comparison(tmp_path: Path) -> None:
    run = sweep.StrategyRun("s", "v1", "r", 2)
    overlapping = ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 7))
    periods = [PairedPeriod("1", overlapping, (10, 11, 12, 13, 14, 15), 16)]
    row = sweep.sweep_row(run, periods, skipped=0)
    assert row.structural_expected > row.original_expected
    assert (row.periods_structural_lower, row.periods_structural_higher) == (0, 1)
    assert row.dominated
    single = sweep.sweep_row(run, [PairedPeriod("1", overlapping[:1], (1, 2, 3, 7, 8, 9), 10)], 0)
    assert (single.periods_structural_lower, single.periods_structural_higher) == (0, 0)
    assert not single.dominated


def test_dominated_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    database = _database(tmp_path / "db.sqlite", strategies={"s3": 3, "one": 1}, periods=20)
    assert sweep.main(["--database", str(database), "--dominated"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["strategies"] == 2
    names = [row["strategy_id"] for row in payload["dominated"]]
    assert "one" not in names
    assert all(row["periods_structural_lower"] == 0 for row in payload["dominated"])
    assert sweep.main(["--database", str(database), "--dominated", "--table"]) == 0
    assert capsys.readouterr().out.startswith("被自己結構版完全勝過的大樂透原版策略(含普獎):")


def test_missing_database_is_an_input_error(tmp_path: Path) -> None:
    assert sweep.main(["--database", str(tmp_path / "missing.db")]) == 2
