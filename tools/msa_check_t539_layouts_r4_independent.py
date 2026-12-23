#!/usr/bin/env python3
"""Independently enumerate 539 winning and losing draws for an R4 report.

This verifier uses only the standard library. It does not import application
code or use draw history. A draw wins when it contains a pair of numbers that
appears together on one of the report's tickets.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

DRAW_SIZE = 5
POOL = 39
TOTAL_DRAWS = math.comb(POOL, DRAW_SIZE)


def _tickets(row: dict[str, Any]) -> tuple[tuple[int, ...], ...]:
    raw = row.get("tickets")
    if not isinstance(raw, list):
        raise ValueError("tickets must be a list")
    result: list[tuple[int, ...]] = []
    for index, value in enumerate(cast(list[Any], raw), start=1):
        if not isinstance(value, list):
            raise ValueError(f"ticket {index} must be a list")
        ticket = tuple(cast(Sequence[int], value))
        if len(ticket) != DRAW_SIZE or len(set(ticket)) != DRAW_SIZE:
            raise ValueError(f"ticket {index} must contain five distinct numbers")
        if any(type(number) is not int or not 1 <= number <= POOL for number in ticket):
            raise ValueError(f"ticket {index} contains a number outside 1..{POOL}")
        result.append(ticket)
    if len(result) != row.get("K"):
        raise ValueError("ticket count does not match K")
    if len(set(result)) != len(result):
        raise ValueError("duplicate tickets are not allowed")
    return tuple(result)


def _count(tickets: tuple[tuple[int, ...], ...]) -> tuple[int, int]:
    covered_pairs = {
        tuple(sorted(pair))
        for ticket in tickets
        for pair in itertools.combinations(ticket, 2)
    }
    losing = 0
    for draw in itertools.combinations(range(1, POOL + 1), DRAW_SIZE):
        draw_pairs = itertools.combinations(draw, 2)
        if not any(tuple(sorted(pair)) in covered_pairs for pair in draw_pairs):
            losing += 1
    return TOTAL_DRAWS - losing, losing


def verify(report_path: Path) -> list[dict[str, object]]:
    payload_obj: object = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(payload_obj, dict):
        raise ValueError("report must be a JSON object")
    payload = cast(dict[str, Any], payload_obj)
    if payload.get("game") != "DAILY_539":
        raise ValueError("report must describe DAILY_539")
    results = payload.get("results")
    if not isinstance(results, list):
        raise ValueError("report results must be a list")
    rows = sorted(cast(list[dict[str, Any]], results), key=lambda row: int(row["K"]))
    if [int(row["K"]) for row in rows] != list(range(11, 21)):
        raise ValueError("report must contain exactly K=11..20")
    output: list[dict[str, object]] = []
    for row in rows:
        tickets = _tickets(row)
        winning, losing = _count(tickets)
        expected_losing = row.get("losing_draws")
        expected_total = row.get("total_draws")
        if expected_total != TOTAL_DRAWS or expected_losing != losing:
            raise ValueError(f"K={row['K']} count mismatch: independent losing={losing}")
        output.append(
            {
                "K": row["K"],
                "winning_draws": winning,
                "losing_draws": losing,
                "total_draws": TOTAL_DRAWS,
                "probability_exact": str(Fraction(winning, TOTAL_DRAWS)),
                "independent_check": "PASS",
            }
        )
    return output


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args(argv)
    try:
        rows = verify(args.report)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        print(json.dumps({"status": "FAIL", "error": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps({"status": "PASS", "results": rows}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
