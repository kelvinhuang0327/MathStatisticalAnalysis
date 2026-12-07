"""Versioned successors that complete short unified-portfolio candidate pools.

The frozen v0.1 adapters deliberately preserve the legacy donors' short-pool
closure. These successors retain the v0.1 candidate order whenever it already
contains 18 unique entries. Only a short pool is extended, using the existing
full deviation and Markov rankings, their original per-strategy weights, and
the original P1 kill-number filter for added candidates.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import math
from collections import Counter
from typing import cast

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.biglotto_wave3 import (
    _markov_order1,
    _markov_order2,
    _markov_order3,
    _numpy_argsort,
    _ticket,
    _unified_deviation_ticket,
    _unified_markov_ticket,
    _unified_statistical_ticket,
)
from lottolab.strategies.adapters.biglotto_wave4 import _kill_numbers
from lottolab.strategies.adapters.biglotto_wave9 import (
    _cooccurrence_matrix,
    _diversified_top18,
)
from lottolab.strategies.adapters.biglotto_wave14 import _ecp_top18

_MIN_NUM = 1
_MAX_NUM = 49
_PICK = 6
_POOL_SIZE = 18
_DEVIATION_WEIGHTS = {
    "frequency": 0.30,
    "zone": 0.25,
    "odd_even": 0.20,
    "high_low": 0.15,
    "gap": 0.10,
}


def _full_deviation_ranking(history: tuple[CausalDrawRow, ...]) -> list[int]:
    """Return all 49 numbers in the frozen deviation scorer's exact order."""

    total_numbers = _MAX_NUM - _MIN_NUM + 1
    expected_frequency = len(history) * _PICK / total_numbers
    all_numbers = [number for draw in history for number in draw.numbers]
    frequency = Counter(all_numbers)
    sum_squared_difference = sum(
        (frequency.get(number, 0) - expected_frequency) ** 2
        for number in range(_MIN_NUM, _MAX_NUM + 1)
    )
    standard_deviation = math.sqrt(sum_squared_difference / total_numbers)
    raw_scores = [0.0] * (_MAX_NUM + 1)
    for number in range(_MIN_NUM, _MAX_NUM + 1):
        z_score = (
            (frequency.get(number, 0) - expected_frequency) / standard_deviation
            if standard_deviation > 0
            else 0.0
        )
        if z_score < -1.5:
            raw_scores[number] += 0.8 + abs(z_score) * 0.1
        elif z_score > 2.0:
            raw_scores[number] += 0.2
        elif 0.5 < z_score < 1.5:
            raw_scores[number] += 0.6 + z_score * 0.1
        else:
            raw_scores[number] += 0.4
    maximum = max(raw_scores)
    scores = [
        value / (maximum + 1e-10) * _DEVIATION_WEIGHTS["frequency"]
        for value in raw_scores
    ]

    zone_size = total_numbers // 5
    zones: dict[int, list[int]] = {}
    for zone_id in range(1, 6):
        start = _MIN_NUM + (zone_id - 1) * zone_size
        end = _MAX_NUM if zone_id == 5 else _MIN_NUM + zone_id * zone_size - 1
        zones[zone_id] = list(range(start, end + 1))
    zone_counts = dict.fromkeys(zones, 0)
    for number in all_numbers:
        for zone_id, zone_numbers in zones.items():
            if number in zone_numbers:
                zone_counts[zone_id] += 1
    for zone_id, zone_numbers in zones.items():
        expected = len(history) * _PICK * len(zone_numbers) / total_numbers
        zone_score = max(0.0, expected - zone_counts[zone_id])
        for number in zone_numbers:
            scores[number] += zone_score * _DEVIATION_WEIGHTS["zone"] / len(zone_numbers)

    odd_count = sum(number % 2 == 1 for number in all_numbers)
    expected_odd = len(all_numbers) / 2
    odd_deviation = expected_odd - odd_count
    for number in range(_MIN_NUM, _MAX_NUM + 1):
        if number % 2 == 1 and odd_deviation > 0:
            scores[number] += _DEVIATION_WEIGHTS["odd_even"] * odd_deviation / expected_odd
        elif number % 2 == 0 and odd_deviation < 0:
            scores[number] += (
                _DEVIATION_WEIGHTS["odd_even"] * abs(odd_deviation) / expected_odd
            )

    midpoint = (_MIN_NUM + _MAX_NUM) // 2
    small_count = sum(number <= midpoint for number in all_numbers)
    expected_small = len(all_numbers) / 2
    small_deviation = expected_small - small_count
    for number in range(_MIN_NUM, _MAX_NUM + 1):
        if number <= midpoint and small_deviation > 0:
            scores[number] += (
                _DEVIATION_WEIGHTS["high_low"] * small_deviation / expected_small
            )
        elif number > midpoint and small_deviation < 0:
            scores[number] += (
                _DEVIATION_WEIGHTS["high_low"] * abs(small_deviation) / expected_small
            )

    gaps: dict[int, int] = {}
    for number in range(_MIN_NUM, _MAX_NUM + 1):
        for index, draw in enumerate(history):
            if number in draw.numbers:
                gaps[number] = index
                break
        if number not in gaps:
            gaps[number] = len(history)
    maximum_gap = max(gaps.values()) if gaps else 1
    for number in range(_MIN_NUM, _MAX_NUM + 1):
        gap_score = gaps.get(number, 0) / maximum_gap if maximum_gap > 0 else 0.0
        scores[number] += gap_score * _DEVIATION_WEIGHTS["gap"]

    return sorted(
        range(_MIN_NUM, _MAX_NUM + 1),
        key=lambda number: scores[number],
        reverse=True,
    )


def _full_markov_ranking(history: tuple[CausalDrawRow, ...]) -> list[int]:
    """Return the frozen adaptive Markov scorer's full 49-number order."""

    draws = tuple(draw.numbers for draw in history)
    if len(draws) < 50:
        probabilities = _markov_order1(draws)
    elif len(draws) < 150:
        probabilities = _markov_order2(draws)
    else:
        probabilities = _markov_order3(draws)
    for number in draws[-1]:
        probabilities[number] *= 0.3
    probabilities[0] = -1.0
    ranked = list(reversed(_numpy_argsort(probabilities)))
    return [number for number in ranked if _MIN_NUM <= number <= _MAX_NUM]


def _complete_candidate_pool(
    history: tuple[CausalDrawRow, ...],
    original_pool: list[int],
    *,
    required_size: int,
    deviation_weight: float,
    markov_weight: float,
) -> list[int]:
    """Extend only a short legacy pool by weighted ranks from its two full scorers.

    ``original_pool`` and its order are kept intact. Added numbers are ranked
    by weighted Borda position in the same deviation/Markov engines already
    used by all three source strategies. Added candidates also honor P1 kill
    numbers; no numeric or random padding is introduced.
    """

    if not 1 <= required_size <= _POOL_SIZE:
        raise ValueError("required candidate pool size must be between 1 and 18")
    if len(original_pool) >= required_size:
        return original_pool[:_POOL_SIZE]

    existing = set(original_pool)
    killed = set(_kill_numbers(history, count=10))
    deviation = _full_deviation_ranking(history)
    markov = _full_markov_ranking(history)
    deviation_rank = {number: rank for rank, number in enumerate(deviation)}
    markov_rank = {number: rank for rank, number in enumerate(markov)}
    remaining = [
        number
        for number in range(_MIN_NUM, _MAX_NUM + 1)
        if number not in existing and number not in killed
    ]
    remaining.sort(
        key=lambda number: (
            deviation_weight * deviation_rank[number] + markov_weight * markov_rank[number],
            deviation_rank[number],
            markov_rank[number],
            number,
        )
    )
    return original_pool + remaining[: required_size - len(original_pool)]


def _cluster_cover_bets(
    history: tuple[CausalDrawRow, ...], pool: list[int]
) -> tuple[tuple[int, ...], ...]:
    matrix = _cooccurrence_matrix(history)
    anchors = pool[:3]
    remaining = pool[3:]
    bets: list[list[int]] = [[anchor] for anchor in anchors]
    available = set(remaining)
    for _pass in range(5):
        for bet_index in range(3):
            if not available:
                break
            best_candidate: int | None = None
            max_score = -1
            for candidate in available:
                score = sum(matrix[candidate][member] for member in bets[bet_index])
                if score > max_score:
                    max_score = score
                    best_candidate = candidate
            if best_candidate is not None:
                bets[bet_index].append(best_candidate)
                available.remove(best_candidate)
    return tuple(_ticket(sorted(bet)) for bet in bets)


class BigLottoClusterCoverSuccessorAdapter(PortfolioBetAdapter):
    """Cluster Cover successor with full-rank completion for short pools."""

    strategy_id = "biglotto__test_cluster_cover__5b43959e7c55__rank_successor"
    strategy_name = "大樂透 Cluster-Cover 共現分群三注（候選排名續補）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = 1
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 3

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        pool = _complete_candidate_pool(
            history,
            _diversified_top18(history),
            required_size=_POOL_SIZE,
            deviation_weight=2.0,
            markov_weight=1.5,
        )
        return _cluster_cover_bets(history, pool)


class BigLottoThreeBetOptimizerSuccessorAdapter(PortfolioBetAdapter):
    """Three Bet Optimizer successor with full-rank pool completion."""

    strategy_id = "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor"
    strategy_name = "大樂透三注智能組合預測器（候選排名續補）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = 1
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 3

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        kill_numbers = _kill_numbers(history, count=10)
        candidates: Counter[int] = Counter()
        for ticket, weight in (
            (_unified_deviation_ticket(history), 2.0),
            (_unified_markov_ticket(history), 1.5),
            (_unified_statistical_ticket(history), 1.0),
        ):
            for number in ticket:
                candidates[number] += cast(int, weight)
        for number in kill_numbers:
            candidates[number] = -9999
        original_pool = [number for number, _score in candidates.most_common(_POOL_SIZE)]
        pool = _complete_candidate_pool(
            history,
            original_pool,
            required_size=14,
            deviation_weight=2.0,
            markov_weight=1.5,
        )
        return tuple(
            _ticket(pool[start:end]) for start, end in ((0, 6), (4, 10), (8, 14))
        )


class BigLottoTestEcpSuccessorAdapter(PortfolioBetAdapter):
    """ECP successor with full-rank pool completion."""

    strategy_id = "biglotto__test_ecp__c9d5ac6decdd__rank_successor"
    strategy_name = "大樂透 ECP 菁英共識池預測器（候選排名續補）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = 1
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 3

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        pool = _complete_candidate_pool(
            history,
            _ecp_top18(history),
            required_size=14,
            deviation_weight=5.0,
            markov_weight=5.0,
        )
        return tuple(_ticket(pool[start:end]) for start, end in ((0, 6), (4, 10), (8, 14)))


__all__ = [
    "BigLottoClusterCoverSuccessorAdapter",
    "BigLottoTestEcpSuccessorAdapter",
    "BigLottoThreeBetOptimizerSuccessorAdapter",
]
