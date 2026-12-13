"""Synthetic draw inputs only. Verify the checked-in aggregates independently."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import date, timedelta
from fractions import Fraction
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from random import Random

import pytest
from tests.unit.test_biglotto_layout_catalog import EXPECTED_BEST_KNOWN

from lottolab.application import biglotto_layout_catalog as live_catalog
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    LayoutChoice,
    exact_win_probability,
)
from lottolab.application.holdout.promotion import DrawReadMode, canonical_sha256
from lottolab.research import b649_full_history_layout_backtest_r1 as replay
from lottolab.research import biglotto_layout_catalog_r1 as r1_catalog
from lottolab.research.biglotto_layout_catalog_r1 import (
    best_known_layout,
    layout_candidates,
    supported_ticket_counts,
)
from lottolab.research.exact_statistics import (
    binomial_lower_tail,
    binomial_two_sided_exact_p_value,
    binomial_upper_tail,
    holm_bonferroni_adjusted,
)
from lottolab.research.other_lottery_layout_historical_backtest_r1 import DrawRecord

_REPORT = (
    Path(__file__).resolve().parents[2] / "docs/research/b649-full-history-layout-backtest-r1.json"
)
type Row = tuple[str, str, str, str, str, str]


def _row(
    issue: str, day: str, numbers: tuple[int, ...] = (1, 2, 3, 4, 5, 6), special: int = 7
) -> Row:
    record = {
        "lottery_type": "BIG_LOTTO",
        "draw_number": issue,
        "draw_date": day,
        "main_numbers": numbers,
        "special_numbers": [special],
    }
    digest = canonical_sha256(json.loads(json.dumps(record)))
    return "BIG_LOTTO", issue, day, json.dumps(numbers), json.dumps([special]), digest


def test_frozen_r1_searched_source_matches_original_sha256() -> None:
    frozen = files("lottolab.application").joinpath("biglotto_searched_layouts_r1.py")
    assert sha256(frozen.read_bytes()).hexdigest() == (
        "3880d4aefaa0ec11383435f2c5de6c6ab3793768607b143254ca6cc67119e5f8"
    )


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Row], list[str]]:
    rows: list[Row] = []
    trace: list[str] = []
    memory = sqlite3.connect

    def connect(database: str, *, uri: bool) -> sqlite3.Connection:
        assert uri and database.endswith("?mode=ro&immutable=1")
        db = memory(":memory:")
        db.execute("CREATE TABLE data(game TEXT, issue TEXT, day TEXT, balls, special, digest)")
        db.executemany("INSERT INTO data VALUES (?,?,?,?,?,?)", rows)
        # Projecting even one forbidden payload raises integer overflow in SQLite.
        db.execute("""
            CREATE VIEW draws AS
            SELECT game AS lottery_type, issue AS draw_number, day AS draw_date,
                   CASE WHEN balls = 'trap' THEN abs(-9223372036854775808)
                        ELSE balls END AS main_numbers_json,
                   special AS special_numbers_json, digest AS normalized_record_hash
            FROM data
        """)
        db.set_trace_callback(trace.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    return rows, trace


def test_sql_filters_before_projection_and_numeric_sort(
    source: tuple[list[Row], list[str]], tmp_path: Path
) -> None:
    rows, trace = source
    rows.extend(
        [
            _row("115000011", "2026-02-06"),
            _row("99000105", "2010-12-31"),
            _row("100000001", "2011-01-04"),
            _row("100000003", "2011-01-11"),
            ("DAILY_539", "100000001", "", "trap", "", ""),
        ]
    )
    for issue in ("115000012", "115000111", "115000112", "116000001", "99x00001", "99000001\0"):
        rows.append(("BIG_LOTTO", issue, "", "trap", "", ""))
    draws, summary = replay.load_selection(tmp_path / "fixture.db")
    assert trace[0] == "PRAGMA query_only = ON"
    assert any("CAST(draw_number AS INTEGER) <= 115000011" in sql for sql in trace)
    assert [d.draw_number for d in draws] == ["99000105", "100000001", "100000003", "115000011"]
    assert summary["missing_draws"] == 1
    assert summary["sql_rows_returned"] == summary["normalized_hashes_verified"] == 4
    assert summary["holdout_or_later_rows_read"] == summary["formal_db_writes"] == 0


@pytest.mark.parametrize("end", [None, 115000010, 115000012])
def test_changed_boundary_fails_before_open(
    end: int | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def bound(game: str, mode: DrawReadMode) -> int | None:
        assert game == "BIG_LOTTO" and mode is DrawReadMode.EXPERIMENT
        return end

    monkeypatch.setattr(replay, "draw_upper_bound", bound)
    with pytest.raises(ValueError, match="selection end"):
        replay.load_selection(tmp_path / "does-not-exist.db")


@pytest.mark.parametrize("issue", ["115000012", "115000111", "115000112", "116000001"])
def test_out_of_bounds_input_rejected(issue: str) -> None:
    row = DrawRecord(issue, "2026-02-10", (1, 2, 3, 4, 5, 6), 7)
    with pytest.raises(ValueError, match=r"selection|holdout"):
        replay.validate_selection([row])


def test_corrupt_and_incomplete_history_rejected(
    source: tuple[list[Row], list[str]], tmp_path: Path
) -> None:
    rows, _ = source
    db = tmp_path / "fixture.db"
    rows.append(_row("96000001", "2007-01-02"))
    with pytest.raises(ValueError, match="incomplete"):
        replay.build_report(db)
    rows.append(rows[0])
    with pytest.raises(ValueError, match="duplicate"):
        replay.load_selection(db)
    rows[:] = [_row("96000001", "2007-01-02", special=1)]
    with pytest.raises(ValueError, match="numbers"):
        replay.load_selection(db)
    rows[:] = [("BIG_LOTTO", "96000001", "2007-01-02", "[1,2,3,4,5,6]", "[7]", "wrong")]
    with pytest.raises(ValueError, match="hash mismatch"):
        replay.load_selection(db)


def test_repeatable_bytes_and_fixed_current_prize_windows(
    source: tuple[list[Row], list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = best_known_layout(1, OFFICIAL_ANY_PRIZE)
    assert one is not None
    monkeypatch.setattr(replay, "fixed_layouts", lambda: ((one,), ()))
    rows, _ = source
    # First 1093 wins require two mains + special, next 700 are general prizes.
    for year in range(96, 116):
        count = {114: 102, 115: 11}.get(year, 110)
        for serial in range(1, count + 1):
            day = date(year + 1911, 1, 1) + timedelta(days=serial - 1)
            if len(rows) < 1093:
                main, special = (1, 2, 7, 8, 9, 10), 3
            elif len(rows) < 1793:
                main, special = (1, 2, 3, 7, 8, 9), 10
            else:
                main, special = (1, 2, 7, 8, 9, 10), 11
            rows.append(_row(f"{year}{serial:06d}", day.isoformat(), main, special))
    db = tmp_path / "fixture.db"
    first = replay.render(replay.build_report(db)).encode()
    rows.reverse()
    assert replay.render(replay.build_report(db)).encode() == first
    report = json.loads(first)
    assert report["results_table"][0]["success_periods"] == 1793
    windows = report["descriptive_windows"]
    assert windows["last_1000"]["results_table"][0]["success_periods"] == 700
    assert windows["last_300"]["results_table"][0]["success_periods"] == 0


# The R1 study ran before the K11-K19 exchange search replaced these entries.
_R1_ANY_BEFORE_EXCHANGE: dict[int, tuple[str, Fraction]] = {
    11: ("searched_swap_climb", Fraction(13663175, 42950292)),
    12: ("searched_swap_climb", Fraction(29448607, 85900584)),
    13: ("searched_swap_climb", Fraction(15764711, 42950292)),
    14: ("searched_any", Fraction(11196617, 28633528)),
    15: ("searched_any", Fraction(35657185, 85900584)),
    16: ("searched_any", Fraction(1795517, 4090504)),
    17: ("searched_ranked", Fraction(449033, 976143)),
    18: ("searched_ranked", Fraction(1248643, 2603048)),
    19: ("searched_ranked", Fraction(43000345, 85900584)),
}


def test_all_catalog_pins_and_relabeling() -> None:
    primary, others = replay.fixed_layouts()
    assert supported_ticket_counts() == tuple(range(1, 55))
    assert len(primary) == 54
    assert len(others) == 18
    assert [(c.source, c.probability) for c in primary] == [
        _R1_ANY_BEFORE_EXCHANGE.get(k, EXPECTED_BEST_KNOWN[k][1]) for k in supported_ticket_counts()
    ]
    assert len(primary + others) == 72
    assert {(c.ticket_count, c.source, c.tickets) for c in primary + others} == {
        (k, c.source, c.tickets) for k in supported_ticket_counts() for c in layout_candidates(k)
    }
    rng = Random(649)
    for choice in primary + others:
        labels = rng.sample(range(1, 50), 49)
        renamed = [tuple(sorted(labels[i - 1] for i in ticket)) for ticket in choice.tickets]
        assert exact_win_probability(renamed, OFFICIAL_ANY_PRIZE) == choice.probability


def test_committed_report_probabilities_windows_and_both_holm_families() -> None:
    raw = _REPORT.read_bytes()
    assert sha256(raw).hexdigest() == (
        "d2afbb3b30a8b6833ae5c19c36fad49c99d434cae0ec06f2e1ee711a13e73387"
    )
    assert len(raw) < 250_000 and b"/Users/" not in raw
    report = json.loads(raw)
    primary, others = replay.fixed_layouts()
    catalog = [(c.ticket_count, c.source, c.tickets) for c in primary + others]
    assert report["catalog_sha256"] == canonical_sha256(json.loads(json.dumps(catalog)))
    summary = report["dataset_summary"]
    assert summary["first_draw_number"] == "96000001"
    assert summary["last_draw_number"] == summary["selection_end"] == "115000011"
    assert summary["holdout_or_later_rows_read"] == summary["formal_db_writes"] == 0
    assert summary["normalized_hashes_verified"] == summary["sql_rows_returned"] == 2093
    windows = report["descriptive_windows"]
    for window, n in ((report, 2093), (windows["last_1000"], 1000), (windows["last_300"], 300)):
        assert window["dataset_summary"]["evaluation_periods"] == n
        assert window["dataset_summary"]["missing_draws"] == 0
        best = window["results_table"]
        assert [r["K"] for r in best] == list(range(1, 55))
        rows = best + window["additional_candidates"]
        for row, choice in zip(rows, primary + others, strict=True):
            assert (row["K"], row["source"]) == (choice.ticket_count, choice.source)
            p = choice.probability
            iid = 1 - (1 - Fraction(7729, 249711)) ** choice.ticket_count
            hits = row["success_periods"]
            rate = Fraction(hits, n)
            assert row["evaluation_periods"] == n
            assert row["p_iid"] == float(iid)
            assert Fraction(row["p_layout_exact"]) == p
            assert row["p_layout"] == float(p)
            assert row["structure_gain"] == float(p - iid)
            assert row["actual_success_rate"] == float(rate)
            assert row["actual_minus_iid"] == float(rate - iid)
            assert row["prediction_gain"] == float(rate - p)
            assert row["p_two_sided"] == pytest.approx(
                binomial_two_sided_exact_p_value(n, hits, float(p)), abs=1e-10, rel=1e-10
            )
            assert row["p_upper"] == pytest.approx(binomial_upper_tail(n, hits, float(p)))
            assert row["p_lower"] == pytest.approx(binomial_lower_tail(n, hits, float(p)))
        for family, key in ((best, "p_holm"), (rows, "p_holm_all_candidates")):
            adjusted = holm_bonferroni_adjusted([r["p_two_sided"] for r in family])
            assert [r[key] for r in family] == pytest.approx(adjusted)


def test_live_search_update_does_not_change_either_r1_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = live_catalog.SEARCHED_LAYOUTS[11]
    candidate = entries[0]
    original_ticket = candidate.tickets[0]
    updated_ticket = tuple(sorted(number % 49 + 1 for number in original_ticket))
    assert updated_ticket != original_ticket
    updated_candidate = replace(candidate, tickets=(updated_ticket, *candidate.tickets[1:]))
    updated_search = dict(live_catalog.SEARCHED_LAYOUTS)
    updated_search[11] = (updated_candidate, *entries[1:])

    try:
        with monkeypatch.context() as patch:
            patch.setattr(live_catalog, "SEARCHED_LAYOUTS", updated_search)
            r1_catalog.best_known_layout.cache_clear()
            assert len(_r1_k1_to_k20()) == 20
            primary, others = replay.fixed_layouts()
            assert len(primary) == 54
            assert len(others) == 18
    finally:
        r1_catalog.best_known_layout.cache_clear()


def _r1_k1_to_k20() -> tuple[LayoutChoice, ...]:
    """K1-K20 straight from the frozen R1 catalog.

    The duplicate K1-K20 replay module was removed in favour of this study; it
    read exactly these entries, so the checks below keep its expectations.
    """
    layouts: list[LayoutChoice] = []
    for k in range(1, 21):
        choice = best_known_layout(k, OFFICIAL_ANY_PRIZE)
        assert choice is not None
        assert choice.ticket_count == k
        layouts.append(choice)
    return tuple(layouts)


def test_two_r1_studies_share_exact_k1_to_k20_expectations() -> None:
    biglotto_layouts = _r1_k1_to_k20()
    b649_primary, _ = replay.fixed_layouts()
    assert len(biglotto_layouts) == 20
    assert [choice.ticket_count for choice in b649_primary[:20]] == list(range(1, 21))
    for biglotto_choice, b649_choice in zip(biglotto_layouts, b649_primary[:20], strict=True):
        assert (
            biglotto_choice.ticket_count,
            biglotto_choice.source,
            biglotto_choice.tickets,
            biglotto_choice.probability,
        ) == (
            b649_choice.ticket_count,
            b649_choice.source,
            b649_choice.tickets,
            b649_choice.probability,
        )
