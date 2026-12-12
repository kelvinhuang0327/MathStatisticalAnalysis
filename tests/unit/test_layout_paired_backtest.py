"""Paired backtest of original tickets against the best-known layout (plan task A4)."""

from __future__ import annotations

import json
import random
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from fractions import Fraction
from itertools import combinations, islice
from pathlib import Path

import pytest
from tools import msa_paired_layout_backtest as cli

from lottolab.application import layout_paired_backtest as scoring
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    OFFICIAL_RANKED_PRIZE,
    WinDefinition,
    exact_win_probability,
)
from lottolab.application.holdout import promotion
from lottolab.application.layout_paired_backtest import (
    PairedPeriod,
    mcnemar_exact_p_value,
    paired_layout_backtest,
    portfolio_wins,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SCHEMA_SQL

CLUSTERED = (
    (1, 2, 3, 4, 5, 6),
    (1, 2, 3, 4, 5, 7),
    (1, 2, 3, 4, 6, 7),
    (1, 2, 3, 5, 6, 7),
    (1, 2, 4, 5, 6, 7),
)


def _periods(count: int, seed: int) -> list[PairedPeriod]:
    generator = random.Random(seed)
    periods: list[PairedPeriod] = []
    for index in range(count):
        drawn = generator.sample(range(1, 50), 7)
        periods.append(
            PairedPeriod(str(index), CLUSTERED, tuple(sorted(drawn[:6])), drawn[6])
        )
    return periods


def test_mcnemar_exact_values() -> None:
    assert mcnemar_exact_p_value(0, 0) == 1.0
    assert mcnemar_exact_p_value(0, 5) == pytest.approx(2 / 32)
    assert mcnemar_exact_p_value(3, 3) == 1.0
    with pytest.raises(ValueError):
        mcnemar_exact_p_value(-1, 2)


def test_general_prize_counts_only_for_any_prize() -> None:
    ticket = ((1, 2, 3, 10, 11, 12),)
    main, special = (1, 2, 3, 40, 41, 42), 49  # three main numbers, no special: 普獎
    assert not portfolio_wins(ticket, main, special, OFFICIAL_RANKED_PRIZE)
    assert portfolio_wins(ticket, main, special, OFFICIAL_ANY_PRIZE)
    assert portfolio_wins(ticket, main, 10, OFFICIAL_RANKED_PRIZE)  # 2 + special: 柒獎


def test_clustered_tickets_gain_exact_probability_when_remapped() -> None:
    periods = _periods(60, seed=5)
    for definition in (OFFICIAL_RANKED_PRIZE, OFFICIAL_ANY_PRIZE):
        result = paired_layout_backtest(periods, definition)
        assert result.periods == 60
        assert result.best_known_source == "disjoint"
        per_period = exact_win_probability(CLUSTERED, definition)
        assert result.original_expected == per_period * 60
        assert result.expected_gain_per_period > Fraction(0)
        assert result.original_won == result.both_won + result.only_original_won
        assert 0.0 <= result.p_value <= 1.0


def test_rejects_mixed_or_unsupported_ticket_counts() -> None:
    period = _periods(1, seed=1)[0]
    shorter = PairedPeriod("x", CLUSTERED[:4], period.winning_main, period.winning_special)
    with pytest.raises(ValueError, match="same ticket count"):
        paired_layout_backtest([period, shorter])
    with pytest.raises(ValueError, match="at least one"):
        paired_layout_backtest([])
    fifty_five = tuple(islice(combinations(range(1, 50), 6), 55))
    with pytest.raises(ValueError, match="no known layout"):
        paired_layout_backtest([PairedPeriod("y", fifty_five, (1, 2, 3, 4, 5, 6), 7)])


@pytest.fixture(autouse=True)
def synthetic_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        promotion,
        "load_boundaries",
        lambda: {
            "BIG_LOTTO": {"selection_end": "100000006"},
            "DAILY_539": {"selection_end": "100000007"},
        },
    )


def _add_run(
    db: sqlite3.Connection,
    run: str,
    periods: Sequence[PairedPeriod],
    *,
    day: int = 1,
    strategy: str = "demo",
    version: str = "v1",
    lottery: str = "BIG_LOTTO",
) -> None:
    db.execute(
        "INSERT INTO replay_backfill_runs(run_id, manifest_json, expected_cells, created_at) "
        "VALUES (?, '{}', ?, ?)",
        (run, len(periods), f"2026-01-{day:02d}"),
    )
    for index, period in enumerate(periods):
        cell = f"{run}-{index}"
        date = f"2026-01-{index + 1:02d}"
        db.execute(
            "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,'src')",
            (
                run,
                lottery,
                period.target_draw_id,
                date,
                json.dumps(period.winning_main),
                json.dumps([period.winning_special]),
            ),
        )
        db.execute(
            "INSERT INTO replay_backfill_cells(cell_identity, lottery_type, strategy_id, "
            "strategy_version, execution_version, dataset_identity, target_draw_id, "
            "target_draw_date, execution_status, result_identity, payload_json) "
            "VALUES (?, ?, ?, ?, 'e1', ?, ?, ?, 'COMPLETE', 'r', '{}')",
            (cell, lottery, strategy, version, cell, period.target_draw_id, date),
        )
        db.execute("INSERT INTO replay_backfill_run_cells VALUES (?, ?)", (run, cell))
        db.executemany(
            "INSERT INTO replay_backfill_tickets(cell_identity, ticket_position, "
            "main_numbers_json, special_numbers_json) VALUES (?, ?, ?, '[]')",
            [(cell, pos, json.dumps(ticket)) for pos, ticket in enumerate(period.tickets)],
        )


def _database(path: Path, periods: list[PairedPeriod]) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA_SQL)
        _add_run(db, "run-1", periods)


def test_cli_reads_a_database_copy_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    periods = [
        replace(period, target_draw_id=str(99_000_001 + index))
        for index, period in enumerate(_periods(12, seed=9))
    ]
    database = tmp_path / "copy.db"
    _database(database, periods)
    before = database.read_bytes()

    assert cli.main(["--database", str(database), "--strategy-id", "demo", "--tickets", "5"]) == 0
    payload = json.loads(capsys.readouterr().out)
    expected = paired_layout_backtest(periods)
    assert payload["run_id"] == "run-1"
    assert payload["periods"] == 12
    assert payload["original_won"] == expected.original_won
    assert payload["remapped_won"] == expected.remapped_won
    assert (expected.original_won, expected.remapped_won) == (1, 3)
    assert database.read_bytes() == before

    argv = ["--database", str(database), "--strategy-id", "demo", "--tickets", "4", "--table"]
    assert cli.main(argv) == 0
    assert "McNemar" in capsys.readouterr().out
    argv = ["--database", str(database), "--strategy-id", "demo", "--tickets", "6"]
    assert cli.main(argv) == 2
    assert "enough tickets" in capsys.readouterr().err
    assert (
        cli.main(["--database", str(tmp_path / "none.db"), "--strategy-id", "x", "--tickets", "5"])
        == 2
    )
    assert database.read_bytes() == before


# Both, original only, four remapped only, neither. The last draw is the cutoff.
_PAIRED = [
    PairedPeriod("99000100", CLUSTERED, CLUSTERED[0], 49),
    PairedPeriod("100000001", CLUSTERED, (1, 2, 31, 32, 33, 34), 7),
    *(
        PairedPeriod(str(100_000_000 + i), CLUSTERED, tuple(range(6 * i - 5, 6 * i + 1)), 49)
        for i in range(2, 6)
    ),
    PairedPeriod("100000006", CLUSTERED, (35, 36, 37, 38, 39, 40), 49),
]
_SHORT = replace(_PAIRED[0], target_draw_id="99000099", tickets=CLUSTERED[:4])
_FUTURE = [
    replace(_PAIRED[0], target_draw_id="100000007"),
    replace(_PAIRED[2], target_draw_id="100000107"),
]


def _args(database: Path) -> list[str]:
    return ["--database", str(database), "--strategy-id", "demo", "--tickets", "5"]


def test_latest_eligible_run_and_explicit_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "runs.db"
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript(SCHEMA_SQL)
        _add_run(db, "A", [*_PAIRED, _SHORT])
        _add_run(db, "B", _FUTURE, day=2)
        _add_run(db, "other-version", _PAIRED, day=3, version="v2")
        _add_run(db, "failed", _PAIRED, day=4)
        db.execute(
            "UPDATE replay_backfill_cells SET execution_status='FAILED' "
            "WHERE cell_identity LIKE 'failed-%'"
        )
        _add_run(db, "other-lottery", _PAIRED, day=5, lottery="DAILY_539")
        _add_run(db, "C", _PAIRED, day=6, strategy="other")
    before = database.read_bytes()
    args = [*_args(database), "--strategy-version", "v1"]
    assert cli.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["run_id"] == "A"
    assert (payload["periods"], payload["skipped_short_periods"]) == (7, 1)
    assert (payload["original_won"], payload["remapped_won"]) == (2, 5)
    assert cli.main([*args, "--run-id", "B"]) == 2
    error = capsys.readouterr()
    assert not error.out and "run B" in error.err and "no eligible COMPLETE" in error.err
    assert "BIG_LOTTO selection period" in error.err
    assert cli.main([*_args(database), "--strategy-version", "v2"]) == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == "other-version"
    assert database.read_bytes() == before


def test_paired_samples_and_statistics_do_not_change_with_future_draws(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    draws = {(p.winning_main, p.winning_special): p.target_draw_id for p in _PAIRED}
    calls: list[tuple[str, int]] = []

    def score(
        tickets: Sequence[Sequence[int]],
        winning_main: Sequence[int],
        winning_special: int,
        definition: WinDefinition,
    ) -> bool:
        calls.append((draws[tuple(winning_main), winning_special], len(tickets)))
        if len(calls) % 2 == 1:
            assert tickets == CLUSTERED
        return portfolio_wins(tickets, winning_main, winning_special, definition)

    monkeypatch.setattr(scoring, "portfolio_wins", score)
    expected = [(p.target_draw_id, 5) for p in _PAIRED]
    # Reverse dates and insertion order, and supply an extra ticket after the first K.
    first = replace(_PAIRED[0], tickets=(*CLUSTERED, (31, 32, 33, 34, 35, 36)))
    legal = [*reversed(_PAIRED[1:]), first, _SHORT]
    results: list[dict[str, object]] = []
    for name, periods in (("legal", legal), ("extended", legal + _FUTURE)):
        database = tmp_path / f"{name}.db"
        _database(database, periods)
        before = database.read_bytes()
        calls.clear()
        assert cli.main(_args(database)) == 0
        payload = json.loads(capsys.readouterr().out)
        assert calls[::2] == calls[1::2] == expected
        assert payload["target_draw_ids"] == [draw for draw, _ in expected]
        assert (payload["run_id"], payload["strategy_id"], payload["strategy_version"]) == (
            "run-1",
            "demo",
            "v1",
        )
        assert (payload["periods"], payload["ticket_count"], payload["skipped_short_periods"]) == (
            7,
            5,
            1,
        )
        assert (payload["original_won"], payload["remapped_won"]) == (2, 5)
        both, original, remapped = (
            payload["both_won"],
            payload["only_original_won"],
            payload["only_remapped_won"],
        )
        neither = payload["periods"] - both - original - remapped
        assert (both, original, remapped, neither) == (1, 1, 4, 1)
        assert payload["mcnemar_p_value"] == 0.375
        assert database.read_bytes() == before
        results.append(payload)
    assert results[0] == results[1]


def test_only_selected_version_and_draw_contents_are_read() -> None:
    reads: list[tuple[str, str]] = []

    def observe(draw: str, field: str, value: str) -> str:
        reads.append((draw, field))
        return value

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA_SQL)
        _add_run(db, "A", [_PAIRED[-1], _PAIRED[0], *_FUTURE])
        db.create_function("observe", 3, observe)
        db.executescript("""
            UPDATE replay_backfill_cells SET strategy_version='v2' WHERE cell_identity='A-1';
            UPDATE replay_backfill_cells SET strategy_version='v3' WHERE cell_identity='A-3';
            UPDATE replay_backfill_targets
            SET actual_main_numbers_json='broken', actual_special_numbers_json='broken'
            WHERE target_draw_id != '100000006';
            ALTER TABLE replay_backfill_targets RENAME TO raw_targets;
            CREATE VIEW replay_backfill_targets AS
            SELECT run_id, lottery_type, target_draw_id,
                   observe(target_draw_id, 'main', actual_main_numbers_json)
                       AS actual_main_numbers_json,
                   observe(target_draw_id, 'special', actual_special_numbers_json)
                       AS actual_special_numbers_json
            FROM raw_targets;
        """)
        with pytest.raises(cli.InputError, match=r"--strategy-version v1, v2$"):
            cli.select_run(db, run_id=None, strategy_id="demo", strategy_version=None)
        run = cli.select_run(db, run_id="A", strategy_id="demo", strategy_version="v1")
        assert reads == []
        assert cli.load_periods(db, run, 5) == ([_PAIRED[-1]], 0)
        assert sorted(reads) == [("100000006", "main"), ("100000006", "special")]


def test_invalid_draw_ids_cannot_select_a_run_or_reach_scoring() -> None:
    invalid = (
        None,
        "",
        "00000000",
        "1234567",
        "0099000001",
        "abcdefgh",
        "99x00001",
        "9900001x",
        " 9900001",
        "+9900001",
        "99000.01",
        "990000e1",
        "\uff19" * 8,
        "99000001\x00x",
        b"99000001",
    )
    with closing(sqlite3.connect(":memory:")) as db:
        # Relax NOT NULL only for this malformed input fixture.
        db.executescript(SCHEMA_SQL.replace("target_draw_id TEXT NOT NULL", "target_draw_id TEXT"))
        _add_run(db, "A", [_PAIRED[0]])
        for i, draw in enumerate(invalid):
            run_id = f"invalid-{i}"
            _add_run(db, run_id, [_PAIRED[0]], day=2)
            db.execute(
                "UPDATE replay_backfill_cells SET target_draw_id=? WHERE cell_identity=?",
                (draw, f"{run_id}-0"),
            )
            db.execute(
                "UPDATE replay_backfill_targets SET target_draw_id=?, "
                "actual_main_numbers_json='broken', actual_special_numbers_json='broken' "
                "WHERE run_id=?",
                (draw, run_id),
            )
            assert cli.load_periods(db, cli.StrategyRun(run_id, "demo", "v1"), 5) == ([], 0)
        assert cli.select_run(db, run_id=None, strategy_id="demo", strategy_version=None) == (
            cli.StrategyRun("A", "demo", "v1")
        )


def test_empty_database_and_run_order() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA_SQL)
        with pytest.raises(cli.InputError, match="no eligible COMPLETE"):
            cli.select_run(db, run_id=None, strategy_id="demo", strategy_version=None)
        _add_run(db, "Z", _PAIRED)
        _add_run(db, "A", [_PAIRED[0]], day=2)
        _add_run(db, "B", [_PAIRED[0]], day=2)
        _add_run(db, "C", [_PAIRED[0]], day=3)
        db.execute("UPDATE replay_backfill_targets SET lottery_type='DAILY_539' WHERE run_id='C'")
        assert cli.select_run(db, run_id=None, strategy_id="demo", strategy_version=None) == (
            cli.StrategyRun("B", "demo", "v1")
        )


@pytest.mark.parametrize("duplicate", ["99000100", "099000100"])
def test_duplicate_numeric_draw_is_rejected(duplicate: str) -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA_SQL)
        _add_run(db, "A", [_PAIRED[0], replace(_SHORT, target_draw_id="099000100")])
        db.execute(
            "UPDATE replay_backfill_cells SET target_draw_id=? WHERE cell_identity='A-1'",
            (duplicate,),
        )
        with pytest.raises(cli.InputError, match="duplicate draw"):
            cli.load_periods(db, cli.StrategyRun("A", "demo", "v1"), 5)


@pytest.mark.parametrize("unbounded", [False, True])
def test_missing_bound_stops_before_sql(monkeypatch: pytest.MonkeyPatch, unbounded: bool) -> None:
    def no_bound(lottery: str, mode: promotion.DrawReadMode) -> None:
        assert (lottery, mode) == ("BIG_LOTTO", promotion.DrawReadMode.EXPERIMENT)

    if unbounded:
        monkeypatch.setattr(cli, "draw_upper_bound", no_bound)
    else:
        monkeypatch.setattr(promotion, "load_boundaries", lambda: {"BIG_LOTTO": None})
    with closing(sqlite3.connect(":memory:")) as db:
        with pytest.raises(ValueError, match="no selection end"):
            cli.select_run(db, run_id=None, strategy_id="demo", strategy_version=None)
        with pytest.raises(ValueError, match="no selection end"):
            cli.load_periods(db, cli.StrategyRun("A", "demo", "v1"), 5)
