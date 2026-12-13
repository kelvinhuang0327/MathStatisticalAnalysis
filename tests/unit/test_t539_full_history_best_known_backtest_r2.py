"""Synthetic draws only. The committed report is checked against the catalog."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path

import pytest

from lottolab.application.other_lottery_layout_search import BestKnown
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research import t539_full_history_best_known_backtest_r2 as replay

_REPORT = (
    Path(__file__).resolve().parents[2]
    / "docs"
    / "research"
    / "t539-full-history-best-known-backtest-r2.json"
)


def test_layouts_cover_k1_to_k20_with_exact_probabilities() -> None:
    layouts = replay.fixed_layouts()
    assert tuple(layouts) == replay.COUNTS == tuple(range(1, 21))
    for count, (tickets, probability, source) in layouts.items():
        assert len(tickets) == count
        assert exact_t539_success_probability(tickets) == probability
        assert probability >= 1 - (1 - replay.SINGLE) ** count
        if count <= 7:
            assert source == "disjoint"
            assert len({n for ticket in tickets for n in ticket}) == 5 * count


def test_catalog_change_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    real = replay.best_known_t539

    def changed(count: int) -> BestKnown[tuple[int, ...]] | None:
        best = real(count)
        if best is None or count != 3:
            return best
        tickets = ((1, 2, 3, 4, 5), (6, 7, 8, 9, 10), (11, 12, 13, 14, 16))
        return BestKnown(tickets, exact_t539_success_probability(tickets), "disjoint")

    monkeypatch.setattr(replay, "best_known_t539", changed)
    with pytest.raises(ValueError, match="pinned run"):
        replay.fixed_layouts()


def test_committed_report_matches_the_pinned_catalog() -> None:
    report = json.loads(_REPORT.read_text(encoding="utf-8"))
    layouts = replay.fixed_layouts()
    assert report["catalog_sha256"] == replay.CATALOG_SHA256
    assert report["p_layout_exact"] == {str(k): str(v[1]) for k, v in layouts.items()}
    summary = report["dataset_summary"]
    assert summary["holdout_or_later_rows_read"] == summary["formal_db_writes"] == 0
    rows = report["results_table"]
    assert [row["K"] for row in rows] == list(replay.COUNTS)
    for row in rows:
        n = row["evaluation_periods"]
        assert n == summary["evaluation_periods"]
        assert row["actual_success_rate"] == row["success_periods"] / n
        assert 0 <= row["p_two_sided"] <= row["p_holm"] <= 1


@pytest.fixture
def memory_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
        "main_numbers_json TEXT, special_numbers_json TEXT)"
    )

    def connect(database: str, *, uri: bool) -> sqlite3.Connection:
        assert uri and database.endswith("?mode=ro&immutable=1")
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    try:
        yield db
    finally:
        db.close()


def test_windows_and_scoring_on_synthetic_draws(
    memory_db: sqlite3.Connection, tmp_path: Path
) -> None:
    # Every draw shares 1 and 2 with the K=1 ticket, so K=1 wins each period.
    rows: list[tuple[str, str, str]] = []
    for year in range(96, 116):
        for serial in range(1, 103 if year == 115 else 81):
            day = date(year + 1911, 1, 1) + timedelta(days=serial - 1)
            rows.append((f"{year}{serial:06d}", day.isoformat(), "[1,2,30,35,39]"))
    memory_db.executemany("INSERT INTO draws VALUES ('DAILY_539', ?, ?, ?, '[]')", reversed(rows))
    first_ticket = replay.fixed_layouts()[1][0][0]
    assert {1, 2} <= set(first_ticket)
    report = json.loads(json.dumps(replay.build_report(tmp_path / "synthetic.db")))
    windows = report["descriptive_windows"]
    for window, n in ((report, 1622), (windows["last_1500"], 1500), (windows["last_500"], 500)):
        table = window["results_table"]
        assert [row["K"] for row in table] == list(replay.COUNTS)
        first = table[0]
        assert first["evaluation_periods"] == first["success_periods"] == n
        layout = Fraction(report["p_layout_exact"]["1"])
        assert first["prediction_gain"] == float(1 - layout)
