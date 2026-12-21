"""Exact one-ticket exchange for conditional Big Lotto K5 coverage."""

from __future__ import annotations

from functools import cache
from itertools import combinations
from math import comb

import numpy as np

from lottolab.application.biglotto_best_layout import Tickets
from lottolab.application.biglotto_wide_marginal_coverage import (
    Counts,
    WidePoolCoverageK5,
    conditional_counts,
    fair_counts,
    greedy_indices,
)
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as pool,
)
from lottolab.strategies.adapters.base import RejectPrediction

_INCLUSION_COEFFICIENTS: tuple[int, ...] = (1, -3, 6, -10)
_MAX_EXACT_MULTIPLIER = sum(abs(value) for value in _INCLUSION_COEFFICIENTS)


@cache
def _state_masks(width: int, old: bool) -> tuple[int, ...]:
    draw_size = 6 if old else 7
    return tuple(
        sum(1 << position for position in chosen)
        for size in range(min(width, draw_size) + 1)
        for chosen in combinations(range(width), size)
    )


@cache
def _ticket_indices(width: int) -> tuple[tuple[int, ...], ...]:
    return tuple(combinations(range(width), 6))


@cache
def _coverage(width: int, old: bool) -> np.ndarray:
    states = np.asarray(_state_masks(width, old), dtype=np.uint16)
    ticket_masks = np.asarray(
        [sum(1 << position for position in ticket) for ticket in _ticket_indices(width)],
        dtype=np.uint16,
    )
    result = np.bitwise_count(np.bitwise_and(ticket_masks[:, None], states[None, :])) >= 3
    result.flags.writeable = False
    return result


def _ranked_numbers(history: Tickets, width: int) -> tuple[int, ...]:
    return pool.calculate_fused_number_ranking(history, len(history)).ORDERED_NUMBERS[:width]


@cache
def _uniform_indices(width: int, old: bool) -> tuple[int, ...]:
    return greedy_indices(fair_counts(width, old), width, old)


def _tickets(ranked: tuple[int, ...], indices: tuple[int, ...], width: int) -> Tickets:
    return tuple(
        tuple(sorted(ranked[position] for position in _ticket_indices(width)[index]))
        for index in indices
    )


@cache
def _ticket_subset_masks(width: int) -> np.ndarray:
    masks: list[tuple[int, ...]] = []
    for ticket in _ticket_indices(width):
        subsets = tuple(
            sum(1 << position for position in subset)
            for size in (3, 4, 5, 6)
            for subset in combinations(ticket, size)
        )
        masks.append(subsets)
    result = np.asarray(masks, dtype=np.uint16)
    result.flags.writeable = False
    return result


@cache
def _subset_coefficients() -> np.ndarray:
    values = np.asarray(
        [
            (-1) ** (size - 3) * comb(size - 1, 2)
            for size in (3, 4, 5, 6)
            for _ in combinations(range(6), size)
        ],
        dtype=np.int64,
    )
    values.flags.writeable = False
    return values


def exact_ticket_gain_scores(uncovered: Counts, width: int, old: bool) -> np.ndarray:
    """Score every six-number ticket against exact uncovered outcome mass."""
    total = sum(int(value) for value in uncovered)
    if total > np.iinfo(np.int64).max // _MAX_EXACT_MULTIPLIER:
        raise OverflowError("exact exchange score exceeds the int64 safety bound")
    zeta = np.zeros(1 << width, dtype=np.int64)
    for state, value in zip(_state_masks(width, old), uncovered, strict=True):
        zeta[state] = value
    for bit_index in range(width):
        bit = 1 << bit_index
        lower = np.arange(1 << width, dtype=np.uint16)
        lower = lower[(lower & bit) == 0]
        zeta[lower] += zeta[lower | bit]
    subset_values = zeta[_ticket_subset_masks(width)]
    return subset_values @ _subset_coefficients()


def one_ticket_exchange_indices(
    mass: Counts,
    width: int,
    old: bool,
    selected: tuple[int, ...],
) -> tuple[int, ...]:
    """Apply the globally best strict one-ticket replacement, if any."""
    if len(selected) != 5 or len(set(selected)) != 5:
        raise ValueError("expected five distinct selected ticket indexes")
    ticket_rows = _ticket_indices(width)
    if any(index < 0 or index >= len(ticket_rows) for index in selected):
        raise ValueError("selected ticket index is out of range")
    state_rows = _state_masks(width, old)
    if len(mass) != len(state_rows):
        raise ValueError("mass does not match the pool and draw size")
    coverage = _coverage(width, old)
    ticket_masks = tuple(
        sum(1 << position for position in ticket) for ticket in ticket_rows
    )
    best_objective = -1
    best_slot = -1
    best_candidate = -1
    best_result = selected
    for slot in range(5):
        kept = selected[:slot] + selected[slot + 1 :]
        covered = np.any(coverage[np.asarray(kept, dtype=np.intp)], axis=0)
        uncovered = np.where(covered, 0, mass)
        base_value = sum(int(value) for value in mass[covered])
        gains = exact_ticket_gain_scores(uncovered, width, old)
        kept_masks = {ticket_masks[index] for index in kept}
        for candidate, candidate_mask in enumerate(ticket_masks):
            if candidate_mask in kept_masks:
                continue
            objective = base_value + int(gains[candidate])
            if objective > best_objective:
                best_objective = objective
                best_slot = slot
                best_candidate = candidate
                best_result = (*selected[:slot], candidate, *selected[slot + 1 :])
    current_covered = np.any(coverage[np.asarray(selected, dtype=np.intp)], axis=0)
    current_objective = sum(int(value) for value in mass[current_covered])
    if best_objective <= current_objective:
        return selected
    if best_slot < 0 or best_candidate < 0:
        raise RuntimeError("strictly improving replacement has no candidate")
    return best_result


class ExchangePoolK5(WidePoolCoverageK5):
    strategy_version = "CWMC_POOL_V2+SINGLE_EXCHANGE_V1"
    pool_width = 14
    weighted = True

    def select(self, history: Tickets, old: bool) -> Tickets:
        if len(history) != self.min_history:
            raise RejectPrediction("K5 exchange requires exactly 751 draws")
        ranked = _ranked_numbers(history, self.pool_width)
        mass = (
            conditional_counts(history, ranked, old)
            if self.weighted
            else fair_counts(self.pool_width, old)
        )
        initial = (
            greedy_indices(mass, self.pool_width, old)
            if self.weighted
            else _uniform_indices(self.pool_width, old)
        )
        exchanged = one_ticket_exchange_indices(
            mass, self.pool_width, old, initial
        )
        return _tickets(ranked, exchanged, self.pool_width)

class ExchangeWeightedPool14K5(ExchangePoolK5):
    strategy_id = "research_cwmc_weighted_pool14_exchange_k5_r3"
    strategy_name = "大樂透 K5 條件加權候選池 14 號精確換票"
    pool_width = 14
    weighted = True


class ExchangeUniformPool14K5(ExchangePoolK5):
    strategy_id = "research_cwmc_uniform_pool14_exchange_k5_r3"
    strategy_name = "大樂透 K5 同池均勻候選池 14 號精確換票"
    pool_width = 14
    weighted = False


class ExchangeWeightedPool15K5(ExchangePoolK5):
    strategy_id = "research_cwmc_weighted_pool15_exchange_k5_r3"
    strategy_name = "大樂透 K5 條件加權候選池 15 號精確換票"
    pool_width = 15
    weighted = True


class ExchangeUniformPool15K5(ExchangePoolK5):
    strategy_id = "research_cwmc_uniform_pool15_exchange_k5_r3"
    strategy_name = "大樂透 K5 同池均勻候選池 15 號精確換票"
    pool_width = 15
    weighted = False


__all__ = [
    "ExchangePoolK5",
    "ExchangeUniformPool14K5",
    "ExchangeUniformPool15K5",
    "ExchangeWeightedPool14K5",
    "ExchangeWeightedPool15K5",
    "exact_ticket_gain_scores",
    "one_ticket_exchange_indices",
]
