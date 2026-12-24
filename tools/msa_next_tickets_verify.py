#!/usr/bin/env python3
"""Independently verify the tickets printed by ``msa_next_tickets.py`` (read-only).

The checker does not reuse the tool's or the catalog's probability code. It
counts losing draws exactly with its own dynamic programme over the Venn
regions of the tickets:

* 大樂透: a draw is 6 main numbers plus a special number from the other 43.
  A ticket wins any official prize (普獎 included) when it holds 3 or more
  main numbers, or exactly 2 main numbers and the special number. That is
  the same as holding 3 or more of the 7 drawn numbers, so the losing draws
  are the 7-sets that meet every ticket in at most 2 numbers.
* 今彩539: 5 numbers from 39; a ticket wins with 2 or more, so the losing
  draws are the 5-sets that meet every ticket in at most 1 number.
* 威力彩: 6 first-zone numbers from 38 and one second-zone number from 8. A
  ticket wins with 3 or more first-zone numbers, or 1 or more first-zone
  numbers and its second-zone number. For each second-zone number Z the
  losing 6-sets meet every ticket in at most 2 numbers, and miss every
  ticket whose second-zone number is Z.

Usage:
    msa_next_tickets_verify.py --runs 1000 --max-k 10 --out /tmp/p5/result.json
"""

from __future__ import annotations

import argparse
import json
import random
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from math import comb
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True, slots=True)
class Rules:
    numbers: int
    ticket_size: int
    second_zone: int  # 0 when the lottery has no second zone


RULES: dict[str, Rules] = {
    "BIG_LOTTO": Rules(numbers=49, ticket_size=6, second_zone=0),
    "DAILY_539": Rules(numbers=39, ticket_size=5, second_zone=0),
    "POWER_LOTTO": Rules(numbers=38, ticket_size=6, second_zone=8),
}

type Ticket = tuple[tuple[int, ...], int | None]


def count_sets_within_caps(
    numbers: int, tickets: Sequence[Sequence[int]], pick: int, caps: Sequence[int]
) -> int:
    """Number of ``pick``-subsets of 1..numbers meeting ticket i in at most caps[i]."""
    membership = [0] * (numbers + 1)
    for index, ticket in enumerate(tickets):
        for number in ticket:
            membership[number] |= 1 << index
    regions = Counter(membership[1:])
    states: dict[tuple[tuple[int, ...], int], int] = {((0,) * len(tickets), 0): 1}
    for mask, size in regions.items():
        members = [index for index in range(len(tickets)) if mask >> index & 1]
        following: dict[tuple[tuple[int, ...], int], int] = {}
        for (hits, drawn), ways in states.items():
            for take in range(min(size, pick - drawn) + 1):
                if take and any(hits[index] + take > caps[index] for index in members):
                    break
                if take:
                    updated = list(hits)
                    for index in members:
                        updated[index] += take
                    key = (tuple(updated), drawn + take)
                else:
                    key = (hits, drawn)
                following[key] = following.get(key, 0) + ways * comb(size, take)
        states = following
    return sum(ways for (_, drawn), ways in states.items() if drawn == pick)


def independent_win_probability(
    lottery: str, tickets: Sequence[Ticket], rules: Rules | None = None
) -> Fraction:
    """Exact chance that at least one ticket wins any official prize.

    ``rules`` may shrink the number pool, so tests can compare with brute force.
    """
    rules = rules or RULES[lottery]
    mains = [main for main, _ in tickets]
    if lottery == "BIG_LOTTO":
        losing = count_sets_within_caps(rules.numbers, mains, 7, [2] * len(mains))
        return 1 - Fraction(losing, comb(rules.numbers, 7))
    if lottery == "DAILY_539":
        losing = count_sets_within_caps(rules.numbers, mains, 5, [1] * len(mains))
        return 1 - Fraction(losing, comb(rules.numbers, 5))
    losing = 0
    for zone in range(1, rules.second_zone + 1):
        caps = [0 if ticket_zone == zone else 2 for _, ticket_zone in tickets]
        losing += count_sets_within_caps(rules.numbers, mains, 6, caps)
    return 1 - Fraction(losing, rules.second_zone * comb(rules.numbers, 6))


def independent_random_probability(lottery: str, ticket_count: int) -> Fraction:
    """K independent uniformly random tickets; one ticket's chance from the same DP."""
    if lottery == "POWER_LOTTO":
        single = independent_win_probability(lottery, [((1, 2, 3, 4, 5, 6), 1)])
    else:
        size = RULES[lottery].ticket_size
        single = independent_win_probability(lottery, [(tuple(range(1, size + 1)), None)])
    return 1 - (1 - single) ** ticket_count


def structure_violations(lottery: str, ticket_count: int, tickets: Sequence[Ticket]) -> list[str]:
    """Plain-language problems with one printed ticket set (empty when it is valid)."""
    rules = RULES[lottery]
    problems: list[str] = []
    if len(tickets) != ticket_count:
        problems.append(f"ticket count {len(tickets)} != {ticket_count}")
    for position, (main, zone) in enumerate(tickets, 1):
        if len(main) != rules.ticket_size:
            problems.append(f"ticket {position}: {len(main)} numbers")
        if len(set(main)) != len(main):
            problems.append(f"ticket {position}: duplicate number")
        if any(type(n) is not int or not 1 <= n <= rules.numbers for n in main):
            problems.append(f"ticket {position}: number out of range")
        if rules.second_zone:
            if type(zone) is not int or not 1 <= zone <= rules.second_zone:
                problems.append(f"ticket {position}: second zone {zone!r} invalid")
        elif zone is not None:
            problems.append(f"ticket {position}: unexpected second zone {zone!r}")
    if len(set(tickets)) != len(tickets):
        problems.append("the same ticket appears twice")
    return problems


def percent_text(value: Fraction) -> str:
    """Round half up at 4 decimals of a percent, exactly."""
    scaled = value * 100 * 10**4
    whole = scaled.numerator // scaled.denominator
    if (scaled - whole) * 2 >= 1:
        whole += 1
    return f"{whole // 10**4}.{whole % 10**4:04d}%"


def catalog_probability(lottery: str, ticket_count: int) -> Fraction:
    """Best-known exact probability the catalog stores for one ticket count."""
    from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, best_known_layout
    from lottolab.application.power_lotto_searched_layouts_r2 import current_best_power
    from lottolab.application.t539_searched_layouts_r4 import current_best_t539

    if lottery == "BIG_LOTTO":
        choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
    elif lottery == "DAILY_539":
        choice = current_best_t539(ticket_count)
    else:
        choice = current_best_power(ticket_count)
    if choice is None:
        raise ValueError(f"no catalog layout for {lottery} K={ticket_count}")
    return choice.probability


def _parse_text(text: str) -> tuple[list[Ticket], str]:
    tickets: list[Ticket] = []
    printed = ""
    for line in text.splitlines():
        row = re.match(r"\s*\d+\.\s+([\d ]+?)(?:\s*｜\s*第二區\s*(\d+))?\s*$", line)  # noqa: RUF001
        if row:
            main = tuple(int(n) for n in row.group(1).split())
            tickets.append((main, int(row.group(2)) if row.group(2) else None))
        if line.startswith("一期至少中一個獎的機率："):  # noqa: RUF001
            printed = line.split("：", 1)[1]  # noqa: RUF001
    return tickets, printed


@dataclass
class Cell:
    runs: int = 0
    exact_equal: int = 0
    tool_equal: int = 0
    printed_equal: int = 0
    random_equal: int = 0
    violations: int = 0


def verify_function(runs: int, max_k: int) -> dict[str, dict[int, Cell]]:
    from tools import msa_next_tickets as tool

    report: dict[str, dict[int, Cell]] = {}
    for lottery in RULES:
        report[lottery] = {}
        for ticket_count in range(1, max_k + 1):
            catalog = catalog_probability(lottery, ticket_count)
            expected_random = independent_random_probability(lottery, ticket_count)
            cell = Cell()
            for seed in range(runs):
                result = tool.next_tickets(lottery, ticket_count, random.Random(seed))
                cell.runs += 1
                problems = structure_violations(lottery, ticket_count, result.tickets)
                cell.violations += bool(problems)
                if problems and cell.violations <= 3:
                    print(lottery, ticket_count, seed, problems, file=sys.stderr)
                cell.exact_equal += independent_win_probability(lottery, result.tickets) == catalog
                cell.tool_equal += result.probability == catalog
                payload = tool.as_json(result)
                _, printed = _parse_text(tool.render_text(result))
                fraction = f"{catalog.numerator}/{catalog.denominator}"
                cell.printed_equal += payload[
                    "win_probability"
                ] == fraction and printed == percent_text(catalog)
                cell.random_equal += result.random_probability == expected_random
            report[lottery][ticket_count] = cell
            print(lottery, ticket_count, cell, file=sys.stderr, flush=True)
    return report


def verify_cli(counts: Sequence[int], seeds: Sequence[int]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    script = str(ROOT / "tools" / "msa_next_tickets.py")
    for lottery in RULES:
        for ticket_count in counts:
            catalog = catalog_probability(lottery, ticket_count)
            for seed in [*seeds, None]:
                base = [
                    sys.executable,
                    "-B",
                    script,
                    "--lottery",
                    lottery,
                    "--k",
                    str(ticket_count),
                ]
                if seed is not None:
                    base += ["--seed", str(seed)]
                text = subprocess.run(base, capture_output=True, text=True, check=True).stdout
                tickets, printed = _parse_text(text)
                row: dict[str, object] = {
                    "lottery": lottery,
                    "k": ticket_count,
                    "seed": seed,
                    "text_violations": structure_violations(lottery, ticket_count, tickets),
                    "text_exact_equal": independent_win_probability(lottery, tickets) == catalog,
                    "text_percent": printed,
                    "catalog_percent": percent_text(catalog),
                }
                if seed is not None:
                    out = subprocess.run(
                        [*base, "--json"], capture_output=True, text=True, check=True
                    ).stdout
                    payload = json.loads(out)
                    json_tickets: list[Ticket] = [
                        (tuple(item["main"]), item["second_zone"]) for item in payload["tickets"]
                    ]
                    row["json_same_tickets_as_text"] = json_tickets == tickets
                    row["json_violations"] = structure_violations(
                        lottery, ticket_count, json_tickets
                    )
                    row["json_fraction_equal"] = Fraction(payload["win_probability"]) == catalog
                rows.append(row)
    return rows


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=1000)
    parser.add_argument("--max-k", type=int, default=10)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    started = time.monotonic()
    report = verify_function(args.runs, args.max_k)
    cli = verify_cli((1, 5, 10), (1, 20261213))
    summary = {
        "runs_per_cell": args.runs,
        "function": {
            lottery: {str(k): vars(cell) for k, cell in cells.items()}
            for lottery, cells in report.items()
        },
        "cli": cli,
        "seconds": round(time.monotonic() - started, 1),
    }
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=1) + "\n")
    bad = sum(
        cell.runs
        - min(cell.exact_equal, cell.tool_equal, cell.printed_equal, cell.random_equal)
        + cell.violations
        for cells in report.values()
        for cell in cells.values()
    )
    print(json.dumps({"bad_runs": bad, "seconds": summary["seconds"]}))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
