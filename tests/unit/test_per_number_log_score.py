from __future__ import annotations

import json
import math
import random
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from tests.unit.test_spa_stepm import experiment_boundaries as experiment_boundaries
from tests.unit.test_spa_stepm import selection_database, selection_ids
from tools import msa_per_number_log_score as tool

from lottolab.application.holdout import promotion
from lottolab.application.per_number_log_score import (
    BIG_LOTTO,
    DAILY_539,
    LogScoreResult,
    NumberGame,
    evaluate,
    forecast,
    holm_adjust,
    log_score,
    newey_west_variance,
    score_difference,
    uniform_log_score,
    with_holm,
)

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


def test_forecast_sums_to_the_drawn_count_and_stays_inside_zero_and_one() -> None:
    tickets = [(1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10)]
    probabilities = forecast(tickets, BIG_LOTTO)
    assert len(probabilities) == 49
    assert math.isclose(sum(probabilities), 6.0)
    assert all(0.0 < p < 1.0 for p in probabilities)
    assert probabilities[0] > probabilities[2] > probabilities[48]


def test_zero_weight_is_the_uniform_forecast() -> None:
    probabilities = forecast([(1, 2, 3, 4, 5)], DAILY_539, weight=0.0)
    assert all(math.isclose(p, 5 / 39) for p in probabilities)
    assert math.isclose(log_score(probabilities, (1, 2, 3, 4, 5)), uniform_log_score(DAILY_539))


def test_score_difference_rewards_hits_and_punishes_misses() -> None:
    tickets = [(1, 2, 3, 4, 5, 6)]
    assert score_difference(tickets, (1, 2, 3, 4, 5, 6), BIG_LOTTO) > 0
    assert score_difference(tickets, (40, 41, 42, 43, 44, 45), BIG_LOTTO) < 0


def test_expected_difference_is_negative_under_a_fair_draw() -> None:
    # Gibbs: no fixed forecast beats the truth in expectation.
    rng = random.Random(3)
    tickets = [(1, 2, 3, 4, 5, 6)]
    total = sum(
        score_difference(tickets, rng.sample(range(1, 50), 6), BIG_LOTTO) for _ in range(4000)
    )
    assert total / 4000 < 0


def test_invalid_inputs_are_refused() -> None:
    with pytest.raises(ValueError):
        forecast([], BIG_LOTTO)
    with pytest.raises(ValueError):
        forecast([(1, 1, 2, 3, 4, 5)], BIG_LOTTO)
    with pytest.raises(ValueError):
        score_difference([(1, 2, 3, 4, 5)], (1, 2, 3, 4), DAILY_539)


def test_newey_west_without_lag_is_the_plain_variance() -> None:
    values = [1.0, 2.0, 3.0, 4.0]
    assert math.isclose(newey_west_variance(values, lag=0), 1.25)


def test_newey_west_grows_with_positive_autocorrelation() -> None:
    values = [1.0] * 20 + [-1.0] * 20
    assert newey_west_variance(values, lag=3) > newey_west_variance(values, lag=0)


def test_evaluate_reports_a_one_sided_dm_p_value() -> None:
    better = evaluate("s", "v1", 1, [0.2, 0.3, 0.1, 0.25, 0.15] * 10)
    worse = evaluate("t", "v1", 1, [-0.2, -0.3, -0.1, -0.25, -0.15] * 10)
    assert better.p_value < 0.001 < 0.999 < worse.p_value
    assert better.ci_low < better.mean_difference < better.ci_high


def test_holm_matches_hand_computation() -> None:
    assert holm_adjust([0.01, 0.04, 0.03]) == pytest.approx((0.03, 0.06, 0.06))
    results = with_holm([evaluate("a", "v", 1, [0.5, 0.6, 0.4] * 20)] * 2)
    assert all(result.significant for result in results)


def _database(path: Path, lottery: str, pool: int, drawn: int, periods: int) -> Path:
    rng = random.Random(11)
    connection = sqlite3.connect(path)
    connection.executescript(_TABLES)
    connection.execute("INSERT INTO replay_backfill_runs VALUES ('run-a', '2026-01-01')")
    draws = [sorted(rng.sample(range(1, pool + 1), drawn)) for _ in range(periods)]
    for number, main in enumerate(draws):
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES ('run-a', ?, ?, '[]')",
            (str(99_000_001 + number), json.dumps(main)),
        )
    for strategy, ticket_count in {"oracle": 1, "random": 3, "short": 2}.items():
        for number in range(periods if strategy != "short" else 5):
            cell = f"{strategy}-{number}"
            connection.execute(
                "INSERT INTO replay_backfill_cells VALUES (?, ?, ?, 'v1', ?, ?, 'COMPLETE')",
                (cell, lottery, strategy, str(99_000_001 + number), f"2025-{number:05d}"),
            )
            connection.execute("INSERT INTO replay_backfill_run_cells VALUES ('run-a', ?)", (cell,))
            for position in range(ticket_count):
                ticket = (
                    draws[number]
                    if strategy == "oracle"
                    else sorted(rng.sample(range(1, pool + 1), drawn))
                )
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES (?, ?, ?)",
                    (cell, position, json.dumps(ticket)),
                )
    connection.commit()
    connection.close()
    return path


@pytest.mark.parametrize(("lottery", "pool", "drawn"), [("BIG_LOTTO", 49, 6), ("DAILY_539", 39, 5)])
def test_tool_finds_the_oracle_and_skips_short_histories(
    tmp_path: Path, lottery: str, pool: int, drawn: int, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _database(tmp_path / "copy.db", lottery, pool, drawn, periods=120)
    assert tool.main(["--database", str(database), "--lottery", lottery]) == 0
    payload = json.loads(capsys.readouterr().out)
    by_id = {row["strategy_id"]: row for row in payload["results"]}
    assert set(by_id) == {"oracle", "random"}
    assert by_id["oracle"]["significant"] is True
    assert by_id["random"]["significant"] is False
    assert payload["significant_after_holm"] == 1
    assert [row["strategy_id"] for row in payload["skipped"]] == ["short"]


def test_tool_table_and_missing_lottery(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    database = _database(tmp_path / "copy.db", "BIG_LOTTO", 49, 6, periods=40)
    assert tool.main(["--database", str(database), "--table"]) == 0
    assert "Holm 校正後顯著 1" in capsys.readouterr().out
    assert tool.main(["--database", str(database), "--lottery", "DAILY_539"]) == 2


def test_tool_never_writes(tmp_path: Path) -> None:
    database = _database(tmp_path / "copy.db", "BIG_LOTTO", 49, 6, periods=40)
    before = database.read_bytes()
    tool.main(["--database", str(database)])
    assert database.read_bytes() == before


@pytest.mark.parametrize("game", [BIG_LOTTO, DAILY_539])
def test_selection_keeps_period_scores_and_dm_holm_inputs(tmp_path: Path, game: NumberGame) -> None:
    lottery = game.lottery_type
    ids = selection_ids(lottery)
    main = tuple(range(1, game.drawn + 1))
    miss = tuple(range(11, 11 + game.drawn))
    expected = [
        log_score(forecast([main if i % 3 == 0 else miss], game), main) - uniform_log_score(game)
        for i in range(len(ids))
    ]

    def sample(database: Path) -> list[LogScoreResult]:
        with tool.open_read_only(database) as connection:
            runs = tool.strategy_runs(connection, game, frozenset({"candidate"}))
            assert [(r.strategy_id, r.run_id) for r in runs] == [("candidate", "A")]
            periods, count = tool.load_periods(connection, game, runs[0])
            assert count == 1
            assert [score_difference(t, d, game) for t, d in periods] == expected
            with patch.object(tool, "evaluate", wraps=evaluate) as dm:
                results, skipped = tool.score_all(connection, game)
            assert not skipped
            assert dm.call_args_list[0].args == ("candidate", "v1", 1, expected)
            peer = [
                score_difference([main if i % 4 == 0 else miss], main, game)
                for i in range(2, len(ids))
            ]
            assert dm.call_args_list[1].args == ("peer", "v1", 1, peer)
            assert {r.strategy_id: r.periods for r in results} == {
                "candidate": len(ids),
                "peer": len(ids) - 2,
            }
            return results

    clean = sample(selection_database(tmp_path / "clean.db", lottery, future=False))
    assert sample(selection_database(tmp_path / "later.db", lottery, future=True)) == clean
    assert (
        sample(selection_database(tmp_path / "bad.db", lottery, future=True, corrupt=True)) == clean
    )


def test_log_score_does_not_report_zero_significance_for_insufficient_data(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _database(tmp_path / "short.db", "BIG_LOTTO", 49, 6, periods=29)
    assert tool.main(["--database", str(database)]) == 2
    captured = capsys.readouterr()
    assert "資料不足" in captured.err and "29" in captured.err
    assert not captured.out


def test_missing_selection_end_stops_log_score(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "load_boundaries", lambda: dict[str, object]())
    with sqlite3.connect(":memory:") as connection, pytest.raises(ValueError, match="BIG_LOTTO"):
        tool.score_all(connection, BIG_LOTTO)
