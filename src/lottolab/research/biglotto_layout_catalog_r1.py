"""The Big Lotto layout catalog as the R1 full-history studies froze it.

Later searches replace entries in ``biglotto_searched_layouts``. The R1
replays (``b649_full_history_layout_backtest_r1`` and
``biglotto_full_history_layout_backtest_r1``) pin the layouts they were run
with, so they read the searched tickets from the byte-for-byte frozen copy
``biglotto_searched_layouts_r1`` and every other candidate from the live
catalog, whose other sources are unchanged.
"""

from __future__ import annotations

from functools import cache

from lottolab.application import biglotto_layout_catalog as live
from lottolab.application.biglotto_layout_catalog import (
    LayoutCandidate,
    LayoutChoice,
    WinDefinition,
    exact_win_probability,
    random_win_probability,
)
from lottolab.application.biglotto_searched_layouts_r1 import SEARCHED_LAYOUT_TICKETS

R1_SEARCHED_LAYOUTS: dict[int, tuple[LayoutCandidate, ...]] = {
    ticket_count: tuple(LayoutCandidate(source, tickets) for source, tickets in entries)
    for ticket_count, entries in SEARCHED_LAYOUT_TICKETS.items()
}


def layout_candidates(ticket_count: int) -> tuple[LayoutCandidate, ...]:
    """The live candidates with the searched entries swapped for the R1 ones."""
    candidates = live.layout_candidates(ticket_count)
    searched = live.SEARCHED_LAYOUTS.get(ticket_count, ())
    if searched:
        if candidates[-len(searched) :] != searched:
            raise ValueError(f"searched layouts are no longer last at K={ticket_count}")
        candidates = candidates[: -len(searched)]
    return candidates + R1_SEARCHED_LAYOUTS.get(ticket_count, ())


def supported_ticket_counts() -> tuple[int, ...]:
    """Ticket counts for which at least one R1 candidate layout exists."""
    counts = set(R1_SEARCHED_LAYOUTS)
    counts.update(k for k in live.supported_ticket_counts() if layout_candidates(k))
    return tuple(sorted(counts))


@cache
def best_known_layout(ticket_count: int, definition: WinDefinition) -> LayoutChoice | None:
    """Highest exact win probability among the R1 candidates; first source wins ties."""
    best: LayoutChoice | None = None
    for candidate in layout_candidates(ticket_count):
        probability = exact_win_probability(candidate.tickets, definition)
        if best is None or probability > best.probability:
            best = LayoutChoice(
                ticket_count=ticket_count,
                definition=definition,
                source=candidate.source,
                tickets=candidate.tickets,
                probability=probability,
                random_probability=random_win_probability(definition, ticket_count),
            )
    return best
