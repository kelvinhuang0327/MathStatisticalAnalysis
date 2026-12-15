"""Synthetic-only checks for paired success rates and historical-era scoring."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from tools.msa_m2_paired_scores import analyze, load_spec


def _make_db(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE replay_backfill_runs(run_id TEXT PRIMARY KEY);
            CREATE TABLE replay_backfill_cells(
                cell_identity TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT,
                execution_version TEXT, dataset_identity TEXT, target_draw_id TEXT,
                target_draw_date TEXT, execution_status TEXT, payload_json TEXT
            );
            CREATE TABLE replay_backfill_run_cells(run_id TEXT, cell_identity TEXT);
            CREATE TABLE replay_backfill_targets(
                run_id TEXT, lottery_type TEXT, target_draw_id TEXT, target_draw_date TEXT,
                actual_main_numbers_json TEXT, actual_special_numbers_json TEXT
            );
            CREATE TABLE replay_backfill_tickets(
                cell_identity TEXT, ticket_position INTEGER, main_numbers_json TEXT,
                special_numbers_json TEXT
            );
            """
        )
        connection.executemany(
            "INSERT INTO replay_backfill_runs VALUES (?)", [("run-left",), ("run-right",)]
        )


def _spec(tmp_path: Path, *, periods: list[dict[str, str]] | None = None) -> Path:
    path = tmp_path / "spec.json"
    value = {
        "lottery_type": "BIG_LOTTO",
        "execution_version": "engine-v1",
        "dataset_identity": "synthetic-dataset-v1",
        "cost_currency": "TWD",
        "ticket_cost_minor_units": 10000,
        "selection_end_draw_id": "103000081",
        "selection_end_date": "2020-01-02",
        "expected_periods": periods
        or [
            {"target_draw_id": "103000080", "target_draw_date": "2020-01-01"},
            {"target_draw_id": "103000081", "target_draw_date": "2020-01-02"},
        ],
        "pairs": [
            {
                "pair_id": "candidate-vs-control",
                "expected_ticket_count": 2,
                "left": {"strategy_id": "candidate", "strategy_version": "1", "run_id": "run-left"},
                "right": {"strategy_id": "control", "strategy_version": "1", "run_id": "run-right"},
            }
        ],
    }
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _insert_cell(
    connection: sqlite3.Connection,
    *,
    side: str,
    strategy: str,
    draw_id: str,
    draw_date: str,
    status: str = "COMPLETE",
    tickets: list[list[int]] | None = None,
) -> None:
    run_id = f"run-{side}"
    cell_id = f"cell-{side}-{draw_id}"
    payload: dict[str, Any] = {
        "cell_identity": cell_id,
        "strategy_id": strategy,
        "strategy_version": "1",
        "execution_version": "engine-v1",
        "dataset_identity": "synthetic-dataset-v1",
        "target_draw_id": draw_id,
        "target_draw_date": draw_date,
        "cutoff_draw_id": "103000078",
        "cutoff_draw_date": "2019-12-30",
        "history_fingerprint": "synthetic-history-sha256",
        "history_count": 100,
        "expected_native_ticket_count": 2,
        "winning_numbers": {"main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 7},
    }
    connection.execute(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            cell_id,
            "BIG_LOTTO",
            strategy,
            "1",
            "engine-v1",
            "synthetic-dataset-v1",
            draw_id,
            draw_date,
            status,
            json.dumps(payload),
        ),
    )
    connection.execute("INSERT INTO replay_backfill_run_cells VALUES(?,?)", (run_id, cell_id))
    connection.execute(
        "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?)",
        (run_id, "BIG_LOTTO", draw_id, draw_date, json.dumps([1, 2, 3, 4, 5, 6]), json.dumps([7])),
    )
    if status == "COMPLETE":
        selected = tickets or (
            [[1, 2, 7, 8, 9, 10], [20, 21, 22, 23, 24, 25]]
            if side == "left"
            else [[20, 21, 22, 23, 24, 25], [30, 31, 32, 33, 34, 35]]
        )
        connection.executemany(
            "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?)",
            [
                (cell_id, position, json.dumps(ticket), "[]")
                for position, ticket in enumerate(selected, start=1)
            ],
        )


def _db_with_complete_pair(path: Path) -> None:
    _make_db(path)
    with sqlite3.connect(path) as connection:
        for draw_id, draw_date in (("103000080", "2020-01-01"), ("103000081", "2020-01-02")):
            _insert_cell(
                connection, side="left", strategy="candidate", draw_id=draw_id, draw_date=draw_date
            )
            _insert_cell(
                connection, side="right", strategy="control", draw_id=draw_id, draw_date=draw_date
            )


def test_pair_reports_current_and_historical_rates_with_boundary(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    spec = load_spec(_spec(tmp_path))
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    result = analyze(connection, spec)
    assert not connection.in_transaction
    with pytest.raises(sqlite3.OperationalError):
        connection.execute("DELETE FROM replay_backfill_cells")
    connection.rollback()
    assert not connection.in_transaction
    connection.close()
    after = hashlib.sha256(database.read_bytes()).hexdigest()

    pair = result["pairs"][0]
    assert before == after
    assert result["status"] == "READ_ONLY_ANALYSIS_COMPLETE"
    assert pair["paired_evaluable_periods"] == 2
    assert pair["sides"]["left"]["current_any_prize"]["successes"] == 2
    assert pair["sides"]["left"]["historical_era_award"]["successes"] == 1
    assert pair["sides"]["right"]["current_any_prize"]["successes"] == 0
    assert pair["sides"]["right"]["historical_era_award"]["successes"] == 0
    assert pair["paired_comparison"]["current_any_prize"]["left_only"] == 2
    assert pair["paired_comparison"]["historical_era_award"]["left_only"] == 1
    assert pair["sides"]["left"]["current_any_prize"]["expected_periods"] == 2
    assert pair["cost_basis"]["strategy_cost_per_period_minor_units"] == 20000
    assert pair["cost_basis"]["pair_cost_per_period_minor_units"] == 40000


def test_missing_and_typed_closure_remain_out_of_denominator(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _make_db(database)
    with sqlite3.connect(database) as connection:
        for side, strategy in (("left", "candidate"), ("right", "control")):
            _insert_cell(
                connection,
                side=side,
                strategy=strategy,
                draw_id="103000080",
                draw_date="2020-01-01",
            )
        _insert_cell(
            connection,
            side="left",
            strategy="candidate",
            draw_id="103000081",
            draw_date="2020-01-02",
            status="TYPED_CLOSURE",
        )
    result = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True), load_spec(_spec(tmp_path))
    )
    pair = result["pairs"][0]
    assert result["status"] == "READ_ONLY_ANALYSIS_COMPLETE_WITH_GAPS"
    assert pair["expected_periods"] == 2
    assert pair["paired_evaluable_periods"] == 1
    assert pair["coverage_rate"] == 0.5
    assert pair["sides"]["left"]["non_evaluable_statuses"] == {"TYPED_CLOSURE": 1}
    assert pair["sides"]["left"]["non_evaluable_draw_ids"] == {"TYPED_CLOSURE": ["103000081"]}
    assert pair["sides"]["right"]["non_evaluable_statuses"] == {"MISSING": 1}
    assert pair["sides"]["left"]["current_any_prize"]["expected_periods"] == 2
    assert pair["sides"]["left"]["period_results"][1]["status"] == "TYPED_CLOSURE"


def test_spec_rejects_period_after_inclusive_selection_end(tmp_path: Path) -> None:
    path = _spec(
        tmp_path, periods=[{"target_draw_id": "103000082", "target_draw_date": "2020-01-03"}]
    )
    with pytest.raises(ValueError, match="at or before"):
        load_spec(path)


def test_selection_end_period_is_included_and_later_rows_are_sql_excluded(
    tmp_path: Path,
) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        cell_id = "cell-left-103000082"
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                cell_id,
                "BIG_LOTTO",
                "candidate",
                "1",
                "engine-v1",
                "synthetic-dataset-v1",
                "103000082",
                "2020-01-03",
                "COMPLETE",
                "{}",
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells VALUES(?,?)", ("run-left", cell_id)
        )
    traced_sql: list[str] = []
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    connection.set_trace_callback(traced_sql.append)
    result = analyze(connection, load_spec(_spec(tmp_path)))
    connection.close()
    pair = result["pairs"][0]
    assert pair["expected_periods"] == 2
    assert pair["sides"]["left"]["current_any_prize"]["evaluated_periods"] == 2
    assert pair["sides"]["left"]["out_of_cohort_draw_ids"] == []
    assert any(
        "CAST(c.target_draw_id AS INTEGER)<=" in sql and "103000081" in sql for sql in traced_sql
    )


def test_target_with_cutoff_at_target_is_not_scored(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        cell = connection.execute(
            "SELECT cell_identity,payload_json FROM replay_backfill_cells "
            "WHERE strategy_id='candidate' AND target_draw_id='103000080'"
        ).fetchone()
        payload = json.loads(cell[1])
        payload["cutoff_draw_id"] = "103000080"
        payload["cutoff_draw_date"] = "2020-01-01"
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
            (json.dumps(payload), cell[0]),
        )

    result = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True),
        load_spec(_spec(tmp_path)),
    )
    pair = result["pairs"][0]
    assert pair["sides"]["left"]["current_any_prize"]["evaluated_periods"] == 1
    assert pair["sides"]["left"]["non_evaluable_statuses"] == {
        "cutoff_not_strictly_before_target": 1
    }


def test_paired_comparison_excludes_conflicting_target_outcome(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_targets SET actual_main_numbers_json=? "
            "WHERE run_id=? AND target_draw_id=?",
            (json.dumps([1, 2, 3, 4, 5, 8]), "run-right", "103000080"),
        )
        cell = connection.execute(
            "SELECT cell_identity,payload_json FROM replay_backfill_cells "
            "WHERE strategy_id='control' AND target_draw_id='103000080'"
        ).fetchone()
        payload = json.loads(cell[1])
        payload["winning_numbers"]["main_numbers"] = [1, 2, 3, 4, 5, 8]
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
            (json.dumps(payload), cell[0]),
        )

    result = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True),
        load_spec(_spec(tmp_path)),
    )
    pair = result["pairs"][0]
    assert pair["sides"]["left"]["current_any_prize"]["evaluated_periods"] == 2
    assert pair["sides"]["right"]["current_any_prize"]["evaluated_periods"] == 2
    assert pair["paired_evaluable_periods"] == 1
    assert pair["paired_exclusion_statuses"] == {"PAIRED_TARGET_OUTCOME_MISMATCH": 1}
    assert pair["paired_exclusion_draw_ids"] == {"PAIRED_TARGET_OUTCOME_MISMATCH": ["103000080"]}
