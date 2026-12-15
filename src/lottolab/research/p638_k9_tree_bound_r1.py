"""Power Lotto K=9: a tighter upper bound from pairwise draw overlaps (task D3, R1).

``p638_k7_k9_optimality_r1`` (Q2) bounds the K=9 any-prize probability by a
union bound per zone: a zone loses the six-sets that avoid its tickets and give
every other ticket at most two hits, and Q2 subtracts each other ticket's
"three or more hits" set ``A_k`` separately. Its optimum (84.3888%) stacks
overlap on a few ticket pairs, where the sets ``A_k`` coincide and the union
bound counts the same draws twice. This module keeps Q2's lemmas (all 38
numbers used, seven single zones and one pair zone ``(a, b)``) and its pair-zone
floor, and sharpens every single zone ``w`` with second-order terms:

* Hunter's bound: ``|U A_k| <= sum |A_k| - sum_{(k,l) in T} |A_k & A_l|`` for
  any spanning tree ``T``; a forest of known edges is enough.
* Uniform weights: ``|U A_k| <= S1 - (2/7) S2``. A draw that gives ``m``
  tickets three or more hits uses ``3m`` ticket-number incidences on six
  numbers, at most ``6 + 16`` in total, so ``m <= 7`` and
  ``1 - m + (2/7) C(m, 2) <= 0`` for ``1 <= m <= 7``.
* Empty-triangle correction: when three tickets have at most two pairwise
  shared numbers in total, their three three-hit events cannot all occur on
  the same six-number draw. All three pair intersections can then be counted
  together, and the other events attached using a maximum spanning forest.

``|A_k & A_l|`` inside zone ``w`` depends on ``|S_k - S_w|``,
``|S_l - S_w|`` and ``|(S_k & S_l) - S_w|``; only pairwise overlaps
``o_ij = |S_i & S_j|`` are kept, so the triple ``|S_w & S_k & S_l|`` takes its
worst value. The resulting floor ``B(o)`` is minimised over every symmetric
integer matrix ``o`` (entries 0..6) that a layout could have:

* ``sum o_ij >= 16`` (``sum_x C(|E_x|, 2) >= sum_x (|E_x| - 1) = 6*9 - 38``);
* ``o_wk + o_wl <= 6 + o_kl`` (``S_w & S_k`` and ``S_w & S_l`` meet inside
  ``S_k & S_l``);
* for every ticket ``a`` and ticket set ``K``:
  ``sum_K o_ak - sum_{k<l in K} min(o_ak, o_al, o_kl) <= 6``
  (Bonferroni on the six numbers of ``a``).

The minimum is found by branch and bound: tickets are added one row of ``o``
at a time (pair tickets first), rows are kept lexicographically largest over
relabellings of the single tickets and of ``a, b``, and a node is cut when its
floor reaches the incumbent. The node floor adds the exact floor of assigned
entries, the corrections already determined, a per-future-ticket table (its
cheapest row against the known tickets, corrections included for rows with at
most one overlap unit, floor-only otherwise) and a knapsack over the rest.
All arithmetic is in integers scaled by 7.
The triangle correction is evaluated at complete matrices; partial-node
pruning retains the original lower bound so no monotonicity is assumed.
"""

from __future__ import annotations

import argparse
import itertools
import json
import random
import sys
import time
from collections.abc import Sequence
from fractions import Fraction
from functools import cache
from math import comb
from pathlib import Path
from typing import Any, Final

from lottolab.research.p638_k7_k9_optimality_r1 import (
    NUMBERS,
    OUTCOMES,
    PICK,
    ZONES,
    PowerLayout,
    extra_copies,
    k9_overlap_union_bound,
)

TICKETS: Final = ZONES + 1
NEED: Final = extra_copies(TICKETS)
UNIVERSE: Final = NUMBERS - PICK
SCALE: Final = 7
"""Every floor is stored times 7, so the 2/7 weight stays an integer."""
UNIFORM_WEIGHT: Final = 2
INF: Final = 1 << 62
ENUMERATED_UNITS: Final = 1
"""Future rows with at most this many overlap units get their zone correction."""

type Matrix = list[list[int]]


@cache
def three_plus(universe: int, size: int) -> int:
    """Six-sets of ``universe`` numbers with three or more in a fixed ``size``-set."""
    return sum(
        comb(size, j) * comb(universe - size, PICK - j) for j in range(3, min(size, PICK) + 1)
    )


@cache
def both_three_plus(universe: int, a: int, b: int, common: int) -> int:
    """Six-sets with three or more in ``A`` and in ``B``.

    ``|A| = a``, ``|B| = b`` and ``|A & B| = common``.
    """
    rest = universe - a - b + common
    total = 0
    for x in range(min(common, PICK) + 1):
        for y in range(min(a - common, PICK - x) + 1):
            for z in range(min(b - common, PICK - x - y) + 1):
                w = PICK - x - y - z
                if w > rest or x + y < 3 or x + z < 3:
                    continue
                total += comb(common, x) * comb(a - common, y) * comb(b - common, z) * comb(rest, w)
    return total


@cache
def pair_weight(o_wk: int, o_wl: int, o_kl: int) -> int:
    """Fewest draws in zone ``w`` hitting tickets ``k`` and ``l`` three times each.

    The triple ``|S_w & S_k & S_l|`` is unknown: it lies between
    ``o_wk + o_wl - 6`` and ``min(o_wk, o_wl, o_kl)``.
    """
    size_k, size_l = PICK - o_wk, PICK - o_wl
    values = [
        both_three_plus(UNIVERSE, size_k, size_l, o_kl - triple)
        for triple in range(max(0, o_wk + o_wl - PICK), min(o_wk, o_wl, o_kl) + 1)
        if o_kl - triple <= min(size_k, size_l)
    ]
    return min(values) if values else 0


WEIGHTS: Final = [
    [[pair_weight(a, b, c) for c in range(PICK + 1)] for b in range(PICK + 1)]
    for a in range(PICK + 1)
]
FULL: Final = three_plus(UNIVERSE, PICK)


def single_pair_cost(overlap: int) -> int:
    """Floor added by two single tickets sharing ``overlap`` numbers (both zones)."""
    return SCALE * 2 * (FULL - three_plus(UNIVERSE, PICK - overlap))


def pair_ticket_cost(p: int, q: int, pair_overlap: int) -> int:
    """Floor added by a single ticket meeting ``a`` in ``p`` and ``b`` in ``q`` numbers."""
    universe = 2 * UNIVERSE - NUMBERS + pair_overlap
    kept = PICK - (p + q - min(p, q, pair_overlap))
    return SCALE * (
        (FULL - three_plus(UNIVERSE, PICK - p))
        + (FULL - three_plus(UNIVERSE, PICK - q))
        + three_plus(universe, PICK)
        - three_plus(universe, kept)
    )


def base_floor(pair_overlap: int) -> int:
    """Floor with no single ticket overlapping anything (Q2's constant term)."""
    universe = 2 * UNIVERSE - NUMBERS + pair_overlap
    return SCALE * (
        (ZONES - 1) * (comb(UNIVERSE, PICK) - ZONES * FULL)
        + comb(universe, PICK)
        - (ZONES - 1) * three_plus(universe, PICK)
    )


def _max_forest(edges: list[tuple[int, int, int]]) -> int:
    edges.sort(reverse=True)
    parent = list(range(TICKETS))
    total = 0
    for weight, k, m in edges:
        while parent[k] != k:
            k = parent[k]
        while parent[m] != m:
            m = parent[m]
        if k != m:
            parent[k] = m
            total += weight
    return total


def zone_correction(o: Matrix, row: Sequence[int], known: int, skip: int) -> int:
    """Scaled second-order correction of one zone over the tickets ``< known``."""
    edges: list[tuple[int, int, int]] = []
    total = 0
    for k in range(known):
        if k == skip:
            continue
        weights_k = WEIGHTS[row[k]]
        o_k = o[k]
        for m in range(k + 1, known):
            if m == skip:
                continue
            weight = weights_k[row[m]][o_k[m]]
            if weight:
                total += weight
                edges.append((weight, k, m))
    if not edges:
        return 0
    return max(SCALE * _max_forest(edges), UNIFORM_WEIGHT * total)


def triangle_correction(o: Matrix, w: int) -> int:
    """A tree plus one triangle whose three events cannot meet.

    Three three-hit events need nine incidences in a six-number draw. If
    their ticket pairs share at most two numbers in total, their intersection
    is empty. Inclusion-exclusion then allows all three triangle edges; a
    maximum spanning forest attaches the remaining events to that triangle.
    """
    ids = [k for k in range(TICKETS) if k != w]
    edges = [
        (WEIGHTS[o[w][k]][o[w][m]][o[k][m]], k, m)
        for k, m in itertools.combinations(ids, 2)
    ]
    edges.sort(reverse=True)
    best = 0
    for a, b, c in itertools.combinations(ids, 3):
        if o[a][b] + o[a][c] + o[b][c] > 2:
            continue
        parent = list(range(TICKETS))

        def root(v: int, parents: list[int] = parent) -> int:
            while parents[v] != v:
                v = parents[v]
            return v

        value = 0
        for k, m in ((a, b), (a, c), (b, c)):
            value += WEIGHTS[o[w][k]][o[w][m]][o[k][m]]
            parent[root(k)] = root(m)
        for weight, k, m in edges:
            left, right = root(k), root(m)
            if left != right:
                parent[left] = right
                value += weight
        best = max(best, SCALE * value)
    return best


def capacity_ok(o: Matrix, row: Sequence[int], known: int, skip: int) -> bool:
    """Bonferroni on the six numbers of one ticket, over every set of known tickets."""
    ids = [k for k in range(known) if k != skip and row[k] > 0]
    if sum(row[k] for k in ids) <= PICK:
        return True
    n = len(ids)
    loss = [[min(row[ids[i]], row[ids[j]], o[ids[i]][ids[j]]) for j in range(n)] for i in range(n)]
    for mask in range(1, 1 << n):
        members = [i for i in range(n) if mask >> i & 1]
        value = sum(row[ids[i]] for i in members)
        if value <= PICK:
            continue
        value -= sum(loss[i][j] for x, i in enumerate(members) for j in members[:x])
        if value > PICK:
            return False
    return True


def matrix_ok(o: Matrix) -> bool:
    """Constraints every real layout's overlap matrix meets (pair tickets 0 and 1)."""
    for w in range(TICKETS):
        for k in range(TICKETS):
            for m in range(k + 1, TICKETS):
                if w not in (k, m) and o[w][k] + o[w][m] > PICK + o[k][m]:
                    return False
        if not capacity_ok(o, o[w], TICKETS, w):
            return False
    return sum(o[i][j] for i in range(TICKETS) for j in range(i + 1, TICKETS)) >= NEED


def floor_value(o: Matrix) -> int:
    """Scaled floor ``7 B(o)``: Q2's pairwise floor plus the zone corrections."""
    pair_overlap = o[0][1]
    value = base_floor(pair_overlap)
    value += sum(pair_ticket_cost(o[0][k], o[1][k], pair_overlap) for k in range(2, TICKETS))
    value += sum(
        single_pair_cost(o[k][m]) for k in range(2, TICKETS) for m in range(k + 1, TICKETS)
    )
    value += sum(
        max(zone_correction(o, o[w], TICKETS, w), triangle_correction(o, w))
        for w in range(2, TICKETS)
    )
    return value


def overlap_matrix(layout: PowerLayout) -> Matrix:
    """Overlap matrix with the pair-zone tickets first (zone lemma layouts only)."""
    zones = [zone for _, zone in layout]
    shared = [zone for zone in set(zones) if zones.count(zone) == 2]
    if len(layout) != TICKETS or len(shared) != 1 or len(set(zones)) != ZONES:
        raise ValueError("need nine tickets on all eight zones")
    order = sorted(range(TICKETS), key=lambda t: zones[t] != shared[0])
    sets = [set(layout[t][0]) for t in order]
    return [[len(sets[i] & sets[j]) for j in range(TICKETS)] for i in range(TICKETS)]


def exact_lost(layout: PowerLayout) -> int:
    """Lost outcomes of a layout, by counting every six-set (numpy)."""
    import numpy as np

    draws = np.array(list(itertools.combinations(range(1, NUMBERS + 1), PICK)), dtype=np.int8)
    low = np.ones(len(draws), dtype=bool)
    missed = {zone: np.ones(len(draws), dtype=bool) for zone in range(1, ZONES + 1)}
    for numbers, zone in layout:
        member = np.zeros(NUMBERS + 1, dtype=np.int8)
        member[list(numbers)] = 1
        hits = member[draws].sum(axis=1)
        low &= hits <= 2
        missed[zone] &= hits == 0
    return sum(int((low & avoid).sum()) for avoid in missed.values())


def _knapsack(items: Sequence[Sequence[int]]) -> list[int]:
    """Least total cost to supply at least ``r`` units, for each ``r <= NEED``."""
    current = [0] + [INF] * NEED
    for costs in items:
        current = _convolve(current, costs)
    return current


def _convolve(left: Sequence[int], right: Sequence[int]) -> list[int]:
    """Min-plus product of two "at least ``r`` units" tables.

    Both tables are non-decreasing, so the cheapest way to supply at least
    ``k`` units splits exactly ``k`` (results stay non-decreasing).
    """
    return [min(INF, min([left[i] + right[k - i] for i in range(k + 1)])) for k in range(NEED + 1)]


class _Search:
    """Branch and bound for ``min 7 B(o)`` at one pair overlap ``o_ab``."""

    def __init__(self, pair_overlap: int, incumbent: int) -> None:
        self.pair_overlap = pair_overlap
        self.best = incumbent
        self.best_matrix: Matrix | None = None
        self.nodes = 0
        self.o: Matrix = [[PICK if i == j else 0 for j in range(TICKETS)] for i in range(TICKETS)]
        self.o[0][1] = self.o[1][0] = pair_overlap
        self.pq = {
            (p, q): pair_ticket_cost(p, q, pair_overlap)
            for p in range(PICK + 1)
            for q in range(PICK + 1)
            if p + q <= PICK + pair_overlap
        }
        self.pq_order = sorted(self.pq)
        self.single = [single_pair_cost(v) for v in range(PICK + 1)]
        single_units = [min(self.single[v:]) for v in range(PICK + 1)] + [INF] * (NEED - PICK)
        self.single_units = single_units[: NEED + 1]
        pq_units = [INF] * (NEED + 1)
        for (p, q), cost in self.pq.items():
            for u in range(min(p + q, NEED) + 1):
                pq_units[u] = min(pq_units[u], cost)
        self.ss_tables = [_knapsack([self.single_units] * n) for n in range(29)]
        self.row_floor = [
            _knapsack([pq_units, *[self.single_units] * known_singles])
            for known_singles in range(TICKETS - 1)
        ]

    def run(self) -> None:
        self.complete(1, base_floor(self.pair_overlap), self.pair_overlap, 0)

    def canonical(self, t: int) -> bool:
        """No relabelling of tickets ``<= t`` makes the row-ordered prefix larger."""
        o = self.o
        perm = [0] * TICKETS
        used = [False] * TICKETS

        def visit(r: int) -> bool:
            if r > t:
                return True
            for x in (0, 1) if r < 2 else range(2, t + 1):
                if used[x]:
                    continue
                order = 0
                o_x, o_r = o[x], o[r]
                for c in range(r):
                    w, v = o_x[perm[c]], o_r[c]
                    if w != v:
                        order = 1 if w > v else -1
                        break
                if order > 0:
                    return False
                if order == 0:
                    perm[r] = x
                    used[x] = True
                    fine = visit(r + 1)
                    used[x] = False
                    if not fine:
                        return False
            return True

        return visit(0)

    def future_table(self, t: int) -> list[int]:
        """Least cost (floor + own zone correction) of one future row vs tickets ``<= t``."""
        o = self.o
        table = list(self.row_floor[t - 1])
        known = t + 1
        row = [0] * TICKETS
        candidates: list[tuple[int, int]] = [(-1, 0)]
        candidates += [(k, 1) for k in range(known)]
        for position, value in candidates:
            if position >= 0:
                row[position] = value
            if self._row_feasible(row, known):
                cost = self.pq.get((row[0], row[1]), INF)
                if cost < INF:
                    cost += sum(self.single[row[k]] for k in range(2, known))
                    cost += zone_correction(o, row, known, TICKETS)
                    units = sum(row[:known])
                    for u in range(units + 1):
                        table[u] = min(table[u], cost)
            if position >= 0:
                row[position] = 0
        return table

    def _row_feasible(self, row: Sequence[int], known: int) -> bool:
        o = self.o
        for k in range(known):
            for m in range(k + 1, known):
                a, b, c = row[k], row[m], o[k][m]
                if a + b > PICK + c or a + c > PICK + b or b + c > PICK + a:
                    return False
        return capacity_ok(o, row, known, TICKETS)

    def complete(self, t: int, floor: int, units: int, tail: int) -> None:
        """Rows ``0..t`` are fixed."""
        self.nodes += 1
        o = self.o
        if t >= 2 and not self.canonical(t):
            return
        if any(not capacity_ok(o, o[a], t + 1, a) for a in range(t + 1)):
            return
        corrections = sum(zone_correction(o, o[w], t + 1, w) for w in range(2, t + 1))
        if floor + corrections + tail >= self.best:
            return
        need = max(0, NEED - units)
        if t == TICKETS - 1:
            if units >= NEED:
                value = floor_value(o)
                if value < self.best:
                    self.best = value
                    self.best_matrix = [list(r) for r in o]
            return
        table = self.future_table(t)
        future = TICKETS - 1 - t
        rest = future - 1
        rows_after = self.ss_tables[0]
        for _ in range(rest):
            rows_after = _convolve(rows_after, table)
        rows_all = _convolve(rows_after, table)
        bound = _convolve(rows_all, self.ss_tables[future * (future - 1) // 2])
        if floor + corrections + bound[need] >= self.best:
            return
        k = t + 1
        tails = [
            _convolve(rows_after, self.ss_tables[(k - 2 - j) + rest + rest * (rest - 1) // 2])
            for j in range(k - 1)
        ]
        self.row(k, floor, units, corrections, tails)

    def row(self, k: int, floor: int, units: int, corrections: int, tails: list[list[int]]) -> None:
        o = self.o
        previous = (o[0][k - 1], o[1][k - 1]) if k > 2 else None
        for p, q in self.pq_order:
            if previous is not None and (p, q) > previous:
                continue
            floor2 = floor + self.pq[(p, q)]
            units2 = units + p + q
            correction = UNIFORM_WEIGHT * WEIGHTS[p][q][self.pair_overlap]
            tail = tails[0][max(0, NEED - units2)]
            if floor2 + corrections + correction + tail >= self.best:
                continue
            o[0][k] = o[k][0] = p
            o[1][k] = o[k][1] = q
            self.entry(k, 2, floor2, units2, corrections + correction, tails, tail)
        o[0][k] = o[k][0] = o[1][k] = o[k][1] = 0

    def entry(
        self,
        k: int,
        m: int,
        floor: int,
        units: int,
        corrections: int,
        tails: list[list[int]],
        tail: int,
    ) -> None:
        if m == k:
            self.complete(k, floor, units, tail)
            return
        o = self.o
        o_k, o_m = o[k], o[m]
        for v in range(PICK + 1):
            if any(
                v + o_k[w] > PICK + o_m[w]
                or v + o_m[w] > PICK + o_k[w]
                or o_k[w] + o_m[w] > PICK + v
                for w in range(k)
                if w != m
            ):
                continue
            floor2 = floor + self.single[v]
            units2 = units + v
            correction = UNIFORM_WEIGHT * sum(WEIGHTS[o_k[j]][v][o[j][m]] for j in range(m))
            tail2 = tails[m - 1][max(0, NEED - units2)]
            if floor2 + corrections + correction + tail2 >= self.best:
                continue
            o_k[m] = o_m[k] = v
            self.entry(k, m + 1, floor2, units2, corrections + correction, tails, tail2)
        o_k[m] = o_m[k] = 0


def minimise(incumbent: int, pair_overlaps: Sequence[int] = range(PICK + 1)) -> dict[str, Any]:
    """Least ``7 B(o)`` below ``incumbent`` (scaled), or ``incumbent`` if none is lower."""
    best: int = incumbent
    best_matrix: Matrix | None = None
    nodes: list[int] = []
    for pair_overlap in pair_overlaps:
        search = _Search(pair_overlap, best)
        search.run()
        nodes.append(search.nodes)
        if search.best_matrix is not None:
            best, best_matrix = search.best, search.best_matrix
        print(
            f"pair_overlap={pair_overlap} nodes={search.nodes} best_x7={best}",
            file=sys.stderr,
            flush=True,
        )
    return {"scaled_floor": best, "matrix": best_matrix, "nodes_per_pair_overlap": nodes}


def bound_probability(scaled_floor: int) -> Fraction:
    """Win probability allowed by a scaled lost-outcome floor (rounded up to whole outcomes)."""
    lost = -(-scaled_floor // SCALE)
    return Fraction(OUTCOMES - lost, OUTCOMES)


REPO_ROOT = Path(__file__).resolve().parents[3]
CERTIFICATE_PATH = REPO_ROOT / "docs/research/matrix-native-results/p638-k9-tree-bound-r1.json"
CHECK_COMMAND: Final = "PYTHONPATH=src python -m lottolab.research.p638_k9_tree_bound_r1 --check"
FULL_COMMAND: Final = f"{CHECK_COMMAND} --full"
SMOKE_TARGET: Final = 3_600_000
"""``--check`` reruns the search below this many lost outcomes (seconds, not the hour)."""
SEED_MATRIX: Final = (
    (6, 0, 3, 3, 1, 0, 0, 0, 0),
    (0, 6, 3, 3, 0, 0, 0, 0, 0),
    (3, 3, 6, 3, 0, 0, 0, 0, 0),
    (3, 3, 3, 6, 0, 0, 0, 0, 0),
    (1, 0, 0, 0, 6, 0, 0, 0, 0),
    (0, 0, 0, 0, 0, 6, 0, 0, 0),
    (0, 0, 0, 0, 0, 0, 6, 0, 0),
    (0, 0, 0, 0, 0, 0, 0, 6, 0),
    (0, 0, 0, 0, 0, 0, 0, 0, 6),
)
"""A feasible matrix whose floor seeds the incumbent; the search must find it or a lower one."""
SPOT_SEED: Final = 638
SPOT_LAYOUTS: Final = 2


def catalog_layout() -> tuple[PowerLayout, Fraction]:
    from lottolab.application.other_lottery_layout_search import best_known_power

    known = best_known_power(TICKETS)
    if known is None:
        raise ValueError("no catalog layout at K=9")
    layout = tuple(sorted((tuple(sorted(n)), z) for n, z in known.tickets))
    return layout, known.probability


def spot_layouts() -> list[PowerLayout]:
    """Seeded layouts on all 38 numbers (one zone pair) to test ``B <= lost``."""
    rng = random.Random(SPOT_SEED)
    layouts: list[PowerLayout] = []
    for _ in range(SPOT_LAYOUTS):
        numbers = list(range(1, NUMBERS + 1))
        rng.shuffle(numbers)
        tickets = [numbers[6 * i : 6 * i + 6] for i in range(6)]
        tickets.append(numbers[36:] + rng.sample(numbers[:36], 4))
        tickets += [rng.sample(range(1, NUMBERS + 1), PICK) for _ in range(2)]
        zones = [1, 1, *range(2, ZONES + 1)]
        rng.shuffle(zones)
        layouts.append(
            tuple(sorted((tuple(sorted(t)), z) for t, z in zip(tickets, zones, strict=True)))
        )
    return layouts


def _percent(value: Fraction) -> str:
    return f"{float(value) * 100:.4f}"


def _layout_rows(layout: PowerLayout, lost: int | None = None) -> dict[str, Any]:
    matrix = overlap_matrix(layout)
    if lost is None:
        lost = exact_lost(layout)
    scaled = floor_value(matrix)
    if scaled > SCALE * lost:
        raise AssertionError("floor exceeds the exact loss: the inequality is broken")
    return {
        "layout": [[list(n), z] for n, z in layout],
        "exact_lost_outcomes": lost,
        "floor_lost_outcomes_x7": scaled,
        "matrix_ok": matrix_ok(matrix),
    }


def certificate_payload(
    full_search: bool, previous: dict[str, Any] | None = None
) -> dict[str, Any]:
    from lottolab.application.power_lotto_exact import exact_power_success

    catalog, catalog_probability = catalog_layout()
    if exact_power_success(catalog) != catalog_probability:
        raise AssertionError("catalog probability differs from the exact evaluator")
    catalog_lost = OUTCOMES - int(catalog_probability * OUTCOMES)
    old_lost, _ = k9_overlap_union_bound()
    old_bound = Fraction(OUTCOMES - old_lost, OUTCOMES)
    catalog_row = _layout_rows(catalog, catalog_lost)
    if full_search:
        started = time.process_time()
        seed = [list(r) for r in SEED_MATRIX]
        if not matrix_ok(seed):
            raise AssertionError("seed matrix breaks a layout constraint")
        result = minimise(min(floor_value(seed), catalog_row["floor_lost_outcomes_x7"]) + 1)
        seconds = round(time.process_time() - started)
    else:
        if previous is None:
            raise ValueError("a check without --full needs the stored search result")
        stored = previous["search"]
        result = {
            "scaled_floor": stored["min_floor_lost_outcomes_x7"],
            "matrix": stored["argmin_overlap_matrix"],
            "nodes_per_pair_overlap": stored["nodes_per_pair_overlap"],
        }
        seconds = stored["cpu_seconds"]
        matrix = result["matrix"]
        if not matrix_ok(matrix) or floor_value(matrix) != result["scaled_floor"]:
            raise AssertionError("stored argmin does not reproduce the stored minimum")
    scaled = result["scaled_floor"]
    bound = bound_probability(scaled)
    smoke = minimise(SCALE * SMOKE_TARGET)
    return {
        "schema": "p638-k9-tree-bound-r1",
        "check_command": CHECK_COMMAND,
        "full_command": FULL_COMMAND,
        "outcomes": OUTCOMES,
        "catalog": {
            "probability": str(catalog_probability),
            "percent": _percent(catalog_probability),
            **catalog_row,
        },
        "previous_bound": {
            "source": "p638_k7_k9_optimality_r1.k9_overlap_union_bound",
            "lost_outcomes_floor": old_lost,
            "probability": str(old_bound),
            "percent": _percent(old_bound),
            "gap_pp": f"{float(old_bound - catalog_probability) * 100:.4f}",
        },
        "search": {
            "min_floor_lost_outcomes_x7": scaled,
            "argmin_overlap_matrix": result["matrix"],
            "nodes_per_pair_overlap": result["nodes_per_pair_overlap"],
            "cpu_seconds": seconds,
            "enumerated_units": ENUMERATED_UNITS,
            "triangle_correction": (
                "At a complete matrix, include all three pair intersections when the "
                "three ticket-pair overlaps sum to at most two; attach remaining events "
                "with a maximum spanning forest. Partial nodes retain the original bound."
            ),
        },
        "bound": {
            "lost_outcomes_floor": -(-scaled // SCALE),
            "probability": str(bound),
            "percent": _percent(bound),
            "gap_pp": f"{float(bound - catalog_probability) * 100:.4f}",
            "gap_closed_pp": f"{float(old_bound - bound) * 100:.4f}",
        },
        "smoke_search": {
            "target_lost_outcomes": SMOKE_TARGET,
            "found_below_target": smoke["matrix"] is not None,
            "nodes_per_pair_overlap": smoke["nodes_per_pair_overlap"],
        },
        "spot_layouts": [_layout_rows(layout) for layout in spot_layouts()],
    }


def check_certificate(full_search: bool) -> list[str]:
    if full_search:
        fresh = certificate_payload(full_search=True)
        stored: Any = json.loads(CERTIFICATE_PATH.read_text(encoding="utf-8"))
        stored["search"].pop("cpu_seconds")
        fresh["search"].pop("cpu_seconds")
    else:
        stored = json.loads(CERTIFICATE_PATH.read_text(encoding="utf-8"))
        fresh = certificate_payload(full_search=False, previous=stored)
    return [key for key in sorted(set(stored) | set(fresh)) if stored.get(key) != fresh.get(key)]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="run the full search and store it")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--full", action="store_true", help="with --check: rerun the full search")
    args = parser.parse_args(argv)
    if args.write:
        payload = certificate_payload(full_search=True)
        CERTIFICATE_PATH.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"wrote {CERTIFICATE_PATH.relative_to(REPO_ROOT)}")
        return 0
    mismatches = check_certificate(args.full)
    for key in mismatches:
        print(f"mismatch: {key}")
    return 1 if mismatches else 0


if __name__ == "__main__":
    sys.exit(main())
