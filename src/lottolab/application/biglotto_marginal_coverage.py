"""Deterministic, target-aware K5 marginal coverage and matched controls.

Only the public issue number determines the prize regime. All candidate numbers
and conditional weights come from the same strictly prior 751 draws.
"""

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
from lottolab.research.biglotto_multi_ticket_constructors_r1 import (
    construct_b649_candidate_set_low_overlap_v1,
)
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InvalidOutput,
    RejectPrediction,
    TargetAwarePortfolioBetAdapter,
)

type Counts = npt.NDArray[np.int64]
_WIDTH = pool.TOP_NUMBER_COUNT
_STATES = 1 << _WIDTH
_TICKETS = tuple(combinations(range(_WIDTH), 6))


@cache
def _coverage() -> Counts:
    """A row covers outcomes with at least three matches in six (old) or seven."""
    masks = [sum(1 << i for i in ticket) for ticket in _TICKETS]
    result = np.array(
        [[(mask & state).bit_count() >= 3 for state in range(_STATES)] for mask in masks],
        dtype=np.int64,
    )
    result.flags.writeable = False
    return result


@cache
def fair_counts(old: bool) -> Counts:
    """Count draws projected to the ten ranked numbers, including all 39 outsiders.

    Under the new rule a win is >=3 hits on the unordered seven-set (each
    seven-set has seven equally likely choices of special). Old rules ignore it.
    """
    size = 6 if old else 7
    counts = np.array(
        [
            comb(49 - _WIDTH, size - m.bit_count()) if m.bit_count() <= size else 0
            for m in range(_STATES)
        ],
        dtype=np.int64,
    )
    counts.flags.writeable = False
    return counts


def conditional_counts(history: Tickets, ranked: tuple[int, ...], old: bool) -> Counts:
    """Integer mass proportional to a 50:50 fair/conditional mixture.

    Give each completed transition weight |previous ∩ anchor|, then split its
    successor's mass equally over all 43 legal specials. The empirical and fair
    totals differ, so cross-multiply before adding. Each total is bounded by
    750*6*43 or C(49,7), and all dot products fit comfortably in int64.
    """
    if len(history) != pool.MINIMUM_HISTORY or len(set(ranked)) != _WIDTH:
        raise ValueError("expected 751 draws and ten ranked numbers")
    bits = {number: 1 << index for index, number in enumerate(ranked)}
    anchor = frozenset(history[-1])
    empirical = np.zeros(_STATES, dtype=np.int64)
    for previous, successor in pairwise(history):
        weight = len(anchor.intersection(previous))
        if weight == 0:
            continue
        state = sum(bits.get(n, 0) for n in successor)
        if old:
            empirical[state] += weight
        else:
            # Each unused pool number adds one state. Outside specials leave
            # the projected set unchanged.
            empirical[state] += weight * (43 - _WIDTH + state.bit_count())
            for bit in bits.values():
                if not state & bit:
                    empirical[state | bit] += weight
    fair = fair_counts(old)
    total = int(empirical.sum())
    return fair if not total else fair * total + empirical * int(fair.sum())


def greedy_indices(mass: Counts) -> tuple[int, ...]:
    """Select exact uncovered probability in rank order, without replacement."""
    remaining = mass.copy()
    coverage = _coverage()
    selected: list[int] = []
    for _ in range(5):
        gains = coverage @ remaining
        gains[selected] = -1
        best = int(gains.argmax())
        selected.append(best)
        remaining[coverage[best] != 0] = 0
    return tuple(selected)


@lru_cache(maxsize=4)
def _top_numbers(history: Tickets) -> tuple[int, ...]:
    return pool.calculate_fused_number_ranking(history, len(history)).TOP_NUMBERS


@cache
def _uniform_indices(old: bool) -> tuple[int, ...]:
    return greedy_indices(fair_counts(old))


def _issue(value: str) -> int:
    if type(value) is not str or not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise InvalidOutput("expected positive decimal issue")
    return int(value)


class MarginalCoverageK5(TargetAwarePortfolioBetAdapter):
    strategy_id = "research_cwmc_weighted_k5"
    strategy_name = "大樂透 K5 條件加權邊際覆蓋"
    strategy_version = "CWMC_V1"
    native_ticket_count = 5
    min_history = pool.MINIMUM_HISTORY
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
        ranked = _top_numbers(history)
        return _tickets(ranked, greedy_indices(conditional_counts(history, ranked, old)))


def _tickets(ranked: tuple[int, ...], indices: tuple[int, ...]) -> Tickets:
    return tuple(tuple(sorted(ranked[i] for i in _TICKETS[index])) for index in indices)


class UniformCoverageK5(MarginalCoverageK5):
    strategy_id = "research_cwmc_uniform_k5"
    strategy_name = "大樂透 K5 同池均勻邊際覆蓋"

    def select(self, history: Tickets, old: bool) -> Tickets:
        return _tickets(_top_numbers(history), _uniform_indices(old))


class LowOverlapK5(MarginalCoverageK5):
    strategy_id = "research_cwmc_low_overlap_k5"
    strategy_name = "大樂透 K5 同池低重疊"

    def select(self, history: Tickets, old: bool) -> Tickets:
        candidates = _tickets(_top_numbers(history), tuple(range(len(_TICKETS))))
        return construct_b649_candidate_set_low_overlap_v1(candidates, self.native_ticket_count)


class FixedLayoutK5(MarginalCoverageK5):
    strategy_id = "research_cwmc_fixed_k5"
    strategy_name = "大樂透 K5 固定不重疊結構"

    def select(self, history: Tickets, old: bool) -> Tickets:
        return BEST_LAYOUT_TICKETS[5]
