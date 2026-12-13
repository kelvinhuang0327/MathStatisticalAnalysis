"""Structural variants of 539 and Power Lotto portfolios for the forward log (D1).

The forward log (``structural_forward_log``) stores each ticket as a list of
integers. A 539 ticket is its five numbers. A Power Lotto ticket is its six
first-zone numbers followed by its second-zone number, so it has seven
integers; ``split_power_ticket`` and ``join_power_ticket`` convert between the
two forms.

As for Big Lotto, the structural version keeps the strategy's preferred
numbers and moves them onto the best-known layout for the ticket count. It is
never worse than the original: when the original tickets already have an equal
or higher exact win probability, they are kept.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Final

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE
from lottolab.application.power_lotto_best_layout import (
    has_known_best_layout,
    remap_to_best_layout,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_structural_variants import (
    t539_portfolio_wins,
    t539_structural_variant,
)

POWER_FIRST_ZONE_SIZE: Final = 6
POWER_FIRST_ZONE_MIN_HITS: Final = 3

type LogTicket = tuple[int, ...]
type PowerTicket = tuple[tuple[int, ...], int]


@dataclass(frozen=True, slots=True)
class ForwardVariant:
    """One strategy's original and structural tickets in the forward-log form."""

    source_strategy_id: str
    definition: str
    original_tickets: tuple[LogTicket, ...]
    tickets: tuple[LogTicket, ...]
    original_probability: Fraction
    structural_probability: Fraction
    random_probability: Fraction

    @property
    def ticket_count(self) -> int:
        return len(self.tickets)


def join_power_ticket(ticket: PowerTicket) -> LogTicket:
    main, zone = ticket
    return (*sorted(main), zone)


def split_power_ticket(ticket: Sequence[int]) -> PowerTicket:
    if len(ticket) != POWER_FIRST_ZONE_SIZE + 1:
        raise ValueError("a Power Lotto log ticket has six first-zone numbers and one zone-2")
    return tuple(ticket[:POWER_FIRST_ZONE_SIZE]), ticket[POWER_FIRST_ZONE_SIZE]


def t539_forward_variant(strategy_id: str, tickets: Sequence[Sequence[int]]) -> ForwardVariant:
    """539 structural variant; raises ``ValueError`` when no layout is known."""
    variant = t539_structural_variant(strategy_id, tickets)
    return ForwardVariant(
        source_strategy_id=strategy_id,
        definition=OFFICIAL_ANY_PRIZE,
        original_tickets=variant.original_tickets,
        tickets=variant.tickets,
        original_probability=variant.original_probability,
        structural_probability=variant.structural_probability,
        random_probability=variant.random_probability,
    )


def random_power_probability(ticket_count: int) -> Fraction:
    """Win probability of ``ticket_count`` independent uniformly random tickets."""
    single = exact_power_success([((1, 2, 3, 4, 5, 6), 1)])
    return 1 - (1 - single) ** ticket_count


def power_forward_variant(strategy_id: str, tickets: Sequence[PowerTicket]) -> ForwardVariant:
    """Power Lotto structural variant; raises ``ValueError`` when no layout is known."""
    original = tuple((tuple(sorted(main)), zone) for main, zone in tickets)
    if not original:
        raise ValueError("a portfolio needs at least one ticket")
    original_probability = exact_power_success(original)
    if len(original) == 1:
        remapped, probability = original, original_probability
    elif not has_known_best_layout(len(original)):
        raise ValueError(f"no known Power Lotto layout for {len(original)} tickets")
    else:
        candidate = remap_to_best_layout(original)
        candidate_probability = exact_power_success(candidate)
        if candidate_probability > original_probability:
            remapped, probability = candidate, candidate_probability
        else:
            remapped, probability = original, original_probability
    return ForwardVariant(
        source_strategy_id=strategy_id,
        definition=OFFICIAL_ANY_PRIZE,
        original_tickets=tuple(join_power_ticket(ticket) for ticket in original),
        tickets=tuple(join_power_ticket(ticket) for ticket in remapped),
        original_probability=original_probability,
        structural_probability=probability,
        random_probability=random_power_probability(len(original)),
    )


def power_portfolio_wins(
    tickets: Sequence[Sequence[int]], winning: Sequence[int], second_zone: int
) -> bool:
    """Any ticket matches three or more first-zone numbers, or one or two plus zone 2."""
    drawn = set(winning)
    for ticket in tickets:
        main, zone = split_power_ticket(ticket)
        hits = len(drawn.intersection(main))
        if hits >= POWER_FIRST_ZONE_MIN_HITS or (hits >= 1 and zone == second_zone):
            return True
    return False


def t539_wins(tickets: Sequence[Sequence[int]], winning: Sequence[int]) -> bool:
    """Any ticket matches two or more of the five drawn numbers."""
    return t539_portfolio_wins(tickets, winning)
