"""Synthetic draws only. The committed report is checked with independent oracles."""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import date, timedelta
from fractions import Fraction
from math import comb
from pathlib import Path

import pytest

from lottolab.application.other_lottery_layout_search import BestKnown
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.domain.draws import Draw, LotteryType
from lottolab.research import p638_full_history_best_known_backtest_r2 as replay
from lottolab.research.other_lottery_bounds_r1 import POWER, disjoint_optimum
from lottolab.research.p638_k10_k20_layout_search_r1 import layout_probability_parts
from lottolab.research.p638_k10_k20_layout_search_r2 import coverage

_REPORT = (
    Path(__file__).resolve().parents[2]
    / "docs/research/p638-full-history-best-known-backtest-r2.json"
)
_OUTCOMES = 8 * comb(38, 6)


def _holm(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=values.__getitem__)
    adjusted = [0.0] * len(values)
    running = 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (len(values) - rank) * values[index]))
        adjusted[index] = running
    return adjusted


def test_layouts_cover_k1_to_k9_with_three_exact_counters() -> None:
    layouts = replay.fixed_layouts()
    assert tuple(layouts) == replay.COUNTS == tuple(range(1, 10))
    for count, (tickets, probability, source) in layouts.items():
        assert len(tickets) == count
        assert exact_power_success(tickets) == probability
        assert layout_probability_parts(tickets).total == probability
        assert Fraction(coverage(tickets).wins, _OUTCOMES) == probability
        assert probability >= 1 - (1 - replay.SINGLE) ** count
        if count <= 6:
            assert source == "disjoint"
            assert probability == Fraction(disjoint_optimum(POWER, count), _OUTCOMES)
            assert len({n for numbers, _ in tickets for n in numbers}) == 6 * count
            assert len({zone for _, zone in tickets}) == count


def test_single_ticket_rate_from_first_principles() -> None:
    hits = [comb(6, i) * comb(32, 6 - i) for i in range(7)]
    single = Fraction(8 * sum(hits[3:]) + sum(hits[1:3]), _OUTCOMES)
    assert replay.SINGLE == single == Fraction(15490, 131461)


def test_catalog_change_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    real = replay.best_known_power

    def changed(count: int) -> BestKnown[tuple[tuple[int, ...], int]] | None:
        best = real(count)
        if best is None or count != 2:
            return best
        tickets = (((1, 2, 3, 4, 5, 6), 1), ((7, 8, 9, 10, 11, 13), 2))
        return BestKnown(tickets, exact_power_success(tickets), "disjoint")

    monkeypatch.setattr(replay, "best_known_power", changed)
    with pytest.raises(ValueError, match="pinned run"):
        replay.fixed_layouts()


def test_direct_scorer_matches_the_r1_scorer_on_random_draws() -> None:
    rng = random.Random(20261213)
    layouts = replay.fixed_layouts()
    for serial in range(1, 400):
        numbers = tuple(sorted(rng.sample(range(1, 39), 6)))
        draw = Draw(LotteryType.POWER_LOTTO, f"113{serial:06d}", numbers, rng.randint(1, 8))
        for tickets, _, _ in layouts.values():
            outcome = replay.score_draw(draw, tickets)
            assert (outcome is not replay.Outcome.MISS) == replay.direct_win(draw, tickets)


def test_committed_report_matches_catalog_and_independent_checks() -> None:
    raw = _REPORT.read_bytes()
    assert len(raw) < 200_000 and b"/Users/" not in raw
    report = json.loads(raw)
    layouts = replay.fixed_layouts()
    assert report["catalog_sha256"] == replay.CATALOG_SHA256
    summary = report["dataset_summary"]
    assert summary["holdout_or_later_rows_read"] == summary["formal_db_writes"] == 0
    assert summary["missing_draws"] == 0
    assert summary["evaluation_periods"] == summary["expected_periods"] == 1833
    rows = report["results"]
    assert [row["K"] for row in rows] == list(replay.COUNTS)
    for name, window in report["windows"].items():
        table = [row["windows"][name] for row in rows]
        assert _holm([row["p_two_sided"] for row in table]) == [row["p_holm"] for row in table]
        for row in table:
            assert row["evaluation_periods"] == window["evaluation_periods"]
    for row in rows:
        k = row["K"]
        tickets, probability, _ = layouts[k]
        assert row["layout_sha256"] == replay.layout_sha256(tickets)
        assert Fraction(row["p_layout"]["exact"]) == probability
        iid = 1 - (1 - replay.SINGLE) ** k
        assert Fraction(row["p_iid"]["exact"]) == iid
        full = row["windows"]["full_selection"]
        n = full["evaluation_periods"]
        assert (
            full["success_periods"]
            == full["main_success_periods"] + full["zone2_increment_periods"]
        )
        assert full["actual_success_rate"] == full["success_periods"] / n
        assert full["prediction_gain"] == float(Fraction(full["success_periods"], n) - probability)
        assert 0 <= full["p_two_sided"] <= full["p_holm"] <= 1
    # K8 uses the same layout as R1, so it must repeat R1's full-selection count.
    r1 = json.loads(_REPORT.with_name("p638-full-history-layout-backtest-r1.json").read_bytes())
    r1_k8 = next(item for item in r1["results"] if item["K"] == 8)
    assert r1_k8["layout_sha256"] == rows[7]["layout_sha256"]
    for key in ("success_periods", "main_success_periods", "evaluation_periods"):
        assert r1_k8["windows"]["full_selection"][key] == rows[7]["windows"]["full_selection"][key]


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
    db.execute("INSERT INTO draws VALUES ('POWER_LOTTO', '114000066', 'x', 'x', 'x')")

    def connect(name: str, *, uri: bool) -> sqlite3.Connection:
        assert uri and name == database.resolve().as_uri() + "?mode=ro&immutable=1"
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    return db


def test_windows_and_scoring_on_synthetic_draws(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "synthetic.db"
    _synthetic_selection(monkeypatch, database)
    report = json.loads(json.dumps(replay.build_report(database)))
    assert report["dataset_summary"]["holdout_or_later_rows_read"] == 0
    first = report["results"][0]
    assert first["K"] == 1
    for name, n in (("full_selection", 1833), ("last_1000", 1000), ("last_300", 300)):
        row = first["windows"][name]
        # The K=1 ticket is 1-6 with zone 1, the synthetic draw itself.
        assert row["success_periods"] == row["main_success_periods"] == n
        assert row["evaluation_periods"] == n
        assert report["windows"][name]["evaluation_periods"] == n
