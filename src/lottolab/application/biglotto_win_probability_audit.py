"""Exact win-probability audit of one Big Lotto portfolio (plan task A1).

For each win definition the audit answers, without any historical data:

* how likely the portfolio is to win at least one prize in a draw;
* how that compares with the same number of independent random tickets
  (the structural gain or loss, which depends only on how tickets overlap);
* how far it sits below the best-known layout with the same ticket count;
* what the portfolio would reach if its numbers were remapped onto that layout.

Predictive skill is not measured here: under a fair draw no choice of numbers
changes these probabilities, only the overlap geometry does.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

from lottolab.application.biglotto_best_layout import validate_big_lotto_tickets
from lottolab.application.biglotto_layout_catalog import (
    WIN_DEFINITIONS,
    WinDefinition,
    best_known_layout,
    exact_win_probability,
    random_win_probability,
    remap_to_best_known_layout,
)

type Ticket = tuple[int, ...]
type Tickets = tuple[Ticket, ...]


@dataclass(frozen=True, slots=True)
class DefinitionAudit:
    """Exact figures for one win definition."""

    definition: WinDefinition
    probability: Fraction
    random_probability: Fraction
    best_known_source: str | None
    best_known_probability: Fraction | None
    remapped_tickets: Tickets | None
    remapped_probability: Fraction | None

    @property
    def structural_gain(self) -> Fraction:
        """Exact probability minus that of independent random tickets."""
        return self.probability - self.random_probability

    @property
    def gap_to_best_known(self) -> Fraction | None:
        """How much probability the portfolio leaves below the best-known layout."""
        if self.best_known_probability is None:
            return None
        return self.best_known_probability - self.probability


@dataclass(frozen=True, slots=True)
class WinProbabilityAudit:
    """Audit of one portfolio under every supported win definition."""

    tickets: Tickets
    definitions: tuple[DefinitionAudit, ...]

    @property
    def ticket_count(self) -> int:
        return len(self.tickets)

    @property
    def has_duplicate_tickets(self) -> bool:
        return len({frozenset(ticket) for ticket in self.tickets}) != len(self.tickets)


def audit_portfolio(tickets: Sequence[Sequence[int]]) -> WinProbabilityAudit:
    """Compute the exact audit; raises ``ValueError`` for invalid tickets."""
    normalized = validate_big_lotto_tickets(tickets)
    if not normalized:
        raise ValueError("a portfolio needs at least one ticket")
    audits: list[DefinitionAudit] = []
    for definition in WIN_DEFINITIONS:
        choice = best_known_layout(len(normalized), definition)
        remapped: Tickets | None = None
        remapped_probability: Fraction | None = None
        if choice is not None:
            remapped = remap_to_best_known_layout(normalized, definition)
            remapped_probability = exact_win_probability(remapped, definition)
        audits.append(
            DefinitionAudit(
                definition=definition,
                probability=exact_win_probability(normalized, definition),
                random_probability=random_win_probability(definition, len(normalized)),
                best_known_source=None if choice is None else choice.source,
                best_known_probability=None if choice is None else choice.probability,
                remapped_tickets=remapped,
                remapped_probability=remapped_probability,
            )
        )
    return WinProbabilityAudit(tickets=normalized, definitions=tuple(audits))


def _fraction_fields(name: str, value: Fraction | None) -> dict[str, object]:
    if value is None:
        return {name: None, f"{name}_percent": None}
    return {name: f"{value.numerator}/{value.denominator}", f"{name}_percent": _percent(value)}


def _percent(value: Fraction) -> float:
    return round(float(value) * 100, 4)


def audit_to_json(audit: WinProbabilityAudit) -> dict[str, object]:
    """Stable JSON shape: exact fractions as strings plus rounded percentages."""
    definitions: list[dict[str, object]] = []
    for item in audit.definitions:
        entry: dict[str, object] = {"definition": item.definition}
        entry.update(_fraction_fields("probability", item.probability))
        entry.update(_fraction_fields("random_probability", item.random_probability))
        entry.update(_fraction_fields("structural_gain", item.structural_gain))
        entry["best_known_source"] = item.best_known_source
        entry.update(_fraction_fields("best_known_probability", item.best_known_probability))
        entry.update(_fraction_fields("gap_to_best_known", item.gap_to_best_known))
        entry.update(_fraction_fields("remapped_probability", item.remapped_probability))
        entry["remapped_tickets"] = (
            None
            if item.remapped_tickets is None
            else [list(ticket) for ticket in item.remapped_tickets]
        )
        definitions.append(entry)
    return {
        "ticket_count": audit.ticket_count,
        "has_duplicate_tickets": audit.has_duplicate_tickets,
        "tickets": [list(ticket) for ticket in audit.tickets],
        "definitions": definitions,
    }
