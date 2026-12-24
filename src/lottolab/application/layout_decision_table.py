"""Which layout to buy, with exact win chances and the tickets to use.

One row per ticket count puts the numbers needed for a decision side by side:

* the chance that independent random tickets win at least one prize;
* the same chance for the best layout this repository knows, and its tickets;
* whether that layout is proven optimal, or how far the certified ceiling is.

Big Lotto has rows for 1-54 tickets. Daily 539 and Power Lotto have rows for
1-20 tickets.

"Win" is any official prize, Big Lotto 普獎 included. Under a fair draw only the
overlap between tickets changes these chances, so any relabelling of the
numbers is equally good. Nothing here reads draw history or predicts numbers.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from types import MappingProxyType
from typing import Final

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    layout_candidates,
)
from lottolab.application.biglotto_layout_catalog import (
    random_win_probability as big_lotto_random_probability,
)
from lottolab.application.biglotto_searched_layouts_r3 import current_best_big_lotto
from lottolab.application.layout_win_probability import (
    LOTTERIES,
    LayoutCeilingKind,
    LayoutLottery,
    layout_ceiling,
)
from lottolab.application.other_lottery_win_probability_audit import (
    random_win_probability as other_random_probability,
)
from lottolab.application.power_lotto_searched_layouts_r2 import current_best_power
from lottolab.application.t539_searched_layouts_r4 import current_best_t539
from lottolab.research.b649_k1_k8_global_optimality import OFFICIAL_ANY_PRIZE_DENOMINATOR

DECISION_TICKET_COUNTS: Final = tuple(range(1, 21))

# Source and winning outcomes of the best catalog layout, so the table does not
# have to re-enumerate every candidate (about 17 seconds). Tests recompute every
# entry from ``best_known_layout`` and fail when the catalog changes.
BIG_LOTTO_BEST_OUTCOMES: Final[Mapping[int, tuple[str, int]]] = MappingProxyType(
    {
        1: ("disjoint", 18_611_432),
        2: ("disjoint", 37_115_064),
        3: ("disjoint", 55_510_896),
        4: ("disjoint", 73_798_928),
        5: ("disjoint", 91_979_160),
        6: ("disjoint", 110_051_592),
        7: ("disjoint", 128_016_224),
        8: ("disjoint", 145_873_056),
        9: ("biglotto_best_layout", 161_337_120),
        10: ("sealed_geometry", 176_345_645),
        11: ("searched_exchange", 191_308_831),
        12: ("searched_exchange", 206_188_339),
        13: ("searched_exchange", 220_817_828),
        14: ("searched_exchange", 235_447_772),
        15: ("searched_exchange", 250_028_100),
        16: ("searched_exchange", 264_295_220),
        17: ("searched_exchange", 277_106_550),
        18: ("searched_exchange", 289_215_563),
        19: ("searched_exchange", 301_279_097),
        20: ("sealed_geometry", 313_263_888),
    }
)


@dataclass(frozen=True, slots=True)
class DecisionTicket:
    """One ticket; ``special_number`` is the Power Lotto second-zone number."""

    main_numbers: tuple[int, ...]
    special_number: int | None = None


@dataclass(frozen=True, slots=True)
class LayoutDecisionRow:
    """The best-known layout for one ticket count next to random tickets."""

    lottery: LayoutLottery
    ticket_count: int
    random: Fraction
    best_known: Fraction
    source: str
    tickets: tuple[DecisionTicket, ...]
    ceiling: Fraction | None
    ceiling_kind: LayoutCeilingKind | None

    @property
    def structural_gain(self) -> Fraction:
        """Best-known chance minus the chance of independent random tickets."""
        return self.best_known - self.random

    @property
    def gap(self) -> Fraction | None:
        """The most a better layout could still add; None without a ceiling."""
        return None if self.ceiling is None else self.ceiling - self.best_known


def _big_lotto_best(ticket_count: int) -> tuple[Fraction, str, tuple[DecisionTicket, ...]]:
    if ticket_count > 20:
        current = current_best_big_lotto(ticket_count)
        if current is None:
            raise LookupError(f"no Big Lotto layout for {ticket_count} tickets")
        return (
            current.probability,
            current.source,
            tuple(DecisionTicket(tuple(ticket)) for ticket in current.tickets),
        )
    source, outcomes = BIG_LOTTO_BEST_OUTCOMES[ticket_count]
    tickets = next(
        candidate.tickets
        for candidate in layout_candidates(ticket_count)
        if candidate.source == source
    )
    return (
        Fraction(outcomes, OFFICIAL_ANY_PRIZE_DENOMINATOR),
        source,
        tuple(DecisionTicket(tuple(ticket)) for ticket in tickets),
    )


def _best(
    lottery: LayoutLottery, ticket_count: int
) -> tuple[Fraction, str, tuple[DecisionTicket, ...]]:
    if lottery == "BIG_LOTTO":
        return _big_lotto_best(ticket_count)
    if lottery == "DAILY_539":
        daily = current_best_t539(ticket_count)
        if daily is None:
            raise LookupError(f"no 539 layout for {ticket_count} tickets")
        return (
            daily.probability,
            daily.source,
            tuple(DecisionTicket(tuple(ticket)) for ticket in daily.tickets),
        )
    power = current_best_power(ticket_count)
    if power is None:
        raise LookupError(f"no Power Lotto layout for {ticket_count} tickets")
    return (
        power.probability,
        power.source,
        tuple(DecisionTicket(tuple(numbers), zone) for numbers, zone in power.tickets),
    )


def layout_decision_table(lottery: LayoutLottery) -> tuple[LayoutDecisionRow, ...]:
    """Rows for supported ticket counts, with extended Big Lotto coverage."""
    if lottery not in LOTTERIES:
        raise ValueError(f"unsupported lottery: {lottery}")
    rows: list[LayoutDecisionRow] = []
    ticket_counts = (
        (*DECISION_TICKET_COUNTS, *range(21, 55))
        if lottery == "BIG_LOTTO"
        else DECISION_TICKET_COUNTS
    )
    for ticket_count in ticket_counts:
        probability, source, tickets = _best(lottery, ticket_count)
        ceiling, kind = layout_ceiling(lottery, ticket_count)
        rows.append(
            LayoutDecisionRow(
                lottery=lottery,
                ticket_count=ticket_count,
                random=(
                    big_lotto_random_probability(OFFICIAL_ANY_PRIZE, ticket_count)
                    if lottery == "BIG_LOTTO"
                    else other_random_probability(lottery, ticket_count)
                ),
                best_known=probability,
                source=source,
                tickets=tickets,
                ceiling=ceiling,
                ceiling_kind=kind,
            )
        )
    return tuple(rows)
