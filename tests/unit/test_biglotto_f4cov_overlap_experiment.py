"""Synthetic checks for the isolated F4COV freeze/evaluate pipeline."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import cast

import pytest

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, exact_win_probability
from lottolab.domain.era_scorer import BOUNDARY
from lottolab.research.b649_official_any_prize_exact import evaluate_portfolio
from lottolab.research.biglotto_f4cov_overlap_experiment import (
    ExperimentInputError,
    StrategySpec,
    evaluate_frozen,
    freeze_candidates,
    historical_exact_win_probability,
    historical_portfolio_wins,
    ticket_shape,
)

SPEC = StrategySpec("synthetic", "Synthetic", 2, 1, 2, 1)
FIRST = ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12))
SECOND = ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 6))


def _database(path: Path, *, include_results: bool) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE replay_backfill_cells(
                cell_identity TEXT, lottery_type TEXT, strategy_id TEXT,
                strategy_version TEXT, target_draw_id TEXT, execution_status TEXT
            );
            CREATE TABLE replay_backfill_tickets(
                cell_identity TEXT, ticket_position INTEGER, main_numbers_json TEXT,
                special_numbers_json TEXT
            );
            CREATE TABLE replay_backfill_targets(
                lottery_type TEXT, target_draw_id TEXT, actual_main_numbers_json TEXT,
                actual_special_numbers_json TEXT
            );
            """
        )
        connection.executemany(
            "INSERT INTO replay_backfill_cells VALUES (?, 'BIG_LOTTO', 'synthetic', 'v1', ?, ?)",
            [
                ("warmup", "115000009", "NOT_ELIGIBLE"),
                ("cell-10", "115000010", "COMPLETE"),
                ("cell-11", "115000011", "COMPLETE"),
            ],
        )
        for cell_identity, tickets in (("cell-10", FIRST), ("cell-11", SECOND)):
            connection.executemany(
                "INSERT INTO replay_backfill_tickets VALUES (?, ?, ?, '[]')",
                [
                    (cell_identity, position, json.dumps(ticket))
                    for position, ticket in enumerate(tickets)
                ],
            )
        if include_results:
            connection.executemany(
                "INSERT INTO replay_backfill_targets VALUES ('BIG_LOTTO', ?, ?, ?)",
                [
                    ("115000010", json.dumps([1, 2, 3, 4, 5, 6]), json.dumps([7])),
                    ("115000011", json.dumps([7, 8, 9, 10, 11, 12]), json.dumps([13])),
                ],
            )


def test_ticket_shape_counts_blank_numbers_duplicates_and_intersections() -> None:
    shape = ticket_shape(((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12)))

    assert shape["blank_numbers"] == list(range(13, 50))
    assert shape["duplicate_paid_ticket_excess"] == 1
    assert shape["unique_ticket_patterns"] == 2
    assert shape["pairwise_intersection_histogram"] == {
        "0": 2,
        "1": 0,
        "2": 0,
        "3": 0,
        "4": 0,
        "5": 0,
        "6": 1,
    }


def test_historical_scoring_excludes_seventh_before_boundary() -> None:
    two_main_plus_special = ((1, 2, 7, 8, 9, 10),)
    three_main = ((1, 2, 3, 8, 9, 10),)
    winning_main = (1, 2, 3, 4, 5, 6)

    assert not historical_portfolio_wins(
        two_main_plus_special, str(BOUNDARY - 1), winning_main, 7
    )
    assert historical_portfolio_wins(
        two_main_plus_special, str(BOUNDARY), winning_main, 7
    )
    assert historical_portfolio_wins(
        three_main, str(BOUNDARY - 1), winning_main, 7
    )

    old_exact = historical_exact_win_probability(two_main_plus_special, str(BOUNDARY - 1))
    new_exact = historical_exact_win_probability(two_main_plus_special, str(BOUNDARY))
    assert old_exact == evaluate_portfolio(two_main_plus_special).m3_plus
    assert new_exact == exact_win_probability(two_main_plus_special, OFFICIAL_ANY_PRIZE)


def test_freeze_succeeds_without_draw_results_then_evaluates_after_freeze(tmp_path: Path) -> None:
    database = tmp_path / "stage.sqlite3"
    frozen = tmp_path / "frozen.json"
    evaluation = tmp_path / "evaluation.json"
    _database(database, include_results=False)

    payload = freeze_candidates(database, frozen, specs=(SPEC,))
    frozen_text = frozen.read_text(encoding="utf-8")
    candidate_rows = payload["candidate_rows"]
    assert isinstance(candidate_rows, list) and candidate_rows
    last_candidate = cast(dict[str, object], candidate_rows[-1])
    candidate_tickets = cast(list[list[int]], last_candidate["candidate_tickets"])
    candidate_ticket = next(
        tuple(ticket) for ticket in candidate_tickets if tuple(ticket) not in SECOND
    )
    winning_special = next(number for number in range(1, 50) if number not in candidate_ticket)
    assert "actual_main_numbers_json" not in frozen_text
    assert "actual_special_numbers_json" not in frozen_text
    shapes = payload["shape_before"]
    assert isinstance(shapes, dict)
    synthetic_shape = cast(dict[str, object], shapes["synthetic"])
    assert synthetic_shape["periods"] == 2
    with pytest.raises(ExperimentInputError, match="already exists"):
        freeze_candidates(database, frozen, specs=(SPEC,))

    with sqlite3.connect(database) as connection:
        connection.executemany(
            "INSERT INTO replay_backfill_targets VALUES ('BIG_LOTTO', ?, ?, ?)",
            [
                ("115000010", json.dumps([1, 2, 3, 4, 5, 6]), json.dumps([7])),
                    (
                        "115000011",
                        json.dumps(candidate_ticket),
                        json.dumps([winning_special]),
                    ),
            ],
        )

    result = evaluate_frozen(database, frozen, evaluation, specs=(SPEC,))
    strategies = result["strategies"]
    assert isinstance(strategies, list)
    strategy_rows = cast(list[object], strategies)
    assert len(strategy_rows) == 1
    strategy = cast(dict[str, object], strategy_rows[0])
    assert strategy["original_successes"] == 1
    assert strategy["periods"] == 2
    assert strategy["missing_periods"] == 0
    assert strategy["replay_matches_handoff"] is True
    paired = cast(dict[str, object], strategy["paired"])
    exact = cast(dict[str, object], strategy["exact_expectation"])
    candidate_mean = cast(dict[str, object], exact["candidate_mean"])
    actual_gain = cast(dict[str, object], strategy["actual_gain_pp"])
    assert cast(int, paired["both_won"]) + cast(int, paired["original_only_won"]) == 1
    assert strategy["candidate_successes"] == 2
    assert actual_gain["percentage_points"] == 50.0
    assert "percent" not in actual_gain
    assert cast(int, candidate_mean["numerator"]) > 0


def test_frozen_checksum_and_selection_boundary_fail_closed(tmp_path: Path) -> None:
    database = tmp_path / "stage.sqlite3"
    frozen = tmp_path / "frozen.json"
    _database(database, include_results=True)
    freeze_candidates(database, frozen, specs=(SPEC,))

    payload = json.loads(frozen.read_text(encoding="utf-8"))
    payload["candidate_rows"][0]["target_draw_id"] = "115000012"
    frozen.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ExperimentInputError, match="checksum"):
        evaluate_frozen(database, frozen, tmp_path / "evaluation.json", specs=(SPEC,))
