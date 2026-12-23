"""Tighter 539 upper bounds for K11-K18 from clique density and ticket structure.

Win: at least one ticket matches two or more of the five drawn numbers. Join two
numbers when some ticket holds both, giving a graph G on 39 vertices. A draw loses
exactly when its five numbers are pairwise unjoined: an independent 5-set of G,
equally a K5 of the complement. Every bound below is a floor on those sets.

``r_v`` is the number of tickets holding number ``v``.

Clique density (both exact, both valid for any graph on n vertices with at least
m complement edges):

* ``polyline_floor``: straight lines through the Turan points
  ``((1 - 1/q) n^2 / 2, C(q, j) (n / q)^j)``. Bollobas 1976.
* ``density_floor``: Reiher, "The clique density theorem", Annals of Mathematics
  184 (2016), Conjecture 1.1 (proved there): with ``m = g n^2``, ``s`` the integer
  with ``g`` in ``[(s-1)/(2s), s/(2(s+1))]`` and ``a`` in ``[0, 1/s]`` with
  ``g = s (1 - a^2) / (2(s+1))``, the number of K_j is at least
  ``C(s+1, j) (n/(s+1))^j (1+a)^(j-1) (1-(j-1)a)``. That expression decreases in
  ``a``, so rounding the square root up keeps it a floor.

Ticket recursion (``_table``). G is covered by at most ``k`` tickets of size at
most 5 whose sizes add to at most ``total``, and every vertex is on at least
``least`` tickets. ``i_j(G)`` counts independent j-sets and N[v] is v with its
neighbours.

1. ``j * i_j(G) = sum over v of i_{j-1}(G - N[v])``.
2. In ``G - N[v]`` the tickets holding v are gone (they lie inside N[v]), so at
   most ``k - r_v`` tickets remain, their sizes add to at most ``total - s_v``
   with ``s_v = sum of r_u over u in N[v]``, and each remaining vertex keeps all
   its tickets, so it is still on at least ``least``.
3. ``sum over v of s_v = sum over u of r_u (d_u + 1)`` and ``d_u <= 4 r_u``.
4. For any integer ``L >= 0`` let ``A = min over t of (floor_{j-1}(t) + L t)``.
   Then ``i_{j-1}(G - N[v]) >= A - L (total - s_v)``. Summed over v, the right
   side splits into one term per vertex, depending only on its ``r_v`` and
   ``d_v``; minimise over ``d_v``, then over all ``r_v`` adding to at most
   ``total`` (dynamic programme). Every ``L`` gives a floor; the largest is kept.

At the top, either some number is on no ticket, and then
``i_5(G) = i_5(G - v) + i_4(G - v)``, or every number is on at least one.

K=18 (``surely_loses``): at least one draw always loses. Suppose none does, so G
has no 5 pairwise unjoined numbers. Take a number on the fewest tickets (r), drop
it with its neighbours, and repeat on what is left: each dropped block of ``a``
numbers has ``a <= 4r + 1``, each of them on at least r tickets, r never falls,
and at most 4 blocks fit. The smallest total ``sum of r_v`` this allows
(``smallest_total``) is above 90 unless every number is on at least 2 tickets and
every number on exactly 2 has 9 = 4*2+1 in its closed neighbourhood. Then at
least ``3*39 - 90 = 27`` numbers are on exactly 2 tickets. Read each as an edge
joining its two tickets: the graph is simple (two such numbers sharing both
tickets would give fewer than 9 neighbours) with degrees at most 5, so by
Vizing's theorem its edges split into 6 matchings, one holding at least
``27/6 > 4`` edges. Those 5 numbers share no ticket, a contradiction.

Upper bounds hold for every K-ticket set, duplicates included; they are not
tight. K19 and K20 keep the trivial bound.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from fractions import Fraction
from functools import cache
from math import ceil, comb, isqrt
from pathlib import Path
from typing import Any, Final, cast

import numpy as np
import numpy.typing as npt

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.research.t539_k11_k20_certificate import upper_bound

NUMBERS: Final = 39
DRAWN: Final = 5
OUTCOMES: Final = comb(NUMBERS, DRAWN)
COUNTS: Final = tuple(range(11, 21))
REPO_ROOT: Final = Path(__file__).resolve().parents[3]
DESTINATION: Final = REPO_ROOT / "docs/certificates/t539-k11-k20-density-ceilings.json"
SCALE: Final = 10**12
# Multipliers L of step 4, by j. Any choice is valid; more values only tighten.
MULTIPLIERS: Final = {
    3: (1, 2, 4),
    4: (*range(61), *range(65, 151, 5)),
    5: (*range(0, 401, 10), *range(450, 1501, 50)),
}
_IMPOSSIBLE: Final = 1 << 50  # no such graph: any floor holds

type Ints = npt.NDArray[np.int64]


# --- clique density ---------------------------------------------------------------


def polyline_floor(vertices: int, edges: int, size: int = DRAWN) -> Fraction:
    """K_size floor of a graph with ``edges`` edges: lines between Turan points."""
    if size < 3 or not 0 <= edges <= comb(vertices, 2):
        raise ValueError("invalid clique size or edge count")
    density = Fraction(edges, vertices * vertices)
    parts = 1
    while density > Fraction(parts, 2 * (parts + 1)):
        parts += 1
    # density lies between the Turan points for `parts` and `parts + 1` classes.
    low_x, high_x = Fraction(parts - 1, 2 * parts), Fraction(parts, 2 * (parts + 1))
    low_y = comb(parts, size) * Fraction(vertices, parts) ** size
    high_y = comb(parts + 1, size) * Fraction(vertices, parts + 1) ** size
    return low_y + (high_y - low_y) * (density - low_x) / (high_x - low_x)


def _root_up(value: Fraction) -> Fraction:
    """Smallest multiple of 1/SCALE that is at least sqrt(value)."""
    root = isqrt(value.numerator * SCALE * SCALE // value.denominator)
    if Fraction(root * root, SCALE * SCALE) < value:
        root += 1
    return Fraction(root, SCALE)


@cache
def density_floor(vertices: int, edges: int, size: int = DRAWN) -> int:
    """K_size floor from the clique density theorem, rounded down to stay valid."""
    if size < 3 or not 0 <= edges <= comb(vertices, 2):
        raise ValueError("invalid clique size or edge count")
    if edges == 0 or vertices < size:
        return 0
    if edges == comb(vertices, 2):
        return comb(vertices, size)
    density = Fraction(edges, vertices * vertices)
    s = 1
    while density > Fraction(s, 2 * (s + 1)):
        s += 1
    if s + 1 < size:
        return 0
    a = _root_up(1 - density * Fraction(2 * (s + 1), s))
    count = comb(s + 1, size) * Fraction(vertices, s + 1) ** size
    return max(0, ceil(count * (1 + a) ** (size - 1) * (1 - (size - 1) * a)))


# --- ticket recursion -------------------------------------------------------------


def edge_cap(vertices: int, total: int) -> int:
    """Most pairs that tickets of size <= 5 with sizes adding to ``total`` join."""
    full, rest = divmod(total, 5)
    return min(10 * full + comb(rest, 2), comb(vertices, 2))


def _spread(cost: Ints, vertices: int, width: int) -> Ints:
    """Least sum of ``cost[r_v]`` over all vertices with sum of r_v <= index."""

    def combine(left: Ints, right: Ints) -> Ints:
        out = np.full(width, _IMPOSSIBLE, dtype=np.int64)
        for r in range(width):
            if right[r] < _IMPOSSIBLE:
                np.minimum(out[r:], left[: width - r] + right[r], out=out[r:])
        return out

    total = np.zeros(width, dtype=np.int64)
    power = np.full(width, _IMPOSSIBLE, dtype=np.int64)
    power[: len(cost)] = cost
    remaining = vertices
    while remaining:  # binary powering of one vertex's costs
        if remaining & 1:
            total = combine(total, power)
        remaining >>= 1
        if remaining:
            power = combine(power, power)
    return np.minimum.accumulate(total)


@cache
def _table(j: int, vertices: int, k: int, least: int) -> Ints:
    """Floor on independent j-sets, indexed by the total ticket size 0..5k."""
    width = 5 * k + 1
    totals = np.arange(width)
    if vertices < j:
        out = np.zeros(width, dtype=np.int64)
    else:
        pairs = comb(vertices, 2)
        spare = [pairs - edge_cap(vertices, t) for t in range(width)]
        if j == 2:
            out = np.array(spare, dtype=np.int64)
        else:
            out = np.array([density_floor(vertices, m, j) for m in spare], dtype=np.int64)
            out[0] = comb(vertices, j)
            if k:
                out = np.maximum(out, _recursion_floor(j, vertices, k, least))
    return np.where(totals < least * vertices, _IMPOSSIBLE, out)


def _recursion_floor(j: int, vertices: int, k: int, least: int) -> Ints:
    width = 5 * k + 1
    totals = np.arange(width)
    best = np.zeros(width, dtype=np.int64)
    for factor in MULTIPLIERS[j]:
        cost = np.full(min(k, width - 1) + 1, _IMPOSSIBLE, dtype=np.int64)
        for r in range(least, len(cost)):
            for d in range(min(4 * r, vertices - 1) + 1):
                child = _table(j - 1, vertices - 1 - d, k - r, least)
                lowest = int((child + factor * np.arange(len(child))).min())
                if lowest < _IMPOSSIBLE:
                    cost[r] = min(int(cost[r]), lowest + factor * r * (d + 1))
        summed = _spread(cost, vertices, width)
        value = -((vertices * factor * totals - summed) // j)
        best = np.maximum(best, np.where(summed >= _IMPOSSIBLE // 2, _IMPOSSIBLE, value))
    return best


def ticket_floor(k: int, vertices: int = NUMBERS) -> int:
    """Draws that every ``k``-ticket set loses, by the recursion."""
    if k < 1 or vertices < DRAWN + 1:
        raise ValueError("expected k >= 1 and at least 6 numbers")
    total = 5 * k
    on_some = int(_table(DRAWN, vertices, k, 1)[total])
    isolated = int(_table(DRAWN, vertices - 1, k, 0)[total]) + int(
        _table(DRAWN - 1, vertices - 1, k, 0)[total]
    )
    return min(on_some, isolated)


# --- at least one losing draw -----------------------------------------------------


@cache
def smallest_total(vertices: int, blocks: int, least: int) -> int:
    """Least sum of r_v if at most ``blocks`` numbers are pairwise unjoined."""
    if vertices == 0:
        return 0
    if blocks == 0:
        return _IMPOSSIBLE
    return min(
        r * a + smallest_total(vertices - a, blocks - 1, r)
        for r in range(least, NUMBERS)
        for a in range(1, min(4 * r + 1, vertices) + 1)
    )


def surely_loses(k: int) -> bool:
    """Whether the block argument above proves every ``k``-ticket set loses a draw."""
    allowed = [
        (r, a)
        for r in range(NUMBERS)
        for a in range(1, min(4 * r + 1, NUMBERS) + 1)
        if r * a + smallest_total(NUMBERS - a, DRAWN - 2, r) <= 5 * k
    ]
    if not allowed:
        return True
    # Numbers on exactly 2 tickets: at least 3*39 - 5k, and Vizing needs more than 6*4.
    return set(allowed) == {(2, 9)} and 3 * NUMBERS - 5 * k > 6 * (DRAWN - 1)


# --- certificate ------------------------------------------------------------------


def losing_floor(k: int) -> tuple[int, str]:
    """Best proven number of losing draws of this module and the method."""
    floors = {  # ties keep the earlier, simpler method
        "density": density_floor(NUMBERS, comb(NUMBERS, 2) - min(10 * k, comb(NUMBERS, 2))),
        "recursion": ticket_floor(k),
        "blocks": int(surely_loses(k)),
    }
    method = max(floors, key=floors.__getitem__)
    return floors[method], method if floors[method] else "none"


def _percent(wins: int) -> float:
    return round(float(Fraction(100 * wins, OUTCOMES)), 6)


def build_certificate() -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for k in COUNTS:
        best = best_known_t539(k)
        if best is None:
            raise ValueError(f"missing catalog entry K={k}")
        wins = int(best.probability * OUTCOMES)
        previous = upper_bound(k)[0]
        spare = comb(NUMBERS, 2) - 10 * k
        lines = OUTCOMES - ceil(polyline_floor(NUMBERS, spare))
        floor, method = losing_floor(k)
        bound = min(previous, OUTCOMES - floor)
        if wins > bound:
            raise ValueError(f"catalog exceeds bound K={k}")
        rows.append(
            {
                "k": k,
                "best_known_winning_draws": wins,
                "best_known_percent": _percent(wins),
                "previous_upper_bound_winning_draws": previous,
                "previous_upper_bound_percent": _percent(previous),
                "polyline_upper_bound_winning_draws": lines,
                "polyline_upper_bound_percent": _percent(lines),
                "density_upper_bound_winning_draws": OUTCOMES - density_floor(NUMBERS, spare),
                "recursion_upper_bound_winning_draws": OUTCOMES - ticket_floor(k),
                "upper_bound_winning_draws": bound,
                "upper_bound_method": method,
                "upper_bound_exact": str(Fraction(bound, OUTCOMES)),
                "upper_bound_percent": _percent(bound),
                "gap_pp": _percent(bound - wins),
            }
        )
    return {
        "event": "at least one ticket matches two or more drawn numbers",
        "draws": OUTCOMES,
        "method": "Clique density theorem, ticket-deletion recursion and, for one losing "
        "draw, the block argument; see the module docstring of "
        "t539_k11_k20_density_ceilings_r1.",
        "upper_bound_scope": "All K-ticket sets, including duplicates; not tight.",
        "multipliers": {str(j): list(values) for j, values in MULTIPLIERS.items()},
        "results": rows,
    }


def _render(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="recompute and compare, no write")
    args = parser.parse_args(argv)
    payload = build_certificate()
    if not cast(bool, args.check):
        DESTINATION.write_text(_render(payload), encoding="utf-8")
        return 0
    same = DESTINATION.read_text(encoding="utf-8") == _render(payload)
    print("OK" if same else "MISMATCH", DESTINATION)
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main())
