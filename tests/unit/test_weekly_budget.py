"""Exact optimization, cost-matched controls and selection-only weekly scoring."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from fractions import Fraction
from itertools import combinations_with_replacement, product
from math import prod
from pathlib import Path

import pytest
from tools import msa_weekly_budget as cli

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, exact_win_probability
from lottolab.application.holdout.promotion import canonical_sha256, draw_upper_bound
from lottolab.application.other_lottery_forward_variants import split_power_ticket
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.structural_forward_log import DrawOutcome
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.application.weekly_budget import (
    BIG,
    DAILY,
    GAMES,
    POWER,
    Game,
    Purchase,
    WeeklyPlan,
    layout,
    optimize,
)
from lottolab.research.weekly_budget_backtest import History, load_history, replay, wilson95


@pytest.mark.parametrize("game", GAMES)
def test_exact_catalog_matches_the_scored_tickets(game: Game) -> None:
    for k in range(1, game.max_k + 1):
        choice = layout(game, k)
        assert len(choice.tickets) == k
        if game == DAILY:
            exact = exact_t539_success_probability(choice.tickets)
        elif game == POWER:
            exact = exact_power_success(tuple(map(split_power_ticket, choice.tickets)))
        else:
            exact = exact_win_probability(choice.tickets, OFFICIAL_ANY_PRIZE)
        assert choice.probability == exact
    with pytest.raises(ValueError, match="unsupported"):
        layout(game, game.max_k + 1)


def _enumerate_misses(game: Game) -> dict[int, Fraction]:
    # Independent oracle: enumerate all multisets of K, ignoring permutations
    # of identical draw opportunities. No slot-by-slot dynamic programming.
    misses = [Fraction(1)] + [1 - layout(game, k).probability for k in range(1, game.max_k + 1)]
    best: dict[int, Fraction] = {}
    for counts in combinations_with_replacement(range(len(misses)), len(game.weekdays)):
        cost = sum(counts) * game.price
        miss = prod((misses[k] for k in counts), start=Fraction(1))
        best[cost] = min(best.get(cost, Fraction(1)), miss)
    return best


def test_every_budget_against_exhaustive_partitions_and_cross_game_spends() -> None:
    assert [(g.price, g.weekdays, g.max_k) for g in GAMES] == [
        (50, (1, 4), 10),
        (50, (0, 1, 2, 3, 4, 5), 20),
        (100, (0, 3), 9),
    ]
    big, daily, power = map(_enumerate_misses, GAMES)
    exact: dict[int, Fraction] = {}
    for a, b, c in product(big, daily, power):
        total = a + b + c
        exact[total] = max(exact.get(total, Fraction()), 1 - big[a] * daily[b] * power[c])
    for budget in range(0, 8801, 50):
        plan = optimize(budget)
        assert plan.spent == budget
        assert plan.probability == exact[budget]
        assert len({(b.game, b.weekday) for b in plan.purchases}) == len(plan.purchases)
        assert all(b.weekday in b.game.weekdays for b in plan.purchases)
        assert 1 - plan.probability == prod(
            (1 - layout(b.game, b.k).probability for b in plan.purchases), start=Fraction(1)
        )
        for game, misses in zip(GAMES, (big, daily, power), strict=True):
            single = optimize(budget, only=game)
            assert single.probability == 1 - min(m for cost, m in misses.items() if cost <= budget)
            assert all(b.game == game for b in single.purchases)


@pytest.mark.parametrize(
    ("budget", "counts", "chance"),
    [
        (100, (2,), Fraction(2034, 9139)),
        (300, (6,), Fraction(115742, 191919)),
        (500, (10,), Fraction(156697, 191919)),
        (1000, (19, 1), Fraction(1925295865, 1961515521)),
        (1500, (19, 11), Fraction(1955342426, 1961515521)),
        (2000, (19, 19, 2), Fraction(28132240802, 28141743087)),
        (3000, (19, 19, 19, 3), Fraction(1282506552816446465, 1282514379707967147)),
    ],
)
def test_acceptance_budgets(budget: int, counts: tuple[int, ...], chance: Fraction) -> None:
    best, big, daily, power = cli.compare(budget)
    assert best.plan == daily.plan
    assert best.plan.probability == chance
    assert best.plan.purchases == tuple(Purchase(DAILY, day, k) for day, k in enumerate(counts))
    assert best.plan.random_probability == 1 - (1 - Fraction(65621, 575757)) ** sum(counts)
    assert best.plan.expected_prize / best.plan.spent < big.plan.expected_prize / big.plan.spent
    assert big.gap > power.gap > daily.gap == 0


def test_budget_boundaries() -> None:
    assert optimize(49).probability == optimize(0).expected_prize == 0
    assert optimize(99).spent == 50
    assert optimize(99, only=POWER).spent == 0
    assert optimize(10**10).spent == 8800
    assert optimize(1000, only=POWER).purchases == (Purchase(POWER, 0, 9), Purchase(POWER, 3, 1))
    with pytest.raises(ValueError, match="budget"):
        optimize(-1)


def test_week_counts_once_and_drops_incomplete_weeks_before_scoring() -> None:
    monday = date(2024, 1, 1)
    # Two winning days, a missing Tuesday after a win, one wholly missing
    # week, then two misses and an off-schedule winning Sunday.
    win = DrawOutcome("113000001", (1, 2, 3, 4, 5), None)
    miss = DrawOutcome("113000002", (1, 7, 11, 12, 13), None)
    assert all(
        len(set(miss.main_numbers).intersection(t)) < 2
        for k in (2, 10)
        for t in layout(DAILY, k).tickets
    )
    rows = {0: win, 1: win, 7: win, 21: miss, 22: miss, 27: win}
    history: History = {DAILY: {monday + timedelta(days=i): d for i, d in rows.items()}}
    two_days = WeeklyPlan(1000, (Purchase(DAILY, 0, 10), Purchase(DAILY, 1, 10)), Fraction())
    first, second = replay([two_days, optimize(100)], history)
    assert first.missing_mondays == second.missing_mondays == (date(2024, 1, 8), date(2024, 1, 15))
    assert first.weeks == second.weeks == 2
    assert first.successes == second.successes == 1
    assert replay([optimize(100)], history)[0].weeks == 3


def test_general_prizes_and_power_second_zone_count_on_the_same_week() -> None:
    history: History = {
        BIG: {date(2024, 1, 2): DrawOutcome("113000001", (1, 2, 3, 40, 41, 42), 43)},
        POWER: {date(2024, 1, 1): DrawOutcome("113000001", (1, 31, 32, 33, 34, 35), 1)},
    }
    plans = [optimize(100, only=g) for g in (BIG, POWER)]
    assert [r.successes for r in replay(plans, history)] == [1, 1]
    history[POWER][date(2024, 1, 1)] = DrawOutcome("113000001", (1, 31, 32, 33, 34, 35), 2)
    assert [r.successes for r in replay(plans, history)] == [1, 0]


def test_wilson_interval_and_zero_trials() -> None:
    assert wilson95(50, 100) == pytest.approx((0.40383153, 0.59616847))
    for n in (1, 3, 4, 10, 916, 1008):
        # Floating endpoints may round (0.9999999999999999 on some platforms).
        assert wilson95(0, n)[0] == pytest.approx(0.0, abs=1e-12)
        assert wilson95(n, n)[1] == pytest.approx(1.0, abs=1e-12)
    with pytest.raises(ValueError):
        wilson95(0, 0)


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    database = tmp_path / "draws.db"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""CREATE TABLE draws(lottery_type TEXT, draw_number TEXT, draw_date TEXT,
                    main_numbers_json TEXT, special_numbers_json TEXT,
                    normalized_record_hash TEXT)""")
        for game in GAMES:
            cutoff = draw_upper_bound(game.lottery.value)
            assert cutoff is not None
            # Any attempt to decode a post-selection row fails.
            db.execute(
                "INSERT INTO draws VALUES (?, ?, 'bad', 'bad', 'bad', '')",
                (game.lottery.value, str(cutoff + 1)),
            )
            day = "2024-01-02" if game == BIG else "2024-01-01"
            main = list(range(1, 6 if game == DAILY else 7))
            special = [] if game == DAILY else [7]
            row = dict(
                lottery_type=game.lottery.value,
                draw_number="113000001",
                draw_date=day,
                main_numbers=main,
                special_numbers=special,
            )
            digest = canonical_sha256(json.loads(json.dumps(row)))
            db.execute(
                "INSERT INTO draws VALUES (?, ?, ?, ?, ?, ?)",
                (
                    game.lottery.value,
                    "113000001",
                    day,
                    json.dumps(main),
                    json.dumps(special),
                    digest,
                ),
            )
    return database


def test_cli_archive_is_capped_and_read_only(
    archive: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = archive.read_bytes()
    assert cli.main(["--budget", "100", "--database", str(archive), "--json"]) == 0
    assert before == archive.read_bytes()
    data = json.loads(capsys.readouterr().out)["results"][0]
    assert data["optimal"]["tickets_per_draw"]["DAILY_539"] == [2, 0, 0, 0, 0, 0]
    assert data["optimal"]["available_history"]["successes"] == 1
    assert data["optimal"]["common_weeks"]["weeks"] == 1
    assert data["BIG_LOTTO"]["optimal_minus_plan_pp"] == pytest.approx(16.083836)
    assert data["DAILY_539"]["estimated_gross_prize_twd"] == pytest.approx(55.83953)
    assert data["POWER_LOTTO"]["common_weeks"]["includes_theory"] is False
    assert cli.main(["--budget", "1000"]) == 0
    assert "98.1535%" in capsys.readouterr().out
    assert cli.main(["--budget", "-50"]) == 2


def test_rejects_changed_draw_and_out_of_bounds_input(archive: Path) -> None:
    history = load_history(archive)
    history[DAILY][date(2024, 1, 1)] = DrawOutcome("199000001", (1, 2, 3, 4, 5), None)
    with pytest.raises(ValueError, match="selection"):
        replay([optimize(100)], history)
    with closing(sqlite3.connect(archive)) as db, db:
        db.execute("UPDATE draws SET normalized_record_hash = 'changed'")
    with pytest.raises(ValueError, match="hash mismatch"):
        load_history(archive)
