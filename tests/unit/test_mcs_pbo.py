from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path

import pytest
from tools import msa_mcs_pbo as tool

from lottolab.application.mcs_pbo import RANDOM_TICKETS, run_mcs, run_pbo, splits_for
from lottolab.application.spa_stepm import AlignedLosses, StrategySeries, align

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


def _series(name: str, wins: dict[str, bool], p: float = 0.1) -> StrategySeries:
    return StrategySeries(name, 1, p, wins)


def _random_family(count: int, periods: int, seed: int, p: float = 0.1) -> AlignedLosses:
    rng = random.Random(seed)
    draws = [f"{i:04d}" for i in range(periods)]
    return align([_series(f"r{k}", {d: rng.random() < p for d in draws}, p) for k in range(count)])


def test_pbo_is_about_half_for_pure_noise() -> None:
    pytest.importorskip("numpy")
    result = run_pbo(_random_family(30, 800, seed=3))
    assert result.splits == splits_for(16) == 12870
    assert 0.3 < result.pbo < 0.7
    assert abs(result.leader_mean_oos_gain_pp) < 2.0


def test_pbo_is_near_zero_with_a_real_edge() -> None:
    pytest.importorskip("numpy")
    rng = random.Random(4)
    draws = [f"{i:04d}" for i in range(800)]
    series = [_series(f"r{k}", {d: rng.random() < 0.1 for d in draws}) for k in range(20)]
    series.append(_series("edge", {d: rng.random() < 0.3 for d in draws}))
    result = run_pbo(align(series))
    assert result.pbo < 0.05
    assert result.leader_counts == {"edge": 12870}
    assert result.leader_mean_oos_gain_pp > 10


def test_pbo_is_one_when_the_past_leader_always_flips() -> None:
    pytest.importorskip("numpy")
    # "a" wins only in the first half of the draws and "b" only in the second.
    # With two blocks the in-sample leader is always last out of sample.
    draws = [f"{i:02d}" for i in range(20)]
    first = {d: int(d) < 10 and int(d) % 2 == 0 for d in draws}
    second = {d: int(d) >= 10 and int(d) % 2 == 0 for d in draws}
    aligned = align([_series("a", first), _series("b", second)])
    result = run_pbo(aligned, blocks=2)
    assert result.splits == 2
    assert result.pbo == 1.0
    assert result.leader_loses_to_random == 1.0


def test_pbo_validates_its_input() -> None:
    aligned = _random_family(3, 40, seed=5)
    with pytest.raises(ValueError):
        run_pbo(aligned, blocks=3)
    with pytest.raises(ValueError):
        run_pbo(_random_family(1, 40, seed=5))
    with pytest.raises(ValueError):
        run_pbo(_random_family(3, 10, seed=5), blocks=16)


def test_mcs_keeps_random_tickets_among_noise_strategies() -> None:
    pytest.importorskip("arch")
    result = run_mcs(_random_family(5, 300, seed=9), reps=300)
    assert result.periods == 300 and result.strategies == 5
    assert result.random_tickets_included is True
    assert set(result.pvalues) == {"r0", "r1", "r2", "r3", "r4", RANDOM_TICKETS}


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
    pytest.importorskip("numpy")
    database = _database(tmp_path / "copy.db", lottery)
    out = tmp_path / "mcs_pbo.json"
    before = database.read_bytes()
    args = ["--database", str(database), "--lottery", lottery, "--out", str(out), "--blocks", "8"]
    code = tool.main([*args, "--no-mcs"])
    assert code == 0
    assert database.read_bytes() == before
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload == json.loads(capsys.readouterr().out)
    assert payload["strategies"] == 3 and payload["periods"] == 200
    assert payload["mcs"] is None
    assert payload["pbo"]["splits"] == 70
    assert payload["pbo"]["leader_counts"] == {"oracle@v1": 70}
    assert payload["pbo"]["probability_of_backtest_overfitting"] == 0.0


def test_tool_reports_mcs_without_the_oracle_losing(tmp_path: Path) -> None:
    pytest.importorskip("arch")
    database = _database(tmp_path / "copy.db", "BIG_LOTTO")
    out = tmp_path / "mcs_pbo.json"
    code = tool.main(["--database", str(database), "--reps", "300", "--out", str(out), "--table"])
    assert code == 0
    mcs = json.loads(out.read_text(encoding="utf-8"))["mcs"]
    assert mcs["included"] == ["oracle@v1"]
    assert mcs["random_tickets_included"] is False


def test_tool_refuses_protected_output_and_missing_database(tmp_path: Path) -> None:
    database = tmp_path / "missing.db"
    assert tool.main(["--database", str(database)]) == 2
    assert tool.main(["--database", str(database), "--out", str(tmp_path / "data" / "x.json")]) == 2
