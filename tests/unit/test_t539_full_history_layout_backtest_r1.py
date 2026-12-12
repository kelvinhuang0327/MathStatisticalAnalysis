from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import date, timedelta
from fractions import Fraction
from math import comb
from pathlib import Path
from random import Random

import pytest

from lottolab.application.holdout import promotion
from lottolab.application.other_lottery_searched_layouts_r1 import SEARCHED_T539_LAYOUTS
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research import t539_full_history_layout_backtest_r1 as replay
from lottolab.research.other_lottery_layout_historical_backtest_r1 import DrawRecord

_COUNTS = (8, 9, 13, 14, 15, 16, 17, 18, 19, 20)


@pytest.mark.parametrize("count", _COUNTS)
def test_catalog_exact_under_relabeling(count: int) -> None:
    tickets, probability = SEARCHED_T539_LAYOUTS[count]
    assert len(tickets) == count
    assert exact_t539_success_probability(tickets) == probability
    for seed in (539, 6599):
        labels = Random(seed).sample(range(1, 40), 39)
        relabeled = [tuple(sorted(labels[x - 1] for x in ticket)) for ticket in tickets]
        assert exact_t539_success_probability(relabeled) == probability


@pytest.mark.parametrize("p", [Fraction(0), Fraction(1, 2), Fraction(2, 7), Fraction(1)])
def test_exact_tails_against_direct_masses_including_ties(p: Fraction) -> None:
    for n in range(10):
        masses = [comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(n + 1)]
        for k, observed in enumerate(masses):
            tails = replay.exact_binomial(k, n, p)
            assert tails.two_sided == sum(x for x in masses if x <= observed)
            assert tails.upper == sum(masses[k:])
            assert tails.lower == sum(masses[: k + 1])
            assert tails.upper + tails.lower == 1 + observed


def test_holm_monotone_with_ties_cap_and_original_order() -> None:
    raw = [Fraction(i, 100) for i in (70, 2, 1, 2, 80)]
    assert replay.holm(raw) == [Fraction(i, 100) for i in (100, 8, 5, 8, 100)]


@pytest.fixture
def memory_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    # Use an in-memory fixture even for the reader integration tests.
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE source (game TEXT, issue TEXT, day TEXT, balls TEXT)")
    db.execute(
        """
        CREATE VIEW draws AS
        SELECT game AS lottery_type, issue AS draw_number, day AS draw_date,
               CASE WHEN balls = 'trap' THEN abs(-9223372036854775808)
                    ELSE balls END AS main_numbers_json,
               '[]' AS special_numbers_json FROM source
        """
    )

    def connect(database: str, *, uri: bool) -> sqlite3.Connection:
        assert uri and database.endswith("?mode=ro&immutable=1")
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    try:
        yield db
    finally:
        db.close()


def test_sql_excludes_payload_before_projection_and_sorts_numerically(
    memory_db: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boundary = {"DAILY_539": {"selection_end": "100000003"}}
    monkeypatch.setattr(promotion, "load_boundaries", lambda: boundary)
    valid = "[1,2,3,4,5]"
    memory_db.executemany(
        "INSERT INTO source VALUES (?, ?, ?, ?)",
        [
            ("DAILY_539", "100000003", "2011-01-03", valid),
            ("DAILY_539", "99000300", "2010-12-31", valid),
            ("DAILY_539", "100000001", "2011-01-01", valid),
            ("POWER_LOTTO", "100000001", "2011-01-01", "trap"),
            *[
                ("DAILY_539", issue, "invalid", "trap")
                for issue in (
                    "100000004",
                    "100000103",
                    "100000104",
                    "100000202",
                    "99000001x",
                    "99000001\x00x",
                    "+99000001",
                    "099000001",
                )
            ],
        ],
    )
    with pytest.raises(sqlite3.OperationalError, match="overflow"):
        memory_db.execute("SELECT main_numbers_json FROM draws WHERE draw_number='100000004'")
    trace: list[str] = []
    memory_db.set_trace_callback(trace.append)
    draws, summary = replay.load_selection(tmp_path / "input.db")
    assert "PRAGMA query_only = ON" in trace
    assert [r.draw_number for r in draws] == ["99000300", "100000001", "100000003"]
    assert summary["missing_draws"] == 1
    assert summary["selection_end"] == "100000003"
    assert summary["sql_rows_returned"] == 3
    assert summary["holdout_or_later_rows_read"] == summary["formal_db_writes"] == 0


@pytest.mark.parametrize("end", [None, 115000103])
def test_no_open_on_missing_or_expanded_boundary(
    end: int | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def limit(game: str, mode: promotion.DrawReadMode) -> int | None:
        assert game == "DAILY_539" and mode is promotion.DrawReadMode.EXPERIMENT
        return end

    monkeypatch.setattr(replay, "draw_upper_bound", limit)
    with pytest.raises(ValueError, match="selection end"):
        replay.load_selection(tmp_path / "absent.db")


@pytest.mark.parametrize("issue", ["115000103", "115000202", "115000203", "116000001"])
def test_out_of_bounds_input_is_rejected(issue: str) -> None:
    draw = DrawRecord(issue, "2026-04-26", (1, 2, 3, 4, 5), None)
    with pytest.raises(ValueError, match=r"selection|holdout"):
        replay.validate_selection([draw])


def test_duplicate_and_bad_numbers_rejected() -> None:
    row = DrawRecord("99000001", "2010-01-01", (1, 2, 3, 4, 5), None)
    with pytest.raises(ValueError, match="duplicate"):
        replay.validate_selection([row, row])
    for numbers in ((1, 2, 3, 4, 4), (1, 2, 3, 4, 40), (True, 2, 3, 4, 5)):
        with pytest.raises(ValueError, match="numbers"):
            replay.validate_selection([DrawRecord(row.draw_number, row.draw_date, numbers, None)])


def test_fixed_windows_and_any_prize_scoring(memory_db: sqlite3.Connection, tmp_path: Path) -> None:
    # First 1,122 draws hit K=8. In the last 500 each ticket has at most one match.
    rows: list[tuple[str, str, str]] = []
    for year in range(96, 116):
        for serial in range(1, 103 if year == 115 else 81):
            day = date(year + 1911, 1, 1) + timedelta(days=serial - 1)
            balls = "[1,2,11,16,21]" if len(rows) < 1122 else "[1,6,11,16,21]"
            rows.append((f"{year}{serial:06d}", day.isoformat(), balls))
    memory_db.executemany("INSERT INTO source VALUES ('DAILY_539', ?, ?, ?)", reversed(rows))
    report = json.loads(json.dumps(replay.build_report(tmp_path / "synthetic.db")))
    windows = report["descriptive_windows"]
    for window, n, successes in (
        (report, 1622, 1122),
        (windows["last_1500"], 1500, 1000),
        (windows["last_500"], 500, 0),
    ):
        assert window["dataset_summary"]["evaluation_periods"] == n
        assert [row["K"] for row in window["results_table"]] == list(_COUNTS)
        first = window["results_table"][0]
        assert first["success_periods"] == successes
        rate = Fraction(successes, n)
        layout = SEARCHED_T539_LAYOUTS[8][1]
        iid = 1 - (1 - exact_t539_success_probability([(1, 2, 3, 4, 5)])) ** 8
        assert first["p_iid"] == float(iid)
        assert first["structure_gain"] == float(layout - iid)
        assert first["actual_success_rate"] == float(rate)
        assert first["prediction_gain"] == float(rate - layout)
        assert first["actual_minus_iid"] == float(rate - iid)
        assert all(0 <= r["p_two_sided"] <= r["p_holm"] <= 1 for r in window["results_table"])
