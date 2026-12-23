"""Recompute the Power Lotto K=10..15 ceilings without the module that made them.

Reads only the certificate. It shares the proof
(``docs/research/p638-k10-k15-zone-ceilings-r1.md``) but no code, and takes a
different route through each step: draw counts by complement, the pair floor by
its Lagrangian dual, every value of ``Q`` instead of the smallest per ``t``, and
the zones by ordered ticket quotas on numpy grids.

    python tools/msa_check_p638_zone_ceilings.py
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator, Sequence
from fractions import Fraction
from functools import cache
from itertools import combinations_with_replacement
from math import comb
from pathlib import Path
from typing import Any, Final

import numpy as np
import numpy.typing as npt

NUMBERS: Final = 38
PICK: Final = 6
NEED: Final = 3
ZONES: Final = 8
OUTCOMES: Final = ZONES * comb(NUMBERS, PICK)
CERTIFICATE: Final = (
    Path(__file__).resolve().parents[1]
    / "docs/research/matrix-native-results/p638-k10-k15-zone-ceilings-r1.json"
)
UNREACHED: Final = 1 << 60
SCALE: Final = 60
"""lcm(1..6): every chord slope times this is an integer."""

type Grid = npt.NDArray[np.int64]
type Choice = tuple[int, int, int]
"""(repeats inside the zone, hits by other tickets, fewest lost six-sets)."""


@cache
def miss_block(universe: int, size: int) -> int:
    """Six-sets with fewer than three in a ``size``-block."""
    return sum(comb(size, j) * comb(universe - size, PICK - j) for j in range(NEED))


@cache
def miss_both(universe: int, r: int, s: int, common: int) -> int:
    """Six-sets with fewer than three in both blocks."""
    rest = universe - r - s + common
    total = 0
    for x in range(min(common, NEED - 1) + 1):
        for y in range(min(r - common, NEED - 1 - x) + 1):
            for z in range(min(s - common, NEED - 1 - x) + 1):
                total += (
                    comb(common, x)
                    * comb(r - common, y)
                    * comb(s - common, z)
                    * comb(rest, PICK - x - y - z)
                )
    return total


@cache
def pair_values(universe: int, r: int, s: int) -> tuple[tuple[int, int], ...]:
    """``(common, |A_k & A_l|)`` for every possible number of shared numbers."""
    everything = comb(universe, PICK)
    return tuple(
        (
            common,
            everything
            - miss_block(universe, r)
            - miss_block(universe, s)
            + miss_both(universe, r, s, common),
        )
        for common in range(max(0, r + s - universe), min(r, s) + 1)
    )


@cache
def slopes(universe: int, r: int, s: int) -> tuple[int, ...]:
    """Candidate prices times ``SCALE``: every chord slope of the pair values."""
    values = pair_values(universe, r, s)
    return tuple(
        (high - low) * (SCALE // (b - a))
        for i, (a, low) in enumerate(values)
        for b, high in values[i + 1 :]
        if high >= low
    )


@cache
def cheapest(universe: int, r: int, s: int, price: int) -> int:
    """``min_o SCALE * |A_k & A_l|(o) - price * o``."""
    return min(SCALE * value - price * o for o, value in pair_values(universe, r, s))


@cache
def dual_pair_floor(universe: int, big: tuple[int, ...], common: int) -> int:
    """``SCALE * max_{price >= 0} price * common + sum_pairs min_o (|A & A'|(o) - price * o)``.

    The objective is concave in the price, so bisect its breakpoints.
    """
    kinds: dict[tuple[int, int], int] = {}
    for i, r in enumerate(big):
        for s in big[i + 1 :]:
            kinds[r, s] = kinds.get((r, s), 0) + 1
    common = min(common, sum(count * min(r, s) for (r, s), count in kinds.items()))
    prices = sorted({0, *(price for r, s in kinds for price in slopes(universe, r, s))})

    def value(index: int) -> int:
        price = prices[index]
        return price * common + sum(
            count * cheapest(universe, r, s, price) for (r, s), count in kinds.items()
        )

    low, high = 0, len(prices) - 1
    while low < high:
        middle = (low + high) // 2
        if value(middle + 1) > value(middle):
            low = middle + 1
        else:
            high = middle
    return max(0, value(low))


@cache
def level_pairs(total: int, places: int) -> int:
    """Least ``sum C(d, 2)``, built one unit at a time on a smallest degree."""
    degrees = [0] * places
    cost = 0
    for _ in range(total if places else 0):
        low = min(range(places), key=degrees.__getitem__)
        cost += degrees[low]
        degrees[low] += 1
    return cost


def zone_floor(universe: int, sizes: Sequence[int]) -> int:
    everything = comb(universe, PICK)
    plain = everything - sum(everything - miss_block(universe, r) for r in sizes)
    big = tuple(sorted(r for r in sizes if r >= NEED))
    if len(big) < 2:
        return max(0, plain)
    total = sum(big)
    even = [total // universe + (i < total % universe) for i in range(universe)]
    values: list[int] = []
    for top in range(sum(even[:PICK]), min(total, PICK * len(big)) + 1):
        together = min(len(big), top // NEED)
        if together < 2:
            values.append(plain)
            continue
        common = level_pairs(top, PICK) + level_pairs(total - top, universe - PICK)
        floor = dual_pair_floor(universe, big, common)
        values.append(plain - (-2 * floor // (together * SCALE)))
    return max(0, min(values, default=plain))


@cache
def zone_choices(tickets: int, ticket_count: int) -> tuple[Choice, ...]:
    """Every way one zone with ``tickets`` tickets can look."""
    others = ticket_count - tickets
    found: list[Choice] = []
    spare = PICK * ticket_count - NUMBERS
    for repeated in range(max(0, PICK * tickets - NUMBERS), min(PICK * (tickets - 1), spare) + 1):
        universe = NUMBERS - PICK * tickets + repeated
        best: dict[int, int] = {}
        for hits, floor in table(universe, others):
            best[hits] = min(floor, best.get(hits, floor))
        lowest = UNREACHED
        for hits in sorted(best, reverse=True):
            if best[hits] < lowest:
                lowest = best[hits]
                found.append((repeated, hits, lowest))
    return tuple(found)


@cache
def table(universe: int, others: int) -> tuple[tuple[int, int], ...]:
    best: dict[int, int] = {}
    for hit_counts in combinations_with_replacement(range(PICK + 1), others):
        sizes = [PICK - h for h in hit_counts]
        if sum(sizes) < universe or any(size > universe for size in sizes):
            continue
        floor = 0 if universe < PICK else zone_floor(universe, sizes)
        hits = sum(hit_counts)
        best[hits] = min(floor, best.get(hits, floor))
    return tuple(best.items())


def quotas(total: int, parts: int, smallest: int = 1) -> Iterator[tuple[int, ...]]:
    """Ticket counts per zone, as non-decreasing partitions."""
    if parts == 1:
        if total >= smallest:
            yield (total,)
        return
    for first in range(smallest, total // parts + 1):
        for rest in quotas(total - first, parts - 1, first):
            yield (first, *rest)


def needed_hits(ticket_count: int, repeated: int) -> int:
    uses = PICK * ticket_count - repeated
    even = [uses // NUMBERS + (i < uses % NUMBERS) for i in range(NUMBERS)]
    return sum(z * (z - 1) for z in even)


def add_zone(grid: Grid, choices: tuple[Choice, ...]) -> Grid:
    """Min-plus step over the (repeats, capped hits) grid."""
    rows, columns = grid.shape
    cap = columns - 1
    out = np.full_like(grid, UNREACHED)
    for repeated, hits, floor in choices:
        source = grid[: rows - repeated] + floor
        target = out[repeated:]
        keep = max(0, cap - hits)
        if keep:
            np.minimum(target[:, hits:cap], source[:, :keep], out=target[:, hits:cap])
        np.minimum(target[:, cap], source[:, keep:].min(axis=1), out=target[:, cap])
    return out


def lost_floor(ticket_count: int) -> int:
    spare = PICK * ticket_count - NUMBERS
    cap = needed_hits(ticket_count, 0)
    start = np.full((spare + 1, cap + 1), UNREACHED, dtype=np.int64)
    start[0, 0] = 0
    best = UNREACHED
    for quota in quotas(ticket_count, ZONES):
        grid = start
        for tickets in quota:
            grid = add_zone(grid, zone_choices(tickets, ticket_count))
        for repeated in range(spare + 1):
            need = min(cap, needed_hits(ticket_count, repeated))
            best = min(best, int(grid[repeated, need:].min()))
    return best


def main() -> int:
    stored: Any = json.loads(CERTIFICATE.read_text(encoding="utf-8"))
    failed = stored["outcomes"] != OUTCOMES
    counts: list[int] = []
    for row in stored["results"]:
        ticket_count = row["ticket_count"]
        counts.append(ticket_count)
        lost = lost_floor(ticket_count)
        bound = Fraction(OUTCOMES - lost, OUTCOMES)
        same = lost == row["lost_outcomes_floor"] and str(bound) == row["upper_bound_probability"]
        failed |= not same
        print(
            f"K={ticket_count}: {bound} = {float(bound):.4%} {'OK' if same else 'MISMATCH'}",
            flush=True,
        )
    failed |= counts != list(range(10, 16))
    print("FAILED" if failed else "OK")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
