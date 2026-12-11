"""Exact success probabilities and best-known layouts for Big Lotto tickets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
from types import MappingProxyType

type Ticket = tuple[int, ...]
type Tickets = tuple[Ticket, ...]

_SUPPORTED_TICKET_COUNTS = (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 25, 30, 40, 54)

BEST_LAYOUT_TICKETS: Mapping[int, Tickets] = MappingProxyType(
{
    2: (
        (38, 39, 40, 41, 42, 43),
        (44, 45, 46, 47, 48, 49),
    ),
    3: (
        (32, 33, 34, 35, 36, 37),
        (38, 39, 40, 41, 42, 43),
        (44, 45, 46, 47, 48, 49),
    ),
    4: (
        (26, 27, 28, 29, 30, 31),
        (32, 33, 34, 35, 36, 37),
        (38, 39, 40, 41, 42, 43),
        (44, 45, 46, 47, 48, 49),
    ),
    5: (
        (20, 21, 22, 23, 24, 25),
        (26, 27, 28, 29, 30, 31),
        (32, 33, 34, 35, 36, 37),
        (38, 39, 40, 41, 42, 43),
        (44, 45, 46, 47, 48, 49),
    ),
    6: (
        (14, 15, 16, 17, 18, 19),
        (20, 21, 22, 23, 24, 25),
        (26, 27, 28, 29, 30, 31),
        (32, 33, 34, 35, 36, 37),
        (38, 39, 40, 41, 42, 43),
        (44, 45, 46, 47, 48, 49),
    ),
    7: (
        (1, 4, 13, 20, 28, 39),
        (2, 14, 15, 21, 41, 49),
        (3, 26, 32, 34, 36, 48),
        (5, 9, 12, 17, 25, 31),
        (6, 10, 27, 38, 40, 42),
        (7, 16, 19, 22, 33, 43),
        (8, 29, 44, 45, 46, 47),
    ),
    8: (
        (2, 4, 6, 18, 34, 43),
        (3, 9, 11, 19, 25, 44),
        (5, 7, 8, 31, 37, 39),
        (10, 29, 32, 41, 45, 49),
        (12, 22, 27, 33, 35, 36),
        (13, 16, 17, 21, 30, 46),
        (14, 15, 38, 40, 42, 48),
        (20, 23, 24, 26, 28, 47),
    ),
    9: (
        (1, 2, 3, 4, 12, 17),
        (5, 6, 7, 8, 13, 18),
        (9, 10, 11, 12, 13, 19),
        (14, 15, 16, 17, 18, 19),
        (20, 21, 22, 23, 24, 25),
        (26, 27, 28, 29, 30, 31),
        (32, 33, 34, 35, 36, 37),
        (38, 39, 40, 41, 42, 43),
        (44, 45, 46, 47, 48, 49),
    ),
    10: (
        (1, 12, 16, 19, 34, 41),
        (2, 14, 15, 24, 40, 48),
        (3, 23, 24, 25, 27, 47),
        (4, 18, 22, 28, 36, 49),
        (5, 9, 10, 28, 33, 39),
        (6, 7, 8, 9, 36, 44),
        (7, 13, 33, 38, 46, 49),
        (8, 21, 26, 42, 43, 47),
        (11, 13, 20, 31, 37, 44),
        (17, 29, 30, 32, 35, 45),
    ),
    11: (
        (1, 14, 34, 43, 44, 45),
        (2, 9, 13, 29, 38, 48),
        (2, 12, 27, 36, 37, 47),
        (3, 6, 8, 29, 43, 47),
        (3, 11, 24, 27, 28, 32),
        (4, 16, 22, 30, 33, 39),
        (5, 6, 13, 17, 34, 49),
        (7, 10, 18, 31, 35, 45),
        (8, 32, 37, 41, 42, 46),
        (14, 15, 17, 20, 23, 26),
        (19, 20, 21, 25, 35, 40),
    ),
    12: (
        (1, 22, 23, 32, 41, 44),
        (2, 10, 17, 20, 28, 48),
        (3, 6, 13, 38, 39, 45),
        (3, 11, 15, 31, 42, 48),
        (4, 5, 12, 27, 32, 37),
        (4, 8, 18, 26, 41, 42),
        (6, 7, 9, 21, 24, 29),
        (11, 21, 25, 30, 43, 45),
        (13, 17, 19, 31, 43, 49),
        (14, 33, 36, 39, 46, 49),
        (15, 18, 27, 34, 38, 44),
        (16, 20, 22, 35, 40, 47),
    ),
    13: (
        (1, 5, 12, 18, 19, 28),
        (1, 8, 13, 27, 38, 39),
        (2, 6, 24, 27, 40, 41),
        (2, 7, 11, 14, 15, 25),
        (3, 4, 6, 14, 26, 38),
        (5, 9, 21, 32, 36, 47),
        (7, 8, 17, 19, 26, 43),
        (9, 13, 28, 30, 37, 49),
        (10, 15, 20, 24, 31, 43),
        (11, 21, 33, 37, 44, 45),
        (12, 34, 35, 36, 44, 49),
        (16, 30, 32, 34, 42, 48),
        (17, 22, 23, 29, 39, 46),
    ),
    25: (
        (1, 5, 15, 20, 26, 36),
        (1, 8, 9, 25, 43, 49),
        (1, 13, 14, 23, 45, 46),
        (2, 4, 15, 33, 37, 47),
        (2, 6, 24, 25, 41, 48),
        (2, 18, 28, 34, 38, 39),
        (3, 7, 17, 27, 36, 44),
        (3, 8, 11, 21, 22, 28),
        (3, 16, 19, 29, 42, 49),
        (4, 20, 23, 30, 39, 41),
        (4, 26, 38, 40, 46, 48),
        (5, 9, 17, 22, 30, 47),
        (5, 16, 21, 32, 39, 45),
        (6, 10, 21, 23, 38, 42),
        (6, 11, 13, 27, 32, 49),
        (7, 10, 12, 19, 32, 47),
        (7, 15, 18, 31, 40, 41),
        (8, 14, 27, 34, 37, 42),
        (9, 11, 29, 31, 37, 44),
        (10, 14, 25, 28, 33, 40),
        (12, 13, 21, 34, 35, 44),
        (12, 20, 24, 27, 33, 46),
        (14, 17, 18, 19, 43, 48),
        (16, 26, 30, 31, 35, 43),
        (22, 24, 29, 35, 36, 45),
    ),
    30: (
        (1, 2, 10, 31, 37, 42),
        (1, 6, 11, 15, 20, 25),
        (1, 12, 23, 30, 38, 40),
        (1, 14, 18, 29, 35, 48),
        (2, 8, 23, 28, 29, 34),
        (2, 9, 24, 27, 39, 45),
        (2, 12, 13, 25, 36, 47),
        (3, 4, 23, 26, 46, 48),
        (3, 10, 18, 21, 32, 38),
        (3, 11, 12, 19, 31, 35),
        (3, 14, 17, 28, 30, 37),
        (4, 8, 10, 30, 33, 35),
        (4, 16, 17, 29, 38, 42),
        (5, 11, 21, 24, 37, 47),
        (5, 19, 20, 41, 45, 49),
        (5, 22, 25, 39, 43, 44),
        (6, 12, 26, 27, 44, 49),
        (6, 13, 24, 34, 41, 43),
        (7, 11, 13, 22, 26, 45),
        (7, 15, 31, 39, 47, 49),
        (7, 20, 24, 28, 36, 44),
        (8, 17, 27, 32, 40, 48),
        (9, 19, 28, 33, 38, 48),
        (9, 21, 26, 35, 40, 42),
        (9, 29, 30, 31, 32, 46),
        (10, 14, 16, 19, 40, 46),
        (14, 23, 32, 33, 42, 43),
        (15, 16, 18, 36, 37, 41),
        (16, 20, 22, 27, 34, 47),
        (17, 21, 33, 34, 45, 46),
    ),
    40: (
        (1, 3, 6, 8, 13, 30),
        (1, 5, 21, 36, 38, 40),
        (1, 9, 12, 27, 34, 49),
        (1, 10, 14, 29, 31, 45),
        (1, 15, 20, 22, 32, 39),
        (2, 3, 11, 22, 28, 44),
        (2, 8, 14, 16, 18, 24),
        (2, 9, 10, 15, 23, 38),
        (2, 12, 17, 25, 32, 37),
        (3, 4, 5, 16, 41, 47),
        (3, 18, 20, 31, 34, 35),
        (3, 24, 38, 39, 43, 49),
        (4, 6, 11, 35, 40, 43),
        (4, 10, 18, 21, 44, 48),
        (4, 13, 24, 31, 33, 36),
        (4, 19, 25, 26, 28, 30),
        (5, 6, 9, 17, 26, 39),
        (5, 13, 19, 23, 35, 44),
        (6, 20, 23, 27, 28, 47),
        (6, 29, 32, 33, 34, 46),
        (7, 9, 14, 20, 37, 44),
        (7, 10, 16, 32, 36, 42),
        (7, 11, 21, 23, 31, 39),
        (7, 12, 13, 18, 26, 40),
        (7, 28, 35, 41, 45, 48),
        (8, 9, 19, 36, 46, 48),
        (8, 17, 34, 38, 42, 47),
        (8, 28, 31, 32, 40, 49),
        (10, 19, 24, 37, 40, 41),
        (11, 16, 26, 27, 33, 38),
        (11, 24, 25, 42, 45, 46),
        (12, 14, 33, 41, 42, 43),
        (12, 22, 29, 30, 36, 47),
        (13, 14, 22, 25, 34, 48),
        (15, 16, 17, 21, 29, 43),
        (15, 27, 30, 41, 44, 46),
        (17, 20, 30, 33, 45, 49),
        (18, 22, 23, 37, 43, 45),
        (21, 26, 35, 46, 47, 49),
        (27, 29, 37, 39, 42, 48),
    ),
    54: (
        (1, 8, 15, 22, 29, 43),
        (1, 10, 19, 28, 30, 39),
        (1, 11, 21, 24, 37, 47),
        (1, 12, 16, 27, 31, 42),
        (1, 13, 18, 23, 35, 45),
        (1, 14, 20, 26, 38, 44),
        (1, 17, 25, 33, 41, 49),
        (2, 3, 4, 5, 6, 7),
        (2, 8, 21, 27, 33, 39),
        (2, 9, 16, 23, 30, 37),
        (2, 10, 18, 26, 34, 42),
        (2, 17, 28, 32, 36, 47),
        (2, 20, 22, 31, 40, 49),
        (3, 8, 20, 30, 42, 47),
        (3, 10, 17, 31, 38, 45),
        (3, 11, 19, 27, 36, 44),
        (3, 12, 21, 23, 32, 43),
        (3, 13, 16, 29, 39, 49),
        (4, 11, 18, 32, 39, 46),
        (4, 12, 28, 29, 37, 45),
        (4, 13, 15, 24, 33, 44),
        (4, 14, 27, 30, 40, 43),
        (4, 19, 23, 34, 38, 49),
        (5, 8, 18, 31, 41, 44),
        (5, 9, 20, 24, 35, 43),
        (5, 11, 17, 29, 42, 48),
        (5, 13, 21, 22, 30, 46),
        (5, 14, 25, 34, 36, 45),
        (5, 19, 26, 33, 40, 47),
        (6, 9, 22, 32, 42, 45),
        (6, 10, 25, 29, 40, 44),
        (6, 11, 16, 28, 38, 43),
        (6, 13, 20, 34, 41, 48),
        (6, 14, 15, 23, 39, 47),
        (7, 8, 16, 24, 40, 48),
        (7, 9, 18, 27, 38, 47),
        (7, 11, 26, 30, 41, 45),
        (7, 12, 17, 34, 39, 44),
        (7, 13, 19, 25, 37, 43),
        (7, 21, 28, 35, 42, 49),
        (8, 9, 11, 12, 13, 14),
        (8, 17, 26, 35, 37, 46),
        (9, 21, 26, 31, 36, 48),
        (10, 15, 27, 32, 37, 49),
        (10, 16, 22, 35, 41, 47),
        (10, 20, 23, 33, 36, 46),
        (12, 15, 25, 35, 38, 48),
        (14, 18, 22, 33, 37, 48),
        (14, 19, 24, 29, 41, 46),
        (15, 16, 17, 19, 20, 21),
        (22, 24, 25, 26, 27, 28),
        (29, 31, 32, 33, 34, 35),
        (36, 38, 39, 40, 41, 42),
        (43, 44, 45, 46, 48, 49),
    ),
})

BEST_LAYOUT_SUCCESS_PROBABILITIES: Mapping[int, Fraction] = MappingProxyType(
{
    2: Fraction(2184433, 75163011),
    3: Fraction(1092104, 25054337),
    4: Fraction(4367966, 75163011),
    5: Fraction(237365, 3267957),
    6: Fraction(198503, 2277667),
    7: Fraction(1091654, 10737573),
    8: Fraction(1247476, 10737573),
    9: Fraction(9765058, 75163011),
    10: Fraction(513620, 3579191),
    11: Fraction(11806757, 75163011),
    12: Fraction(12827341, 75163011),
    13: Fraction(659416, 3579191),
    25: Fraction(3635917, 10737573),
    30: Fraction(29868893, 75163011),
    40: Fraction(38195282, 75163011),
    54: Fraction(48432532, 75163011),
})

def _validate_tickets(tickets: Sequence[Sequence[int]]) -> Tickets:
    """Return immutable, validated Big Lotto tickets."""
    try:
        normalized = tuple(tuple(ticket) for ticket in tickets)
    except TypeError as exc:
        raise ValueError("tickets must be a sequence of six-number tickets") from exc

    for ticket_index, ticket in enumerate(normalized, start=1):
        if len(ticket) != 6:
            raise ValueError(f"ticket {ticket_index} must contain exactly 6 numbers")
        if any(type(number) is not int for number in ticket):
            raise ValueError(f"ticket {ticket_index} numbers must be integers")
        if len(set(ticket)) != 6:
            raise ValueError(f"ticket {ticket_index} contains duplicate numbers")
        if any(number < 1 or number > 49 for number in ticket):
            raise ValueError(f"ticket {ticket_index} numbers must be in the range 1-49")
    return normalized


def validate_big_lotto_tickets(tickets: Sequence[Sequence[int]]) -> Tickets:
    """Public form of the ticket check: six distinct integers in 1-49 per ticket."""
    return _validate_tickets(tickets)


def remap_to_best_layout(tickets: Sequence[Sequence[int]]) -> Tickets:
    """Preserve a portfolio's number preference while applying its best layout."""
    normalized = _validate_tickets(tickets)
    ticket_count = len(normalized)
    if ticket_count not in BEST_LAYOUT_TICKETS:
        supported = ", ".join(str(value) for value in _SUPPORTED_TICKET_COUNTS)
        raise ValueError(
            f"unsupported ticket count {ticket_count}; supported counts are {supported}"
        )
    return remap_onto_layout(normalized, BEST_LAYOUT_TICKETS[ticket_count])


def remap_onto_layout(
    tickets: Sequence[Sequence[int]], layout: Sequence[Sequence[int]]
) -> Tickets:
    """Give the layout's most-used positions to the portfolio's most-used numbers.

    The result has exactly the layout's overlap geometry, so its exact win
    probability equals the layout's, while the strategy's preferred numbers
    stay in the portfolio wherever the layout has room for them.
    """
    normalized = _validate_tickets(tickets)
    best_layout = _validate_tickets(layout)
    ticket_count = len(normalized)
    if len(best_layout) != ticket_count:
        raise ValueError(
            f"layout has {len(best_layout)} tickets but the portfolio has {ticket_count}"
        )

    frequencies = [0] * 50
    first_seen: dict[int, tuple[int, int]] = {}
    for ticket_index, ticket in enumerate(normalized):
        for number_index, number in enumerate(ticket):
            frequencies[number] += 1
            first_seen.setdefault(number, (ticket_index, number_index))

    strategy_order = sorted(
        range(1, 50),
        key=lambda number: (
            -frequencies[number],
            *first_seen.get(number, (ticket_count, 6)),
            number,
        ),
    )

    layout_frequencies = [0] * 50
    for ticket in best_layout:
        for number in ticket:
            layout_frequencies[number] += 1
    layout_order = sorted(
        range(1, 50), key=lambda number: (-layout_frequencies[number], number)
    )
    number_mapping = dict(zip(layout_order, strategy_order, strict=True))
    return tuple(
        tuple(sorted(number_mapping[number] for number in ticket))
        for ticket in best_layout
    )
