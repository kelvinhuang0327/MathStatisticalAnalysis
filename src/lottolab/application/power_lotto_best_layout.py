"""Exact success probabilities and best-known layouts for Power Lotto tickets."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from fractions import Fraction
from types import MappingProxyType

# Frozen from best_layouts.json; SHA-256:
# e022867f76cbadf69c671e486a942b8069c526312fb2eefddb322da7187e6137.
type PowerTicket = tuple[tuple[int, ...], int]
type Tickets = tuple[PowerTicket, ...]

_SUPPORTED_TICKET_COUNTS = (2, 3, 4, 5, 7, 10, 11, 12, 25)

BEST_LAYOUT_TICKETS: Mapping[int, Tickets] = MappingProxyType(
    {
        2: (((1, 2, 3, 4, 5, 6), 1), ((7, 8, 9, 10, 11, 12), 2)),
        3: (
            ((1, 4, 16, 23, 26, 35), 7),
            ((5, 13, 22, 28, 36, 37), 6),
            ((14, 15, 21, 25, 32, 38), 8),
        ),
        4: (
            ((1, 15, 24, 26, 30, 37), 4),
            ((2, 6, 11, 16, 20, 34), 1),
            ((3, 5, 8, 14, 23, 25), 3),
            ((9, 12, 18, 21, 22, 32), 2),
        ),
        5: (
            ((1, 18, 22, 23, 26, 35), 7),
            ((4, 5, 6, 11, 19, 31), 8),
            ((8, 10, 14, 32, 34, 38), 6),
            ((9, 12, 16, 20, 27, 30), 4),
            ((13, 15, 17, 25, 29, 36), 5),
        ),
        7: (
            ((1, 3, 5, 17, 23, 34), 1),
            ((2, 14, 24, 27, 29, 30), 3),
            ((4, 6, 18, 25, 32, 38), 5),
            ((7, 8, 9, 16, 28, 31), 4),
            ((10, 12, 13, 20, 21, 33), 8),
            ((10, 12, 15, 21, 24, 35), 6),
            ((11, 19, 22, 26, 36, 37), 2),
        ),
        10: (
            ((1, 4, 13, 20, 23, 34), 8),
            ((1, 10, 13, 21, 24, 37), 3),
            ((2, 4, 6, 29, 30, 31), 5),
            ((2, 9, 29, 30, 36, 38), 4),
            ((3, 5, 8, 22, 32, 37), 6),
            ((6, 10, 15, 21, 26, 31), 8),
            ((7, 12, 19, 23, 27, 33), 1),
            ((9, 16, 24, 35, 36, 38), 7),
            ((11, 14, 17, 18, 25, 28), 2),
            ((15, 16, 20, 26, 34, 35), 3),
        ),
        11: (
            ((1, 3, 5, 15, 17, 28), 2),
            ((2, 14, 16, 19, 25, 31), 4),
            ((4, 6, 11, 12, 24, 32), 8),
            ((4, 7, 9, 11, 22, 38), 6),
            ((6, 10, 24, 27, 33, 36), 1),
            ((7, 20, 21, 23, 26, 33), 7),
            ((8, 10, 22, 27, 29, 37), 8),
            ((8, 16, 23, 30, 32, 37), 1),
            ((9, 13, 18, 34, 35, 38), 5),
            ((12, 13, 29, 30, 31, 36), 6),
            ((18, 20, 21, 26, 34, 35), 3),
        ),
        12: (
            ((1, 2, 3, 21, 25, 26), 5),
            ((1, 3, 7, 11, 17, 36), 4),
            ((2, 10, 13, 25, 26, 27), 1),
            ((4, 14, 15, 30, 34, 38), 7),
            ((5, 6, 9, 18, 29, 37), 2),
            ((5, 10, 17, 23, 27, 35), 3),
            ((6, 9, 11, 12, 22, 31), 8),
            ((7, 8, 13, 19, 28, 29), 8),
            ((8, 12, 19, 23, 24, 31), 2),
            ((14, 15, 30, 32, 33, 34), 6),
            ((16, 18, 20, 24, 36, 37), 3),
            ((16, 20, 21, 22, 28, 35), 4),
        ),
        25: (
            ((1, 2, 5, 17, 29, 32), 1),
            ((1, 6, 9, 12, 17, 21), 3),
            ((1, 7, 15, 21, 27, 32), 2),
            ((1, 12, 15, 17, 26, 28), 7),
            ((2, 5, 7, 15, 26, 37), 3),
            ((2, 6, 9, 12, 22, 29), 2),
            ((2, 16, 21, 27, 29, 37), 7),
            ((3, 8, 11, 13, 20, 30), 8),
            ((3, 10, 18, 30, 34, 36), 5),
            ((3, 10, 20, 25, 33, 38), 6),
            ((3, 14, 20, 24, 30, 31), 4),
            ((4, 8, 24, 25, 33, 35), 5),
            ((4, 9, 14, 19, 26, 27), 1),
            ((4, 10, 31, 34, 35, 38), 8),
            ((5, 6, 7, 9, 22, 32), 7),
            ((5, 16, 17, 26, 28, 37), 2),
            ((6, 14, 15, 16, 19, 28), 1),
            ((7, 12, 19, 21, 22, 37), 1),
            ((8, 10, 11, 18, 23, 35), 4),
            ((8, 23, 30, 31, 35, 36), 6),
            ((11, 13, 18, 19, 24, 34), 6),
            ((11, 13, 20, 23, 31, 38), 5),
            ((13, 25, 33, 34, 36, 38), 4),
            ((14, 18, 23, 25, 33, 36), 8),
            ((16, 22, 27, 28, 29, 32), 3),
        ),
    }
)

BEST_LAYOUT_SUCCESS_PROBABILITIES: Mapping[int, Fraction] = MappingProxyType(
    {
        2: Fraction("2551319/11042724"),
        3: Fraction("1250159/3680908"),
        4: Fraction("816439/1840454"),
        5: Fraction("2997895/5521362"),
        7: Fraction("1319525/1840454"),
        10: Fraction("18738271/22085448"),
        11: Fraction("459875/525844"),
        12: Fraction("1804955/2007768"),
        25: Fraction("7360545/7361816"),
    }
)


def _validate_tickets(tickets: Sequence[PowerTicket]) -> Tickets:
    ticket_count = len(tickets)
    if ticket_count not in _SUPPORTED_TICKET_COUNTS:
        supported = ", ".join(str(count) for count in _SUPPORTED_TICKET_COUNTS)
        raise ValueError(
            f"unsupported ticket count {ticket_count}; supported counts are {supported}"
        )

    normalized: list[PowerTicket] = []
    for index, ticket in enumerate(tickets, start=1):
        if len(ticket) != 2:
            raise ValueError(f"ticket {index} must contain zone 1 and zone 2")
        numbers, zone = ticket
        if len(numbers) != 6:
            raise ValueError(f"ticket {index} zone 1 must contain exactly 6 numbers")
        if any(type(number) is not int for number in numbers):
            raise ValueError(f"ticket {index} zone 1 numbers must be integers")
        if len(set(numbers)) != 6:
            raise ValueError(f"ticket {index} zone 1 numbers must be distinct")
        if any(not 1 <= number <= 38 for number in numbers):
            raise ValueError(f"ticket {index} zone 1 numbers must be in range 1-38")
        if type(zone) is not int or not 1 <= zone <= 8:
            raise ValueError(f"ticket {index} zone 2 must be an integer in range 1-8")
        normalized.append((tuple(numbers), zone))
    return tuple(normalized)


def _strategy_number_order(tickets: Tickets) -> tuple[int, ...]:
    counts: Counter[int] = Counter()
    first_seen: dict[int, tuple[int, int]] = {}
    for ticket_index, (numbers, _zone) in enumerate(tickets):
        for number_index, number in enumerate(numbers):
            counts[number] += 1
            first_seen.setdefault(number, (ticket_index, number_index))
    return tuple(
        sorted(
            range(1, 39),
            key=lambda number: (
                -counts[number],
                first_seen.get(number, (len(tickets), number)),
                number,
            ),
        )
    )


def _strategy_zone_order(tickets: Tickets) -> tuple[int, ...]:
    counts: Counter[int] = Counter()
    first_seen: dict[int, int] = {}
    for ticket_index, (_numbers, zone) in enumerate(tickets):
        counts[zone] += 1
        first_seen.setdefault(zone, ticket_index)
    return tuple(
        sorted(
            range(1, 9),
            key=lambda zone: (
                -counts[zone],
                first_seen.get(zone, len(tickets)),
                zone,
            ),
        )
    )


def _layout_number_order(layout: Tickets) -> tuple[int, ...]:
    counts = Counter(number for numbers, _zone in layout for number in numbers)
    return tuple(sorted(range(1, 39), key=lambda number: (-counts[number], number)))


def _layout_zone_order(layout: Tickets) -> tuple[int, ...]:
    counts = Counter(zone for _numbers, zone in layout)
    return tuple(sorted(range(1, 9), key=lambda zone: (-counts[zone], zone)))


def remap_to_best_layout(tickets: Sequence[PowerTicket]) -> Tickets:
    """Map preferred Power Lotto numbers onto the best known ticket geometry."""
    normalized = _validate_tickets(tickets)
    ticket_count = len(normalized)
    layout = BEST_LAYOUT_TICKETS[ticket_count]

    number_mapping = dict(
        zip(
            _layout_number_order(layout),
            _strategy_number_order(normalized),
            strict=True,
        )
    )
    zone_mapping = dict(
        zip(
            _layout_zone_order(layout),
            _strategy_zone_order(normalized),
            strict=True,
        )
    )
    return tuple(
        (
            tuple(sorted(number_mapping[number] for number in numbers)),
            zone_mapping[zone],
        )
        for numbers, zone in layout
    )
