"""Exact success probabilities and best-known layouts for Taiwan 539 tickets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
from functools import cache
from math import comb
from types import MappingProxyType

type Ticket = tuple[int, ...]
type Tickets = tuple[Ticket, ...]

_DRAW_COUNT = comb(39, 5)
_SUPPORTED_TICKET_COUNTS = (2, 3, 4, 5, 7, 10, 11, 12, 25)

BEST_LAYOUT_TICKETS: Mapping[int, Tickets] = MappingProxyType(
    {
        2: ((1, 2, 3, 4, 5), (6, 7, 8, 9, 10)),
        3: (
            (1, 2, 3, 4, 5),
            (6, 7, 8, 9, 10),
            (11, 12, 13, 14, 15),
        ),
        4: (
            (1, 2, 3, 4, 5),
            (6, 7, 8, 9, 10),
            (11, 12, 13, 14, 15),
            (16, 17, 18, 19, 20),
        ),
        5: (
            (1, 2, 3, 4, 5),
            (6, 7, 8, 9, 10),
            (11, 12, 13, 14, 15),
            (16, 17, 18, 19, 20),
            (21, 22, 23, 24, 25),
        ),
        7: (
            (1, 2, 3, 4, 5),
            (6, 7, 8, 9, 10),
            (11, 12, 13, 14, 15),
            (16, 17, 18, 19, 20),
            (21, 22, 23, 24, 25),
            (26, 27, 28, 29, 30),
            (31, 32, 33, 34, 35),
        ),
        10: (
            (5, 6, 10, 25, 30),
            (5, 8, 16, 26, 36),
            (3, 11, 16, 30, 32),
            (9, 12, 14, 23, 34),
            (4, 7, 18, 19, 33),
            (8, 10, 11, 21, 31),
            (21, 25, 26, 28, 32),
            (13, 15, 20, 24, 29),
            (22, 27, 35, 38, 39),
            (1, 2, 6, 17, 37),
        ),
        11: (
            (2, 3, 4, 5, 9),
            (6, 7, 9, 10, 15),
            (5, 12, 14, 15, 25),
            (16, 17, 18, 19, 20),
            (10, 21, 22, 24, 25),
            (26, 27, 28, 29, 30),
            (31, 32, 33, 34, 35),
            (1, 36, 37, 38, 39),
            (2, 6, 11, 14, 21),
            (3, 7, 11, 12, 22),
            (4, 8, 13, 23, 24),
        ),
        12: (
            (2, 14, 16, 18, 20),
            (10, 18, 23, 27, 34),
            (4, 13, 24, 26, 36),
            (5, 6, 12, 35, 37),
            (11, 12, 15, 23, 31),
            (8, 9, 15, 16, 37),
            (9, 11, 14, 27, 35),
            (3, 6, 17, 21, 22),
            (7, 28, 30, 38, 39),
            (1, 19, 25, 29, 33),
            (5, 20, 22, 32, 34),
            (2, 8, 10, 31, 32),
        ),
        25: (
            (13, 18, 19, 27, 29),
            (2, 8, 13, 21, 24),
            (10, 15, 19, 28, 39),
            (6, 9, 16, 17, 23),
            (3, 29, 31, 32, 39),
            (4, 5, 16, 34, 35),
            (3, 15, 18, 28, 32),
            (8, 9, 24, 27, 37),
            (4, 7, 16, 25, 33),
            (11, 13, 25, 30, 36),
            (5, 17, 25, 33, 38),
            (2, 11, 21, 27, 30),
            (2, 12, 17, 22, 36),
            (5, 6, 7, 14, 34),
            (21, 22, 28, 29, 38),
            (1, 9, 20, 33, 34),
            (8, 11, 12, 30, 38),
            (1, 10, 23, 31, 36),
            (4, 6, 14, 33, 35),
            (18, 26, 36, 38, 39),
            (7, 15, 20, 31, 35),
            (12, 23, 25, 26, 37),
            (3, 10, 19, 20, 32),
            (11, 22, 24, 26, 30),
            (1, 14, 16, 17, 37),
        ),
    }
)

BEST_LAYOUT_SUCCESS_PROBABILITIES: Mapping[int, Fraction] = MappingProxyType(
    {
        2: Fraction(2034, 9139),
        3: Fraction(62521, 191919),
        4: Fraction(12836, 30303),
        5: Fraction(99035, 191919),
        7: Fraction(56321, 82251),
        10: Fraction(156697, 191919),
        11: Fraction(488812, 575757),
        12: Fraction(12916, 14763),
        25: Fraction(30185, 30303),
    }
)


def _validate_tickets(tickets: Sequence[Sequence[int]]) -> Tickets:
    """Return immutable tickets after validating the DAILY_539 input shape."""
    try:
        normalized = tuple(tuple(ticket) for ticket in tickets)
    except TypeError as exc:
        raise ValueError("tickets must be a sequence of five-number tickets") from exc

    for ticket_index, ticket in enumerate(normalized, start=1):
        if len(ticket) != 5:
            raise ValueError(f"ticket {ticket_index} must contain exactly 5 numbers")
        if any(type(number) is not int for number in ticket):
            raise ValueError(f"ticket {ticket_index} numbers must be integers")
        if len(set(ticket)) != 5:
            raise ValueError(f"ticket {ticket_index} contains duplicate numbers")
        if any(number < 1 or number > 39 for number in ticket):
            raise ValueError(f"ticket {ticket_index} numbers must be in the range 1-39")
    return normalized


def exact_t539_success_probability(tickets: Sequence[Sequence[int]]) -> Fraction:
    """Return the exact chance any ticket matches at least two of five draws.

    A draw fails exactly when its five numbers form an independent set in the
    graph whose edges are the number pairs that occur together on a ticket.
    The independent five-set count is evaluated with memoized bit-mask
    recursion, then divided by all ``C(39, 5)`` possible draws.
    """
    normalized = _validate_tickets(tickets)
    adjacency = [0] * 39
    for ticket in normalized:
        for first_index, first in enumerate(ticket):
            first_bit = 1 << (first - 1)
            for second in ticket[first_index + 1 :]:
                second_bit = 1 << (second - 1)
                adjacency[first - 1] |= second_bit
                adjacency[second - 1] |= first_bit

    @cache
    def count_independent_sets(candidates: int, remaining: int) -> int:
        if remaining == 0:
            return 1
        if candidates.bit_count() < remaining:
            return 0
        if remaining == 1:
            return candidates.bit_count()

        vertex = candidates & -candidates
        without_vertex = candidates ^ vertex
        vertex_index = vertex.bit_length() - 1
        including = without_vertex & ~adjacency[vertex_index]
        return count_independent_sets(without_vertex, remaining) + count_independent_sets(
            including, remaining - 1
        )

    all_numbers = (1 << 39) - 1
    failure_count = count_independent_sets(all_numbers, 5)
    return Fraction(_DRAW_COUNT - failure_count, _DRAW_COUNT)


def remap_to_best_layout(tickets: Sequence[Sequence[int]]) -> Tickets:
    """Remap a supported ticket set onto its best-known structural layout.

    The ranking preserves the strategy's ticket frequency and first-seen
    ordering. Layout numbers are ordered by their frequency in the stored
    best layout, then by number. Equal-frequency unused numbers are naturally
    placed last in ascending order on both sides of the mapping.
    """
    normalized = _validate_tickets(tickets)
    ticket_count = len(normalized)
    if ticket_count not in BEST_LAYOUT_TICKETS:
        supported = ", ".join(str(value) for value in _SUPPORTED_TICKET_COUNTS)
        raise ValueError(
            f"unsupported ticket count {ticket_count}; supported counts are {supported}"
        )

    frequencies = [0] * 40
    first_seen: dict[int, tuple[int, int]] = {}
    for ticket_index, ticket in enumerate(normalized):
        for number_index, number in enumerate(ticket):
            frequencies[number] += 1
            first_seen.setdefault(number, (ticket_index, number_index))

    strategy_order = sorted(
        range(1, 40),
        key=lambda number: (
            -frequencies[number],
            *first_seen.get(number, (ticket_count, 5)),
            number,
        ),
    )

    best_layout = BEST_LAYOUT_TICKETS[ticket_count]
    layout_frequencies = [0] * 40
    for ticket in best_layout:
        for number in ticket:
            layout_frequencies[number] += 1
    layout_order = sorted(
        range(1, 40), key=lambda number: (-layout_frequencies[number], number)
    )
    number_mapping = dict(zip(layout_order, strategy_order, strict=True))
    return tuple(
        tuple(number_mapping[number] for number in ticket) for ticket in best_layout
    )
