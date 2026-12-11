"""Best-known Big Lotto layouts per ticket count, under two win definitions.

Under a fair draw every ticket has the same chance, so a K-ticket portfolio can
only raise P(at least one ticket wins) by overlapping less. This module pools
every exact-evaluated layout the repository already holds and picks, for each
ticket count and each win definition, the one with the highest exact
probability. Nothing here reads historical draws or predicts numbers.

Win definitions:

* ``OFFICIAL_RANKED_PRIZE``: the formal ranking's event (頭獎 to 柒獎; 普獎, three
  main numbers without the special number, is excluded). Computed by
  ``replay_official_ranking.exact_portfolio_probability``.
* ``OFFICIAL_ANY_PRIZE``: any official prize including 普獎. Computed by
  ``research.b649_official_any_prize_exact``.

"Best known" is not "proven optimal": K1-K8 (disjoint tickets) and K10 under
``OFFICIAL_ANY_PRIZE`` are proven by repository certificates; other entries are
the best layout found so far (K14-K24 come from ``biglotto_searched_layouts``).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from typing import Final, Literal

from lottolab.application.b649_sealed_geometry_portfolio import (
    SEALED_GEOMETRY_K20_VERSIONS,
    SEALED_GEOMETRY_PORTFOLIOS,
)
from lottolab.application.biglotto_best_layout import (
    BEST_LAYOUT_TICKETS,
    remap_onto_layout,
)
from lottolab.application.biglotto_searched_layouts import SEARCHED_LAYOUT_TICKETS
from lottolab.application.replay_official_ranking import (
    exact_portfolio_probability,
    iid_period_probability,
    portfolio_geometry_key,
    ranking_draws,
    representative_tickets_from_geometry_key,
)
from lottolab.research.b649_official_any_prize_exact import (
    evaluate_portfolio as evaluate_any_prize_portfolio,
)
from lottolab.research.b649_official_any_prize_exact import (
    independent_random_official_any_prize,
)

type Ticket = tuple[int, ...]
type Tickets = tuple[Ticket, ...]
type WinDefinition = Literal["OFFICIAL_RANKED_PRIZE", "OFFICIAL_ANY_PRIZE"]

OFFICIAL_RANKED_PRIZE: Final = "OFFICIAL_RANKED_PRIZE"
OFFICIAL_ANY_PRIZE: Final = "OFFICIAL_ANY_PRIZE"
WIN_DEFINITIONS: Final[tuple[WinDefinition, ...]] = (OFFICIAL_RANKED_PRIZE, OFFICIAL_ANY_PRIZE)
DISJOINT_MAX_TICKETS: Final = 8


@dataclass(frozen=True, slots=True)
class LayoutCandidate:
    """One exact-evaluable layout and where it came from in the repository."""

    source: str
    tickets: Tickets


@dataclass(frozen=True, slots=True)
class LayoutChoice:
    """The best candidate for one ticket count and win definition."""

    ticket_count: int
    definition: WinDefinition
    source: str
    tickets: Tickets
    probability: Fraction
    random_probability: Fraction

    @property
    def structural_gain(self) -> Fraction:
        """Exact win probability minus that of independent random tickets."""
        return self.probability - self.random_probability


def _check_definition(definition: str) -> WinDefinition:
    if definition == OFFICIAL_RANKED_PRIZE:
        return OFFICIAL_RANKED_PRIZE
    if definition == OFFICIAL_ANY_PRIZE:
        return OFFICIAL_ANY_PRIZE
    raise ValueError(f"unsupported win definition: {definition}")


@cache
def _any_prize_geometry_probability(
    key: tuple[tuple[int, int], ...], ticket_count: int
) -> Fraction:
    tickets = representative_tickets_from_geometry_key(key, ticket_count)
    return evaluate_any_prize_portfolio(tickets, draws=ranking_draws()).official_any_prize


def exact_win_probability(tickets: Sequence[Sequence[int]], definition: str) -> Fraction:
    """Exact P(at least one ticket wins) over every main draw and special number."""
    checked = _check_definition(definition)
    normalized = tuple(tuple(ticket) for ticket in tickets)
    if checked == OFFICIAL_RANKED_PRIZE:
        return exact_portfolio_probability(normalized)
    return _any_prize_geometry_probability(portfolio_geometry_key(normalized), len(normalized))


def random_win_probability(definition: str, ticket_count: int) -> Fraction:
    """Win probability of ``ticket_count`` independent uniformly random tickets."""
    checked = _check_definition(definition)
    if type(ticket_count) is not int or ticket_count < 1:
        raise ValueError("ticket_count must be a positive integer")
    if checked == OFFICIAL_RANKED_PRIZE:
        probability = iid_period_probability("BIG_LOTTO", ticket_count)
        assert probability is not None
        return probability
    return independent_random_official_any_prize(ticket_count)


def disjoint_layout(ticket_count: int) -> Tickets:
    """Pairwise-disjoint tickets 1-6, 7-12, ...; proven optimal for K1-K8."""
    if not 1 <= ticket_count <= DISJOINT_MAX_TICKETS:
        raise ValueError(f"disjoint layouts exist for 1..{DISJOINT_MAX_TICKETS} tickets")
    return tuple(
        tuple(range(6 * index + 1, 6 * index + 7)) for index in range(ticket_count)
    )


# Found by the local layout search (plan task A3); exact values are pinned in tests.
SEARCHED_LAYOUTS: Final[dict[int, tuple[LayoutCandidate, ...]]] = {
    ticket_count: tuple(LayoutCandidate(source, tickets) for source, tickets in entries)
    for ticket_count, entries in SEARCHED_LAYOUT_TICKETS.items()
}


def layout_candidates(ticket_count: int) -> tuple[LayoutCandidate, ...]:
    """Every repository layout with exactly ``ticket_count`` tickets."""
    candidates: list[LayoutCandidate] = []
    if 1 <= ticket_count <= DISJOINT_MAX_TICKETS:
        candidates.append(LayoutCandidate("disjoint", disjoint_layout(ticket_count)))
    if ticket_count in BEST_LAYOUT_TICKETS:
        candidates.append(
            LayoutCandidate("biglotto_best_layout", BEST_LAYOUT_TICKETS[ticket_count])
        )
    sealed = SEALED_GEOMETRY_PORTFOLIOS.get(ticket_count)
    if sealed is not None:
        candidates.append(LayoutCandidate("sealed_geometry", sealed.tickets))
    if ticket_count == 20:
        for version, entry in sorted(SEALED_GEOMETRY_K20_VERSIONS.items()):
            if sealed is None or entry.tickets != sealed.tickets:
                candidates.append(LayoutCandidate(f"sealed_geometry_v{version}", entry.tickets))
    candidates.extend(SEARCHED_LAYOUTS.get(ticket_count, ()))
    return tuple(candidates)


def supported_ticket_counts() -> tuple[int, ...]:
    """Ticket counts for which at least one candidate layout exists."""
    counts = set(range(1, DISJOINT_MAX_TICKETS + 1))
    counts.update(BEST_LAYOUT_TICKETS)
    counts.update(SEALED_GEOMETRY_PORTFOLIOS)
    counts.update(SEARCHED_LAYOUTS)
    return tuple(sorted(counts))


@cache
def best_known_layout(ticket_count: int, definition: str) -> LayoutChoice | None:
    """Highest exact win probability among the candidates; first source wins ties."""
    checked = _check_definition(definition)
    best: LayoutChoice | None = None
    for candidate in layout_candidates(ticket_count):
        probability = exact_win_probability(candidate.tickets, checked)
        if best is None or probability > best.probability:
            best = LayoutChoice(
                ticket_count=ticket_count,
                definition=checked,
                source=candidate.source,
                tickets=candidate.tickets,
                probability=probability,
                random_probability=random_win_probability(checked, ticket_count),
            )
    return best


def remap_to_best_known_layout(tickets: Sequence[Sequence[int]], definition: str) -> Tickets:
    """Keep the portfolio's preferred numbers; give it the best-known geometry."""
    normalized = tuple(tuple(ticket) for ticket in tickets)
    choice = best_known_layout(len(normalized), definition)
    if choice is None:
        supported = ", ".join(str(count) for count in supported_ticket_counts())
        raise ValueError(
            f"no known layout for {len(normalized)} tickets; supported counts are {supported}"
        )
    return remap_onto_layout(normalized, choice.tickets)
