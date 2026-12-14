"""Layout search for 今彩539 and Power Lotto (plan task P10).

Win definition: any official prize (539: two or more of five numbers; Power
Lotto: three or more first-zone numbers, or one or two plus the zone number).
Under a fair draw only the overlap between tickets changes the chance that at
least one ticket wins, so this module looks for low-overlap layouts:

* small counts use pairwise-disjoint tickets (539 up to 7 tickets, Power Lotto
  up to 6 tickets with distinct zone numbers);
* larger counts use a deterministic local search: change one number (or one
  zone number) of one ticket and keep the change only when the exact
  probability rises.

Results are "best known", never claimed optimal.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Final

from lottolab.application import power_lotto_best_layout, t539_best_layout
from lottolab.application.other_lottery_searched_layouts import (
    SEARCHED_POWER_LAYOUTS,
    SEARCHED_T539_LAYOUTS,
    T539Layout,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability

type T539Ticket = tuple[int, ...]
type PowerTicket = tuple[tuple[int, ...], int]

T539_MAX_DISJOINT: Final = 7
POWER_MAX_DISJOINT: Final = 6


def disjoint_t539(ticket_count: int) -> tuple[T539Ticket, ...]:
    """Tickets 1-5, 6-10, ...; possible for at most seven tickets."""
    if not 1 <= ticket_count <= T539_MAX_DISJOINT:
        raise ValueError(f"disjoint 539 layouts exist for 1-{T539_MAX_DISJOINT} tickets")
    return tuple(tuple(range(5 * index + 1, 5 * index + 6)) for index in range(ticket_count))


def disjoint_power(ticket_count: int) -> tuple[PowerTicket, ...]:
    """First zone 1-6, 7-12, ...; zone numbers 1, 2, ...; at most six tickets."""
    if not 1 <= ticket_count <= POWER_MAX_DISJOINT:
        raise ValueError(f"disjoint Power Lotto layouts exist for 1-{POWER_MAX_DISJOINT} tickets")
    return tuple(
        (tuple(range(6 * index + 1, 6 * index + 7)), index + 1) for index in range(ticket_count)
    )


@dataclass(frozen=True, slots=True)
class SearchResult[T]:
    tickets: tuple[T, ...]
    probability: Fraction
    start_probability: Fraction
    evaluations: int


def _canonical_t539(tickets: Sequence[T539Ticket]) -> tuple[T539Ticket, ...]:
    return tuple(sorted(tuple(sorted(ticket)) for ticket in tickets))


def _canonical_power(tickets: Sequence[PowerTicket]) -> tuple[PowerTicket, ...]:
    return tuple(sorted((tuple(sorted(numbers)), zone) for numbers, zone in tickets))


def _round_robin_start(ticket_count: int, size: int, numbers: int) -> list[list[int]]:
    """Spread numbers as evenly as possible: ticket i takes the next ``size`` in a cycle."""
    tickets: list[list[int]] = []
    cursor = 0
    for _ in range(ticket_count):
        ticket: list[int] = []
        while len(ticket) < size:
            number = cursor % numbers + 1
            cursor += 1
            if number not in ticket:
                ticket.append(number)
        tickets.append(ticket)
    return tickets


def _climb[T](
    start: list[T],
    neighbours: Callable[[list[T], random.Random], list[list[T]]],
    evaluate: Callable[[list[T]], Fraction],
    generator: random.Random,
    max_evaluations: int,
) -> tuple[list[T], Fraction, Fraction, int]:
    current = start
    current_value = evaluate(current)
    start_value = current_value
    evaluations = 1
    improved = True
    while improved and evaluations < max_evaluations:
        improved = False
        for candidate in neighbours(current, generator):
            if evaluations >= max_evaluations:
                break
            value = evaluate(candidate)
            evaluations += 1
            if value > current_value:
                current, current_value, improved = candidate, value, True
                break
    return current, current_value, start_value, evaluations


def search_t539(
    ticket_count: int, *, seed: int = 0, max_evaluations: int = 20_000
) -> SearchResult[T539Ticket]:
    """Hill-climb a 539 layout; strictly-improving single-number changes only.

    Seed 0 starts from an even round-robin spread; other seeds start from
    random tickets drawn with that seed.
    """
    if ticket_count < 1:
        raise ValueError("ticket_count must be positive")
    generator = random.Random(seed)
    start = (
        [tuple(sorted(ticket)) for ticket in _round_robin_start(ticket_count, 5, 39)]
        if seed == 0
        else [tuple(sorted(generator.sample(range(1, 40), 5))) for _ in range(ticket_count)]
    )

    def neighbours(tickets: list[T539Ticket], rng: random.Random) -> list[list[T539Ticket]]:
        moves = [
            (index, old, new)
            for index, ticket in enumerate(tickets)
            for old in ticket
            for new in range(1, 40)
            if new not in ticket
        ]
        rng.shuffle(moves)
        result: list[list[T539Ticket]] = []
        for index, old, new in moves:
            changed = list(tickets)
            changed[index] = tuple(
                sorted(new if number == old else number for number in tickets[index])
            )
            result.append(changed)
        return result

    tickets, value, start_value, evaluations = _climb(
        start, neighbours, exact_t539_success_probability, generator, max_evaluations
    )
    return SearchResult(_canonical_t539(tickets), value, start_value, evaluations)


def search_power(
    ticket_count: int, *, seed: int = 0, max_evaluations: int = 5_000
) -> SearchResult[PowerTicket]:
    """Hill-climb a Power Lotto layout over first-zone numbers and zone numbers."""
    if ticket_count < 1:
        raise ValueError("ticket_count must be positive")
    generator = random.Random(seed)
    firsts = (
        _round_robin_start(ticket_count, 6, 38)
        if seed == 0
        else [generator.sample(range(1, 39), 6) for _ in range(ticket_count)]
    )
    start: list[PowerTicket] = [
        (tuple(sorted(numbers)), index % 8 + 1 if seed == 0 else generator.randint(1, 8))
        for index, numbers in enumerate(firsts)
    ]

    def neighbours(tickets: list[PowerTicket], rng: random.Random) -> list[list[PowerTicket]]:
        moves: list[tuple[int, int, int]] = [
            (index, old, new)
            for index, (numbers, _zone) in enumerate(tickets)
            for old in numbers
            for new in range(1, 39)
            if new not in numbers
        ]
        moves.extend(
            (index, 0, zone)
            for index, (_numbers, current) in enumerate(tickets)
            for zone in range(1, 9)
            if zone != current
        )
        rng.shuffle(moves)
        result: list[list[PowerTicket]] = []
        for index, old, new in moves:
            numbers, zone = tickets[index]
            changed = list(tickets)
            if old == 0:
                changed[index] = (numbers, new)
            else:
                changed[index] = (
                    tuple(sorted(new if number == old else number for number in numbers)),
                    zone,
                )
            result.append(changed)
        return result

    tickets, value, start_value, evaluations = _climb(
        start, neighbours, exact_power_success, generator, max_evaluations
    )
    return SearchResult(_canonical_power(tickets), value, start_value, evaluations)


@dataclass(frozen=True, slots=True)
class BestKnown[T]:
    """Best layout this repository knows for one ticket count, and where it came from."""

    tickets: tuple[T, ...]
    probability: Fraction
    source: str  # "disjoint", "stored" or "search"


def best_known_t539(
    ticket_count: int,
    searched_layouts: Mapping[int, tuple[T539Layout, Fraction]] = SEARCHED_T539_LAYOUTS,
) -> BestKnown[T539Ticket] | None:
    """Highest exact probability among disjoint, stored and searched 539 layouts.

    ``searched_layouts`` lets frozen reports replay an earlier searched catalog.
    """
    candidates: list[BestKnown[T539Ticket]] = []
    if 1 <= ticket_count <= T539_MAX_DISJOINT:
        tickets = disjoint_t539(ticket_count)
        candidates.append(BestKnown(tickets, exact_t539_success_probability(tickets), "disjoint"))
    stored = t539_best_layout.BEST_LAYOUT_TICKETS.get(ticket_count)
    if stored is not None:
        probability = t539_best_layout.BEST_LAYOUT_SUCCESS_PROBABILITIES[ticket_count]
        candidates.append(BestKnown(tuple(stored), probability, "stored"))
    searched = searched_layouts.get(ticket_count)
    if searched is not None:
        candidates.append(BestKnown(searched[0], searched[1], "search"))
    return max(candidates, key=lambda item: item.probability, default=None)


def best_known_power(ticket_count: int) -> BestKnown[PowerTicket] | None:
    """Highest exact probability among disjoint, stored and searched Power Lotto layouts."""
    candidates: list[BestKnown[PowerTicket]] = []
    if 1 <= ticket_count <= POWER_MAX_DISJOINT:
        tickets = disjoint_power(ticket_count)
        candidates.append(BestKnown(tickets, exact_power_success(tickets), "disjoint"))
    stored = power_lotto_best_layout.BEST_LAYOUT_TICKETS.get(ticket_count)
    if stored is not None:
        probability = power_lotto_best_layout.BEST_LAYOUT_SUCCESS_PROBABILITIES[ticket_count]
        candidates.append(BestKnown(tuple(stored), probability, "stored"))
    searched = SEARCHED_POWER_LAYOUTS.get(ticket_count)
    if searched is not None:
        candidates.append(BestKnown(searched[0], searched[1], "search"))
    return max(candidates, key=lambda item: item.probability, default=None)
