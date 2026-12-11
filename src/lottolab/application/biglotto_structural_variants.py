"""Structural ("_layout") variants of Big Lotto strategy portfolios (plan task S1).

A strategy's K tickets carry two things: which numbers it prefers and how the
tickets overlap. Under a fair draw only the overlap changes P(at least one
ticket wins). The structural variant keeps the strategy's preferred numbers and
moves them onto the best-known K-ticket layout, so its exact win probability is
the best known for K whatever the strategy picked. The original output is never
changed; the variant is a second, separately named output.

The default win definition is ``OFFICIAL_ANY_PRIZE`` (any official prize,
including 普獎), the project's primary measure.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Final

from lottolab.application.biglotto_best_layout import validate_big_lotto_tickets
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    Tickets,
    best_known_layout,
    exact_win_probability,
    random_win_probability,
    remap_to_best_known_layout,
)

STRUCTURAL_SUFFIX: Final = "_layout"


def structural_strategy_id(strategy_id: str) -> str:
    """Name of the structural variant; never collides with the original id."""
    if not strategy_id or strategy_id.endswith(STRUCTURAL_SUFFIX):
        raise ValueError(f"not a source strategy id: {strategy_id!r}")
    return strategy_id + STRUCTURAL_SUFFIX


@dataclass(frozen=True, slots=True)
class StructuralVariant:
    source_strategy_id: str
    strategy_id: str
    definition: str
    original_tickets: Tickets
    tickets: Tickets
    original_probability: Fraction
    structural_probability: Fraction
    random_probability: Fraction

    @property
    def ticket_count(self) -> int:
        return len(self.tickets)

    @property
    def gain(self) -> Fraction:
        return self.structural_probability - self.original_probability


@dataclass(frozen=True, slots=True)
class UnsupportedPortfolio:
    source_strategy_id: str
    ticket_count: int
    reason: str


def structural_variant(
    strategy_id: str,
    tickets: Sequence[Sequence[int]],
    definition: str = OFFICIAL_ANY_PRIZE,
) -> StructuralVariant:
    """Return the ``_layout`` variant of one strategy portfolio.

    Raises ``ValueError`` for invalid tickets or a ticket count with no known
    layout. Repeated tickets are allowed (some strategies emit them; they waste
    a ticket, which the variant repairs). If the original already reaches the
    best-known layout's probability, the original tickets are kept, so the
    variant is never worse than the original.
    """
    variant_id = structural_strategy_id(strategy_id)
    original = validate_big_lotto_tickets(tickets)
    choice = best_known_layout(len(original), definition)
    if choice is None:
        raise ValueError(f"no known layout for {len(original)} tickets")
    original_probability = exact_win_probability(original, definition)
    if original_probability >= choice.probability:
        remapped, structural_probability = original, original_probability
    else:
        remapped = remap_to_best_known_layout(original, definition)
        structural_probability = choice.probability
    return StructuralVariant(
        source_strategy_id=strategy_id,
        strategy_id=variant_id,
        definition=definition,
        original_tickets=original,
        tickets=remapped,
        original_probability=original_probability,
        structural_probability=structural_probability,
        random_probability=random_win_probability(definition, len(original)),
    )


def structural_variants(
    portfolios: Mapping[str, Sequence[Sequence[int]]],
    definition: str = OFFICIAL_ANY_PRIZE,
) -> tuple[tuple[StructuralVariant, ...], tuple[UnsupportedPortfolio, ...]]:
    """Build variants for many strategies; report the ones that cannot have one."""
    variants: list[StructuralVariant] = []
    unsupported: list[UnsupportedPortfolio] = []
    for strategy_id, tickets in portfolios.items():
        try:
            variants.append(structural_variant(strategy_id, tickets, definition))
        except ValueError as error:
            unsupported.append(UnsupportedPortfolio(strategy_id, len(tickets), str(error)))
    return tuple(variants), tuple(unsupported)
