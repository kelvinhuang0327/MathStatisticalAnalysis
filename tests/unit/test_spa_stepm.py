from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path

import pytest
from tools import msa_spa_stepm as tool

from lottolab.application.spa_stepm import StrategySeries, align, run_spa_stepm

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


def test_align_keeps_shared_draws_and_reports_short_and_constant_strategies() -> None:
    long_a = _series("a", {str(i): i % 3 == 0 for i in range(10)})
    long_b = _series("b", {str(i): i % 2 == 0 for i in range(1, 10)})
    short = _series("short", {"0": True, "1": False})
    never = _series("never", {str(i): False for i in range(10)})
    aligned = align([long_a, long_b, short, never])
    assert aligned.names == ("a", "b")
    assert aligned.draw_ids == tuple(sorted(str(i) for i in range(1, 10)))
    assert dict(aligned.skipped).keys() == {"short", "never"}
    row = dict(zip(aligned.draw_ids, aligned.losses, strict=True))["3"]
    assert row == pytest.approx((0.1 - 1.0, 0.1 - 0.0))


def test_align_validates_coverage_and_handles_no_strategies() -> None:
    with pytest.raises(ValueError):
        align([], coverage=0.0)
    assert align([]).names == ()


def test_run_refuses_too_few_draws() -> None:
    aligned = align([_series("a", {"0": True, "1": False})])
    with pytest.raises(ValueError):
        run_spa_stepm(align([_series("a", {"0": True})]))
    assert aligned.names == ("a",)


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
            (f"{number:04d}", json.dumps(main), json.dumps(special)),
        )
    for strategy in ("oracle", "random-1", "random-2", "eleven"):
        ticket_count = 11 if strategy == "eleven" else 2
        for number in range(periods):
            cell = f"{strategy}-{number}"
            connection.execute(
                "INSERT INTO replay_backfill_cells VALUES (?, ?, ?, 'v1', ?, ?, 'COMPLETE')",
                (cell, lottery, strategy, f"{number:04d}", f"2025-{number:05d}"),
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
def test_collect_scores_with_the_official_rule(tmp_path: Path, lottery: str) -> None:
    database = _database(tmp_path / "copy.db", lottery)
    with tool.open_read_only(database) as connection:
        series, skipped = tool.collect(connection, lottery)
    by_name = {item.name: item for item in series}
    assert set(by_name) == {"oracle@v1", "random-1@v1", "random-2@v1"}
    assert [name for name, _ in skipped] == ["eleven@v1"]
    oracle = by_name["oracle@v1"]
    assert len(oracle.wins) == 200 and oracle.ticket_count == 2
    assert sum(oracle.wins.values()) >= 120
    assert 0.0 < oracle.random_probability < 0.5


def test_output_path_guard(tmp_path: Path) -> None:
    with pytest.raises(tool.InputError):
        tool.refuse_protected_output(tmp_path / "data" / "spa.json")
    with pytest.raises(tool.InputError):
        tool.refuse_protected_output(tmp_path / "spa.txt")
    tool.refuse_protected_output(tmp_path / "_scratch" / "spa.json")


def test_unusable_database_exits_2(tmp_path: Path) -> None:
    assert tool.main(["--database", str(tmp_path / "missing.db")]) == 2


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539"])
def test_spa_and_stepm_find_only_the_oracle(
    tmp_path: Path, lottery: str, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("arch")
    database = _database(tmp_path / "copy.db", lottery)
    out = tmp_path / "spa.json"
    before = database.read_bytes()
    code = tool.main(
        ["--database", str(database), "--lottery", lottery, "--reps", "300", "--out", str(out)]
    )
    assert code == 0
    assert database.read_bytes() == before
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload == json.loads(capsys.readouterr().out)
    assert payload["strategies"] == 3 and payload["periods"] == 200
    assert payload["any_beats_random"] is True
    assert payload["spa_p_value"]["consistent"] < 0.05
    assert payload["stepm_superior"] == ["oracle@v1"]


def test_spa_finds_nothing_among_random_strategies() -> None:
    pytest.importorskip("arch")
    rng = random.Random(9)
    draws = [str(i) for i in range(300)]
    series = [_series(f"r{k}", {d: rng.random() < 0.08 for d in draws}) for k in range(5)]
    result = run_spa_stepm(align(series), reps=300)
    assert result.strategies == 5 and result.periods == 300
    assert result.spa_p_consistent > 0.05
    assert result.superior == ()
    assert result.any_beats_random is False
