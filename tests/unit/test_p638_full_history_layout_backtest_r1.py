"""Synthetic G4 reader checks and independent oracles for the frozen report."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from fractions import Fraction
from math import comb
from pathlib import Path

import pytest

from lottolab.domain.draws import Draw, LotteryType
from lottolab.research import p638_full_history_layout_backtest_r1 as replay
from lottolab.research.exact_statistics import (
    binomial_lower_tail,
    binomial_two_sided_exact_p_value,
    binomial_upper_tail,
)
from lottolab.research.p638_k10_k20_layout_search_r1 import layout_probability_parts

_REPORT = (
    Path(__file__).resolve().parents[2] / "docs/research/p638-full-history-layout-backtest-r1.json"
)
_NUMBERS = (1, 2, 3, 4, 5, 6)


def _synthetic_selection(monkeypatch: pytest.MonkeyPatch, database: Path) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE draws(lottery_type, draw_number TEXT, draw_date, "
        "main_numbers_json, special_numbers_json)"
    )
    day = date(2008, 1, 24)
    rows: list[tuple[str, str]] = []
    serial = 1
    while day <= date(2025, 8, 14):
        rows.append((f"{day.year - 1911}{serial:06d}", day.isoformat()))
        following = day + timedelta(days=3 if day.weekday() == 0 else 4)
        serial = serial + 1 if day.year == following.year else 1
        day = following
    db.executemany(
        "INSERT INTO draws VALUES ('POWER_LOTTO', ?, ?, '[1,2,3,4,5,6]', '[1]')", reversed(rows)
    )
    # These synthetic poisons must be excluded by SQL, before decoding any payload.
    db.executemany(
        "INSERT INTO draws VALUES (?, ?, 'invalid', 'invalid', 'invalid')",
        [
            ("POWER_LOTTO", "114000066"),
            ("POWER_LOTTO", "115000099"),
            ("POWER_LOTTO", "11400x066"),
            ("POWER_LOTTO", "1140\x000066"),
            ("BIG_LOTTO", "114000065"),
        ],
    )

    def connect(name: str, *, uri: bool) -> sqlite3.Connection:
        assert uri and name == database.resolve().as_uri() + "?mode=ro&immutable=1"
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    return db


def test_reader_caps_before_decode_and_handles_year_99(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "synthetic.db"
    db = _synthetic_selection(monkeypatch, database)
    queries: list[str] = []
    db.set_trace_callback(queries.append)
    history, summary = replay.load_selection(database)
    assert "PRAGMA query_only = ON" in queries
    assert len([q for q in queries if "SELECT" in q]) == 1
    assert "CAST(draw_number AS INTEGER) <= 114000065" in queries[-1]
    assert summary["rows_above_selection_end"] == summary["missing_draws"] == 0
    assert summary["formal_db_writes"] == 0
    assert len(history) == summary["expected_periods"] == 1833
    issues = [obs.draw.draw_id for obs in history]
    assert issues[0] == "97000001" and issues[-1] == "114000065"
    assert issues[issues.index("99000104") + 1] == "100000001"


def test_windows_use_the_inclusive_trailing_draws(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "synthetic.db"
    db = _synthetic_selection(monkeypatch, database)
    # Default synthetic draw wins K=8 via zone 2. Give each window's first
    # draw a main win instead, leaving the number of successful draws unchanged.
    db.execute(
        "UPDATE draws SET main_numbers_json='[1,5,18,26,29,33]' "
        "WHERE draw_number IN ('97000001', '105000005', '111000079')"
    )
    report = replay.build_report(database)
    first = report["results"][0]
    assert first["K"] == 8 and len(report["results"]) == 13
    for name, n, main in (
        ("last_300", 300, 1),
        ("last_1000", 1000, 2),
        ("full_selection", 1833, 3),
    ):
        row = first["windows"][name]
        assert row["main_success_periods"] == main
        assert row["zone2_increment_periods"] == n - main
        assert row["success_periods"] == row["evaluation_periods"] == n


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("DELETE FROM draws WHERE draw_number='99000104'", "missing 1"),
        ("INSERT INTO draws SELECT * FROM draws WHERE draw_number='97000001'", "duplicate"),
        ("UPDATE draws SET draw_date='2008-01-25' WHERE draw_number='97000001'", "mismatch"),
    ],
)
def test_reject_corrupt_calendar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sql: str, error: str
) -> None:
    database = tmp_path / "synthetic.db"
    db = _synthetic_selection(monkeypatch, database)
    db.execute(sql)
    with pytest.raises(ValueError, match=error):
        replay.load_selection(database)


def test_boundary_change_stops_before_connect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def changed_limit(*_: object) -> int:
        return 114000066

    monkeypatch.setattr(replay, "draw_upper_bound", changed_limit)
    with pytest.raises(ValueError, match="selection end"):
        replay.load_selection(tmp_path / "absent.db")


@pytest.mark.parametrize("issue", ["114000066", "115000062", "116000001"])
def test_reject_post_selection_draw(issue: str) -> None:
    draw = Draw(LotteryType.POWER_LOTTO, issue, _NUMBERS, 1)
    with pytest.raises(ValueError, match="selection end"):
        replay.score_draw(draw, ((_NUMBERS, 1),))


def test_any_prize_is_counted_once_with_main_precedence() -> None:
    draw = Draw(LotteryType.POWER_LOTTO, "114000065", _NUMBERS, 1)
    main = ((1, 2, 3, 7, 8, 9), 8)
    added = ((1, 7, 8, 9, 10, 11), 1)
    assert replay.score_draw(draw, ((added[0], 2),)) == replay.Outcome.MISS
    assert replay.score_draw(draw, (added,)) == replay.Outcome.ZONE2_ONLY
    for tickets in ((added, main), (main, added)):
        assert replay.score_draw(draw, tickets) == replay.Outcome.MAIN


def test_exact_integer_tails_include_ties_and_endpoints() -> None:
    for p in (Fraction(0), Fraction(1, 2), Fraction(2, 3), Fraction(1)):
        for n in range(1, 9):
            mass = [comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(n + 1)]
            for i, observed in enumerate(mass):
                assert replay.exact_tails(i, n, p) == {
                    "lower_inclusive": sum(mass[: i + 1]),
                    "upper_inclusive": sum(mass[i:]),
                    "two_sided_probability_ordering": sum(x for x in mass if x <= observed),
                }


@pytest.mark.parametrize("k", range(8, 21))
def test_frozen_probabilities_and_two_zone_permutations(k: int) -> None:
    layouts, _ = replay.fixed_layouts()
    tickets, expected = layouts[k]
    permuted = tuple(
        (tuple(sorted(39 - x for x in numbers)), 1 + (3 * zone + 1) % 8)
        for numbers, zone in tickets
    )
    parts = layout_probability_parts(tickets)
    assert parts.total == expected
    assert layout_probability_parts(permuted) == parts


def test_committed_report_against_independent_probability_and_holm_checks() -> None:
    raw = _REPORT.read_bytes()
    assert len(raw) < 200_000 and b"/Users/" not in raw
    report = json.loads(raw)
    layouts, sources = replay.fixed_layouts()
    assert report["source_sha256"] == sources
    assert [r["K"] for r in report["results"]] == list(range(8, 21))
    counts = [comb(6, i) * comb(32, 6 - i) for i in range(7)]
    main = Fraction(sum(counts[3:]), comb(38, 6))
    single = main + Fraction(sum(counts[1:3]), 8 * comb(38, 6))
    for item in report["results"]:
        k = item["K"]
        p = Fraction(item["p_layout"]["exact"])
        iid = 1 - (1 - single) ** k
        assert p == layouts[k][1]
        assert iid == Fraction(item["p_iid"]["exact"])
        assert Fraction(item["iid_main"]["exact"]) == 1 - (1 - main) ** k
        gain = Fraction(item["structure_gain_main"]["exact"]) + Fraction(
            item["structure_gain_zone2"]["exact"]
        )
        assert gain == p - iid == Fraction(item["structure_gain"]["exact"])
    for key, n in (("last_300", 300), ("last_1000", 1000), ("full_selection", 1833)):
        pairs: list[tuple[float, float]] = []
        for item in report["results"]:
            result = item["windows"][key]
            assert result["evaluation_periods"] == n
            hits = result["success_periods"]
            assert hits == result["main_success_periods"] + result["zone2_increment_periods"]
            p = Fraction(item["p_layout"]["exact"])
            assert Fraction(hits, n) - p == Fraction(result["prediction_gain"]["exact"])
            tails = result["exact_binomial_p_values"]
            two = tails["two_sided_probability_ordering"]
            assert two == pytest.approx(binomial_two_sided_exact_p_value(n, hits, float(p)))
            assert tails["lower_inclusive"] == pytest.approx(binomial_lower_tail(n, hits, float(p)))
            assert tails["upper_inclusive"] == pytest.approx(binomial_upper_tail(n, hits, float(p)))
            pairs.append((two, result["holm_two_sided_p"]))
        previous = 0.0
        for rank, (two, adjusted) in enumerate(sorted(pairs)):
            previous = min(1.0, max(previous, two * (13 - rank)))
            assert adjusted == pytest.approx(previous)
