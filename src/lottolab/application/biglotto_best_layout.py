"""Exact success probabilities and best-known layouts for Big Lotto tickets."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from fractions import Fraction
from types import MappingProxyType

type Ticket = tuple[int, ...]
type Tickets = tuple[Ticket, ...]

_SUPPORTED_TICKET_COUNTS = (10, 13, 25, 30, 40, 54)

BEST_LAYOUT_TICKETS: Mapping[int, Tickets] = MappingProxyType(
{10: ((1, 11, 17, 20, 29, 48),
      (2, 24, 35, 38, 39, 41),
      (3, 15, 18, 23, 42, 43),
      (4, 10, 12, 13, 23, 30),
      (5, 7, 21, 22, 28, 46),
      (6, 9, 10, 14, 46, 47),
      (7, 8, 26, 36, 45, 47),
      (9, 19, 25, 27, 33, 36),
      (16, 31, 32, 34, 37, 49),
      (21, 34, 38, 40, 43, 44)),
 13: ((1, 3, 22, 32, 41, 44),
      (2, 14, 15, 27, 34, 38),
      (3, 7, 30, 31, 42, 48),
      (4, 5, 12, 27, 28, 37),
      (4, 7, 16, 22, 25, 26),
      (5, 6, 18, 38, 45, 49),
      (8, 10, 18, 26, 29, 42),
      (9, 10, 17, 20, 34, 47),
      (9, 11, 15, 21, 24, 29),
      (11, 12, 25, 31, 32, 43),
      (13, 19, 23, 24, 33, 47),
      (14, 20, 33, 36, 39, 46),
      (16, 35, 37, 40, 41, 49)),
 25: ((1, 5, 6, 9, 16, 33),
      (1, 14, 27, 37, 45, 48),
      (1, 24, 30, 32, 34, 46),
      (2, 5, 13, 28, 41, 49),
      (2, 11, 32, 37, 42, 44),
      (2, 20, 31, 36, 45, 46),
      (3, 14, 23, 33, 35, 46),
      (3, 15, 19, 34, 36, 43),
      (3, 16, 29, 30, 38, 39),
      (4, 7, 10, 11, 15, 26),
      (4, 24, 25, 29, 44, 45),
      (5, 10, 18, 21, 23, 32),
      (6, 8, 15, 27, 41, 42),
      (6, 13, 21, 24, 35, 47),
      (7, 9, 14, 20, 27, 34),
      (7, 19, 25, 31, 33, 47),
      (8, 11, 12, 13, 23, 38),
      (8, 18, 26, 31, 43, 49),
      (9, 18, 19, 24, 28, 42),
      (10, 17, 29, 35, 36, 40),
      (12, 21, 27, 28, 36, 44),
      (12, 22, 26, 30, 37, 41),
      (15, 17, 20, 22, 25, 49),
      (16, 17, 23, 43, 47, 48),
      (21, 25, 34, 39, 40, 42)),
 30: ((1, 2, 10, 31, 37, 42),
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
      (17, 21, 33, 34, 45, 46)),
 40: ((1, 2, 7, 20, 33, 35),
      (1, 4, 18, 24, 39, 40),
      (1, 8, 30, 41, 43, 46),
      (1, 14, 29, 34, 36, 38),
      (2, 4, 5, 6, 23, 31),
      (2, 14, 17, 21, 25, 45),
      (2, 15, 26, 28, 38, 40),
      (2, 19, 24, 32, 36, 37),
      (3, 4, 37, 42, 44, 47),
      (3, 8, 20, 23, 29, 33),
      (3, 11, 12, 25, 35, 36),
      (3, 22, 24, 41, 48, 49),
      (3, 27, 31, 34, 39, 46),
      (4, 10, 11, 22, 28, 43),
      (4, 12, 17, 19, 38, 49),
      (5, 9, 12, 21, 24, 45),
      (5, 14, 20, 28, 46, 47),
      (5, 25, 32, 38, 41, 44),
      (6, 7, 11, 24, 44, 46),
      (6, 10, 12, 20, 32, 42),
      (6, 13, 16, 28, 30, 35),
      (6, 22, 27, 33, 40, 45),
      (7, 10, 30, 34, 37, 45),
      (7, 12, 14, 15, 16, 48),
      (7, 13, 29, 31, 40, 41),
      (8, 9, 19, 26, 44, 48),
      (8, 16, 18, 21, 27, 38),
      (9, 16, 20, 25, 39, 49),
      (9, 17, 23, 36, 40, 42),
      (9, 18, 28, 33, 34, 41),
      (10, 13, 27, 36, 47, 49),
      (10, 19, 29, 35, 39, 44),
      (11, 21, 23, 26, 32, 34),
      (13, 15, 19, 33, 42, 46),
      (13, 18, 23, 25, 37, 43),
      (14, 22, 23, 26, 30, 39),
      (15, 21, 22, 29, 30, 47),
      (16, 26, 31, 42, 43, 45),
      (17, 27, 29, 32, 43, 48),
      (18, 22, 31, 32, 35, 47)),
 54: ((1, 2, 3, 5, 6, 9),
      (1, 4, 6, 37, 46, 48),
      (1, 8, 10, 11, 28, 38),
      (1, 8, 16, 26, 46, 49),
      (1, 13, 34, 39, 40, 44),
      (1, 14, 15, 19, 29, 33),
      (1, 22, 31, 33, 36, 48),
      (2, 3, 18, 21, 36, 47),
      (2, 4, 10, 25, 32, 34),
      (2, 8, 27, 33, 43, 45),
      (2, 13, 14, 23, 37, 42),
      (2, 17, 18, 30, 34, 45),
      (2, 19, 28, 31, 38, 46),
      (3, 4, 13, 15, 16, 28),
      (3, 8, 23, 31, 32, 40),
      (3, 11, 17, 27, 42, 46),
      (3, 12, 19, 22, 34, 49),
      (3, 24, 26, 32, 35, 43),
      (4, 5, 25, 33, 40, 47),
      (4, 19, 24, 27, 39, 41),
      (4, 22, 23, 42, 43, 44),
      (4, 34, 35, 36, 38, 41),
      (5, 7, 9, 19, 26, 37),
      (5, 7, 11, 16, 29, 44),
      (5, 10, 12, 15, 18, 41),
      (5, 22, 30, 32, 35, 49),
      (6, 7, 8, 10, 22, 45),
      (6, 12, 14, 16, 38, 40),
      (6, 15, 21, 22, 41, 47),
      (6, 15, 23, 31, 34, 39),
      (6, 17, 25, 28, 29, 36),
      (7, 14, 17, 20, 27, 35),
      (7, 16, 22, 24, 25, 46),
      (7, 23, 24, 30, 36, 48),
      (8, 9, 12, 13, 30, 44),
      (8, 9, 20, 24, 33, 41),
      (9, 15, 36, 40, 42, 45),
      (9, 18, 29, 35, 39, 46),
      (10, 16, 19, 20, 21, 35),
      (10, 27, 29, 30, 32, 40),
      (11, 13, 22, 26, 33, 38),
      (11, 19, 20, 25, 30, 37),
      (12, 21, 24, 29, 45, 47),
      (12, 32, 33, 34, 37, 42),
      (13, 20, 43, 47, 48, 49),
      (14, 25, 38, 41, 45, 49),
      (15, 28, 35, 37, 44, 45),
      (16, 17, 30, 31, 39, 47),
      (17, 18, 22, 32, 36, 44),
      (17, 21, 25, 40, 43, 48),
      (17, 24, 31, 37, 43, 49),
      (18, 20, 21, 27, 38, 44),
      (18, 26, 28, 41, 42, 48),
      (20, 23, 29, 31, 41, 46))})

BEST_LAYOUT_SUCCESS_PROBABILITIES: Mapping[int, Fraction] = MappingProxyType(
{10: Fraction(3595304, 25054337),
 13: Fraction(419624, 2277667),
 25: Fraction(202804451, 601304088),
 30: Fraction(29868893, 75163011),
 40: Fraction(75933131, 150326022),
 54: Fraction(369759125, 601304088)})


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


def remap_to_best_layout(tickets: Sequence[Sequence[int]]) -> Tickets:
    """Preserve a portfolio's number preference while applying its best layout."""
    normalized = _validate_tickets(tickets)
    ticket_count = len(normalized)
    if ticket_count not in BEST_LAYOUT_TICKETS:
        supported = ", ".join(str(value) for value in _SUPPORTED_TICKET_COUNTS)
        raise ValueError(
            f"unsupported ticket count {ticket_count}; supported counts are {supported}"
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

    best_layout = BEST_LAYOUT_TICKETS[ticket_count]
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
