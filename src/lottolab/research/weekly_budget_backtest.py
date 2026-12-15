"""Replay fixed weekly plans with current prize rules over the visible draw archive."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction
from math import sqrt
from pathlib import Path
from statistics import NormalDist

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    canonical_sha256,
    draw_upper_bound,
    visible_history,
)
from lottolab.application.holdout.read_guard import guard_draw_read
from lottolab.application.structural_forward_log import DrawOutcome, portfolio_won
from lottolab.application.weekly_budget import GAMES, Game, WeeklyPlan, layout
from lottolab.domain.lottery_rules import LOTTERY_RULE_CONTRACTS
from lottolab.research.other_lottery_layout_historical_backtest_r1 import open_readonly_database

type History = dict[Game, dict[date, DrawOutcome]]


def _read_game(db: sqlite3.Connection, game: Game) -> dict[date, DrawOutcome]:
    end = draw_upper_bound(game.lottery.value, DrawReadMode.EXPERIMENT)
    if end is None:
        raise ValueError(f"no experiment limit for {game.lottery}")
    records = db.execute(
        """
        SELECT draw_number, draw_date, main_numbers_json, special_numbers_json,
               normalized_record_hash
        FROM draws
        WHERE lottery_type = ? AND CAST(draw_number AS INTEGER) <= ?
          AND typeof(draw_number) = 'text' AND length(draw_number) IN (8, 9)
          AND instr(draw_number, char(0)) = 0 AND draw_number NOT GLOB '*[^0-9]*'
          AND substr(draw_number, 1, 1) <> '0' AND substr(draw_number, -6) <> '000000'
        ORDER BY CAST(draw_number AS INTEGER)
        """,
        (game.lottery.value, end),
    ).fetchall()
    guard_draw_read(
        game.lottery.value,
        [record[0] for record in records],
        entry_point=f"{__name__}.load_history",
    )
    rules = LOTTERY_RULE_CONTRACTS[game.lottery]
    draws: dict[date, DrawOutcome] = {}
    last_day, last_issue = date.min, 0
    for issue, day_text, main_json, special_json, digest in records:
        day = date.fromisoformat(day_text)
        main: list[int] = json.loads(main_json)
        special: list[int] = json.loads(special_json)
        if (
            day.isoformat() != day_text
            or day.year != 1911 + int(issue[:-6])
            or day <= last_day
            or int(issue) <= last_issue
            or type(main) is not list
            or type(special) is not list
            or len(main) != rules.main_number_count
            or len(special) != rules.special_number_count
            or any(type(n) is not int or not 1 <= n <= rules.main_number_max for n in main)
            or main != sorted(set(main))
            or any(type(n) is not int or not 1 <= n <= rules.special_number_max for n in special)
            or (not rules.main_special_overlap_allowed and set(main).intersection(special))
        ):
            raise ValueError(f"invalid draw for {game.lottery} at {issue}")
        record = {
            "lottery_type": game.lottery.value,
            "draw_number": issue,
            "draw_date": day_text,
            "main_numbers": main,
            "special_numbers": special,
        }
        if canonical_sha256(json.loads(json.dumps(record))) != digest:
            raise ValueError(f"draw hash mismatch for {game.lottery} at {issue}")
        draws[day] = DrawOutcome(issue, tuple(main), special[0] if special else None)
        last_day, last_issue = day, int(issue)
    if not draws:
        raise ValueError(f"no visible draws for {game.lottery}")
    return draws


def load_history(database: Path) -> History:
    """Read a single immutable snapshot, capping each lottery in SQL."""
    with closing(open_readonly_database(database)) as db:
        return {game: _read_game(db, game) for game in GAMES}


def wilson95(successes: int, weeks: int) -> tuple[float, float]:
    """Two-sided 95% Wilson score interval for a weekly Bernoulli rate."""
    if not 0 <= successes <= weeks or weeks == 0:
        raise ValueError("invalid weekly counts")
    z = NormalDist().inv_cdf(0.975)
    # The closed forms avoid platform-dependent rounding at 0 and 1.
    if successes == 0:
        return 0.0, z**2 / (weeks + z**2)
    if successes == weeks:
        return weeks / (weeks + z**2), 1.0
    p = successes / weeks
    center = successes + z**2 / 2
    radius = z * sqrt(weeks * p * (1 - p) + z**2 / 4)
    return max(0.0, (center - radius) / (weeks + z**2)), min(
        1.0, (center + radius) / (weeks + z**2)
    )


@dataclass(frozen=True, slots=True)
class Replay:
    first_monday: date
    last_monday: date
    missing_mondays: tuple[date, ...]
    weeks: int
    successes: int

    @property
    def rate(self) -> Fraction:
        return Fraction(self.successes, self.weeks)


def replay(plans: Sequence[WeeklyPlan], history: History) -> tuple[Replay, ...]:
    """Use the identical weeks for every supplied plan.

    Only require draws purchased in advance. Ignore holiday extras. Trim the
    edges to weeks where all purchased dates fall inside each game's archive.
    Count every interior gap, including wholly absent weeks. A missing draw
    excludes the whole week even if an earlier draw already won.
    """
    slots = {(b.game, b.weekday) for plan in plans for b in plan.purchases}
    if not slots:
        raise ValueError("no scheduled purchases")
    # Callers can also supply an in-memory history. Apply the same gate to it.
    for game in {g for g, _ in slots}:
        visible_history(
            game.lottery.value, [d.draw_id for d in history[game].values()], DrawReadMode.EXPERIMENT
        )
    first = max(min(history[g]) - timedelta(days=d) for g, d in slots)
    last = min(max(history[g]) - timedelta(days=d) for g, d in slots)
    first += timedelta(days=(-first.weekday()) % 7)
    last -= timedelta(days=last.weekday())
    wins = [0] * len(plans)
    missing: list[date] = []
    weeks = 0
    for offset in range(0, (last - first).days + 1, 7):
        monday = first + timedelta(days=offset)
        if any(monday + timedelta(days=d) not in history[g] for g, d in slots):
            missing.append(monday)
            continue
        weeks += 1
        for index, plan in enumerate(plans):
            wins[index] += any(
                portfolio_won(
                    b.game.lottery.value,
                    layout(b.game, b.k).tickets,
                    history[b.game][monday + timedelta(days=b.weekday)],
                )
                for b in plan.purchases
            )
    if not weeks:
        raise ValueError("no complete weeks for the selected purchases")
    return tuple(Replay(first, last, tuple(missing), weeks, count) for count in wins)
