#!/usr/bin/env python3
"""Search low-overlap 539 or Power Lotto layouts (read-only, prints JSON).

Usage:
    msa_other_lottery_layout_search.py --lottery DAILY_539 --tickets 8 [--seeds 6]
        [--max-evaluations 8000]
    msa_other_lottery_layout_search.py --lottery DAILY_539 --best-known 20

The second form prints, for 1..N tickets, the best-known layout probability
(disjoint, stored or searched) next to the random-ticket baseline.

Runs the deterministic hill climb in ``other_lottery_layout_search`` once per
seed and prints the best layout found with its exact win probability (any
official prize). If an exact proof and the recomputed known layout agree, the
CLI returns that proven optimum without running the hill climb.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from fractions import Fraction
from typing import cast

from lottolab.application.layout_win_probability import LayoutLottery, layout_win_probability
from lottolab.application.other_lottery_layout_search import (
    best_known_power,
    best_known_t539,
    search_power,
    search_t539,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.application.t539_searched_layouts_r4 import current_best_t539

LOTTERIES = ("DAILY_539", "POWER_LOTTO")


def _proven_best_layout(lottery: str, ticket_count: int) -> tuple[object, Fraction] | None:
    """Return a best-known layout only when its exact score reaches a proof ceiling."""
    if not 1 <= ticket_count <= 100:
        return None

    probability = layout_win_probability(cast(LayoutLottery, lottery), ticket_count)
    if (
        probability.ceiling_kind != "PROVEN_OPTIMUM"
        or probability.ceiling is None
        or probability.best_known is None
    ):
        return None

    if lottery == "DAILY_539":
        best_t539 = best_known_t539(ticket_count)
        if best_t539 is None:
            return None
        if len(best_t539.tickets) != ticket_count:
            raise ValueError(
                f"cannot verify {lottery} K{ticket_count}: best-known layout has "
                f"{len(best_t539.tickets)} tickets, expected {ticket_count}"
            )
        if best_t539.probability != probability.best_known:
            raise ValueError(
                f"cannot verify {lottery} K{ticket_count}: best-known probability "
                "does not match layout_win_probability()"
            )
        try:
            exact_probability = exact_t539_success_probability(best_t539.tickets)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"cannot verify {lottery} K{ticket_count}: invalid best-known ticket layout"
            ) from exc
        if exact_probability != best_t539.probability:
            raise ValueError(
                f"cannot verify {lottery} K{ticket_count}: recomputed exact probability "
                f"{exact_probability} does not match best-known probability "
                f"{best_t539.probability}"
            )
        known_tickets: object = [list(ticket) for ticket in best_t539.tickets]
    else:
        best_power = best_known_power(ticket_count)
        if best_power is None:
            return None
        if len(best_power.tickets) != ticket_count:
            raise ValueError(
                f"cannot verify {lottery} K{ticket_count}: best-known layout has "
                f"{len(best_power.tickets)} tickets, expected {ticket_count}"
            )
        if best_power.probability != probability.best_known:
            raise ValueError(
                f"cannot verify {lottery} K{ticket_count}: best-known probability "
                "does not match layout_win_probability()"
            )
        try:
            exact_probability = exact_power_success(best_power.tickets)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"cannot verify {lottery} K{ticket_count}: invalid best-known ticket layout"
            ) from exc
        if exact_probability != best_power.probability:
            raise ValueError(
                f"cannot verify {lottery} K{ticket_count}: recomputed exact probability "
                f"{exact_probability} does not match best-known probability "
                f"{best_power.probability}"
            )
        known_tickets = [
            [list(numbers), zone] for numbers, zone in best_power.tickets
        ]
    if exact_probability != probability.ceiling:
        return None
    return known_tickets, exact_probability


def run(lottery: str, ticket_count: int, seeds: int, max_evaluations: int) -> dict[str, object]:
    proven = _proven_best_layout(lottery, ticket_count)
    if proven is not None:
        known_tickets, known_probability = proven
        return {
            "lottery": lottery,
            "ticket_count": ticket_count,
            "seeds": seeds,
            "seeds_requested": seeds,
            "seeds_completed": 0,
            "evaluations": 0,
            "stop_reason": "PROVEN_OPTIMUM",
            "probability": f"{known_probability.numerator}/{known_probability.denominator}",
            "probability_percent": round(float(known_probability) * 100, 4),
            "tickets": known_tickets,
        }

    best_tickets: object = None
    best_probability = Fraction(-1)
    evaluations = 0
    for seed in range(seeds):
        if lottery == "DAILY_539":
            result = search_t539(ticket_count, seed=seed, max_evaluations=max_evaluations)
            tickets: object = [list(ticket) for ticket in result.tickets]
        else:
            power = search_power(ticket_count, seed=seed, max_evaluations=max_evaluations)
            result = power
            tickets = [[list(numbers), zone] for numbers, zone in power.tickets]
        evaluations += result.evaluations
        if result.probability > best_probability:
            best_tickets, best_probability = tickets, result.probability
    return {
        "lottery": lottery,
        "ticket_count": ticket_count,
        "seeds": seeds,
        "seeds_requested": seeds,
        "seeds_completed": seeds,
        "evaluations": evaluations,
        "stop_reason": "SEARCH_COMPLETED",
        "probability": f"{best_probability.numerator}/{best_probability.denominator}",
        "probability_percent": round(float(best_probability) * 100, 4),
        "tickets": best_tickets,
    }


def best_known_rows(lottery: str, max_tickets: int) -> list[dict[str, object]]:
    """One row per ticket count that has a best-known layout."""
    if lottery == "DAILY_539":
        single = exact_t539_success_probability([(1, 2, 3, 4, 5)])
    else:
        single = exact_power_success([((1, 2, 3, 4, 5, 6), 1)])
    rows: list[dict[str, object]] = []
    for ticket_count in range(1, max_tickets + 1):
        best = (
            current_best_t539(ticket_count)
            if lottery == "DAILY_539"
            else best_known_power(ticket_count)
        )
        if best is None:
            continue
        random_probability = 1 - (1 - single) ** ticket_count
        rows.append(
            {
                "ticket_count": ticket_count,
                "source": best.source,
                "best_known_percent": round(float(best.probability) * 100, 4),
                "random_percent": round(float(random_probability) * 100, 4),
                "gain_points": round(float(best.probability - random_probability) * 100, 4),
            }
        )
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="539 / Power Lotto layout search")
    parser.add_argument("--lottery", required=True, choices=LOTTERIES)
    parser.add_argument("--tickets", type=int)
    parser.add_argument("--best-known", type=int, metavar="N")
    parser.add_argument("--seeds", type=int, default=6)
    parser.add_argument("--max-evaluations", type=int, default=8000)
    args = parser.parse_args(argv)
    lottery = cast(str, args.lottery)
    best_known = cast(int | None, args.best_known)
    if best_known is not None:
        print(json.dumps(best_known_rows(lottery, best_known), indent=2))
        return 0
    if args.tickets is None:
        print("error: give --tickets or --best-known", file=sys.stderr)
        return 2
    ticket_count = cast(int, args.tickets)
    seeds = cast(int, args.seeds)
    if ticket_count < 1 or seeds < 1:
        print("error: --tickets and --seeds must be positive", file=sys.stderr)
        return 2
    try:
        payload = run(lottery, ticket_count, seeds, cast(int, args.max_evaluations))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
