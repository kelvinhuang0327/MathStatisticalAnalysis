#!/usr/bin/env python3
"""Print K tickets for the next draw on the current best-known layout (read-only).

Usage:
    msa_next_tickets.py --lottery BIG_LOTTO --k 5
    msa_next_tickets.py --lottery DAILY_539 --k 3 --seed 20261213 --json
    msa_next_tickets.py --lottery POWER_LOTTO --list

The tickets are the repository's best-known K-ticket layout for the chance
that at least one ticket wins any official prize (Big Lotto includes the
普獎). The numbers are then relabeled by a random permutation: every number
is equally likely in a fair draw, so relabeling keeps the exact win
probability unchanged while giving different tickets each time. Power Lotto
relabels the two zones separately.

No prediction is involved: the selection-period backtests show no predictive
gain, so the whole advantage over random tickets is the layout. The script
reads no database and writes nothing.
"""

# ruff: noqa: RUF001  (Chinese output uses full-width punctuation)
from __future__ import annotations

import argparse
import json
import random
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    best_known_layout,
    exact_win_probability,
    random_win_probability,
    supported_ticket_counts,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.power_lotto_searched_layouts_r2 import current_best_power
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.application.t539_searched_layouts_r4 import current_best_t539

LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
MAX_LISTED_TICKETS = 60
MAIN_NUMBERS = {"BIG_LOTTO": 49, "DAILY_539": 39, "POWER_LOTTO": 38}
_POWER_SECOND_ZONE = 8

type Ticket = tuple[tuple[int, ...], int | None]


@dataclass(frozen=True, slots=True)
class NextTickets:
    lottery: str
    ticket_count: int
    source: str
    tickets: tuple[Ticket, ...]
    probability: Fraction
    random_probability: Fraction


def _random_k(single: Fraction, ticket_count: int) -> Fraction:
    return 1 - (1 - single) ** ticket_count


def _layout(lottery: str, ticket_count: int) -> tuple[str, tuple[Ticket, ...], Fraction] | None:
    if lottery == "BIG_LOTTO":
        choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
        if choice is None:
            return None
        return choice.source, tuple((t, None) for t in choice.tickets), choice.probability
    if lottery == "DAILY_539":
        known539 = current_best_t539(ticket_count)
        if known539 is None:
            return None
        return known539.source, tuple((t, None) for t in known539.tickets), known539.probability
    if lottery == "POWER_LOTTO":
        known_power = current_best_power(ticket_count)
        if known_power is None:
            return None
        tickets = tuple((main, zone) for main, zone in known_power.tickets)
        return known_power.source, tickets, known_power.probability
    raise ValueError(f"unknown lottery: {lottery}")


def random_probability(lottery: str, ticket_count: int) -> Fraction:
    """Chance that K independent uniformly random tickets win at least once."""
    if lottery == "BIG_LOTTO":
        return random_win_probability(OFFICIAL_ANY_PRIZE, ticket_count)
    if lottery == "DAILY_539":
        return _random_k(exact_t539_success_probability([(1, 2, 3, 4, 5)]), ticket_count)
    if lottery == "POWER_LOTTO":
        return _random_k(exact_power_success([((1, 2, 3, 4, 5, 6), 1)]), ticket_count)
    raise ValueError(f"unknown lottery: {lottery}")


def exact_probability(lottery: str, tickets: Sequence[Ticket]) -> Fraction:
    """Exact chance that at least one ticket wins any official prize."""
    if lottery == "BIG_LOTTO":
        return exact_win_probability([main for main, _ in tickets], OFFICIAL_ANY_PRIZE)
    if lottery == "DAILY_539":
        return exact_t539_success_probability([main for main, _ in tickets])
    if lottery == "POWER_LOTTO":
        return exact_power_success(
            [(main, zone) for main, zone in tickets if zone is not None]
        )
    raise ValueError(f"unknown lottery: {lottery}")


def relabel(lottery: str, tickets: Sequence[Ticket], rng: random.Random) -> tuple[Ticket, ...]:
    """Apply one random permutation of the numbers (each zone separately)."""
    size = MAIN_NUMBERS[lottery]
    main_order = list(range(1, size + 1))
    rng.shuffle(main_order)
    main_map = dict(zip(range(1, size + 1), main_order, strict=True))
    zone_order = list(range(1, _POWER_SECOND_ZONE + 1))
    rng.shuffle(zone_order)
    zone_map = dict(zip(range(1, _POWER_SECOND_ZONE + 1), zone_order, strict=True))
    relabeled = (
        (tuple(sorted(main_map[n] for n in main)), None if zone is None else zone_map[zone])
        for main, zone in tickets
    )
    return tuple(sorted(relabeled, key=lambda ticket: (ticket[0], ticket[1] or 0)))


def next_tickets(
    lottery: str, ticket_count: int, rng: random.Random, *, verify: bool = True
) -> NextTickets:
    """Best-known K-ticket layout with randomly relabeled numbers."""
    if lottery not in LOTTERIES:
        raise ValueError(f"unknown lottery: {lottery}")
    if ticket_count < 1:
        raise ValueError("ticket count must be at least 1")
    layout = _layout(lottery, ticket_count)
    if layout is None:
        raise ValueError(f"no known layout for {lottery} with {ticket_count} tickets")
    source, tickets, probability = layout
    relabeled = relabel(lottery, tickets, rng)
    if verify and exact_probability(lottery, relabeled) != probability:
        raise AssertionError("relabeling changed the exact win probability")
    return NextTickets(
        lottery=lottery,
        ticket_count=ticket_count,
        source=source,
        tickets=relabeled,
        probability=probability,
        random_probability=random_probability(lottery, ticket_count),
    )


def available_ticket_counts(lottery: str) -> tuple[int, ...]:
    """Ticket counts this script can print for one lottery."""
    if lottery == "BIG_LOTTO":
        return supported_ticket_counts()
    return tuple(k for k in range(1, MAX_LISTED_TICKETS + 1) if _layout(lottery, k) is not None)


def _percent(value: Fraction) -> str:
    return f"{float(value) * 100:.4f}%"


def _ticket_text(ticket: Ticket) -> str:
    main, zone = ticket
    numbers = " ".join(f"{n:02d}" for n in main)
    return numbers if zone is None else f"{numbers} ｜ 第二區 {zone:02d}"


def render_text(result: NextTickets) -> str:
    names = {"BIG_LOTTO": "大樂透", "DAILY_539": "今彩539", "POWER_LOTTO": "威力彩"}
    lines = [f"{names[result.lottery]} {result.ticket_count} 注（最佳已知排法，號碼隨機換位）"]
    lines.extend(
        f"{index:>2}. {_ticket_text(ticket)}" for index, ticket in enumerate(result.tickets, 1)
    )
    gain = result.probability - result.random_probability
    lines.append(f"一期至少中一個獎的機率：{_percent(result.probability)}")
    lines.append(f"隨機買 {result.ticket_count} 注：{_percent(result.random_probability)}")
    lines.append(f"多出：{float(gain) * 100:.4f} 個百分點")
    return "\n".join(lines)


def as_json(result: NextTickets) -> dict[str, object]:
    return {
        "lottery": result.lottery,
        "ticket_count": result.ticket_count,
        "layout_source": result.source,
        "tickets": [
            {"main": list(main), "second_zone": zone} for main, zone in result.tickets
        ],
        "win_probability": f"{result.probability.numerator}/{result.probability.denominator}",
        "win_percent": round(float(result.probability) * 100, 6),
        "random_percent": round(float(result.random_probability) * 100, 6),
        "gain_points": round(float(result.probability - result.random_probability) * 100, 6),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lottery", choices=LOTTERIES, required=True)
    parser.add_argument("--k", type=int, help="number of tickets")
    parser.add_argument("--seed", type=int, help="fix the relabeling, for a repeatable run")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--list", action="store_true", help="print the ticket counts available")
    args = parser.parse_args(argv)
    if args.list:
        counts = available_ticket_counts(args.lottery)
        print(json.dumps({"lottery": args.lottery, "ticket_counts": counts}))
        return 0
    if args.k is None:
        parser.error("--k is required unless --list is given")
    rng = random.Random(args.seed) if args.seed is not None else random.SystemRandom()
    try:
        result = next_tickets(args.lottery, args.k, rng)
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(json.dumps(as_json(result), ensure_ascii=False) if args.json else render_text(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
