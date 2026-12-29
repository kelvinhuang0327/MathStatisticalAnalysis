"""Exact K5 marginal coverage over several ranked Big Lotto pool widths."""

from __future__ import annotations

from typing import ClassVar

from lottolab.application.biglotto_best_layout import Tickets
from lottolab.domain import era_scorer
from lottolab.domain.draws import LotteryType
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as pool,
)
from lottolab.research.biglotto_k5_parent_portfolios import (
    POOL_WIDTHS,
    Counts,
    conditional_counts,
    fair_counts,
    fixed_disjoint_portfolio,
    greedy_indices,
    wide_pool_portfolio,
)
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InvalidOutput,
    RejectPrediction,
    TargetAwarePortfolioBetAdapter,
)


def _issue(value: str) -> int:
    if type(value) is not str or not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise InvalidOutput("expected positive decimal issue")
    return int(value)


class WidePoolCoverageK5(TargetAwarePortfolioBetAdapter):
    strategy_id = "research_cwmc_weighted_pool10_k5_r2"
    strategy_name = "大樂透 K5 條件加權候選池 10 號"
    strategy_version = "CWMC_POOL_V2"
    native_ticket_count = 5
    min_history = pool.MINIMUM_HISTORY
    pool_width = 10
    weighted = True
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)

    def __init__(self, target: int | None = None) -> None:
        self._target = target

    def get_bets_for_target(
        self, history: object, lottery_type: LotteryType, target_draw_id: str
    ) -> Tickets:
        return type(self)(_issue(target_draw_id)).get_bets(history, lottery_type)

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> Tickets:
        if self._target is None:
            raise RejectPrediction("K5 coverage requires a target issue")
        previous = 0
        previous_date = ""
        for row in history:
            number = _issue(row.draw)
            if not previous < number < self._target or row.date <= previous_date:
                raise InvalidOutput("history must be chronological and strictly prior")
            previous, previous_date = number, row.date
        return self.select(
            tuple(row.numbers for row in history[-self.min_history :]),
            self._target < era_scorer.BOUNDARY,
        )

    def select(self, history: Tickets, old: bool) -> Tickets:
        return wide_pool_portfolio(
            history,
            self.pool_width,
            weighted=self.weighted,
            old=old,
        )


class WeightedPool10K5(WidePoolCoverageK5):
    pass


class UniformPool10K5(WidePoolCoverageK5):
    strategy_id = "research_cwmc_uniform_pool10_k5_r2"
    strategy_name = "大樂透 K5 同池均勻候選池 10 號"
    weighted = False


class WeightedPool12K5(WidePoolCoverageK5):
    strategy_id = "research_cwmc_weighted_pool12_k5_r2"
    strategy_name = "大樂透 K5 條件加權候選池 12 號"
    pool_width = 12


class UniformPool12K5(WidePoolCoverageK5):
    strategy_id = "research_cwmc_uniform_pool12_k5_r2"
    strategy_name = "大樂透 K5 同池均勻候選池 12 號"
    pool_width = 12
    weighted = False


class WeightedPool14K5(WidePoolCoverageK5):
    strategy_id = "research_cwmc_weighted_pool14_k5_r2"
    strategy_name = "大樂透 K5 條件加權候選池 14 號"
    pool_width = 14


class UniformPool14K5(WidePoolCoverageK5):
    strategy_id = "research_cwmc_uniform_pool14_k5_r2"
    strategy_name = "大樂透 K5 同池均勻候選池 14 號"
    pool_width = 14
    weighted = False


class WeightedPool15K5(WidePoolCoverageK5):
    strategy_id = "research_cwmc_weighted_pool15_k5_r2"
    strategy_name = "大樂透 K5 條件加權候選池 15 號"
    pool_width = 15


class UniformPool15K5(WidePoolCoverageK5):
    strategy_id = "research_cwmc_uniform_pool15_k5_r2"
    strategy_name = "大樂透 K5 同池均勻候選池 15 號"
    pool_width = 15
    weighted = False


class FixedDisjointK5(WidePoolCoverageK5):
    strategy_id = "research_cwmc_fixed_disjoint_k5_r2"
    strategy_name = "大樂透 K5 固定不重疊對照"
    weighted = False

    def select(self, history: Tickets, old: bool) -> Tickets:
        del history, old
        return fixed_disjoint_portfolio()


__all__ = [
    "POOL_WIDTHS",
    "Counts",
    "FixedDisjointK5",
    "UniformPool10K5",
    "UniformPool12K5",
    "UniformPool14K5",
    "UniformPool15K5",
    "WeightedPool10K5",
    "WeightedPool12K5",
    "WeightedPool14K5",
    "WeightedPool15K5",
    "conditional_counts",
    "fair_counts",
    "greedy_indices",
]
