from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path

import pytest
from tools import msa_online_aggregation as tool

from lottolab.application.online_aggregation import by_ticket_count, hedge
from lottolab.application.spa_stepm import StrategySeries
from lottolab.application.structural_aggregation import StrategyPeriods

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


def _series(name: str, wins: dict[str, bool], k: int = 1, p: float = 0.1) -> StrategySeries:
    return StrategySeries(name, k, p, wins)


def _draws(count: int) -> list[str]:
    return [f"{i:04d}" for i in range(count)]


def test_hedge_follows_a_strategy_with_a_real_edge() -> None:
    rng = random.Random(1)
    draws = _draws(1000)
    series = [_series(f"r{k}", {d: rng.random() < 0.1 for d in draws}) for k in range(9)]
    series.append(_series("edge", {d: rng.random() < 0.3 for d in draws}))
    result = hedge(series)
    assert result.best_strategy == "edge"
    assert result.final_top[0][0] == "edge" and result.final_top[0][1] > 0.99
    assert result.hedge_mean_gain_pp > 15
    assert 0 <= result.regret_pp < 5
    assert result.hedge_t_stat > 5


def test_hedge_gains_nothing_among_noise() -> None:
    rng = random.Random(2)
    draws = _draws(1000)
    series = [_series(f"r{k}", {d: rng.random() < 0.1 for d in draws}) for k in range(10)]
    result = hedge(series)
    assert abs(result.hedge_mean_gain_pp) < 2
    assert abs(result.hedge_t_stat) < 3
    assert result.regret_pp > 0


def test_hedge_uses_only_earlier_draws() -> None:
    # "late" wins only on the last draw; nothing before it can favour it.
    draws = _draws(10)
    early = _series("early", {d: d == "0000" for d in draws})
    late = _series("late", {d: d == "0009" for d in draws})
    result = hedge([early, late], learning_rate=50.0)
    # Draw 0 split 50/50 (gain 0.4 average), draws 1-8 lose 0.1, the last draw
    # follows "early" (gain -0.1): (0.4 - 0.8 - 0.1) / 10 = -0.05.
    assert result.hedge_mean_gain_pp == pytest.approx(-5.0, abs=1e-6)
    # The leader breaks the first tie toward "early", which wins draw 0 (0.9), then
    # loses 0.1 on each of the nine later draws: 0.
    assert result.leader_mean_gain_pp == pytest.approx(0.0, abs=1e-9)


def test_hedge_refuses_bad_input() -> None:
    draws = _draws(5)
    one = _series("a", dict.fromkeys(draws, False))
    with pytest.raises(ValueError):
        hedge([one])
    with pytest.raises(ValueError):
        hedge([one, _series("b", dict.fromkeys(draws, True), k=2)])
    with pytest.raises(ValueError):
        hedge([one, _series("b", {"9999": True})])
    with pytest.raises(ValueError):
        hedge([one, _series("b", dict.fromkeys(draws, True))], learning_rate=0.0)


def test_grouping_by_ticket_count_reports_what_it_leaves_out() -> None:
    draws = _draws(50)
    series = [
        _series("a2", {d: d < "0025" for d in draws}, k=2),
        _series("b2", {d: d >= "0025" for d in draws}, k=2),
        _series("short2", {d: True for d in draws[:5]}, k=2),
        _series("alone3", {d: True for d in draws}, k=3),
    ]
    results, skipped = by_ticket_count(series)
    assert [r.ticket_count for r in results] == [2]
    assert results[0].strategies == 2
    assert {name for name, _ in skipped} == {"short2", "alone3"}
    with pytest.raises(ValueError):
        by_ticket_count(series, coverage=0.0)


def _database(path: Path, lottery: str, periods: int = 200) -> Path:
    pool, drawn = (49, 6) if lottery == "BIG_LOTTO" else (39, 5)
    rng = random.Random(5)
    connection = sqlite3.connect(path)
    connection.executescript(_TABLES)
    connection.execute("INSERT INTO replay_backfill_runs VALUES ('run-a', '2026-01-01')")
    draws: list[tuple[list[int], list[int]]] = []
    for number in range(periods):
        sample = rng.sample(range(1, pool + 1), drawn + 1)
        main = sorted(sample[:drawn])
        special = [sample[drawn]] if lottery == "BIG_LOTTO" else []
        draws.append((main, special))
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES ('run-a', ?, ?, ?)",
            (str(10000000 + number), json.dumps(main), json.dumps(special)),
        )
    for strategy in ("oracle", "random-1", "random-2", "eleven"):
        ticket_count = 11 if strategy == "eleven" else 2
        for number in range(periods):
            cell = f"{strategy}-{number}"
            connection.execute(
                "INSERT INTO replay_backfill_cells VALUES (?, ?, ?, 'v1', ?, ?, 'COMPLETE')",
                (cell, lottery, strategy, str(10000000 + number), f"2025-{number:05d}"),
            )
            connection.execute("INSERT INTO replay_backfill_run_cells VALUES ('run-a', ?)", (cell,))
            for position in range(ticket_count):
                if strategy == "oracle" and position == 0 and number % 5 < 3:
                    ticket = draws[number][0]
                else:
                    ticket = sorted(rng.sample(range(1, pool + 1), drawn))
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES (?, ?, ?)",
                    (cell, position, json.dumps(ticket)),
                )
    connection.commit()
    connection.close()
    return path


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539"])
def test_tool_runs_read_only_on_a_database_copy(
    tmp_path: Path, lottery: str, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _database(tmp_path / "copy.db", lottery)
    out = tmp_path / "hedge.json"
    before = database.read_bytes()
    assert tool.main(["--database", str(database), "--lottery", lottery, "--out", str(out)]) == 0
    assert database.read_bytes() == before
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload == json.loads(capsys.readouterr().out)
    (group,) = payload["groups"]
    assert group["ticket_count"] == 2 and group["strategies"] == 3 and group["periods"] == 200
    assert group["best_strategy_in_hindsight"] == "oracle@v1"
    assert group["hedge_mean_gain_pp"] > 30
    assert tool.main(["--database", str(database), "--lottery", lottery, "--table"]) == 0
    assert "Hedge" in capsys.readouterr().out


def test_tool_guards(tmp_path: Path) -> None:
    database = tmp_path / "missing.db"
    assert tool.main(["--database", str(database)]) == 2
    assert tool.main(["--database", str(database), "--out", str(tmp_path / "data" / "x.json")]) == 2


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539"])
def test_structural_mode_compares_hedge_over_layout_variants(
    tmp_path: Path, lottery: str, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _database(tmp_path / "copy.db", lottery, periods=60)
    out = tmp_path / "structural.json"
    before = database.read_bytes()
    argv = ["--database", str(database), "--lottery", lottery, "--structural"]
    assert tool.main([*argv, "--out", str(out)]) == 0
    assert database.read_bytes() == before
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload == json.loads(capsys.readouterr().out)
    assert payload["all_ok"] is True
    (group,) = payload["groups"]
    assert group["ticket_count"] == 2 and group["strategies"] == 3 and group["periods"] == 60
    assert group["structural_exact_gain_pp"] >= group["original_exact_gain_pp"]
    assert group["structural_ok"] is True
    assert tool.main([*argv, "--table"]) == 0
    assert "結構化" in capsys.readouterr().out
    assert tool.main([*argv, "--out", str(tmp_path / "data" / "x.json")]) == 2


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539"])
def test_structured_periods_bind_the_lottery_specific_cutoff(
    tmp_path: Path, lottery: str
) -> None:
    database = _database(tmp_path / "copy.db", lottery, periods=1)
    with tool.open_read_only(database) as connection:
        result = tool.strategy_periods(
            connection, lottery, tool.StrategyRun("oracle", "v1", "run-a")
        )
    assert isinstance(result, StrategyPeriods)
    assert len(result.periods) == 1
