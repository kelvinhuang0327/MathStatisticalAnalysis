"""Exact fair-draw probability for an arbitrary paid Daily 539 portfolio.

No draws or historical data are read.  A winning draw contains a pair of
numbers from at least one ticket. Duplicate tickets count toward the random
baseline but do not expand coverage.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import cache, lru_cache
from itertools import combinations
from math import comb

TOTAL_DRAWS = comb(39, 5)
_SINGLE_FAILURE = comb(34, 5) + 5 * comb(34, 4)
type Ticket = tuple[int, ...]
type Component = tuple[int, tuple[tuple[tuple[int, ...], int], ...]]
type Geometry = tuple[Component, ...]


def _normalize(tickets: Sequence[Sequence[int]]) -> tuple[Ticket, ...]:
    try:
        rows = tuple(tuple(row) for row in tickets)
    except TypeError as exc:
        raise ValueError("tickets must be sequences of five numbers") from exc
    if len(rows) > 100:
        raise ValueError("at most 100 tickets are supported")
    for row in rows:
        if len(row) != 5 or any(type(n) is not int or not 1 <= n <= 39 for n in row):
            raise ValueError("each ticket must contain five integers in 1..39")
        if len(set(row)) != 5:
            raise ValueError("a ticket cannot repeat a number")
    return tuple(sorted(tuple(sorted(row)) for row in rows))


def _canonical_component(rows: tuple[tuple[Ticket, int], ...]) -> Component:
    numbers = sorted({n for row, _ in rows for n in row})
    index = {n: i for i, n in enumerate(numbers)}
    n_numbers = len(numbers)
    neighbors: list[set[int]] = [set() for _ in range(n_numbers + len(rows))]
    for i, (row, _) in enumerate(rows):
        node = n_numbers + i
        for number in row:
            v = index[number]
            neighbors[node].add(v)
            neighbors[v].add(node)
    initial: list[tuple[int, ...]] = [tuple(range(n_numbers))]
    for weight in sorted({weight for _, weight in rows}):
        initial.append(tuple(n_numbers + i for i, (_, w) in enumerate(rows) if w == weight))

    def refine(cells: tuple[tuple[int, ...], ...]) -> tuple[tuple[int, ...], ...]:
        while True:
            result: list[tuple[int, ...]] = []
            for cell in cells:
                groups: dict[tuple[int, ...], list[int]] = {}
                for vertex in cell:
                    signature = tuple(sum(v in neighbors[vertex] for v in other) for other in cells)
                    groups.setdefault(signature, []).append(vertex)
                result.extend(tuple(groups[key]) for key in sorted(groups))
            updated = tuple(result)
            if updated == cells:
                return updated
            cells = updated

    def encode(cells: tuple[tuple[int, ...], ...]) -> Component:
        ordered = [v for cell in cells for v in cell if v < n_numbers]
        position = {v: i for i, v in enumerate(ordered)}
        edges = tuple(sorted((tuple(sorted(position[v] for v in neighbors[n_numbers + i])), weight)
                             for i, (_, weight) in enumerate(rows)))
        return n_numbers, edges

    def visit(cells: tuple[tuple[int, ...], ...]) -> Component:
        cells = refine(cells)
        choices = [(len(cell), i) for i, cell in enumerate(cells)
                   if cell[0] < n_numbers and len(cell) > 1
                   and any(neighbors[v] != neighbors[cell[0]] for v in cell[1:])]
        if not choices:
            return encode(cells)
        _, i = min(choices)
        cell = cells[i]
        ticket_cell = {v: j for j, group in enumerate(cells) for v in group if v >= n_numbers}
        ticket_sets = Counter((ticket_cell[v], frozenset(neighbors[v])) for v in ticket_cell)

        def exchangeable(a: int, b: int) -> bool:
            # An actual automorphism: swap the two numbers and permute only
            # ticket vertices within their current refinement cells.
            swapped = Counter(
                (group, frozenset(b if n == a else a if n == b else n for n in edge))
                for (group, edge), copies in ticket_sets.items() for _ in range(copies)
            )
            return swapped == ticket_sets

        representatives: list[int] = []
        best: Component | None = None
        for vertex in cell:
            if any(exchangeable(vertex, prior) for prior in representatives):
                continue
            representatives.append(vertex)
            rest = tuple(v for v in cell if v != vertex)
            candidate = visit((*cells[:i], (vertex,), rest, *cells[i + 1:]))
            if best is None or candidate < best:
                best = candidate
        assert best is not None
        return best

    return visit(tuple(initial))


@lru_cache(maxsize=4096)
def _geometry(rows: tuple[Ticket, ...]) -> Geometry:
    counts = Counter(rows)
    remaining = set(counts)
    components: list[Component] = []
    while remaining:
        first = min(remaining)
        pending = [first]
        remaining.remove(first)
        component: list[Ticket] = []
        while pending:
            ticket = pending.pop()
            component.append(ticket)
            touching = {other for other in remaining if not set(ticket).isdisjoint(other)}
            remaining.difference_update(touching)
            pending.extend(touching)
        components.append(
            _canonical_component(tuple((row, counts[row]) for row in sorted(component)))
        )
    return tuple(sorted(components))


def canonical_geometry_key(tickets: Sequence[Sequence[int]]) -> str:
    """Return a JSON key invariant under number labels and ticket order.

    The key encodes the complete ticket incidence geometry, including paid
    duplicates. It is an exact canonical labelling, not a hash or a heuristic.
    """
    return json.dumps(_geometry(_normalize(tickets)), separators=(",", ":"))


def _representative(geometry: Geometry) -> tuple[Ticket, ...]:
    result: list[Ticket] = []
    offset = 0
    for size, edges in geometry:
        for edge, copies in edges:
            ticket = tuple(offset + n for n in edge)
            result.extend([ticket] * copies)
        offset += size
    return tuple(result)


def _classes(rows: tuple[Ticket, ...]) -> tuple[tuple[int, int], ...]:
    memberships = [0] * 39
    for i, row in enumerate(rows):
        for n in row:
            memberships[n] |= 1 << i
    return tuple(sorted(Counter(memberships).items()))


def _composition_count(classes: tuple[tuple[int, int], ...]) -> int:
    counts = [1, 0, 0, 0, 0, 0]
    for _, size in classes:
        counts = [sum(counts[k - t] for t in range(min(k, size) + 1)) for k in range(6)]
    return counts[5]


def _grouped_count(classes: tuple[tuple[int, int], ...]) -> int:
    """Count losing allocations; selected nonzero classes must be disjoint."""
    outside = next((size for mask, size in classes if mask == 0), 0)
    active = tuple((mask, size) for mask, size in classes if mask)

    @cache
    def losing(i: int, selected: int, used: int) -> int:
        if selected > 5:
            return 0
        if i == len(active):
            missing = 5 - selected
            return comb(outside, missing) if missing <= outside else 0
        mask, size = active[i]
        total = losing(i + 1, selected, used)
        if selected < 5 and not used & mask:
            total += size * losing(i + 1, selected + 1, used | mask)
        return total

    return TOTAL_DRAWS - losing(0, 0, 0)


def _enumerated_count(rows: tuple[Ticket, ...]) -> int:
    adjacency = [0] * 39
    for row in rows:
        for a, b in combinations(row, 2):
            adjacency[a] |= 1 << b
            adjacency[b] |= 1 << a
    wins = 0
    for a, b, c, d, e in combinations(range(39), 5):
        wins += bool((adjacency[a] & ((1 << b) | (1 << c) | (1 << d) | (1 << e)))
                     or (adjacency[b] & ((1 << c) | (1 << d) | (1 << e)))
                     or (adjacency[c] & ((1 << d) | (1 << e)))
                     or (adjacency[d] & (1 << e)))
    return wins


@dataclass(frozen=True, slots=True)
class ExactExpectation:
    ticket_count: int
    winning_draws: int
    denominator: int
    random_probability: Fraction
    method: str

    @property
    def probability(self) -> Fraction:
        return Fraction(self.winning_draws, self.denominator)

    @property
    def structural_gain(self) -> Fraction:
        return self.probability - self.random_probability


@lru_cache(maxsize=4096)
def _evaluate(geometry: Geometry) -> ExactExpectation:
    rows = _representative(geometry)
    count = len(rows)
    baseline = 1 - Fraction(_SINGLE_FAILURE, TOTAL_DRAWS) ** count
    if not rows:
        return ExactExpectation(0, 0, TOTAL_DRAWS, baseline, "grouped")
    classes = _classes(rows)
    if _composition_count(classes) <= 300_000:
        wins, method = _grouped_count(classes), "grouped"
    else:
        wins, method = _enumerated_count(rows), "enumerated"
    return ExactExpectation(count, wins, TOTAL_DRAWS, baseline, method)


def exact_expectation(tickets: Sequence[Sequence[int]]) -> ExactExpectation:
    """Return exact coverage, independent-random baseline, and structural gain."""
    return _evaluate(_geometry(_normalize(tickets)))


def clear_expectation_cache() -> None:
    """Clear in-process geometry and outcome caches for cold benchmarking."""
    _geometry.cache_clear()
    _evaluate.cache_clear()


def enumerate_draws(tickets: Sequence[Sequence[int]]) -> int:
    """Enumerate all 575,757 draws; useful as a slower validation reference."""
    return _enumerated_count(tuple(tuple(n - 1 for n in row) for row in _normalize(tickets)))
