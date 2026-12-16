"""Turn the weekly any-prize budget plan (#707) into dated tickets to buy.

``weekly_budget.optimize`` picks how many tickets each regular draw of a
Monday-Sunday week gets. This module lays that plan onto real dates, prints the
exact catalog tickets for every draw, and recomposes the week's probability of
at least one prize (普獎 included) from the per-draw probabilities, so it can be
checked against the optimizer's own value. It reads no draw history and
invents no tickets: every ticket is ``weekly_budget.layout(game, k)``.

Proof status of each layout (any official prize):

* Big Lotto K1-K10: proven optimum (``layout_win_probability``).
* 539 K1-K7 and Power Lotto K1-K6: proven optimum (disjoint layouts,
  ``other_lottery_bounds_r1``).
* 539 K8-K10: proven by exhaustive enumeration
  (``t539_k8_k10_exhaustive_optimum_r1``, ``t539_k9_exhaustive_optimum_r1``).
* Power Lotto K7-K8: proven by exhaustive enumeration
  (``p638_k7_k9_optimality_r1``).
* Power Lotto K9: best known only. Its proven ceiling is 2610143/3155064
  (``p638_k9_tree_bound_r1``), 0.7885 pp above the catalog layout.

``forward_records`` writes one pre-draw record per purchased draw in the
settlement shape read by the forward scoreboard (PR #679): status
``OUTCOME_UNAVAILABLE`` until a settled record with the same key replaces it.
Each budget is its own forecast stream, so several budgets can share a draw.
A record must be made before 20:00 Taipei time on its draw date
(``require_pre_draw``); ``weekly_plan_settlement`` re-checks this when it settles.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from fractions import Fraction
from math import prod
from typing import Final, Literal
from zoneinfo import ZoneInfo

from lottolab.application.layout_win_probability import (
    POWER_K9_UPPER_BOUND as POWER_K9_UPPER_BOUND,
)
from lottolab.application.layout_win_probability import (
    LayoutLottery,
    big_lotto_proven_optimum,
    layout_win_probability,
)
from lottolab.application.other_lottery_forward_variants import split_power_ticket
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

type LayoutStatus = Literal["PROVEN_OPTIMUM", "BEST_KNOWN"]

# Exhaustive-enumeration optima pinned from the research certificates under
# docs/research/matrix-native-results/ (a test re-reads them).
_EXHAUSTIVE_OPTIMA: Final[Mapping[tuple[Game, int], Fraction]] = {
    (DAILY, 8): Fraction(432632, 575757),
    (DAILY, 9): Fraction(150244, 191919),
    (DAILY, 10): Fraction(156697, 191919),
    (POWER, 7): Fraction(1319525, 1840454),
    (POWER, 8): Fraction(725988, 920227),
}
_LAYOUT_LOTTERY: Final[Mapping[Game, LayoutLottery]] = {DAILY: "DAILY_539", POWER: "POWER_LOTTO"}

STRATEGY_ID: Final = "weekly_any_prize_budget"
# v2: 539 K11-K20 enter the optimizer and the R3 searched catalog applies.
STRATEGY_VERSION: Final = "weekly-budget-539k20-r3-catalog-v2"
FORECAST_STREAM_ID: Final = "weekly_any_prize_budget"
RECORD_STATUS: Final = "OUTCOME_UNAVAILABLE"
TAIPEI: Final = ZoneInfo("Asia/Taipei")
# Same cutoff as tools/msa_forward_next.py: sales close at 20:00 on the draw date.
DRAW_CUTOFF: Final = time(20, 0)


class LateRecordError(ValueError):
    """A forward record was made at or after its draw's cutoff."""


def forecast_stream_id(budget: int) -> str:
    """One forecast stream per weekly budget, so budgets never share a record key."""
    return f"{FORECAST_STREAM_ID}_{budget}twd"


def draw_cutoff(draw_date: date) -> datetime:
    return datetime.combine(draw_date, DRAW_CUTOFF, TAIPEI)


def require_pre_draw(recorded_at: datetime, draw_date: date) -> None:
    """Reject a record time that is not strictly before the draw's 20:00 Taipei cutoff."""
    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
        raise ValueError("record time must be timezone-aware")
    if recorded_at >= draw_cutoff(draw_date):
        raise LateRecordError(
            f"record time {recorded_at.isoformat()} is not before the {draw_date} draw "
            "(20:00 Taipei)"
        )


def proven_optimum(game: Game, k: int) -> Fraction | None:
    """Certified best any-prize probability for ``k`` tickets, or None if unproven."""
    if game == BIG:
        return big_lotto_proven_optimum(k)
    pinned = _EXHAUSTIVE_OPTIMA.get((game, k))
    if pinned is not None:
        return pinned
    ceiling = layout_win_probability(_LAYOUT_LOTTERY[game], k)
    return ceiling.ceiling if ceiling.ceiling_kind == "PROVEN_OPTIMUM" else None


def layout_status(game: Game, k: int) -> LayoutStatus:
    """Whether the catalog layout the optimizer uses is a proven optimum."""
    optimum = proven_optimum(game, k)
    if optimum is None:
        return "BEST_KNOWN"
    if layout(game, k).probability != optimum:
        raise ValueError(f"{game.lottery} K={k} catalog layout is below its proven optimum")
    return "PROVEN_OPTIMUM"


@dataclass(frozen=True, slots=True)
class Ticket:
    main_numbers: tuple[int, ...]
    special_number: int | None  # Power Lotto zone-two number


@dataclass(frozen=True, slots=True)
class DrawPurchase:
    """One regular draw of the week, with the tickets to buy (possibly none)."""

    draw_date: date
    game: Game
    tickets: tuple[Ticket, ...]
    probability: Fraction
    status: LayoutStatus | None
    expected_prize: Fraction

    @property
    def cost(self) -> int:
        return self.game.price * len(self.tickets)


@dataclass(frozen=True, slots=True)
class WeekPurchasePlan:
    week_start: date
    plan: WeeklyPlan
    draws: tuple[DrawPurchase, ...]

    @property
    def purchases(self) -> tuple[DrawPurchase, ...]:
        return tuple(draw for draw in self.draws if draw.tickets)

    @property
    def week_probability(self) -> Fraction:
        """Recomposed from the per-draw probabilities of the listed tickets."""
        return 1 - prod((1 - draw.probability for draw in self.draws), start=Fraction(1))


def week_monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _tickets(game: Game, k: int) -> tuple[Ticket, ...]:
    if k == 0:
        return ()
    rows = layout(game, k).tickets
    if game == POWER:
        return tuple(Ticket(main, zone) for main, zone in map(split_power_ticket, rows))
    return tuple(Ticket(tuple(row), None) for row in rows)


def build_week_plan(budget: int, any_day_of_week: date) -> WeekPurchasePlan:
    """Every regular draw of the week, in date order, with #707's ticket counts."""
    monday = week_monday(any_day_of_week)
    plan = optimize(budget)
    counts = {(bet.game, bet.weekday): bet.k for bet in plan.purchases}
    slots = sorted(
        ((day, index, game) for index, game in enumerate(GAMES) for day in game.weekdays),
        key=lambda slot: (slot[0], slot[1]),
    )
    draws: list[DrawPurchase] = []
    for day, _, game in slots:
        k = counts.get((game, day), 0)
        single = WeeklyPlan(0, (Purchase(game, day, k),), Fraction()) if k else None
        draws.append(
            DrawPurchase(
                draw_date=monday + timedelta(days=day),
                game=game,
                tickets=_tickets(game, k),
                probability=layout(game, k).probability if k else Fraction(),
                status=layout_status(game, k) if k else None,
                expected_prize=single.expected_prize if single else Fraction(),
            )
        )
    return WeekPurchasePlan(monday, plan, tuple(draws))


def _canonical_json(value: object) -> str:
    return json.dumps(
        json.loads(json.dumps(value, allow_nan=False)),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def strategy_parameters(budget: int) -> dict[str, object]:
    return {"budget_twd": budget, "optimizer": "weekly_budget.optimize"}


def strategy_version_hash(budget: int) -> str:
    """Same digest the scoreboard derives from strategy_version and parameters."""
    identity = {"strategy_version": STRATEGY_VERSION, "parameters": strategy_parameters(budget)}
    return _sha256(_canonical_json(identity))


def forward_records(
    week: WeekPurchasePlan,
    draw_numbers: Mapping[tuple[str, date], str],
    *,
    recorded_at: str,
    source_commit: str | None,
    numbering_projection_starts: Mapping[str, tuple[str, date]] | None = None,
) -> list[dict[str, object]]:
    """Pre-draw records, one per purchased draw, keyed like the forward scoreboard."""
    budget = week.plan.budget
    version_hash = strategy_version_hash(budget)
    records: list[dict[str, object]] = []
    for draw in week.purchases:
        lottery = draw.game.lottery.value
        number = draw_numbers[(lottery, draw.draw_date)]
        if not number.isascii() or not number.isdecimal():
            raise ValueError(f"draw number for {lottery} {draw.draw_date} must be digits")
        require_pre_draw(datetime.fromisoformat(recorded_at), draw.draw_date)
        tickets: list[dict[str, object]] = []
        for position, ticket in enumerate(draw.tickets, start=1):
            entry: dict[str, object] = {
                "ticket_id": f"{lottery}-{number}-{STRATEGY_ID}-{budget}-{position}",
                "strategy_id": STRATEGY_ID,
                "strategy_version": STRATEGY_VERSION,
                "strategy_parameters": strategy_parameters(budget),
                "strategy_version_hash": version_hash,
                "position": position,
                "main_numbers": list(ticket.main_numbers),
            }
            if ticket.special_number is not None:
                entry["special_number"] = ticket.special_number
            tickets.append(entry)
        probability = draw.probability
        record: dict[str, object] = {
            "key": {
                "lottery_type": lottery,
                "target_draw_number": number,
                "forecast_stream_id": forecast_stream_id(budget),
                "version": 1,
            },
            "status": RECORD_STATUS,
            "target_draw_date": draw.draw_date.isoformat(),
            "draw_date": None,
            "recorded_at": recorded_at,
            "source_commit": source_commit,
            "week_start": week.week_start.isoformat(),
            "layout_status": draw.status,
            "ticket_count": len(tickets),
            "repeated_ticket_count": 0,
            "archived_tickets": tickets,
            "exact_portfolio_probability": {
                "numerator": str(probability.numerator),
                "denominator": str(probability.denominator),
            },
            "any_prize": None,
            "tickets": [],
        }
        if numbering_projection_starts is not None:
            try:
                start_number, start_date = numbering_projection_starts[lottery]
            except KeyError as error:
                raise ValueError(f"missing numbering projection start for {lottery}") from error
            record["numbering_basis"] = "SCHEDULE_PROJECTED"
            record["numbering_projection_start"] = {
                "draw_number": start_number,
                "draw_date": start_date.isoformat(),
            }
        record["settlement_sha256"] = _sha256(_canonical_json(record))
        records.append(record)
    return records
