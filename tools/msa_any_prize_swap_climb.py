#!/usr/bin/env python3
"""Hill-climb a Big Lotto layout by one-number swaps (read-only, prints JSON).

Usage:
    msa_any_prize_swap_climb.py --tickets 11 [--max-moves 50]

Starts from the catalog's best-known OFFICIAL_ANY_PRIZE layout for that ticket
count, applies the best strict improvement among all one-number swaps until
none is left, and prints the start and final exact coverage and the final
tickets. Scores come from ``b649_any_prize_fast_dp``; the result is "best
known", not proven optimal, and writes nothing.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from fractions import Fraction

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, best_known_layout
from lottolab.research.b649_any_prize_fast_dp import BIG_LOTTO, MAX_TICKETS, swap_climb


def run(ticket_count: int, max_moves: int | None) -> dict[str, object]:
    choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
    if choice is None:
        raise SystemExit(f"no best-known layout for {ticket_count} tickets")
    result = swap_climb(choice.tickets, max_moves=max_moves)
    total = BIG_LOTTO.outcome_count
    return {
        "ticket_count": ticket_count,
        "start_source": choice.source,
        "start_covered": result.start_covered,
        "covered": result.covered,
        "probability": str(Fraction(result.covered, total)),
        "improved": result.covered > result.start_covered,
        "moves": result.moves,
        "tickets": [list(ticket) for ticket in result.tickets],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--tickets", type=int, required=True, choices=range(2, MAX_TICKETS + 1))
    parser.add_argument("--max-moves", type=int, default=None)
    args = parser.parse_args(argv)
    print(json.dumps(run(args.tickets, args.max_moves), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
