from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path

import pytest
from tools import msa_spa_stepm as tool

from lottolab.application.holdout import promotion
from lottolab.application.spa_stepm import AlignedLosses, StrategySeries, align, run_spa_stepm


@pytest.fixture(autouse=True)
def experiment_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        promotion,
        "load_boundaries",
        lambda: {
            "BIG_LOTTO": {"selection_end": "100000030"},
            "DAILY_539": {"selection_end": "100000032"},
        },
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
            (str(99_000_001 + number), json.dumps(main), json.dumps(special)),
        )
    for strategy in ("oracle", "random-1", "random-2", "eleven"):
        ticket_count = 11 if strategy == "eleven" else 2
        for number in range(periods):
            cell = f"{strategy}-{number}"
            connection.execute(
                "INSERT INTO replay_backfill_cells VALUES (?, ?, ?, 'v1', ?, ?, 'COMPLETE')",
                (cell, lottery, strategy, str(99_000_001 + number), f"2025-{number:05d}"),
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


def selection_ids(lottery: str) -> tuple[str, ...]:
    last = 30 if lottery == "BIG_LOTTO" else 32
    return tuple(str(99_000_001 + i) for i in range(10)) + tuple(
        str(100_000_001 + i) for i in range(last)
    )


def selection_database(
    database: Path, lottery: str, *, future: bool, corrupt: bool = False
) -> Path:
    """A leads B by one eligible period. Two extra future cells reverse that lead."""
    ids = selection_ids(lottery)
    end = int(ids[-1])
    drawn = 6 if lottery == "BIG_LOTTO" else 5
    main = json.dumps(list(range(1, drawn + 1)))
    miss = json.dumps(list(range(11, 11 + drawn)))
    special = "[7]" if drawn == 6 else "[]"
    connection = sqlite3.connect(database)
    connection.executescript(_TABLES)
    for run, count in (("A", len(ids)), ("B", len(ids) - 1)):
        connection.execute("INSERT INTO replay_backfill_runs VALUES (?, ?)", (run, run))
        draws: list[str | bytes | None] = list(ids[:count])
        if future:
            # Holdout, deferred selection gap, then subsequent draws.
            draws.extend(str(end + i) for i in (1, 101, 201))
            if run == "B":
                draws.extend(str(end + i) for i in (2, 3))
        if corrupt:
            draws.extend(
                [
                    None,
                    "",
                    "1234",
                    "9999999",
                    "0099000001",
                    "00000000",
                    "9900000x",
                    " 9900001",
                    "9900001 ",
                    "+9900001",
                    "-9900001",
                    "9.90e007",
                    "\uff19" * 8,
                    "99000001\x00x",
                    b"99000001",
                ]
            )
        for i, draw in enumerate(draws):
            bad = corrupt and i >= count
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES (?, ?, ?, ?)",
                (run, draw, "broken" if bad else main, "broken" if bad else special),
            )
            for strategy in ("candidate", "peer"):
                if strategy == "peer" and (run == "B" or i < 2):
                    continue
                cell = f"{run}-{strategy}-{i}"
                connection.execute(
                    "INSERT INTO replay_backfill_cells VALUES (?, ?, ?, 'v1', ?, '', 'COMPLETE')",
                    (cell, lottery, strategy, draw),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_run_cells VALUES (?, ?)", (run, cell)
                )
                hit = i % (3 if strategy == "candidate" else 4) == 0
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES (?, 1, ?)",
                    (cell, "broken" if bad else main if hit else miss),
                )
    connection.commit()
    connection.close()
    return database


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539"])
def test_selection_precedes_run_choice_and_alignment(tmp_path: Path, lottery: str) -> None:
    ids = selection_ids(lottery)

    def sample(database: Path) -> AlignedLosses:
        with tool.open_read_only(database) as connection:
            runs = tool.strategy_runs(connection, lottery)
            assert [(r.strategy_id, r.run_id) for r in runs] == [("candidate", "A"), ("peer", "A")]
            series, skipped = tool.collect(connection, lottery)
        assert not skipped
        assert tuple(series[0].wins) == ids
        assert tuple(series[1].wins) == ids[2:]
        aligned = tool.aligned_sample(series)
        assert aligned.draw_ids == ids[2:]
        assert aligned.names == ("candidate@v1", "peer@v1")
        assert aligned.losses == tuple(
            (
                series[0].random_probability - (i % 3 == 0),
                series[1].random_probability - (i % 4 == 0),
            )
            for i in range(2, len(ids))
        )
        return aligned

    clean = sample(selection_database(tmp_path / "clean.db", lottery, future=False))
    assert sample(selection_database(tmp_path / "later.db", lottery, future=True)) == clean
    assert (
        sample(selection_database(tmp_path / "bad.db", lottery, future=True, corrupt=True)) == clean
    )


def test_fixed_seed_results_ignore_later_draws(tmp_path: Path) -> None:
    pytest.importorskip("arch")
    outputs: list[object] = []
    for future in (False, True):
        database = selection_database(tmp_path / f"{future}.db", "BIG_LOTTO", future=future)
        out = tmp_path / f"{future}.json"
        assert (
            tool.main(
                ["--database", str(database), "--out", str(out), "--reps", "300", "--seed", "17"]
            )
            == 0
        )
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["periods"] == 38
        assert (payload["first_draw_id"], payload["last_draw_id"]) == ("99000003", "100000030")
        outputs.append(payload)
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize("common", [0, 1])
def test_insufficient_legal_overlap_stops_before_bootstrap(
    tmp_path: Path, common: int, capsys: pytest.CaptureFixture[str]
) -> None:
    database = selection_database(tmp_path / "disjoint.db", "BIG_LOTTO", future=True)
    with sqlite3.connect(database) as connection:
        # Two comparable histories with only the future periods in common (plus 0 or 1).
        connection.execute(
            """UPDATE replay_backfill_cells SET execution_status = 'FAILED'
               WHERE CAST(target_draw_id AS INTEGER) <= 100000030 AND
                 ((strategy_id = 'candidate' AND CAST(target_draw_id AS INTEGER) > 100000010)
                  OR (strategy_id = 'peer' AND CAST(target_draw_id AS INTEGER) <= ?))""",
            (100_000_010 - common,),
        )
    out = tmp_path / "result.json"
    assert tool.main(["--database", str(database), "--out", str(out), "--table"]) == 2
    captured = capsys.readouterr()
    assert f"資料不足:共同期數 {common}" in captured.err
    assert not captured.out and not out.exists()


def test_missing_selection_end_stops_before_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "load_boundaries", lambda: dict[str, object]())
    with sqlite3.connect(":memory:") as connection, pytest.raises(ValueError, match="DAILY_539"):
        tool.collect(connection, "DAILY_539")


def test_run_ties_and_identity_filters(tmp_path: Path) -> None:
    database = selection_database(tmp_path / "ties.db", "BIG_LOTTO", future=True, corrupt=True)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_cells SET execution_status = 'FAILED' "
            "WHERE cell_identity = 'A-candidate-39'"
        )
        connection.execute(
            "UPDATE replay_backfill_cells SET strategy_version = 'v2' "
            "WHERE cell_identity = 'B-candidate-0'"
        )
        connection.execute(
            "UPDATE replay_backfill_cells SET lottery_type = 'DAILY_539' "
            "WHERE cell_identity = 'A-candidate-0'"
        )
        connection.execute("UPDATE replay_backfill_runs SET created_at = 'Z' WHERE run_id = 'A'")
        assert tool.strategy_runs(connection, "BIG_LOTTO") == [
            tool.StrategyRun("candidate", "v1", "A"),
            tool.StrategyRun("candidate", "v2", "B"),
            tool.StrategyRun("peer", "v1", "A"),
        ]
        connection.execute("UPDATE replay_backfill_runs SET created_at = 'Z'")
        runs = tool.strategy_runs(connection, "BIG_LOTTO")
        assert runs[0] == tool.StrategyRun("candidate", "v1", "B")
        item = tool.strategy_series(connection, "BIG_LOTTO", runs[0])
        assert isinstance(item, StrategySeries)
        assert tuple(item.wins) == selection_ids("BIG_LOTTO")[1:-1]


def test_unbounded_mode_is_never_a_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_bound(lottery: str, mode: promotion.DrawReadMode) -> None:
        assert (lottery, mode) == ("DAILY_539", promotion.DrawReadMode.EXPERIMENT)

    monkeypatch.setattr(promotion, "draw_upper_bound", no_bound)
    with (
        sqlite3.connect(":memory:") as connection,
        pytest.raises(tool.InputError, match="DAILY_539"),
    ):
        tool.collect(connection, "DAILY_539")


def test_only_invalid_or_future_cells_cannot_nominate_a_run(tmp_path: Path) -> None:
    database = selection_database(tmp_path / "invalid.db", "BIG_LOTTO", future=True, corrupt=True)
    with sqlite3.connect(database) as connection:
        connection.executemany(
            "UPDATE replay_backfill_cells SET execution_status = 'FAILED' WHERE target_draw_id = ?",
            [(draw,) for draw in selection_ids("BIG_LOTTO")],
        )
        assert tool.strategy_runs(connection, "BIG_LOTTO") == []
        assert tool.collect(connection, "BIG_LOTTO") == ([], [])
