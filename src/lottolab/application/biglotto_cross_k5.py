"""Cross the top-ten ordering with the supplemental twenty for Big Lotto K5."""

from __future__ import annotations

from collections import Counter
from functools import lru_cache
from typing import ClassVar, Literal

from lottolab.application.biglotto_best_layout import Tickets
from lottolab.application.biglotto_wide_marginal_coverage import WeightedPool10K5
from lottolab.domain.draws import LotteryType
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as ranker,
)
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InvalidOutput,
    RejectPrediction,
    TargetAwarePortfolioBetAdapter,
)

type FirstTen = Literal["weighted", "ranked"]
type SupplementalTwenty = Literal["ascending", "ranked"]

TICKET_COUNT = 5
NUMBERS_PER_TICKET = 6
RANKED_NUMBER_COUNT = 30
FIRST_POOL_COUNT = 10


def _issue(value: str) -> int:
    if type(value) is not str or not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise InvalidOutput("expected positive decimal issue")
    return int(value)


@lru_cache(maxsize=16)
def _fused_ranking(history: tuple[CausalDrawRow, ...]) -> tuple[int, ...]:
    if len(history) < ranker.MINIMUM_HISTORY:
        raise ValueError("at least 751 earlier draws are required")
    main_numbers = tuple(row.numbers for row in history[-ranker.MINIMUM_HISTORY :])
    ordered = ranker.calculate_fused_number_ranking(main_numbers, len(main_numbers)).ORDERED_NUMBERS
    if (
        len(ordered) != 49
        or len(set(ordered)) != 49
        or any(type(number) is not int or not 1 <= number <= 49 for number in ordered)
    ):
        raise ValueError("fused ranking did not return each Big Lotto number exactly once")
    return ordered


def weighted_first_ten(
    history: tuple[CausalDrawRow, ...], target_draw_id: str
) -> tuple[int, ...]:
    """Order the weighted parent numbers by frequency and their first occurrence."""
    target = _issue(target_draw_id)
    parent_tickets = WeightedPool10K5(target).get_bets_for_target(
        history, LotteryType.BIG_LOTTO, str(target)
    )
    frequencies: Counter[int] = Counter()
    first_seen: dict[int, tuple[int, int]] = {}
    for ticket_index, ticket in enumerate(parent_tickets):
        for number_index, number in enumerate(ticket):
            frequencies[number] += 1
            first_seen.setdefault(number, (ticket_index, number_index))
    ordered = tuple(
        sorted(
            frequencies,
            key=lambda number: (-frequencies[number], *first_seen[number], number),
        )
    )
    if len(ordered) != FIRST_POOL_COUNT:
        raise ValueError("weighted parent did not provide exactly ten pool numbers")
    return ordered


def _validate_first_ten(first_ten: tuple[int, ...]) -> None:
    if (
        len(first_ten) != FIRST_POOL_COUNT
        or len(set(first_ten)) != FIRST_POOL_COUNT
        or any(type(number) is not int or not 1 <= number <= 49 for number in first_ten)
    ):
        raise ValueError("first ten must contain ten distinct Big Lotto numbers")


def tickets_from_components(
    first_ten: tuple[int, ...], supplemental_twenty: tuple[int, ...]
) -> Tickets:
    """Partition a fixed 10+20 ordered pool into five consecutive K5 tickets."""
    _validate_first_ten(first_ten)
    if (
        len(supplemental_twenty) != 20
        or len(set(supplemental_twenty)) != 20
        or any(
            type(number) is not int or not 1 <= number <= 49
            for number in supplemental_twenty
        )
    ):
        raise ValueError("supplemental pool must contain twenty distinct Big Lotto numbers")
    combined = (*first_ten, *supplemental_twenty)
    if len(set(combined)) != RANKED_NUMBER_COUNT:
        raise ValueError("the first ten and supplemental twenty must be disjoint")
    tickets = tuple(
        tuple(sorted(combined[start : start + NUMBERS_PER_TICKET]))
        for start in range(0, RANKED_NUMBER_COUNT, NUMBERS_PER_TICKET)
    )
    if (
        len(tickets) != TICKET_COUNT
        or any(len(ticket) != NUMBERS_PER_TICKET for ticket in tickets)
        or len({number for ticket in tickets for number in ticket}) != RANKED_NUMBER_COUNT
    ):
        raise ValueError("invalid disjoint K5 portfolio")
    return tickets


def cross_portfolio(
    history: tuple[CausalDrawRow, ...],
    target_draw_id: str,
    first_ten_mode: FirstTen,
    supplemental_mode: SupplementalTwenty,
) -> Tickets:
    """Build one of W+A, W+F, R+A or R+F using prior draws only."""
    portfolios = cross_portfolios(history, target_draw_id)
    return portfolios[(first_ten_mode, supplemental_mode)]


def cross_portfolios(
    history: tuple[CausalDrawRow, ...], target_draw_id: str
) -> dict[tuple[FirstTen, SupplementalTwenty], Tickets]:
    """Build all four cells once, sharing the causal rank and weighted parent."""
    target = _issue(target_draw_id)
    if any(
        type(row.draw) is not str
        or not row.draw.isascii()
        or not row.draw.isdecimal()
        or int(row.draw) >= target
        for row in history
    ):
        raise InvalidOutput("history must contain strictly prior issue numbers")
    if any(history[index - 1].date >= history[index].date for index in range(1, len(history))):
        raise InvalidOutput("history must be strictly chronological")
    ranked = _fused_ranking(history)
    ranked_first = tuple(ranked[:FIRST_POOL_COUNT])
    weighted_first = weighted_first_ten(history, str(target))
    if set(weighted_first) != set(ranked_first):
        raise ValueError("weighted parent pool and fused ranking top ten disagree")

    first_ten_options: tuple[tuple[FirstTen, tuple[int, ...]], ...] = (
        ("weighted", weighted_first),
        ("ranked", ranked_first),
    )
    supplement_modes: tuple[SupplementalTwenty, ...] = ("ascending", "ranked")
    portfolios: dict[tuple[FirstTen, SupplementalTwenty], Tickets] = {}
    for first_mode, first_ten in first_ten_options:
        ascending = tuple(
            number for number in range(1, 50) if number not in set(first_ten)
        )[:20]
        for supplement_mode in supplement_modes:
            supplement = (
                ascending
                if supplement_mode == "ascending"
                else tuple(ranked[FIRST_POOL_COUNT:RANKED_NUMBER_COUNT])
            )
            portfolios[(first_mode, supplement_mode)] = tickets_from_components(
                first_ten, supplement
            )
    return portfolios


class _CrossPortfolioK5(TargetAwarePortfolioBetAdapter):
    native_ticket_count = TICKET_COUNT
    min_history = ranker.MINIMUM_HISTORY
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)
    first_ten_mode: ClassVar[FirstTen]
    supplemental_mode: ClassVar[SupplementalTwenty]

    def __init__(self, target: int | None = None) -> None:
        self._target = target

    def get_bets_for_target(
        self, history: object, lottery_type: LotteryType, target_draw_id: str
    ) -> Tickets:
        return type(self)(_issue(target_draw_id)).get_bets(history, lottery_type)

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> Tickets:
        del lottery_type
        if self._target is None:
            raise RejectPrediction("cross K5 requires an exact target issue")
        return cross_portfolio(
            history,
            str(self._target),
            self.first_ten_mode,
            self.supplemental_mode,
        )


class WeightedRankedSupplementK5(_CrossPortfolioK5):
    """Weighted parent ordering for ten numbers plus ranked ranks 11 to 30."""

    strategy_id = "research_cwmc_weighted10_ranked_supplement_k5_r4"
    strategy_name = "大樂透 K5 加權前十與融合排名補號交叉"
    strategy_version = "CWMC_CROSS_V1"
    first_ten_mode: ClassVar[FirstTen] = "weighted"
    supplemental_mode: ClassVar[SupplementalTwenty] = "ranked"


class RankedAscendingSupplementK5(_CrossPortfolioK5):
    """Fused rank top ten plus the smallest twenty numbers outside that set."""

    strategy_id = "research_cwmc_ranked10_ascending_supplement_k5_r4"
    strategy_name = "大樂透 K5 融合排名前十與小號補號交叉"
    strategy_version = "CWMC_CROSS_V1"
    first_ten_mode: ClassVar[FirstTen] = "ranked"
    supplemental_mode: ClassVar[SupplementalTwenty] = "ascending"


__all__ = [
    "RankedAscendingSupplementK5",
    "WeightedRankedSupplementK5",
    "cross_portfolio",
    "cross_portfolios",
    "tickets_from_components",
    "weighted_first_ten",
]
