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
from lottolab.application.biglotto_searched_layouts_r3 import (
    BIG_LOTTO_LAYOUTS_R3,
)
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

# Source and official winning outcomes for every Big Lotto row. Keeping these
# values fixed avoids exact re-enumeration on the first table call; tests
# recompute the selected layout and fail if a value or source becomes stale.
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
        21: ("searched_exchange_r2", 325_256_477),
        22: ("search-r3", 336_318_976),
        23: ("searched_exchange_r2", 347_832_373),
        24: ("searched_exchange_r2", 359_165_184),
        25: ("searched_exchange_r2", 369_461_057),
        26: ("searched_exchange_r2", 378_804_531),
        27: ("searched_exchange_r2", 387_843_337),
        28: ("searched_exchange_r2", 397_297_586),
        29: ("searched_exchange_r2", 406_290_185),
        30: ("searched_exchange_r2", 415_226_448),
        31: ("searched_removal_chain", 421_399_013),
        32: ("search-r3", 431_366_817),
        33: ("searched_removal_chain", 437_817_765),
        34: ("searched_removal_chain", 445_377_121),
        35: ("searched_removal_chain", 452_858_532),
        36: ("searched_removal_chain", 460_071_941),
        37: ("searched_removal_chain", 466_976_559),
        38: ("searched_removal_chain", 473_772_852),
        39: ("searched_removal_chain", 480_484_158),
        40: ("biglotto_best_layout", 487_123_175),
        41: ("searched_removal_chain", 491_972_019),
        42: ("searched_removal_chain", 497_630_231),
        43: ("searched_removal_chain", 503_060_733),
        44: ("searched_removal_chain", 508_424_343),
        45: ("searched_removal_chain", 513_717_610),
        46: ("searched_removal_chain", 518_944_020),
        47: ("searched_removal_chain", 523_913_915),
        48: ("searched_removal_chain", 528_804_143),
        49: ("searched_removal_chain", 533_271_529),
        50: ("searched_removal_chain", 537_261_949),
        51: ("searched_removal_chain", 541_153_004),
        52: ("searched_removal_chain", 544_845_000),
        53: ("searched_removal_chain", 548_481_395),
        54: ("biglotto_best_layout", 552_056_414),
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
    source, outcomes = BIG_LOTTO_BEST_OUTCOMES[ticket_count]
    if source == "search-r3":
        candidate = BIG_LOTTO_LAYOUTS_R3.get(ticket_count)
        if candidate is None:
            raise LookupError(f"no R3 Big Lotto layout for {ticket_count} tickets")
        tickets = candidate[0]
    else:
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
