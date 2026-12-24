"""Recompute the 539 K11-K18 density ceilings without importing their module.

Reads only ``docs/certificates/t539-k11-k20-density-ceilings.json``. It repeats the
argument of ``t539_k11_k20_density_ceilings_r1`` with its own code: the ticket
recursion adds one vertex at a time for all multipliers at once, the square root
is rounded up by bisection, and the K18 block search is written again.
"""

from __future__ import annotations

import json
import sys
from fractions import Fraction
from functools import cache
from math import ceil, comb
from pathlib import Path
from typing import Any, cast

import numpy as np
import numpy.typing as npt

CERTIFICATE = (
    Path(__file__).resolve().parents[1] / "docs/certificates/t539-k11-k20-density-ceilings.json"
)
OUTCOMES = comb(39, 5)
NEVER = 1 << 50
SCALE = 10**12

type Ints = npt.NDArray[np.int64]


@cache
def theorem(n: int, m: int, j: int) -> int:
    """Clique density theorem: K_j floor with n vertices and m edges."""
    if m == 0 or n < j:
        return 0
    if m == comb(n, 2):
        return comb(n, j)
    g = Fraction(m, n * n)
    s = next(s for s in range(1, n * n) if g <= Fraction(s, 2 * s + 2))
    if s + 1 < j:
        return 0
    square = (1 - g * (2 * s + 2) / s) * SCALE * SCALE
    low, high = 0, SCALE
    while low < high:  # smallest integer whose square reaches `square`
        middle = (low + high) // 2
        low, high = (low, middle) if middle * middle >= square else (middle + 1, high)
    a = Fraction(low, SCALE)
    value = comb(s + 1, j) * (Fraction(n, s + 1) ** j) * (1 + a) ** (j - 1) * (1 - (j - 1) * a)
    return max(0, ceil(value))


class Recursion:
    def __init__(self, multipliers: dict[int, list[int]]) -> None:
        self.multipliers = {j: np.array(v, dtype=np.int64) for j, v in multipliers.items()}
        self.tables: dict[tuple[int, int, int, int], Ints] = {}
        self.minima: dict[tuple[int, int, int, int], Ints] = {}

    def table(self, j: int, n: int, k: int, least: int) -> Ints:
        key = (j, n, k, least)
        if key in self.tables:
            return self.tables[key]
        totals = np.arange(5 * k + 1)
        out = np.zeros(len(totals), dtype=np.int64)
        if n >= j:
            for t in range(len(totals)):
                joined = min(10 * (t // 5) + comb(t % 5, 2), comb(n, 2))
                spare = comb(n, 2) - joined
                out[t] = spare if j == 2 else theorem(n, spare, j)
            if j > 2:
                out[0] = comb(n, j)
                if k:
                    out = np.maximum(out, self.recursion(j, n, k, least))
        out[totals < least * n] = NEVER
        self.tables[key] = out
        return out

    def lowest(self, j: int, n: int, k: int, least: int) -> Ints:
        """For each multiplier L of level j+1: min over t of table[t] + L t."""
        key = (j, n, k, least)
        if key not in self.minima:
            table = self.table(j, n, k, least)
            factors = self.multipliers[j + 1]
            self.minima[key] = (table + factors[:, None] * np.arange(len(table))).min(axis=1)
        return self.minima[key]

    def recursion(self, j: int, n: int, k: int, least: int) -> Ints:
        factors = self.multipliers[j]
        width = 5 * k + 1
        choices = min(k, width - 1) + 1
        cost = np.full((len(factors), choices), NEVER, dtype=np.int64)
        for r in range(least, choices):
            for d in range(min(4 * r, n - 1) + 1):
                child = self.lowest(j - 1, n - 1 - d, k - r, least)
                value = np.where(child < NEVER, child + factors * r * (d + 1), NEVER)
                cost[:, r] = np.minimum(cost[:, r], value)
        # spent[b, r] is b - r, or the extra "impossible" column when r > b.
        spent = np.array(
            [[b - r if r <= b else width for r in range(choices)] for b in range(width)]
        )
        best = np.full((len(factors), width + 1), NEVER, dtype=np.int64)
        best[:, :width] = 0
        for _ in range(n):
            best[:, :width] = np.minimum(
                (best[:, spent] + cost[:, None, :]).min(axis=2), NEVER
            )
        summed = np.minimum.accumulate(best[:, :width], axis=1)
        scaled = summed - n * factors[:, None] * np.arange(width)
        floors = np.where(summed >= NEVER // 2, NEVER, -(-scaled // j))
        return np.maximum(floors.max(axis=0), 0)

    def losing(self, k: int) -> int:
        every = int(self.table(5, 39, k, 1)[5 * k])
        isolated = int(self.table(5, 38, k, 0)[5 * k]) + int(self.table(4, 38, k, 0)[5 * k])
        return min(every, isolated)


@cache
def blocks(n: int, count: int, least: int) -> int:
    """Least total of tickets-per-number for n numbers in at most ``count`` blocks."""
    if n == 0 or count == 0:
        return 0 if n == 0 else NEVER
    best = NEVER
    for r in range(least, 39):
        for size in range(1, min(4 * r + 1, n) + 1):
            best = min(best, r * size + blocks(n - size, count - 1, r))
    return best


def eighteen_loses() -> bool:
    fits = {
        (r, size)
        for r in range(39)
        for size in range(1, min(4 * r + 1, 39) + 1)
        if r * size + blocks(39 - size, 3, r) <= 90
    }
    doubles = 3 * 39 - 90  # numbers on exactly two tickets
    return fits == {(2, 9)} and doubles > 6 * 4


def main() -> int:
    data = cast(dict[str, Any], json.loads(CERTIFICATE.read_text(encoding="utf-8")))
    multipliers = cast(dict[str, list[int]], data["multipliers"])
    recursion = Recursion({int(j): values for j, values in multipliers.items()})
    ok = True
    for row in cast(list[dict[str, Any]], data["results"]):
        k = int(row["k"])
        claimed = OUTCOMES - int(row["upper_bound_winning_draws"])
        if k <= 17:
            dense = theorem(39, comb(39, 2) - 10 * k, 5)
            found = max(dense, recursion.losing(k))
        elif k == 18:
            found = int(eighteen_loses())
        else:
            found = 0
        ok &= found == claimed
        print(f"K={k} losing floor recomputed={found} certificate={claimed}", flush=True)
    print("OK" if ok else "MISMATCH")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
