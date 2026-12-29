"""Cross the top-ten ordering with the supplemental twenty for Big Lotto K5."""

from __future__ import annotations

from functools import lru_cache
from typing import ClassVar, Literal

from lottolab.application.biglotto_best_layout import Tickets
from lottolab.domain import era_scorer
from lottolab.domain.draws import LotteryType
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as ranker,
)
from lottolab.research.biglotto_k5_parent_portfolios import (
    ranked_numbers,
    tickets_from_components,
    weighted_first_ten_from_history,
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
    ordered = ranked_numbers(main_numbers, 49)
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
    ordered = weighted_first_ten_from_history(
        tuple(row.numbers for row in history), target < era_scorer.BOUNDARY
    )
    if len(ordered) != FIRST_POOL_COUNT:
        raise ValueError("weighted parent did not provide exactly ten pool numbers")
    return ordered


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
