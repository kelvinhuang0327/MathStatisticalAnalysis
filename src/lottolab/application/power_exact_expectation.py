"""Exact any-prize expectation for Power Lotto portfolios, without draw data.

A paid duplicate changes the random baseline but cannot increase coverage.
The independent random baseline samples tickets uniformly *with replacement*.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
from itertools import combinations
from math import comb

from lottolab.application.power_lotto_exact import (
    _ticket_masks,  # pyright: ignore[reportPrivateUsage]
)

DRAW_COUNT = comb(38, 6)
OUTCOME_COUNT = 8 * DRAW_COUNT
type Ticket = tuple[tuple[int, ...], int]


def normalize_tickets(tickets: Sequence[tuple[Sequence[int], int]]) -> tuple[Ticket, ...]:
    """Validate and normalize while retaining paid duplicates."""
    try:
        rows = tuple((tuple(numbers), zone) for numbers, zone in tickets)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "tickets must contain first-zone numbers and a second-zone number"
        ) from exc
    if not rows:
        raise ValueError("at least one ticket is required")
    result: list[Ticket] = []
    for numbers, zone in rows:
        if (
            len(numbers) != 6
            or any(type(n) is not int or not 1 <= n <= 38 for n in numbers)
            or len(set(numbers)) != 6
        ):
            raise ValueError("zone 1 must contain six distinct integers in 1..38")
        if type(zone) is not int or not 1 <= zone <= 8:
            raise ValueError("zone 2 must be an integer in 1..8")
        result.append((tuple(sorted(numbers)), zone))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class ExactExpectation:
    numerator: int
    denominator: int
    ticket_count: int
    random_probability: Fraction

    @property
    def probability(self) -> Fraction:
        return Fraction(self.numerator, self.denominator)

    @property
    def structural_gain(self) -> Fraction:
        return self.probability - self.random_probability


def _single_numerator() -> int:
    return 8 * sum(comb(6, h) * comb(32, 6 - h) for h in range(3, 7)) + sum(
        comb(6, h) * comb(32, 6 - h) for h in (1, 2)
    )


@lru_cache(maxsize=256)
def _fast_numerator(rows: tuple[Ticket, ...]) -> int:
    three = 0
    ones = [0] * 8
    for numbers, zone in set(rows):
        one, three_ticket = _ticket_masks(numbers)
        three |= three_ticket
        ones[zone - 1] |= one
    return sum((three | one).bit_count() for one in ones)


def exact_expectation(tickets: Sequence[tuple[Sequence[int], int]]) -> ExactExpectation:
    """Count each of the eight conditional first-zone coverage events exactly."""
    rows = normalize_tickets(tickets)
    numerator = _fast_numerator(tuple(sorted(set(rows))))
    random_probability = 1 - (1 - Fraction(_single_numerator(), OUTCOME_COUNT)) ** len(rows)
    return ExactExpectation(numerator, OUTCOME_COUNT, len(rows), random_probability)


def brute_force_numerator(tickets: Sequence[tuple[Sequence[int], int]]) -> int:
    """Independently enumerate every first-zone draw and every second-zone result."""
    rows = normalize_tickets(tickets)
    masks = tuple((sum(1 << (n - 1) for n in numbers), zone) for numbers, zone in set(rows))
    total = 0
    for draw in combinations(range(38), 6):
        draw_mask = sum(1 << n for n in draw)
        hit_zones = 0
        any_three = False
        for mask, zone in masks:
            hits = (draw_mask & mask).bit_count()
            if hits >= 3:
                any_three = True
                break
            if hits >= 1:
                hit_zones |= 1 << (zone - 1)
        for zone in range(8):
            total += int(any_three or bool(hit_zones & (1 << zone)))
    return total


def geometry_key(tickets: Sequence[tuple[Sequence[int], int]]) -> tuple[object, ...]:
    """Canonical incidence graph under independent label and ticket permutations.

    Vertex colors distinguish tickets, zone 1 and zone 2. Refinement and
    individualization enumerate all remaining ticket orderings, so the key
    does not rely on a lossy pairwise-overlap signature.
    """
    rows = normalize_tickets(tickets)
    n = len(rows)
    columns = Counter(
        tuple(i for i, (numbers, _) in enumerate(rows) if number in numbers)
        for number in range(1, 39)
    )
    zones = Counter(tuple(i for i, (_, zone) in enumerate(rows) if zone == z) for z in range(1, 9))
    # Empty columns carry no geometry; their counts follow from the fixed zone sizes.
    main = tuple((tuple(ids), count) for ids, count in columns.items() if ids)
    special = tuple((tuple(ids), count) for ids, count in zones.items() if ids)

    def representation(order: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
        position = {old: new for new, old in enumerate(order)}

        def encode(groups: tuple[tuple[tuple[int, ...], int], ...]) -> tuple[int, ...]:
            return tuple(
                sorted(
                    sum(1 << position[i] for i in ids)
                    for ids, count in groups
                    for _ in range(count)
                )
            )

        return encode(main), encode(special)

    def refine(partition: tuple[tuple[int, ...], ...]) -> tuple[tuple[int, ...], ...]:
        while True:
            colors = {v: c for c, cell in enumerate(partition) for v in cell}

            def signature(v: int, colors: dict[int, int] = colors) -> tuple[object, ...]:
                def neighborhood(
                    groups: tuple[tuple[tuple[int, ...], int], ...],
                ) -> tuple[object, ...]:
                    return tuple(
                        sorted(
                            (tuple(sorted(Counter(colors[x] for x in ids).items())), count)
                            for ids, count in groups
                            if v in ids
                        )
                    )

                return neighborhood(main), neighborhood(special)

            updated: list[tuple[int, ...]] = []
            for cell in partition:
                buckets: dict[tuple[object, ...], list[int]] = {}
                for v in cell:
                    buckets.setdefault(signature(v), []).append(v)
                updated.extend(tuple(buckets[k]) for k in sorted(buckets))
            new = tuple(updated)
            if new == partition:
                return new
            partition = new

    def interchangeable(a: int, b: int) -> bool:
        def swapped(groups: tuple[tuple[tuple[int, ...], int], ...]) -> Counter[tuple[int, ...]]:
            result: Counter[tuple[int, ...]] = Counter()
            for ids, count in groups:
                result[tuple(sorted(b if x == a else a if x == b else x for x in ids))] += count
            return result

        return swapped(main) == Counter(dict(main)) and swapped(special) == Counter(dict(special))

    def search(partition: tuple[tuple[int, ...], ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
        partition = refine(partition)
        index = next((i for i, cell in enumerate(partition) if len(cell) > 1), None)
        if index is None:
            return representation(tuple(cell[0] for cell in partition))
        cell = partition[index]
        representatives: list[int] = []
        best = None
        for v in cell:
            if any(interchangeable(v, old) for old in representatives):
                continue
            representatives.append(v)
            rest = tuple(x for x in cell if x != v)
            candidate = search((*partition[:index], (v,), rest, *partition[index + 1 :]))
            if best is None or candidate < best:
                best = candidate
        assert best is not None
        return best

    return (n, *search((tuple(range(n)),)))
