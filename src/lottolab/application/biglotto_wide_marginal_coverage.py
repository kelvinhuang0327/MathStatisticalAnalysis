"""Exact K5 marginal coverage over several ranked Big Lotto pool widths."""

from __future__ import annotations

from functools import cache, lru_cache
from itertools import combinations, pairwise
from math import comb
from typing import ClassVar

import numpy as np
import numpy.typing as npt

from lottolab.application.biglotto_best_layout import BEST_LAYOUT_TICKETS, Tickets
from lottolab.domain import era_scorer
from lottolab.domain.draws import LotteryType
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as pool,
)
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InvalidOutput,
    RejectPrediction,
    TargetAwarePortfolioBetAdapter,
)

type Counts = npt.NDArray[np.int64]
POOL_WIDTHS = (10, 12, 14, 15)


@cache
def _state_masks(width: int, old: bool) -> tuple[int, ...]:
    draw_size = 6 if old else 7
    return tuple(
        sum(1 << position for position in chosen)
        for size in range(min(width, draw_size) + 1)
        for chosen in combinations(range(width), size)
    )


@cache
def _state_indexes(width: int, old: bool) -> dict[int, int]:
    return {mask: index for index, mask in enumerate(_state_masks(width, old))}


@cache
def _ticket_indices(width: int) -> tuple[tuple[int, ...], ...]:
    return tuple(combinations(range(width), 6))


@cache
def _coverage(width: int, old: bool) -> npt.NDArray[np.bool_]:
    states = np.asarray(_state_masks(width, old), dtype=np.uint16)
    tickets = np.asarray(
        [sum(1 << position for position in ticket) for ticket in _ticket_indices(width)],
        dtype=np.uint16,
    )
    matrix = np.bitwise_count(np.bitwise_and(tickets[:, None], states[None, :])) >= 3
    matrix.flags.writeable = False
    return matrix


@cache
def fair_counts(width: int, old: bool) -> Counts:
    draw_size = 6 if old else 7
    outside = 49 - width
    counts = np.asarray(
        [
            comb(outside, draw_size - mask.bit_count())
            if 0 <= draw_size - mask.bit_count() <= outside
            else 0
            for mask in _state_masks(width, old)
        ],
        dtype=np.int64,
    )
    counts.flags.writeable = False
    return counts


def conditional_counts(history: Tickets, ranked: tuple[int, ...], old: bool) -> Counts:
    """Encode a 50:50 fair and conditional mass mixture with integer weights."""
    width = len(ranked)
    if len(history) != pool.MINIMUM_HISTORY or not 6 <= width <= 15:
        raise ValueError("expected 751 draws and a pool width in 6..15")
    bits = {number: 1 << index for index, number in enumerate(ranked)}
    state_indexes = _state_indexes(width, old)
    empirical = np.zeros(len(state_indexes), dtype=np.int64)
    anchor = frozenset(history[-1])
    for previous, successor in pairwise(history):
        transition_weight = len(anchor.intersection(previous))
        if transition_weight == 0:
            continue
        state = sum(bits.get(number, 0) for number in successor)
        if old:
            empirical[state_indexes[state]] += transition_weight
        else:
            pool_specials = tuple(
                bit for bit in bits.values() if not state & bit
            )
            empirical[state_indexes[state]] += transition_weight * (
                43 - len(pool_specials)
            )
            for bit in pool_specials:
                empirical[state_indexes[state | bit]] += transition_weight
    fair = fair_counts(width, old)
    conditional_total = int(empirical.sum())
    fair_total = comb(49, 6 if old else 7)
    if conditional_total == 0:
        return fair.copy()
    return fair * conditional_total + empirical * fair_total


def greedy_indices(mass: Counts, width: int, old: bool) -> tuple[int, ...]:
    if len(mass) != len(_state_masks(width, old)):
        raise ValueError("mass does not match the pool and draw size")
    remaining = mass.copy()
    coverage = _coverage(width, old)
    selected: list[int] = []
    for _ in range(5):
        gains = coverage @ remaining
        gains[selected] = -1
        best = int(gains.argmax())
        selected.append(best)
        remaining[coverage[best]] = 0
    return tuple(selected)


@lru_cache(maxsize=16)
def _ranked_numbers(history: Tickets, width: int) -> tuple[int, ...]:
    return pool.calculate_fused_number_ranking(history, len(history)).ORDERED_NUMBERS[:width]


@cache
def _uniform_indices(width: int, old: bool) -> tuple[int, ...]:
    return greedy_indices(fair_counts(width, old), width, old)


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
        ranked = _ranked_numbers(history, self.pool_width)
        indices = (
            greedy_indices(
                conditional_counts(history, ranked, old),
                self.pool_width,
                old,
            )
            if self.weighted
            else _uniform_indices(self.pool_width, old)
        )
        return _tickets(
            ranked,
            indices,
            self.pool_width,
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
        return BEST_LAYOUT_TICKETS[5]


def _tickets(
    ranked: tuple[int, ...], indices: tuple[int, ...], width: int
) -> Tickets:
    ticket_combinations = _ticket_indices(width)
    return tuple(
        tuple(sorted(ranked[position] for position in ticket_combinations[index]))
        for index in indices
    )


__all__ = [
    "POOL_WIDTHS",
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
