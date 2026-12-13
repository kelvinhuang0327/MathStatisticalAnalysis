"""Selection boundaries, official scoring and inference on synthetic Big Lotto data."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import date, timedelta
from fractions import Fraction
from math import comb
from pathlib import Path

import pytest

from lottolab.application import biglotto_layout_catalog as catalog
from lottolab.application.holdout import promotion
from lottolab.research import biglotto_full_history_layout_backtest_r1 as replay
from lottolab.research import biglotto_layout_catalog_r1 as r1_catalog
from lottolab.research.other_lottery_layout_historical_backtest_r1 import DrawRecord

_TICKET = (1, 2, 3, 4, 5, 6)
_OTHER = (7, 8, 9, 10, 11, 12)


@pytest.fixture
def synthetic_db(monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE source (game TEXT, issue TEXT, day TEXT, balls TEXT)")
    db.execute(
        """
        CREATE VIEW draws AS
        SELECT game AS lottery_type, issue AS draw_number, day AS draw_date,
               CASE WHEN balls = 'trap' THEN abs(-9223372036854775808)
                    ELSE balls END AS main_numbers_json,
               '[49]' AS special_numbers_json FROM source
        """
    )
    ends = (104, 105, 104, 105, 104, 104, 108, 108, 109, 111,
            108, 108, 112, 112, 114, 114, 116, 118, 118, 11)
    rows = [
        (f"{year}{i + 1:06d}", (date(year + 1911, 1, 1) + timedelta(days=i)).isoformat())
        for year, last in enumerate(ends, 96)
        for i in range(last)
    ]
    db.executemany(
        "INSERT INTO source VALUES ('BIG_LOTTO', ?, ?, '[1,2,3,4,5,6]')", reversed(rows)
    )

    def connect(database: str, *, uri: bool) -> sqlite3.Connection:
        assert uri and database.endswith("?mode=ro&immutable=1")
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    return db


def test_sql_caps_before_projection_and_orders_by_integer(
    synthetic_db: sqlite3.Connection, tmp_path: Path
) -> None:
    synthetic_db.executemany(
        "INSERT INTO source VALUES (?, ?, 'invalid', 'trap')",
        [
            ("DAILY_539", "96000001"),
            ("BIG_LOTTO", "115000012"),
            ("BIG_LOTTO", "116000001"),
            ("BIG_LOTTO", "99000001x"),
            ("BIG_LOTTO", "99000001\x00x"),
            ("BIG_LOTTO", "099000001"),
        ],
    )
    trace: list[str] = []
    synthetic_db.set_trace_callback(trace.append)
    draws, audit = replay.load_selection(tmp_path / "synthetic.db")
    assert "PRAGMA query_only = ON" in trace
    selects = [q for q in trace if "SELECT" in q]
    assert len(selects) == 1
    assert "CAST(draw_number AS INTEGER) <= 115000011" in selects[0]
    assert "lottery_type = 'BIG_LOTTO'" in selects[0]
    assert len(draws) == audit["sql_rows_returned"] == audit["evaluation_periods"] == 2093
    assert audit["first_draw_number"] == "96000001"
    assert audit["selection_end"] == audit["last_draw_number"] == "115000011"
    assert audit["missing_draws"] == 0
    assert audit["formal_db_writes"] == audit["holdout_or_later_rows_read"] == 0
    assert [r.draw_number for r in draws[417:419]] == ["99000105", "100000001"]


@pytest.mark.parametrize("end", [None, 115000010, 115000012])
def test_changed_bound_fails_before_open(
    end: int | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def limit(game: str, mode: promotion.DrawReadMode) -> int | None:
        assert game == "BIG_LOTTO" and mode is promotion.DrawReadMode.EXPERIMENT
        return end

    monkeypatch.setattr(replay, "draw_upper_bound", limit)
    with pytest.raises(ValueError, match="selection end"):
        replay.load_selection(tmp_path / "absent.db")


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("DELETE FROM source WHERE issue='99000105'", "1 missing"),
        ("INSERT INTO source SELECT * FROM source WHERE issue='96000001'", "duplicate"),
        ("UPDATE source SET day='2007-01-01' WHERE issue='96000002'", "nonchronological"),
    ],
)
def test_invalid_history_rejected(
    synthetic_db: sqlite3.Connection, tmp_path: Path, sql: str, error: str
) -> None:
    synthetic_db.execute(sql)
    with pytest.raises(ValueError, match=error):
        replay.load_selection(tmp_path / "synthetic.db")


def test_any_prize_includes_three_main_and_two_plus_special() -> None:
    draw = DrawRecord("96000001", "2007-01-02", (1, 2, 3, 7, 8, 15), 9)
    assert replay.wins((_TICKET,), draw)  # three main, no special
    assert replay.wins((_OTHER,), draw)  # two main plus special
    assert replay.wins((_TICKET, _OTHER), draw) is True
    assert not replay.wins((_OTHER,), replace(draw, special_number=49))
    assert not replay.wins(((7, 9, 10, 11, 12, 13),), draw)
    assert replay.wins((_OTHER, _TICKET), replace(draw, special_number=49))


def test_full_family_against_direct_masses_and_independent_holm() -> None:
    layouts = replay.fixed_layouts()
    assert [c.ticket_count for c in layouts] == list(range(1, 21))
    assert all(c.definition == "OFFICIAL_ANY_PRIZE" for c in layouts)
    draws = [
        DrawRecord(f"9600000{i}", f"2007-01-0{i}", (1, 2, 3, 7, 8, 9), 49)
        for i in range(1, 5)
    ]
    rows = json.loads(json.dumps(replay.results_table(layouts, draws)))
    assert [r["K"] for r in rows] == list(range(1, 21))
    assert rows[1]["success_periods"] == 4  # two winning tickets per period
    raw: list[Fraction] = []
    for choice, row in zip(layouts, rows, strict=True):
        p = choice.probability
        iid = 1 - (1 - Fraction(7729, 249711)) ** choice.ticket_count
        hits = row["success_periods"]
        assert row["evaluation_periods"] == 4
        assert row["p_iid"] == float(iid)
        assert row["p_layout"] == float(p)
        assert row["structure_gain_pp"] == float(100 * (p - iid))
        assert row["prediction_gain_pp"] == float(100 * (Fraction(hits, 4) - p))
        masses = [comb(4, i) * p**i * (1 - p) ** (4 - i) for i in range(5)]
        raw.append(sum((mass for mass in masses if mass <= masses[hits]), Fraction(0)))
        assert row["p_two_sided"] == float(raw[-1])
    # At each distinct threshold, count every hypothesis still at risk, including ties.
    for row, p in zip(rows, raw, strict=True):
        adjusted = max(t * sum(x >= t for x in raw) for t in raw if t <= p)
        assert row["p_holm"] == float(min(1, adjusted))
    assert 0 < rows[0]["p_holm"] < 1


def test_catalog_rejects_changed_tickets(monkeypatch: pytest.MonkeyPatch) -> None:
    original = r1_catalog.best_known_layout

    def changed(k: int, definition: catalog.WinDefinition) -> catalog.LayoutChoice | None:
        choice = original(k, definition)
        if k == 1 and choice is not None:
            return replace(choice, tickets=(_OTHER,))
        return choice

    monkeypatch.setattr(r1_catalog, "best_known_layout", changed)
    with pytest.raises(ValueError, match="catalog tickets"):
        replay.fixed_layouts()
