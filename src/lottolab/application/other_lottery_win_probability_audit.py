"""Exact win-probability audit and layout table for 539 and Power Lotto (plan task P4).

The Big Lotto audit (``biglotto_win_probability_audit``) answers how likely a
portfolio is to win, how that compares with independent random tickets and
with the best-known layout. This module gives the same answers for the two
other games, reusing their exact evaluators and stored layouts:

* ``DAILY_539``: a ticket wins when it matches at least two of the five drawn
  numbers (every official prize).
* ``POWER_LOTTO``: a ticket wins any official prize (three or more first-zone
  numbers, or one or two first-zone numbers plus the second-zone number).

Under a fair draw only the overlap between tickets changes these numbers; no
historical data is read.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from math import comb
from typing import Final, Literal, cast

from lottolab.application import power_lotto_best_layout as power_layouts
from lottolab.application import t539_best_layout as t539_layouts
from lottolab.application.power_lotto_exact import exact_power_success

type Lottery = Literal["DAILY_539", "POWER_LOTTO"]
type PowerTicket = tuple[tuple[int, ...], int]

DAILY_539: Final = "DAILY_539"
POWER_LOTTO: Final = "POWER_LOTTO"
LOTTERIES: Final[tuple[Lottery, ...]] = (DAILY_539, POWER_LOTTO)

_T539_SINGLE: Final = 1 - Fraction(
    comb(34, 5) + comb(5, 1) * comb(34, 4), comb(39, 5)
)
_POWER_SINGLE: Final = Fraction(
    # 3+ first-zone matches (any zone), or 1-2 matches with the zone number.
    8 * sum(comb(6, hit) * comb(32, 6 - hit) for hit in range(3, 7))
    + sum(comb(6, hit) * comb(32, 6 - hit) for hit in (1, 2)),
    8 * comb(38, 6),
)


def _check(lottery: str) -> Lottery:
    if lottery == DAILY_539:
        return DAILY_539
    if lottery == POWER_LOTTO:
        return POWER_LOTTO
    raise ValueError(f"unsupported lottery {lottery!r}; use one of {', '.join(LOTTERIES)}")


def single_ticket_probability(lottery: str) -> Fraction:
    """Exact chance one ticket wins any official prize."""
    return _T539_SINGLE if _check(lottery) == DAILY_539 else _POWER_SINGLE


def random_win_probability(lottery: str, ticket_count: int) -> Fraction:
    """Win probability of ``ticket_count`` independent uniformly random tickets."""
    if type(ticket_count) is not int or ticket_count < 1:
        raise ValueError("ticket_count must be a positive integer")
    return 1 - (1 - single_ticket_probability(lottery)) ** ticket_count


def _stored_layouts(lottery: Lottery) -> tuple[dict[int, Fraction], frozenset[int]]:
    if lottery == DAILY_539:
        return dict(t539_layouts.BEST_LAYOUT_SUCCESS_PROBABILITIES), frozenset()
    return (
        dict(power_layouts.BEST_LAYOUT_SUCCESS_PROBABILITIES),
        frozenset(power_layouts.BEST_LAYOUT_PROVEN_OPTIMAL_TICKET_COUNTS),
    )


@dataclass(frozen=True, slots=True)
class LayoutRow:
    lottery: Lottery
    ticket_count: int
    best_known_probability: Fraction
    random_probability: Fraction
    proven_optimal: bool

    @property
    def structural_gain(self) -> Fraction:
        return self.best_known_probability - self.random_probability


def layout_table(lottery: str) -> tuple[LayoutRow, ...]:
    """Best-known layout per ticket count against independent random tickets."""
    checked = _check(lottery)
    probabilities, proven = _stored_layouts(checked)
    rows = [
        LayoutRow(
            lottery=checked,
            ticket_count=1,
            best_known_probability=single_ticket_probability(checked),
            random_probability=single_ticket_probability(checked),
            proven_optimal=True,
        )
    ]
    rows.extend(
        LayoutRow(
            lottery=checked,
            ticket_count=count,
            best_known_probability=probability,
            random_probability=random_win_probability(checked, count),
            proven_optimal=count in proven,
        )
        for count, probability in sorted(probabilities.items())
    )
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class OtherLotteryAudit:
    lottery: Lottery
    tickets: tuple[object, ...]
    probability: Fraction
    random_probability: Fraction
    best_known_probability: Fraction | None
    remapped_tickets: tuple[object, ...] | None
    remapped_probability: Fraction | None

    @property
    def ticket_count(self) -> int:
        return len(self.tickets)

    @property
    def structural_gain(self) -> Fraction:
        return self.probability - self.random_probability

    @property
    def gap_to_best_known(self) -> Fraction | None:
        if self.best_known_probability is None:
            return None
        return self.best_known_probability - self.probability


def audit_t539(tickets: Sequence[Sequence[int]]) -> OtherLotteryAudit:
    normalized = tuple(tuple(ticket) for ticket in tickets)
    if not normalized:
        raise ValueError("a portfolio needs at least one ticket")
    probability = t539_layouts.exact_t539_success_probability(normalized)
    best = t539_layouts.BEST_LAYOUT_SUCCESS_PROBABILITIES.get(len(normalized))
    remapped: tuple[tuple[int, ...], ...] | None = None
    remapped_probability: Fraction | None = None
    if best is not None:
        remapped = t539_layouts.remap_to_best_layout(normalized)
        remapped_probability = t539_layouts.exact_t539_success_probability(remapped)
    return OtherLotteryAudit(
        lottery=DAILY_539,
        tickets=normalized,
        probability=probability,
        random_probability=random_win_probability(DAILY_539, len(normalized)),
        best_known_probability=best,
        remapped_tickets=remapped,
        remapped_probability=remapped_probability,
    )


def audit_power(tickets: Sequence[tuple[Sequence[int], int]]) -> OtherLotteryAudit:
    normalized: tuple[PowerTicket, ...] = tuple(
        (tuple(numbers), zone) for numbers, zone in tickets
    )
    if not normalized:
        raise ValueError("a portfolio needs at least one ticket")
    probability = exact_power_success(normalized)
    best = power_layouts.BEST_LAYOUT_SUCCESS_PROBABILITIES.get(len(normalized))
    remapped: tuple[PowerTicket, ...] | None = None
    remapped_probability: Fraction | None = None
    if best is not None:
        remapped = power_layouts.remap_to_best_layout(normalized)
        remapped_probability = exact_power_success(remapped)
    return OtherLotteryAudit(
        lottery=POWER_LOTTO,
        tickets=normalized,
        probability=probability,
        random_probability=random_win_probability(POWER_LOTTO, len(normalized)),
        best_known_probability=best,
        remapped_tickets=remapped,
        remapped_probability=remapped_probability,
    )


def _fraction(name: str, value: Fraction | None) -> dict[str, object]:
    if value is None:
        return {name: None, f"{name}_percent": None}
    return {
        name: f"{value.numerator}/{value.denominator}",
        f"{name}_percent": round(float(value) * 100, 4),
    }


def _tickets_json(lottery: Lottery, tickets: tuple[object, ...]) -> list[object]:
    if lottery == POWER_LOTTO:
        return [
            {"numbers": list(numbers), "zone": zone}
            for numbers, zone in cast(tuple[PowerTicket, ...], tickets)
        ]
    return [list(ticket) for ticket in cast(tuple[tuple[int, ...], ...], tickets)]


def audit_to_json(audit: OtherLotteryAudit) -> dict[str, object]:
    payload: dict[str, object] = {
        "lottery": audit.lottery,
        "ticket_count": audit.ticket_count,
        "tickets": _tickets_json(audit.lottery, audit.tickets),
    }
    payload.update(_fraction("probability", audit.probability))
    payload.update(_fraction("random_probability", audit.random_probability))
    payload.update(_fraction("structural_gain", audit.structural_gain))
    payload.update(_fraction("best_known_probability", audit.best_known_probability))
    payload.update(_fraction("gap_to_best_known", audit.gap_to_best_known))
    payload.update(_fraction("remapped_probability", audit.remapped_probability))
    payload["remapped_tickets"] = (
        None
        if audit.remapped_tickets is None
        else _tickets_json(audit.lottery, audit.remapped_tickets)
    )
    return payload


def layout_table_to_json(rows: Sequence[LayoutRow]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for row in rows:
        entry: dict[str, object] = {
            "lottery": row.lottery,
            "ticket_count": row.ticket_count,
            "proven_optimal": row.proven_optimal,
        }
        entry.update(_fraction("best_known_probability", row.best_known_probability))
        entry.update(_fraction("random_probability", row.random_probability))
        entry.update(_fraction("structural_gain", row.structural_gain))
        result.append(entry)
    return result
