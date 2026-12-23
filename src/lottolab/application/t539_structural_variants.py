"""Structural ("_layout") variants of 今彩539 strategy portfolios (plan task N5).

Same idea as the Big Lotto variants: keep the strategy's preferred numbers and
move them onto the best-known K-ticket 539 layout, so the exact chance that at
least one ticket matches two or more of the five drawn numbers (any official
539 prize) is the best known for K. The original tickets are never changed; if
they already reach the layout's probability they are kept as they are.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Final

from lottolab.application.replay_official_ranking import iid_period_probability
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.application.t539_searched_layouts_r4 import current_best_t539

POOL: Final = 39
TICKET_SIZE: Final = 5
WIN_MATCHES: Final = 2

type T539Ticket = tuple[int, ...]
type T539Tickets = tuple[T539Ticket, ...]


def _validate(tickets: Sequence[Sequence[int]]) -> T539Tickets:
    normalized = tuple(tuple(ticket) for ticket in tickets)
    if not normalized:
        raise ValueError("a portfolio needs at least one ticket")
    for index, ticket in enumerate(normalized, start=1):
        if (
            len(ticket) != TICKET_SIZE
            or len(set(ticket)) != TICKET_SIZE
            or any(type(n) is not int or not 1 <= n <= POOL for n in ticket)
        ):
            raise ValueError(f"ticket {index} must be five distinct integers in 1..{POOL}")
    return normalized


def remap_onto_t539_layout(
    tickets: Sequence[Sequence[int]], layout: Sequence[Sequence[int]]
) -> T539Tickets:
    """Give the layout's most-used numbers to the portfolio's most-used numbers."""
    normalized = _validate(tickets)
    target = _validate(layout)
    if len(target) != len(normalized):
        raise ValueError(
            f"layout has {len(target)} tickets but the portfolio has {len(normalized)}"
        )
    frequencies = [0] * (POOL + 1)
    first_seen: dict[int, tuple[int, int]] = {}
    for ticket_index, ticket in enumerate(normalized):
        for number_index, number in enumerate(ticket):
            frequencies[number] += 1
            first_seen.setdefault(number, (ticket_index, number_index))
    strategy_order = sorted(
        range(1, POOL + 1),
        key=lambda n: (-frequencies[n], *first_seen.get(n, (len(normalized), TICKET_SIZE)), n),
    )
    layout_frequencies = [0] * (POOL + 1)
    for ticket in target:
        for number in ticket:
            layout_frequencies[number] += 1
    layout_order = sorted(range(1, POOL + 1), key=lambda n: (-layout_frequencies[n], n))
    mapping = dict(zip(layout_order, strategy_order, strict=True))
    return tuple(tuple(sorted(mapping[n] for n in ticket)) for ticket in target)


def random_t539_probability(ticket_count: int) -> Fraction:
    """Win probability of ``ticket_count`` independent uniformly random tickets."""
    probability = iid_period_probability("DAILY_539", ticket_count)
    assert probability is not None
    return probability


def t539_portfolio_wins(tickets: Sequence[Sequence[int]], winning: Sequence[int]) -> bool:
    drawn = set(winning)
    return any(len(drawn.intersection(ticket)) >= WIN_MATCHES for ticket in tickets)


@dataclass(frozen=True, slots=True)
class T539StructuralVariant:
    source_strategy_id: str
    original_tickets: T539Tickets
    tickets: T539Tickets
    original_probability: Fraction
    structural_probability: Fraction
    random_probability: Fraction

    @property
    def strategy_id(self) -> str:
        return self.source_strategy_id + "_layout"

    @property
    def ticket_count(self) -> int:
        return len(self.tickets)


def t539_structural_variant(
    strategy_id: str, tickets: Sequence[Sequence[int]]
) -> T539StructuralVariant:
    """Return the ``_layout`` variant; never worse than the original."""
    original = _validate(tickets)
    choice = current_best_t539(len(original))
    if choice is None:
        raise ValueError(f"no known 539 layout for {len(original)} tickets")
    original_probability = exact_t539_success_probability(original)
    if original_probability >= choice.probability:
        remapped, probability = original, original_probability
    else:
        remapped = remap_onto_t539_layout(original, choice.tickets)
        probability = exact_t539_success_probability(remapped)
    return T539StructuralVariant(
        source_strategy_id=strategy_id,
        original_tickets=original,
        tickets=remapped,
        original_probability=original_probability,
        structural_probability=probability,
        random_probability=random_t539_probability(len(original)),
    )
