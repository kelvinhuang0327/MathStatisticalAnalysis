"""Best-known multi-ticket win probability next to its proven ceiling.

For each lottery and ticket count this reports two exact numbers:

* the best-known layout's probability that at least one ticket wins any
  prize (Big Lotto includes 普獎), taken from the repository's layout tables;
* the proven ceiling: the optimum where it is proven, otherwise a certified
  upper bound from the research certificates.

The gap between them is the most a better layout could still add. Big Lotto
optima are proven for 1-10 tickets and bounded for 11-38 (11-20 and 21-38 by
successive overlap linear programs); 539 optima are
proven for 1-10 and bounded for 11-18; Power Lotto optima are proven for 1-9
and bounded for 10-15. Outside those ranges no bound below 100% is known, so
there is no ceiling. Nothing here reads draw history or predicts numbers.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from math import comb
from typing import Final, Literal

from lottolab.application.biglotto_searched_layouts_r3 import current_best_big_lotto
from lottolab.application.power_lotto_searched_layouts_r2 import current_best_power
from lottolab.application.t539_searched_layouts_r4 import current_best_t539
from lottolab.research.b649_chained_upper_bounds_r1 import (
    chained_bounds as big_lotto_chained_bounds,
)
from lottolab.research.b649_chained_upper_bounds_r1 import last_useful_ticket_count
from lottolab.research.b649_k1_k8_global_optimality import (
    OFFICIAL_ANY_PRIZE_DENOMINATOR,
    OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
)
from lottolab.research.b649_k11_upper_bound_r1 import K10_OPTIMUM_OUTCOMES
from lottolab.research.biglotto_overlap_lp_upper_bounds_r1 import (
    CERTIFIED_BOUND_OUTCOMES as BIG_LOTTO_OVERLAP_BOUND_OUTCOMES,
)
from lottolab.research.biglotto_overlap_lp_upper_bounds_r2 import (
    CERTIFIED_BOUND_OUTCOMES as BIG_LOTTO_OVERLAP_K21_K38_BOUND_OUTCOMES,
)
from lottolab.research.biglotto_overlap_lp_upper_bounds_r3 import (
    CERTIFIED_BOUND_OUTCOMES as BIG_LOTTO_OVERLAP_K16_K20_R3_BOUND_OUTCOMES,
)
from lottolab.research.other_lottery_bounds_r1 import (
    POWER,
    T539,
    Game,
    disjoint_optimum,
)
from lottolab.research.other_lottery_bounds_r1 import (
    chained_bounds as other_chained_bounds,
)

type LayoutLottery = Literal["BIG_LOTTO", "DAILY_539", "POWER_LOTTO"]
type LayoutCeilingKind = Literal["PROVEN_OPTIMUM", "UPPER_BOUND"]

LOTTERIES: Final[tuple[LayoutLottery, ...]] = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
MAX_TICKET_COUNT: Final = 100

# Two disjoint Big Lotto tickets that both win: shared outcomes for the K1-K8 optimum.
BIG_LOTTO_DISJOINT_PAIR_OUTCOMES: Final = 107_800
BIG_LOTTO_DISJOINT_MAX: Final = 8
# Proven by the K9 global-optimality certificate.
BIG_LOTTO_K9_OPTIMUM_OUTCOMES: Final = 161_337_120
BIG_LOTTO_PROVEN_MAX: Final = 10

# Exact results from the frozen exhaustive and tree-bound research certificates.
# These values are separate from the disjoint-ticket proof and require no search.
# Every K=9 structure counted: p638-k9-degree-two-enumeration-r1.json.
POWER_K9_OPTIMUM: Final = Fraction(1292633, 1577532)
CERTIFIED_OTHER_CEILINGS: Final[
    dict[tuple[LayoutLottery, int], tuple[Fraction, LayoutCeilingKind]]
] = {
    ("DAILY_539", 8): (Fraction(432632, 575757), "PROVEN_OPTIMUM"),
    ("DAILY_539", 9): (Fraction(150244, 191919), "PROVEN_OPTIMUM"),
    ("DAILY_539", 10): (Fraction(156697, 191919), "PROVEN_OPTIMUM"),
    ("POWER_LOTTO", 7): (Fraction(1319525, 1840454), "PROVEN_OPTIMUM"),
    ("POWER_LOTTO", 8): (Fraction(725988, 920227), "PROVEN_OPTIMUM"),
    ("POWER_LOTTO", 9): (POWER_K9_OPTIMUM, "PROVEN_OPTIMUM"),
    # Every K=11 structure counted: docs/certificates/t539-k11-optimality.json.
    ("DAILY_539", 11): (Fraction(488812, 575757), "PROVEN_OPTIMUM"),
    # K19-K20 only have the trivial bound of 1; see the 539 ceiling certificate.
    ("DAILY_539", 12): (Fraction(74245, 82251), "UPPER_BOUND"),
    ("DAILY_539", 13): (Fraction(41234, 44289), "UPPER_BOUND"),
    ("DAILY_539", 14): (Fraction(61059, 63973), "UPPER_BOUND"),
    ("DAILY_539", 15): (Fraction(558305, 575757), "UPPER_BOUND"),
    ("DAILY_539", 16): (Fraction(62926, 63973), "UPPER_BOUND"),
    ("DAILY_539", 17): (Fraction(573635, 575757), "UPPER_BOUND"),
    ("DAILY_539", 18): (Fraction(575756, 575757), "UPPER_BOUND"),
    ("DAILY_539", 19): (Fraction(1), "UPPER_BOUND"),
    ("DAILY_539", 20): (Fraction(1), "UPPER_BOUND"),
    # p638-k10-k15-zone-ceilings-r1.json; K16-K20 only have the trivial bound of 1.
    ("POWER_LOTTO", 10): (Fraction(169545, 193732), "UPPER_BOUND"),
    ("POWER_LOTTO", 11): (Fraction(6665117, 7361816), "UPPER_BOUND"),
    ("POWER_LOTTO", 12): (Fraction(20599729, 22085448), "UPPER_BOUND"),
    ("POWER_LOTTO", 13): (Fraction(3521803, 3680908), "UPPER_BOUND"),
    ("POWER_LOTTO", 14): (Fraction(2695424, 2760681), "UPPER_BOUND"),
    ("POWER_LOTTO", 15): (Fraction(10957733, 11042724), "UPPER_BOUND"),
}


@dataclass(frozen=True, slots=True)
class LayoutWinProbability:
    """Best-known win probability and proven ceiling for one ticket count."""

    lottery: LayoutLottery
    ticket_count: int
    best_known: Fraction | None
    best_known_source: str | None
    ceiling: Fraction | None
    ceiling_kind: LayoutCeilingKind | None

    @property
    def gap(self) -> Fraction | None:
        """Ceiling minus best known: the most a better layout could still add."""
        if self.best_known is None or self.ceiling is None:
            return None
        return self.ceiling - self.best_known


def big_lotto_proven_optimum(ticket_count: int) -> Fraction:
    """Proven optimum for 1-10 Big Lotto tickets (any prize, 普獎 included)."""
    if not 1 <= ticket_count <= BIG_LOTTO_PROVEN_MAX:
        raise ValueError(f"Big Lotto optimum is proven for 1..{BIG_LOTTO_PROVEN_MAX} tickets")
    if ticket_count <= BIG_LOTTO_DISJOINT_MAX:
        outcomes = (
            ticket_count * OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES
            - comb(ticket_count, 2) * BIG_LOTTO_DISJOINT_PAIR_OUTCOMES
        )
    elif ticket_count == 9:
        outcomes = BIG_LOTTO_K9_OPTIMUM_OUTCOMES
    else:
        outcomes = K10_OPTIMUM_OUTCOMES
    return Fraction(outcomes, OFFICIAL_ANY_PRIZE_DENOMINATOR)


@cache
def _big_lotto_upper_bounds() -> dict[int, Fraction]:
    """Chained bounds lowered by the Big Lotto overlap LP certificates (R1, R2, R3)."""
    outcomes = {
        step.ticket_count: step.bound_outcomes
        for step in big_lotto_chained_bounds(last_useful_ticket_count())
    }
    for ticket_count, bound in BIG_LOTTO_OVERLAP_BOUND_OUTCOMES.items():
        outcomes[ticket_count] = min(outcomes[ticket_count], bound)
    for ticket_count, bound in BIG_LOTTO_OVERLAP_K16_K20_R3_BOUND_OUTCOMES.items():
        outcomes[ticket_count] = min(outcomes[ticket_count], bound)
    for ticket_count, bound in BIG_LOTTO_OVERLAP_K21_K38_BOUND_OUTCOMES.items():
        outcomes[ticket_count] = min(
            outcomes.get(ticket_count, OFFICIAL_ANY_PRIZE_DENOMINATOR), bound
        )
    return {
        ticket_count: Fraction(bound, OFFICIAL_ANY_PRIZE_DENOMINATOR)
        for ticket_count, bound in outcomes.items()
    }


@cache
def _other_upper_bounds(game: Game) -> dict[int, Fraction]:
    return {
        ticket_count: Fraction(bound, game.outcomes)
        for ticket_count, bound, _ in other_chained_bounds(game)
    }


def layout_ceiling(
    lottery: LayoutLottery,
    ticket_count: int,
    *,
    best_known: Fraction | None = None,
) -> tuple[Fraction | None, LayoutCeilingKind | None]:
    """Proven optimum or certified upper bound; ``(None, None)`` when unknown."""
    if best_known is None:
        best_known, _ = _best_known(lottery, ticket_count)
    if best_known == 1:
        return Fraction(1), "PROVEN_OPTIMUM"
    if lottery == "BIG_LOTTO":
        if ticket_count <= BIG_LOTTO_PROVEN_MAX:
            return big_lotto_proven_optimum(ticket_count), "PROVEN_OPTIMUM"
        bound = _big_lotto_upper_bounds().get(ticket_count)
    else:
        game = T539 if lottery == "DAILY_539" else POWER
        if ticket_count <= game.max_disjoint:
            optimum = Fraction(disjoint_optimum(game, ticket_count), game.outcomes)
            return optimum, "PROVEN_OPTIMUM"
        certified = CERTIFIED_OTHER_CEILINGS.get((lottery, ticket_count))
        if certified is not None:
            return certified
        bound = _other_upper_bounds(game).get(ticket_count)
    return (bound, "UPPER_BOUND") if bound is not None else (None, None)


def _best_known(lottery: LayoutLottery, ticket_count: int) -> tuple[Fraction | None, str | None]:
    if lottery == "BIG_LOTTO":
        found = current_best_big_lotto(ticket_count)
        return (None, None) if found is None else (found.probability, found.source)
    finder = current_best_t539 if lottery == "DAILY_539" else current_best_power
    found = finder(ticket_count)
    return (None, None) if found is None else (found.probability, found.source)


@cache
def layout_win_probability(lottery: LayoutLottery, ticket_count: int) -> LayoutWinProbability:
    """Best-known probability, proven ceiling and gap for ``ticket_count`` tickets."""
    if lottery not in LOTTERIES:
        raise ValueError(f"unsupported lottery: {lottery}")
    if type(ticket_count) is not int or not 1 <= ticket_count <= MAX_TICKET_COUNT:
        raise ValueError(f"ticket_count must be an integer in 1..{MAX_TICKET_COUNT}")
    best_known, source = _best_known(lottery, ticket_count)
    ceiling, kind = layout_ceiling(lottery, ticket_count, best_known=best_known)
    return LayoutWinProbability(lottery, ticket_count, best_known, source, ceiling, kind)
