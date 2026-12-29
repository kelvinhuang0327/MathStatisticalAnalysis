"""Unoverlapped K5 layouts using the fused ranking's first thirty numbers."""

from __future__ import annotations

from typing import ClassVar, Literal

from lottolab.application.biglotto_best_layout import Tickets
from lottolab.domain.draws import LotteryType
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as ranker,
)
from lottolab.research.biglotto_k5_parent_portfolios import (
    ranked_numbers,
    tickets_from_ranked_numbers,
)
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InvalidOutput,
    RejectPrediction,
    TargetAwarePortfolioBetAdapter,
)

type Allocation = Literal["consecutive", "serpentine"]
RANKED_NUMBER_COUNT = 30
TICKET_COUNT = 5
NUMBERS_PER_TICKET = 6


def _issue(value: str) -> int:
    if type(value) is not str or not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise InvalidOutput("expected positive decimal issue")
    return int(value)


class Rank30K5(TargetAwarePortfolioBetAdapter):
    """Target-aware fused-ranking K5 allocation with a frozen rank partition."""

    strategy_id = "research_cwmc_rank30_consecutive_k5_r3"
    strategy_name = "大樂透 K5 融合排名前30號連續分組"
    strategy_version = "CWMC_RANK30_V1"
    native_ticket_count = TICKET_COUNT
    min_history = ranker.MINIMUM_HISTORY
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)
    allocation: ClassVar[Allocation] = "consecutive"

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
            raise RejectPrediction("rank-30 K5 requires a target issue")
        previous_issue = 0
        previous_date = ""
        for row in history:
            issue = _issue(row.draw)
            if not previous_issue < issue < self._target or row.date <= previous_date:
                raise InvalidOutput("history must be chronological and strictly prior")
            previous_issue, previous_date = issue, row.date

        prior_numbers = tuple(row.numbers for row in history[-self.min_history :])
        ordered = ranked_numbers(prior_numbers, RANKED_NUMBER_COUNT)
        return tickets_from_ranked_numbers(ordered, self.allocation)


class Rank30SerpentineK5(Rank30K5):
    """Distribute each consecutive block of five ranks across ticket positions."""

    strategy_id = "research_cwmc_rank30_serpentine_k5_r3"
    strategy_name = "大樂透 K5 融合排名前30號蛇形分組"
    allocation: ClassVar[Allocation] = "serpentine"


__all__ = [
    "Rank30K5",
    "Rank30SerpentineK5",
    "tickets_from_ranked_numbers",
]
