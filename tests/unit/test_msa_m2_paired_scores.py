"""Synthetic-only checks for paired success rates and historical-era scoring."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from tools.msa_m2_paired_scores import analyze, load_spec

from lottolab.application.holdout.promotion import draw_upper_bound
from lottolab.domain.era_scorer import score_ticket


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
            "INSERT INTO replay_backfill_runs VALUES (?)",
            [("run-left",), ("run-right",), ("run-left-2",), ("run-right-2",)],
        )


def _spec(
    tmp_path: Path,
    *,
    periods: list[dict[str, str]] | None = None,
    ticket_counts: dict[str, int] | None = None,
    selection_end_draw_id: str = "103000081",
    selection_end_date: str = "2020-01-02",
) -> Path:
    path = tmp_path / "spec.json"
    selected_periods = periods or [
        {"target_draw_id": "103000080", "target_draw_date": "2020-01-01"},
        {"target_draw_id": "103000081", "target_draw_date": "2020-01-02"},
    ]
    k_by_target = ticket_counts or {
        item["target_draw_id"]: (2 if item["target_draw_id"] == "103000080" else 1)
        for item in selected_periods
    }
    value = {
        "lottery_type": "BIG_LOTTO",
        "execution_version": "engine-v1",
        "dataset_identity": "synthetic-dataset-v1",
        "cost_currency": "TWD",
        "ticket_cost_minor_units": 10000,
        "selection_end_draw_id": selection_end_draw_id,
        "selection_end_date": selection_end_date,
        "expected_periods": selected_periods,
        "pairs": [
            {
                "pair_id": "candidate-vs-control",
                "expected_ticket_counts_by_target": k_by_target,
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
    run_id_override: str | None = None,
    cell_prefix: str | None = None,
) -> None:
    run_id = run_id_override or f"run-{side}"
    cell_id = f"{cell_prefix or f'cell-{side}'}-{draw_id}"
    ticket_count = 2 if int(draw_id) < 103000081 else 1
    selected = tickets or (
        [[1, 2, 7, 8, 9, 10]] * ticket_count
        if side == "left"
        else [[20, 21, 22, 23, 24, 25]] * ticket_count
    )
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
        "expected_native_ticket_count": ticket_count,
        "predicted_tickets": (
            [
                {
                    "ticket_position": position,
                    "main_numbers": numbers,
                    "special_number": None,
                }
                for position, numbers in enumerate(selected, start=1)
            ]
            if status == "COMPLETE"
            else []
        ),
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
        connection.executemany(
            "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?)",
            [
                (cell_id, position, json.dumps(ticket), "[]")
                for position, ticket in enumerate(selected, start=1)
            ],
        )


def test_ticket_table_payload_mismatch_is_not_counted_as_a_loss(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _make_db(database)
    with sqlite3.connect(database) as connection:
        _insert_cell(
            connection,
            side="left",
            strategy="candidate",
            draw_id="103000081",
            draw_date="2020-01-02",
            tickets=[[1, 2, 7, 8, 9, 10]],
        )
        _insert_cell(
            connection,
            side="right",
            strategy="control",
            draw_id="103000081",
            draw_date="2020-01-02",
            tickets=[[20, 21, 22, 23, 24, 25]],
        )
        connection.execute(
            "UPDATE replay_backfill_tickets SET main_numbers_json=? "
            "WHERE cell_identity='cell-left-103000081' AND ticket_position=1",
            (json.dumps([20, 21, 22, 23, 24, 25]),),
        )

    spec = load_spec(
        _spec(
            tmp_path,
            periods=[{"target_draw_id": "103000081", "target_draw_date": "2020-01-02"}],
            ticket_counts={"103000081": 1},
        )
    )
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        result = analyze(connection, spec)

    pair = result["pairs"][0]
    left = pair["sides"]["left"]
    right = pair["sides"]["right"]
    assert left["non_evaluable_statuses"] == {"TICKET_PAYLOAD_MISMATCH": 1}
    assert left["non_evaluable_draw_ids"] == {"TICKET_PAYLOAD_MISMATCH": ["103000081"]}
    assert left["current_any_prize"]["evaluated_periods"] == 0
    assert left["current_any_prize"]["successes"] == 0
    assert left["period_results"][0]["success_current"] is None
    assert right["current_any_prize"]["evaluated_periods"] == 1
    assert pair["paired_evaluable_periods"] == 0
    assert pair["paired_comparison"]["current_any_prize"]["left_only"] == 0
    assert pair["expected_periods"] == 1
    assert left["current_any_prize"]["expected_periods"] == 1
    assert result["status"] == "READ_ONLY_ANALYSIS_COMPLETE_WITH_GAPS"


def test_missing_prediction_payload_is_explicitly_not_crosschecked(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT payload_json FROM replay_backfill_cells "
            "WHERE cell_identity='cell-left-103000081'"
        ).fetchone()
        assert row is not None
        payload = json.loads(row[0])
        del payload["predicted_tickets"]
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=? "
            "WHERE cell_identity='cell-left-103000081'",
            (json.dumps(payload),),
        )

    result = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True),
        load_spec(
            _spec(
                tmp_path,
                periods=[{"target_draw_id": "103000081", "target_draw_date": "2020-01-02"}],
                ticket_counts={"103000081": 1},
            )
        ),
    )
    pair = result["pairs"][0]
    left = pair["sides"]["left"]
    assert left["non_evaluable_statuses"] == {
        "PREDICTED_TICKETS_MISSING_NOT_CROSSCHECKED": 1
    }
    assert left["period_results"][0]["success_current"] is None
    assert left["current_any_prize"]["evaluated_periods"] == 0
    assert pair["paired_evaluable_periods"] == 0


@pytest.mark.parametrize(
    ("mutation", "expected_status"),
    [
        ("duplicate_position", "PREDICTED_TICKET_COUNT_OR_POSITION_MISMATCH"),
        ("missing_ticket", "PREDICTED_TICKET_COUNT_OR_POSITION_MISMATCH"),
        ("extra_ticket", "PREDICTED_TICKET_COUNT_OR_POSITION_MISMATCH"),
        ("boolean_position", "PREDICTED_TICKETS_INVALID"),
        ("boolean_number", "PREDICTED_TICKETS_INVALID"),
        ("special_number", "PREDICTED_TICKETS_INVALID"),
        ("illegal_number", "PREDICTED_TICKETS_INVALID"),
        ("missing_main_numbers", "PREDICTED_TICKETS_INVALID"),
    ],
)
def test_malformed_payload_ticket_groups_are_excluded(
    tmp_path: Path, mutation: str, expected_status: str
) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT payload_json FROM replay_backfill_cells "
            "WHERE cell_identity='cell-left-103000081'"
        ).fetchone()
        assert row is not None
        payload = json.loads(row[0])
        raw_tickets = payload["predicted_tickets"]
        if mutation == "duplicate_position":
            extra = raw_tickets[0].copy()
            extra["main_numbers"] = [20, 21, 22, 23, 24, 25]
            raw_tickets.append(extra)
        elif mutation == "missing_ticket":
            raw_tickets.clear()
        elif mutation == "extra_ticket":
            extra = raw_tickets[0].copy()
            extra["ticket_position"] = 2
            raw_tickets.append(extra)
        elif mutation == "boolean_position":
            raw_tickets[0]["ticket_position"] = True
        elif mutation == "boolean_number":
            raw_tickets[0]["main_numbers"][0] = True
        elif mutation == "special_number":
            raw_tickets[0]["special_number"] = 7
        elif mutation == "illegal_number":
            raw_tickets[0]["main_numbers"][-1] = 50
        elif mutation == "missing_main_numbers":
            del raw_tickets[0]["main_numbers"]
        else:
            pytest.fail(f"unknown test mutation: {mutation}")
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=? "
            "WHERE cell_identity='cell-left-103000081'",
            (json.dumps(payload),),
        )

    result = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True),
        load_spec(
            _spec(
                tmp_path,
                periods=[{"target_draw_id": "103000081", "target_draw_date": "2020-01-02"}],
                ticket_counts={"103000081": 1},
            )
        ),
    )
    pair = result["pairs"][0]
    left = pair["sides"]["left"]
    assert left["non_evaluable_statuses"] == {expected_status: 1}
    assert left["current_any_prize"]["evaluated_periods"] == 0
    assert left["period_results"][0]["success_current"] is None
    assert pair["paired_evaluable_periods"] == 0


def _db_with_complete_pair(
    path: Path,
    periods: list[tuple[str, str]] | None = None,
) -> None:
    _make_db(path)
    with sqlite3.connect(path) as connection:
        for draw_id, draw_date in periods or [
            ("103000080", "2020-01-01"),
            ("103000081", "2020-01-02"),
        ]:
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
    assert pair["sides"]["left"]["expected_ticket_count_total"] == 3
    assert pair["cost_basis"]["strategy_cost_total_minor_units"] == 30000
    assert pair["cost_basis"]["pair_cost_total_minor_units"] == 60000
    assert pair["sides"]["left"]["period_results"][0]["ticket_count"] == 2
    assert pair["sides"]["left"]["period_results"][0]["success_current"] is True
    assert (
        result["weighted_aggregate_by_ticket_count"]["2"]["sides"]["left"]["current_any_prize"][
            "expected_periods"
        ]
        == 1
    )


def test_historical_scorer_covers_pre_and_post_boundary_hit_cases() -> None:
    winning = [1, 2, 3, 4, 5, 6]
    assert score_ticket("103000080", [1, 2, 7, 8, 9, 10], winning, 7)["is_winner"] is False
    assert score_ticket("103000081", [1, 2, 7, 8, 9, 10], winning, 7)["prize_tier"] == "SEVENTH"
    assert score_ticket("103000081", [1, 2, 3, 8, 9, 10], winning, 7)["prize_tier"] == "GENERAL"
    assert score_ticket("103000081", [1, 2, 3, 4, 5, 6], winning, 7)["prize_tier"] == "FIRST"
    assert score_ticket("103000081", [20, 21, 22, 23, 24, 25], winning, 7)["is_winner"] is False


def test_failed_and_typed_closure_on_both_sides_are_excluded(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _make_db(database)
    with sqlite3.connect(database) as connection:
        for draw_id, draw_date, status in (
            ("103000080", "2020-01-01", "FAILED"),
            ("103000081", "2020-01-02", "TYPED_CLOSURE"),
        ):
            for side, strategy in (("left", "candidate"), ("right", "control")):
                _insert_cell(
                    connection,
                    side=side,
                    strategy=strategy,
                    draw_id=draw_id,
                    draw_date=draw_date,
                    status=status,
                )
    pair = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True), load_spec(_spec(tmp_path))
    )["pairs"][0]
    assert pair["paired_evaluable_periods"] == 0
    assert pair["sides"]["left"]["non_evaluable_statuses"] == {"FAILED": 1, "TYPED_CLOSURE": 1}
    assert pair["sides"]["right"]["non_evaluable_statuses"] == {"FAILED": 1, "TYPED_CLOSURE": 1}


def test_one_sided_failed_cell_does_not_enter_paired_denominator(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_cells SET execution_status='FAILED' "
            "WHERE cell_identity='cell-left-103000080'"
        )
        connection.execute(
            "DELETE FROM replay_backfill_tickets WHERE cell_identity='cell-left-103000080'"
        )
    pair = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True), load_spec(_spec(tmp_path))
    )["pairs"][0]
    assert pair["sides"]["left"]["non_evaluable_draw_ids"] == {"FAILED": ["103000080"]}
    assert pair["sides"]["right"]["current_any_prize"]["evaluated_periods"] == 2
    assert pair["paired_evaluable_periods"] == 1


def test_both_missing_and_duplicate_six_key_are_reported(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "DELETE FROM replay_backfill_run_cells "
            "WHERE run_id='run-left' AND cell_identity='cell-left-103000081'"
        )
        connection.execute(
            "DELETE FROM replay_backfill_cells WHERE cell_identity='cell-left-103000081'"
        )
        connection.execute(
            "DELETE FROM replay_backfill_run_cells "
            "WHERE run_id='run-right' AND cell_identity='cell-right-103000081'"
        )
        connection.execute(
            "DELETE FROM replay_backfill_cells WHERE cell_identity='cell-right-103000081'"
        )
        connection.execute(
            "INSERT INTO replay_backfill_cells SELECT 'duplicate-left',lottery_type,strategy_id,"
            "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
            "execution_status,payload_json FROM replay_backfill_cells "
            "WHERE cell_identity='cell-left-103000080'"
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells VALUES('run-left','duplicate-left')"
        )
    pair = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True), load_spec(_spec(tmp_path))
    )["pairs"][0]
    assert pair["sides"]["left"]["non_evaluable_statuses"] == {
        "DUPLICATE_SIX_KEY": 1,
        "MISSING": 1,
    }
    assert pair["sides"]["right"]["non_evaluable_statuses"] == {"MISSING": 1}
    assert pair["sides"]["left"]["non_evaluable_draw_ids"] == {
        "DUPLICATE_SIX_KEY": ["103000080"],
        "MISSING": ["103000081"],
    }


def test_same_count_different_target_sets_report_missing_and_out_of_cohort(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database, [("103000080", "2020-01-01"), ("103000082", "2020-01-03")])
    spec = load_spec(
        _spec(
            tmp_path,
            periods=[
                {"target_draw_id": "103000080", "target_draw_date": "2020-01-01"},
                {"target_draw_id": "103000081", "target_draw_date": "2020-01-02"},
            ],
            ticket_counts={"103000080": 2, "103000081": 2},
            selection_end_draw_id="103000082",
            selection_end_date="2020-01-03",
        )
    )
    pair = analyze(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True), spec)["pairs"][0]
    assert pair["sides"]["left"]["non_evaluable_draw_ids"] == {"MISSING": ["103000081"]}
    assert pair["sides"]["left"]["out_of_cohort_draw_ids"] == ["103000082"]
    assert pair["sides"]["right"]["non_evaluable_draw_ids"] == {"MISSING": ["103000081"]}
    assert pair["sides"]["right"]["out_of_cohort_draw_ids"] == ["103000082"]


@pytest.mark.parametrize(
    ("column", "replacement", "variant_key"),
    [
        ("strategy_version", "2", "strategy_version"),
        ("execution_version", "engine-v2", "execution_version"),
        ("dataset_identity", "synthetic-dataset-v2", "dataset_identity"),
    ],
)
def test_identity_variants_are_not_silently_counted_as_missing(
    tmp_path: Path, column: str, replacement: str, variant_key: str
) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        connection.execute(
            f"UPDATE replay_backfill_cells SET {column}=? "
            "WHERE cell_identity='cell-left-103000080'",
            (replacement,),
        )
    pair = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True), load_spec(_spec(tmp_path))
    )["pairs"][0]
    assert pair["sides"]["left"]["non_evaluable_draw_ids"]["IDENTITY_MISMATCH"] == ["103000080"]
    assert (
        pair["sides"]["left"]["identity_mismatch_variants"]["103000080"][0][variant_key]
        == replacement
    )


def test_ticket_count_mismatch_is_gap_and_illegal_ticket_fails_closed(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "DELETE FROM replay_backfill_tickets "
            "WHERE cell_identity='cell-left-103000080' AND ticket_position=2"
        )
    pair = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True), load_spec(_spec(tmp_path))
    )["pairs"][0]
    assert pair["sides"]["left"]["non_evaluable_draw_ids"]["TICKET_COUNT_OR_POSITION_MISMATCH"] == [
        "103000080"
    ]

    invalid_database = tmp_path / "invalid.sqlite3"
    _db_with_complete_pair(invalid_database)
    with sqlite3.connect(invalid_database) as connection:
        connection.execute(
            "UPDATE replay_backfill_tickets SET main_numbers_json=? "
            "WHERE cell_identity='cell-left-103000080' AND ticket_position=1",
            (json.dumps([1, 1, 2, 3, 4, 5]),),
        )
    with (
        sqlite3.connect(f"{invalid_database.as_uri()}?mode=ro", uri=True) as connection,
        pytest.raises(ValueError, match="invalid or repeated"),
    ):
        analyze(connection, load_spec(_spec(tmp_path)))


def test_each_side_is_analyzed_against_its_exact_run_identity(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_run_cells SET run_id='wrong-run' "
            "WHERE run_id='run-left' AND cell_identity='cell-left-103000080'"
        )
    pair = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True), load_spec(_spec(tmp_path))
    )["pairs"][0]
    assert pair["sides"]["left"]["non_evaluable_draw_ids"] == {"RUN_LINK_MISSING": ["103000080"]}


def test_selection_end_and_rerun_are_deterministic_and_read_only(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    results: list[dict[str, Any]] = []
    for _ in range(2):
        with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
            results.append(analyze(connection, load_spec(_spec(tmp_path))))
    after = hashlib.sha256(database.read_bytes()).hexdigest()
    assert before == after
    assert results[0] == results[1]


def test_weighted_denominator_and_per_k_aggregates_are_hand_calculable(tmp_path: Path) -> None:
    periods = [
        {"target_draw_id": "103000079", "target_draw_date": "2019-12-31"},
        {"target_draw_id": "103000080", "target_draw_date": "2020-01-01"},
        {"target_draw_id": "103000081", "target_draw_date": "2020-01-02"},
    ]
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(
        database,
        [(item["target_draw_id"], item["target_draw_date"]) for item in periods],
    )
    with sqlite3.connect(database) as connection:
        for draw_id in ("103000079", "103000081"):
            cell_id = f"cell-left-{draw_id}"
            connection.execute(
                "UPDATE replay_backfill_tickets SET main_numbers_json=? WHERE cell_identity=?",
                (json.dumps([20, 21, 22, 23, 24, 25]), cell_id),
            )
            row = connection.execute(
                "SELECT payload_json FROM replay_backfill_cells WHERE cell_identity=?",
                (cell_id,),
            ).fetchone()
            assert row is not None
            payload = json.loads(row[0])
            for ticket in payload["predicted_tickets"]:
                ticket["main_numbers"] = [20, 21, 22, 23, 24, 25]
            connection.execute(
                "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
                (json.dumps(payload), cell_id),
            )
        for draw_id, draw_date in (
            ("103000079", "2019-12-31"),
            ("103000080", "2020-01-01"),
            ("103000081", "2020-01-02"),
        ):
            _insert_cell(
                connection,
                side="left",
                strategy="candidate-2",
                draw_id=draw_id,
                draw_date=draw_date,
                tickets=([[1, 2, 3, 8, 9, 10]] * 2 if draw_id == "103000079" else None),
                run_id_override="run-left-2",
                cell_prefix="cell-left-2",
            )
            _insert_cell(
                connection,
                side="right",
                strategy="control-2",
                draw_id=draw_id,
                draw_date=draw_date,
                run_id_override="run-right-2",
                cell_prefix="cell-right-2",
            )
    spec_path = _spec(
        tmp_path,
        periods=periods,
        ticket_counts={"103000079": 2, "103000080": 2, "103000081": 1},
    )
    spec_data = json.loads(spec_path.read_text(encoding="utf-8"))
    spec_data["pairs"].append(
        {
            "pair_id": "second-candidate-vs-control",
            "expected_ticket_counts_by_target": {
                "103000079": 2,
                "103000080": 2,
                "103000081": 1,
            },
            "left": {
                "strategy_id": "candidate-2",
                "strategy_version": "1",
                "run_id": "run-left-2",
            },
            "right": {
                "strategy_id": "control-2",
                "strategy_version": "1",
                "run_id": "run-right-2",
            },
        }
    )
    spec_path.write_text(json.dumps(spec_data), encoding="utf-8")
    spec = load_spec(spec_path)
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        result = analyze(connection, spec)
    overall = result["weighted_aggregate_overall"]["sides"]["left"]["current_any_prize"]
    assert overall["successes"] == 4
    assert overall["evaluated_periods"] == 6
    assert overall["expected_periods"] == 6
    assert overall["success_rate"] == 2 / 3
    by_k = result["weighted_aggregate_by_ticket_count"]
    assert by_k["2"]["sides"]["left"]["current_any_prize"]["success_rate"] == 3 / 4
    assert by_k["1"]["sides"]["left"]["current_any_prize"]["success_rate"] == 1 / 2
    assert result["pairs"][0]["sides"]["left"]["expected_ticket_count_total"] == 5
    assert result["pairs"][0]["cost_basis"]["strategy_cost_total_minor_units"] == 50000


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


def test_spec_cannot_widen_selection_end_past_experiment_holdout_boundary(
    tmp_path: Path,
) -> None:
    experiment_upper_bound = draw_upper_bound("BIG_LOTTO")
    assert experiment_upper_bound is not None
    path = _spec(
        tmp_path,
        selection_end_draw_id=str(experiment_upper_bound + 1),
        selection_end_date="2099-12-31",
    )
    with pytest.raises(ValueError, match="configured experiment draw boundary"):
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
    experiment_upper_bound = draw_upper_bound("BIG_LOTTO")
    assert experiment_upper_bound is not None
    assert any(
        f"CAST(target_draw_id AS INTEGER)<={experiment_upper_bound}" in sql for sql in traced_sql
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


def test_cutoff_after_selection_end_is_excluded(tmp_path: Path) -> None:
    database = tmp_path / "synthetic.sqlite3"
    _db_with_complete_pair(database)
    with sqlite3.connect(database) as connection:
        cell = connection.execute(
            "SELECT cell_identity,payload_json FROM replay_backfill_cells "
            "WHERE strategy_id='candidate' AND target_draw_id='103000080'"
        ).fetchone()
        payload = json.loads(cell[1])
        payload["cutoff_draw_id"] = "103000082"
        payload["cutoff_draw_date"] = "2020-01-03"
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
            (json.dumps(payload), cell[0]),
        )
    pair = analyze(
        sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True), load_spec(_spec(tmp_path))
    )["pairs"][0]
    assert pair["sides"]["left"]["non_evaluable_draw_ids"] == {
        "cutoff_after_selection_end": ["103000080"]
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
