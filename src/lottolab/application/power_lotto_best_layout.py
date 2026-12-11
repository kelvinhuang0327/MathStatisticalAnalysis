"""Exact success rates and best-known layouts for Power Lotto portfolios."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
from types import MappingProxyType

type Ticket = tuple[tuple[int, ...], int]
type Tickets = tuple[Ticket, ...]

BEST_LAYOUT_TICKETS: Mapping[int, Tickets] = MappingProxyType(
{
    2: (
        ((1, 2, 3, 4, 5, 6), 1),
        ((7, 8, 9, 10, 11, 12), 2),
    ),
    3: (
        ((13, 5, 36, 22, 28, 37), 6),
        ((26, 35, 1, 23, 16, 4), 7),
        ((14, 25, 38, 15, 32, 21), 8),
    ),
    4: (
        ((2, 11, 6, 34, 16, 20), 1),
        ((12, 32, 22, 21, 9, 18), 2),
        ((23, 14, 5, 3, 8, 25), 3),
        ((15, 30, 26, 24, 1, 37), 4),
    ),
    5: (
        ((12, 9, 30, 20, 16, 27), 4),
        ((25, 15, 17, 13, 36, 29), 5),
        ((8, 32, 10, 38, 14, 34), 6),
        ((22, 18, 26, 23, 35, 1), 7),
        ((19, 5, 4, 11, 6, 31), 8),
    ),
    7: (
        ((13, 12, 20, 21, 33, 10), 8),
        ((23, 5, 34, 1, 3, 17), 1),
        ((26, 37, 11, 19, 36, 22), 2),
        ((30, 2, 29, 27, 14, 24), 3),
        ((16, 31, 28, 8, 7, 9), 4),
        ((4, 32, 6, 18, 38, 25), 5),
        ((35, 15, 12, 21, 10, 24), 6),
    ),
    10: (
        ((29, 9, 36, 30, 2, 38), 4),
        ((9, 38, 16, 36, 35, 24), 7),
        ((22, 8, 32, 5, 37, 3), 6),
        ((20, 4, 34, 13, 23, 1), 8),
        ((21, 6, 31, 15, 10, 26), 8),
        ((33, 12, 7, 23, 19, 27), 1),
        ((17, 18, 11, 25, 14, 28), 2),
        ((1, 10, 24, 13, 37, 21), 3),
        ((26, 15, 35, 16, 20, 34), 3),
        ((6, 4, 30, 29, 2, 31), 5),
    ),
    11: (
        ((16, 31, 2, 19, 25, 14), 4),
        ((27, 29, 22, 37, 8, 10), 8),
        ((33, 27, 6, 10, 36, 24), 1),
        ((15, 28, 5, 1, 17, 3), 2),
        ((26, 18, 35, 20, 34, 21), 3),
        ((12, 24, 11, 32, 4, 6), 8),
        ((38, 35, 34, 18, 13, 9), 5),
        ((30, 36, 29, 13, 12, 31), 6),
        ((23, 26, 20, 33, 7, 21), 7),
        ((38, 7, 9, 11, 4, 22), 6),
        ((37, 23, 32, 16, 30, 8), 1),
    ),
    12: (
        ((25, 2, 13, 26, 10, 27), 1),
        ((35, 21, 20, 16, 28, 22), 4),
        ((23, 8, 12, 24, 31, 19), 2),
        ((3, 1, 36, 7, 17, 11), 4),
        ((18, 29, 5, 6, 9, 37), 2),
        ((15, 30, 14, 33, 32, 34), 6),
        ((34, 4, 30, 38, 14, 15), 7),
        ((20, 37, 36, 18, 24, 16), 3),
        ((22, 9, 31, 6, 11, 12), 8),
        ((28, 8, 7, 13, 29, 19), 8),
        ((10, 23, 35, 17, 5, 27), 3),
        ((1, 25, 21, 2, 3, 26), 5),
    ),
    25: (
        ((9, 22, 12, 2, 6, 29), 2),
        ((22, 27, 29, 32, 28, 16), 3),
        ((24, 20, 14, 30, 3, 31), 4),
        ((28, 6, 15, 14, 19, 16), 1),
        ((34, 19, 13, 18, 24, 11), 6),
        ((26, 12, 15, 1, 28, 17), 7),
        ((8, 11, 30, 20, 3, 13), 8),
        ((12, 19, 21, 7, 22, 37), 1),
        ((37, 5, 26, 28, 16, 17), 2),
        ((9, 6, 17, 1, 12, 21), 3),
        ((13, 33, 34, 38, 25, 36), 4),
        ((8, 25, 35, 4, 24, 33), 5),
        ((23, 31, 35, 30, 36, 8), 6),
        ((5, 22, 6, 32, 9, 7), 7),
        ((25, 23, 14, 33, 18, 36), 8),
        ((1, 2, 32, 17, 29, 5), 1),
        ((13, 31, 20, 38, 23, 11), 5),
        ((37, 26, 5, 2, 7, 15), 3),
        ((10, 8, 35, 18, 11, 23), 4),
        ((30, 36, 18, 3, 10, 34), 5),
        ((38, 3, 20, 33, 10, 25), 6),
        ((2, 29, 37, 27, 16, 21), 7),
        ((34, 35, 38, 4, 31, 10), 8),
        ((4, 19, 9, 26, 27, 14), 1),
        ((32, 15, 1, 21, 7, 27), 2),
    ),
})

BEST_LAYOUT_SUCCESS_PROBABILITIES: Mapping[int, Fraction] = MappingProxyType(
{
    2: Fraction(2551319, 11042724),
    3: Fraction(1250159, 3680908),
    4: Fraction(816439, 1840454),
    5: Fraction(2997895, 5521362),
    7: Fraction(1319525, 1840454),
    10: Fraction(18738271, 22085448),
    11: Fraction(459875, 525844),
    12: Fraction(1804955, 2007768),
    25: Fraction(7360545, 7361816),
})

BEST_LAYOUT_PROVEN_OPTIMAL_TICKET_COUNTS = frozenset(
    (2, 3, 4, 5, 7)
)

BEST_LAYOUT_UPPER_BOUNDS: Mapping[int, Fraction] = MappingProxyType(
{
    10: Fraction(4919975, 5521362),
    11: Fraction(2550761, 2760681),
    12: Fraction(2621261, 2760681),
    25: Fraction(1, 1),
})


def has_known_best_layout(ticket_count: int) -> bool:
    """Return whether a researched layout exists for this ticket count."""
    return ticket_count in BEST_LAYOUT_TICKETS


def _validate_tickets(tickets: Sequence[tuple[Sequence[int], int]]) -> Tickets:
    """Return immutable, validated Power Lotto tickets."""
    try:
        normalized: Tickets = tuple((tuple(numbers), zone) for numbers, zone in tickets)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "tickets must be a sequence of six-number and one-number tickets"
        ) from exc

    if not normalized:
        raise ValueError("at least one ticket is required")

    for ticket_index, (numbers, zone) in enumerate(normalized, start=1):
        if len(numbers) != 6:
            raise ValueError(
                f"ticket {ticket_index} must contain exactly 6 zone-1 numbers"
            )
        if any(type(number) is not int for number in numbers):
            raise ValueError("zone 1 numbers must be integers")
        if len(set(numbers)) != 6:
            raise ValueError(f"ticket {ticket_index} zone-1 numbers must be distinct")
        if any(number < 1 or number > 38 for number in numbers):
            raise ValueError("zone 1 numbers must be in the range 1..38")
        if type(zone) is not int or not 1 <= zone <= 8:
            raise ValueError("zone 2 must be an integer in 1..8")

    return normalized


def _preference_mapping(
    source_tickets: Sequence[Sequence[int]],
    layout_tickets: Sequence[Sequence[int]],
    number_max: int,
) -> dict[int, int]:
    """Map layout values to user values by frequency and first-seen preference."""
    source_frequencies = [0] * (number_max + 1)
    first_seen: dict[int, tuple[int, int]] = {}
    for ticket_index, ticket in enumerate(source_tickets):
        for number_index, number in enumerate(ticket):
            source_frequencies[number] += 1
            first_seen.setdefault(number, (ticket_index, number_index))

    source_order = sorted(
        range(1, number_max + 1),
        key=lambda number: (
            -source_frequencies[number],
            *first_seen.get(number, (len(source_tickets), number_max)),
            number,
        ),
    )

    layout_frequencies = [0] * (number_max + 1)
    for ticket in layout_tickets:
        for number in ticket:
            layout_frequencies[number] += 1
    layout_order = sorted(
        range(1, number_max + 1),
        key=lambda number: (-layout_frequencies[number], number),
    )
    return dict(zip(layout_order, source_order, strict=True))


def remap_to_best_layout(
    tickets: Sequence[tuple[Sequence[int], int]],
) -> Tickets:
    """Preserve number preferences while applying the best-known layout.

    Counts with a stored research snapshot use its layout. Other counts return
    the original tickets unchanged, allowing callers to report that no layout
    is known while still evaluating their exact success probability.
    """
    normalized = _validate_tickets(tickets)
    best_layout = BEST_LAYOUT_TICKETS.get(len(normalized))
    if best_layout is None:
        return normalized

    first_zone_mapping = _preference_mapping(
        tuple(ticket[0] for ticket in normalized),
        tuple(ticket[0] for ticket in best_layout),
        38,
    )
    second_zone_mapping = _preference_mapping(
        tuple((ticket[1],) for ticket in normalized),
        tuple((ticket[1],) for ticket in best_layout),
        8,
    )
    return tuple(
        (
            tuple(sorted(first_zone_mapping[number] for number in layout_numbers)),
            second_zone_mapping[layout_zone],
        )
        for layout_numbers, layout_zone in best_layout
    )
