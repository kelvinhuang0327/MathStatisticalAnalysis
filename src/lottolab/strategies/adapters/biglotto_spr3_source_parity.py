"""SPR3 source-parity repaired Big Lotto adapters.

Adds four isolated ``__source_parity_v1`` sibling adapters without modifying
any existing adapter module, so frozen identities, fingerprints, and historical
replays remain byte-for-byte unchanged:

1. ``legacy_biglotto__anti_consensus_strategy__a454ddd26cef__source_parity_v1``
   Fixes the self-symmetry bug (``50 - n != n``) so ball 25 is not penalized.
2. ``legacy_biglotto__backtest_apriori__2abb53765703__source_parity_v1``
   Uses one deterministic causal RNG stream sequentially across fallback bets
   within a draw instead of reseeding per fallback bet index.
3. ``legacy_biglotto__frontend_unified_ensemble_combined__8f1183a9d8a7__source_parity_v1``
   Matches ``de225cf6^`` synchronous ``StatisticsService.calculateMissingValues(data)``,
   which returns all zeros when passed an array as ``lotteryTypeId``.
4. ``legacy_biglotto__frontend_auto_optimize_strategy__a121d28125c6__source_parity_v1``
   Matches ``AutoOptimizeStrategy.js`` under ``de225cf6^`` (``SPA1_SYNC=1``)
   with one deterministic causal per-draw seed.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import cmp_to_key
from typing import Any, Final, Literal, Protocol

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters import biglotto_frontend_collaborative as collaborative
from lottolab.strategies.adapters import biglotto_frontend_ml as ml
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InvalidOutput,
    PortfolioBetAdapter,
    RejectPrediction,
)
from lottolab.strategies.adapters.biglotto_anti_consensus import (
    _has_common_patterns,
    _is_arithmetic_sequence,
    _LegacyNumpyRandomState,
)
from lottolab.strategies.adapters.biglotto_anti_consensus import (
    _ticket as _anti_consensus_ticket,
)
from lottolab.strategies.adapters.biglotto_batch16 import (
    _APRIORI_MIN_CONFIDENCE,
    _APRIORI_MIN_SUPPORT,
    _APRIORI_NATIVE_TICKET_COUNT,
    _APRIORI_WINDOW,
    _apriori_generate_rules,
    _apriori_mine_frequent_itemsets,
    _AprioriRule,
)
from lottolab.strategies.adapters.biglotto_frontend_auto_optimize import (
    _CANDIDATE_ORDER,
    _COLLABORATIVE_EXPERTS,
    _GENETIC_GENERATIONS,
    _GENETIC_POPULATION,
    _K_FOLD_COUNT,
    _MAX_DATA_SIZE,
    _MIN_FOLD_SIZE,
    _MIN_HISTORY,
    _CandidateScore,
    _compare_scores,
)
from lottolab.strategies.adapters.biglotto_frontend_bayesian import (
    BigLottoFrontendBayesianAdapter,
)
from lottolab.strategies.adapters.biglotto_frontend_deviation import (
    BigLottoFrontendDeviationAdapter,
)
from lottolab.strategies.adapters.biglotto_frontend_frequency import (
    BigLottoFrontendFrequencyAdapter,
)
from lottolab.strategies.adapters.biglotto_frontend_markov import (
    BigLottoFrontendMarkovAdapter,
)
from lottolab.strategies.adapters.biglotto_frontend_monte_carlo import (
    BigLottoFrontendMonteCarloAdapter,
)
from lottolab.strategies.adapters.biglotto_frontend_statistical_analysis import (
    BigLottoFrontendStatisticalAnalysisAdapter,
)
from lottolab.strategies.adapters.biglotto_frontend_sum_range import (
    BigLottoFrontendSumRangeAdapter,
)
from lottolab.strategies.adapters.biglotto_frontend_trend import (
    BigLottoFrontendTrendAdapter,
)
from lottolab.strategies.adapters.biglotto_frontend_unified_ensemble import (
    _BOOSTING_LEARNING_RATE,
    _BOOSTING_ROUNDS,
    _NUMBER_RANGE,
    _TREND_LAMBDA,
    _deviation_probabilities,
    _frequency_map,
    _frequency_probabilities,
    _markov_probabilities,
    _monte_carlo_probabilities,
    _normalize,
    _tail_bonus,
    _top_ticket,
    _trend_probabilities,
)

_MIN_NUMBER: Final = 1
_MAX_NUMBER: Final = 49
_PICK_COUNT: Final = 6
_MAX_RANDOM_STATE_SEED: Final = 2**32 - 1
_DEFAULT_ANTI_CONSENSUS_SEED: Final = 0

ANTI_CONSENSUS_SOURCE_PARITY_ID: Final = (
    "legacy_biglotto__anti_consensus_strategy__a454ddd26cef__source_parity_v1"
)
BACKTEST_APRIORI_SOURCE_PARITY_ID: Final = (
    "legacy_biglotto__backtest_apriori__2abb53765703__source_parity_v1"
)
UNIFIED_ENSEMBLE_COMBINED_SOURCE_PARITY_ID: Final = (
    "legacy_biglotto__frontend_unified_ensemble_combined__8f1183a9d8a7__source_parity_v1"
)
AUTO_OPTIMIZE_SOURCE_PARITY_ID: Final = (
    "legacy_biglotto__frontend_auto_optimize_strategy__a121d28125c6__source_parity_v1"
)

_ZERO_MISSING: Final[dict[int, int]] = {number: 0 for number in _NUMBER_RANGE}


class _RandomSource(Protocol):
    def random(self) -> float: ...


# ═════════════════════════════════════════════════════════════════════════
# 1. Anti-Consensus (fixes missing mirror != number guard for ball 25)
# ═════════════════════════════════════════════════════════════════════════


def _anti_consensus_score_source_parity(numbers: list[int]) -> float:
    """Donor ``calculate_consensus_score`` with ``mirror != n`` retained."""

    birthday_count = sum(number <= 31 for number in numbers)
    score = birthday_count / len(numbers) * 50
    score += sum(number in {6, 8, 9, 18, 28, 38} for number in numbers) * 10
    score -= sum(number in {4, 13, 14} for number in numbers) * 5
    sorted_numbers = sorted(numbers)
    score += (
        sum(
            sorted_numbers[index + 1] - sorted_numbers[index] == 1
            for index in range(len(sorted_numbers) - 1)
        )
        * 15
    )
    symmetry_count = sum(
        (50 - number in numbers and 50 - number != number) for number in numbers
    )
    score += symmetry_count / 2 * 10
    if _is_arithmetic_sequence(sorted_numbers):
        score += 30
    tails = [number % 10 for number in numbers]
    score += (len(tails) - len(set(tails))) * 8
    odd_count = sum(number % 2 == 1 for number in numbers)
    if odd_count == 0 or odd_count == len(numbers):
        score += 20
    if sum(numbers) % 10 == 0:
        score += 15
    return score


def _anti_consensus_tickets_source_parity(
    rng: _LegacyNumpyRandomState,
) -> tuple[tuple[int, ...], ...]:
    """Execute donor RNG calls in exact order using the repaired score."""

    results: list[tuple[float, tuple[int, ...]]] = []
    large_numbers = list(range(32, _MAX_NUMBER + 1))
    for _ in range(3):
        selected = rng.choice_without_replacement(large_numbers, _PICK_COUNT)
        results.append(
            (_anti_consensus_score_source_parity(selected), _anti_consensus_ticket(selected))
        )

    unlucky_heavy = list({4, 13, 14})
    remaining = [
        number for number in range(_MIN_NUMBER, _MAX_NUMBER + 1) if number not in unlucky_heavy
    ]
    for _ in range(3):
        selected = rng.choice_without_replacement(unlucky_heavy, 2)
        needed = _PICK_COUNT - len(selected)
        candidates = [number for number in remaining if number >= 32]
        if len(candidates) < needed:
            candidates = remaining
        selected.extend(rng.choice_without_replacement(candidates, needed))
        results.append(
            (_anti_consensus_score_source_parity(selected), _anti_consensus_ticket(selected))
        )

    for _ in range(3):
        best_score = float("inf")
        best_numbers: list[int] | None = None
        for _attempt in range(1000):
            selected = rng.choice_without_replacement(list(range(1, 32)), 2)
            selected.extend(
                rng.choice_without_replacement(
                    list(range(32, _MAX_NUMBER + 1)),
                    4,
                )
            )
            consensus = _anti_consensus_score_source_parity(selected)
            if _has_common_patterns(selected):
                continue
            if consensus < best_score:
                best_score = consensus
                best_numbers = selected
        if best_numbers is not None:
            results.append((best_score, _anti_consensus_ticket(best_numbers)))

    results.sort(key=lambda item: item[0])
    return tuple(ticket for _score, ticket in results[:_PICK_COUNT])


class BigLottoAntiConsensusSourceParityAdapter(PortfolioBetAdapter):
    """Source-parity Anti-Consensus 6-ticket portfolio (fixes ``mirror != n``)."""

    strategy_id = ANTI_CONSENSUS_SOURCE_PARITY_ID
    strategy_name = "大樂透 Anti-Consensus 6注（來源對齊修正版）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = 1
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 6

    def __init__(self, *, rng_seed: int = _DEFAULT_ANTI_CONSENSUS_SEED) -> None:
        if type(rng_seed) is not int or not 0 <= rng_seed <= _MAX_RANDOM_STATE_SEED:
            raise InvalidOutput(
                f"{self.strategy_id}: rng_seed must be an integer in [0..{_MAX_RANDOM_STATE_SEED}]"
            )
        self._rng_seed = rng_seed

    def with_seed(self, seed: int) -> BigLottoAntiConsensusSourceParityAdapter:
        """Return a call-local adapter configured with one explicit seed."""

        return BigLottoAntiConsensusSourceParityAdapter(rng_seed=seed)

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        del history, lottery_type
        rng = _LegacyNumpyRandomState(self._rng_seed)
        return _anti_consensus_tickets_source_parity(rng)


# ═════════════════════════════════════════════════════════════════════════
# 2. Backtest Apriori (one sequential RNG stream per draw for fallbacks)
# ═════════════════════════════════════════════════════════════════════════


def apriori_source_parity_draw_seed(
    strategy_id: str,
    recent_history: Sequence[CausalDrawRow],
) -> int:
    """Derive one deterministic causal seed per draw for Apriori fallback."""

    payload: dict[str, Any] = {
        "contract": "spr3-backtest-apriori-source-parity-v1",
        "strategy_id": strategy_id,
        "lottery_type": LotteryType.BIG_LOTTO.value,
        "causal_history": [
            {"draw": row.draw, "date": row.date, "numbers": list(row.numbers)}
            for row in recent_history
        ],
    }
    preimage = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(preimage.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _apriori_source_parity_bets(
    history: tuple[CausalDrawRow, ...],
    *,
    num_bets: int,
    window: int,
    strategy_id: str,
) -> list[list[int]]:
    """Run ``BacktestApriori.predict_for_backtest`` with one draw-local RNG."""

    recent_history = history[-window:]
    frequent = _apriori_mine_frequent_itemsets(recent_history, min_support=_APRIORI_MIN_SUPPORT)
    rules = _apriori_generate_rules(frequent, min_confidence=_APRIORI_MIN_CONFIDENCE)
    draw_seed = apriori_source_parity_draw_seed(strategy_id, recent_history)
    rng = random.Random()
    rng.seed(draw_seed, version=2)

    bets: list[list[int]] = []
    used_antecedents: set[tuple[int, ...]] = set()

    for bet_index in range(num_bets):
        target_rule: _AprioriRule | None = None
        for rule in rules:
            if rule.antecedent not in used_antecedents:
                target_rule = rule
                used_antecedents.add(rule.antecedent)
                break

        if target_rule is None:
            bets.append(sorted(rng.sample(range(1, _MAX_NUMBER + 1), 6)))
            continue

        current_numbers = sorted(set(target_rule.antecedent) | {target_rule.consequent})

        while len(current_numbers) < 6:
            last_number = current_numbers[-1]
            candidates = [
                rule
                for rule in rules
                if rule.consequent not in current_numbers
                and (
                    rule.antecedent == (last_number,)
                    or (len(rule.antecedent) == 1 and rule.antecedent[0] in current_numbers)
                )
            ]
            if candidates:
                candidates.sort(key=lambda rule: rule.confidence, reverse=True)
                best_next = candidates[0].consequent
            else:
                remaining = [n for n in range(1, _MAX_NUMBER + 1) if n not in current_numbers]
                if not remaining:
                    break
                best_next = remaining[bet_index % len(remaining)]
            current_numbers.append(best_next)
            current_numbers = sorted(set(current_numbers))

        bets.append(sorted(current_numbers[:6]))

    return bets


class BigLottoBacktestAprioriSourceParityAdapter(PortfolioBetAdapter):
    """Source-parity Apriori 13-ticket portfolio (sequential fallback RNG)."""

    strategy_id = BACKTEST_APRIORI_SOURCE_PARITY_ID
    strategy_name = "大樂透 Apriori 關聯規則回測預測器（來源對齊修正版）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = _APRIORI_WINDOW
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = _APRIORI_NATIVE_TICKET_COUNT

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        del lottery_type
        bets = _apriori_source_parity_bets(
            history,
            num_bets=_APRIORI_NATIVE_TICKET_COUNT,
            window=_APRIORI_WINDOW,
            strategy_id=self.strategy_id,
        )
        return tuple(tuple(bet) for bet in bets)


# ═════════════════════════════════════════════════════════════════════════
# 3. Frontend Unified Ensemble Combined (de225cf6^ zero-missing behavior)
# ═════════════════════════════════════════════════════════════════════════


def _combined_probabilities_zero_missing(
    newest_first: tuple[CausalDrawRow, ...],
) -> dict[int, float]:
    """Donor ``predictCombined`` under ``de225cf6^`` (``missing[i] = 0``)."""

    history_length = len(newest_first)
    frequency = {number: 0 for number in _NUMBER_RANGE}
    weighted = {number: 0.0 for number in _NUMBER_RANGE}
    for age, row in enumerate(newest_first):
        exp_weight = math.exp(-_TREND_LAMBDA * age)
        for number in row.numbers:
            frequency[number] += 1
            weighted[number] += exp_weight

    is_small_sample = history_length < 50
    is_large_sample = history_length > 300
    weights = {
        "frequency": 0.40 if is_large_sample else 0.25 if is_small_sample else 0.35,
        "trend": 0.40 if is_small_sample else 0.25 if is_large_sample else 0.30,
        "missing": 0.20,
        "tail": 0.15,
    }

    total_weighted = sum(weighted.values()) or 1
    probabilities: dict[int, float] = {}
    for number in _NUMBER_RANGE:
        freq_score = (frequency[number] / history_length) * weights["frequency"]
        trend_score = (weighted[number] / total_weighted) * weights["trend"]
        # In de225cf6^ StatisticsService.calculateMissingValues(data) filters
        # d.lotteryType === data, returning [] so every missing[i] is 0.
        probabilities[number] = freq_score + trend_score
    return _normalize(probabilities, zero_guard=False)


def _boosting_probabilities_zero_missing(
    newest_first: tuple[CausalDrawRow, ...],
) -> dict[int, float]:
    """Donor ``predictBoosting`` under ``de225cf6^`` (``missing[i] = 0``)."""

    frequency = _frequency_probabilities(newest_first)
    trend = _trend_probabilities(newest_first)
    markov = _markov_probabilities(newest_first)
    probabilities = {number: 1 / _MAX_NUMBER for number in _NUMBER_RANGE}
    for _round in range(_BOOSTING_ROUNDS):
        for number in _NUMBER_RANGE:
            average = trend[number] * 0.3 + markov[number] * 0.3 + frequency[number] * 0.2
            probabilities[number] += _BOOSTING_LEARNING_RATE * (average - probabilities[number])
    return _normalize(probabilities, zero_guard=False)


def _feature_weighted_probabilities_zero_missing(
    newest_first: tuple[CausalDrawRow, ...],
) -> dict[int, float]:
    """Donor ``predictFeatureWeighted`` under ``de225cf6^`` (``missing[i] = 0``)."""

    history_length = len(newest_first)
    frequency = _frequency_map(newest_first)
    tail_bonus = _tail_bonus(newest_first)

    zone_counts = {zone: 0 for zone in range(5)}
    for row in newest_first:
        for number in row.numbers:
            zone_counts[math.floor((number - 1) / 10)] += 1
    average_per_zone = (history_length * _PICK_COUNT) / 5

    odd_count = sum(1 for row in newest_first for number in row.numbers if number % 2 != 0)
    total_nums = history_length * _PICK_COUNT
    odd_ratio = odd_count / total_nums

    recent_window = min(20, history_length)
    recent_frequency = {number: 0 for number in _NUMBER_RANGE}
    for index in range(recent_window):
        for number in newest_first[index].numbers:
            recent_frequency[number] += 1

    probabilities: dict[int, float] = {}
    for number in _NUMBER_RANGE:
        freq_score = (frequency[number] / history_length) * 0.25
        tail_score = (tail_bonus.get(number) or 0) * 0.15
        zone_index = math.floor((number - 1) / 10)
        zone_count = zone_counts.get(zone_index) or 0
        zone_score = (average_per_zone / (zone_count + 1)) * 0.15 / average_per_zone
        odd_even_score = 0.0
        if (number % 2 == 1 and odd_ratio < 0.5) or (number % 2 == 0 and odd_ratio > 0.5):
            odd_even_score = 0.1
        trend_score = (recent_frequency[number] / recent_window) * 0.15
        probabilities[number] = (
            freq_score + tail_score + zone_score + odd_even_score + trend_score
        )
    return _normalize(probabilities, zero_guard=False)


def _weighted_probabilities_sync1(
    newest_first: tuple[CausalDrawRow, ...],
    rng: _RandomSource,
) -> dict[int, float]:
    """Donor ``predictWeighted`` (does not call ``calculateMissingValues``)."""

    leaf_vectors = (
        (_frequency_probabilities(newest_first), 1.2),
        (_trend_probabilities(newest_first), 1.2),
        (_markov_probabilities(newest_first), 1.3),
        (_monte_carlo_probabilities(newest_first, rng), 1.2),
        (_deviation_probabilities(newest_first), 1.3),
    )
    totals = {number: 0.0 for number in _NUMBER_RANGE}
    for probabilities, weight in leaf_vectors:
        for number in _NUMBER_RANGE:
            leaf_probability = probabilities[number]
            if leaf_probability:
                totals[number] += leaf_probability * weight
    return _normalize(totals, zero_guard=True)


class BigLottoFrontendUnifiedEnsembleCombinedSourceParityAdapter(PortfolioBetAdapter):
    """Source-parity single-ticket ``UnifiedEnsembleStrategy`` combined mode."""

    strategy_id = UNIFIED_ENSEMBLE_COMBINED_SOURCE_PARITY_ID
    strategy_name = "大樂透 Frontend Unified Ensemble Combined（來源對齊修正版）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = 1
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 1

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        del lottery_type
        newest_first = tuple(reversed(history))
        return (_top_ticket(_combined_probabilities_zero_missing(newest_first)),)


# ═════════════════════════════════════════════════════════════════════════
# 4. Frontend Auto Optimize (de225cf6^ SPA1_SYNC=1 + deterministic seed)
# ═════════════════════════════════════════════════════════════════════════


def auto_optimize_source_parity_draw_seed(
    strategy_id: str,
    bounded_history: Sequence[CausalDrawRow],
) -> int:
    """Derive one deterministic causal seed per draw from ``history[-500:]``."""

    payload: dict[str, Any] = {
        "contract": "spr3-frontend-auto-optimize-source-parity-v1",
        "strategy_id": strategy_id,
        "lottery_type": LotteryType.BIG_LOTTO.value,
        "causal_history": [
            {"draw": row.draw, "date": row.date, "numbers": list(row.numbers)}
            for row in bounded_history
        ],
    }
    preimage = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(preimage.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def _ml_random_forest_zero_missing(
    newest_first: tuple[CausalDrawRow, ...],
    rng: _RandomSource,
) -> Any:
    """Donor ``MLStrategy.predictRandomForest`` with ``calculateMissingValues(data) == 0``."""

    num_trees = 50
    frequency = ml._frequency_map(newest_first)
    missing = dict(_ZERO_MISSING)
    total_draws = len(newest_first)

    recent_data = newest_first[:10]
    recent_freq = ml._frequency_map(recent_data)

    zone_counts = {0: 0, 1: 0, 2: 0, 3: 0, 4: 0}
    for draw in newest_first:
        for n in draw.numbers:
            zone_counts[(n - 1) // 10] += 1
    avg_per_zone = (len(newest_first) * _PICK_COUNT) / 5

    tree_predictions: list[dict[int, float]] = []
    for _ in range(num_trees):
        tree_prob: dict[int, float] = {}

        r1 = rng.random()
        freq_w = rng.random() * 0.3 * 2 if r1 > 0.2 else 0.0

        r2 = rng.random()
        missing_w = rng.random() * 0.2 * 2 if r2 > 0.2 else 0.0

        r3 = rng.random()
        recent_w = rng.random() * 0.4 * 2 if r3 > 0.2 else 0.0

        r4 = rng.random()
        zone_w = rng.random() * 0.1 * 3 if r4 > 0.5 else 0.0

        random_w = rng.random() * 0.1

        if freq_w + missing_w + recent_w == 0.0:
            freq_w = 0.3

        for num in _NUMBER_RANGE:
            score = 0.0
            if freq_w > 0.0:
                score += (frequency[num] / total_draws) * freq_w
            if missing_w > 0.0:
                m = missing[num]
                if 5 <= m <= 15:
                    m_score = 1.0
                elif m > 15:
                    m_score = 0.4
                else:
                    m_score = 0.2
                score += m_score * missing_w
            if recent_w > 0.0:
                score += (recent_freq[num] / 10) * recent_w
            if zone_w > 0.0:
                z_idx = (num - 1) // 10
                if zone_counts[z_idx] < avg_per_zone:
                    score += 0.5 * zone_w
            score += rng.random() * random_w
            tree_prob[num] = score

        tree_predictions.append(tree_prob)

    probabilities: dict[int, float] = {}
    for i in _NUMBER_RANGE:
        probabilities[i] = sum(tree[i] for tree in tree_predictions) / num_trees
    total_prob = sum(probabilities.values()) or 1.0
    for i in _NUMBER_RANGE:
        probabilities[i] /= total_prob

    return collaborative._ModelOutcome(
        _top_ticket(probabilities),
        probabilities,
        84.0,
    )


def _ml_genetic_zero_missing(
    newest_first: tuple[CausalDrawRow, ...],
    rng: _RandomSource,
) -> Any:
    """Donor ``MLStrategy.geneticAlgorithm`` with ``calculateMissingValues(data) == 0``."""

    frequency = ml._frequency_map(newest_first)
    missing = dict(_ZERO_MISSING)
    population = [
        ml._random_selection(_MAX_NUMBER, _PICK_COUNT, frequency, rng)
        for _ in range(_GENETIC_POPULATION)
    ]

    for _ in range(_GENETIC_GENERATIONS):
        fitness = [
            ml._calculate_fitness(individual, frequency, missing) for individual in population
        ]
        new_population: list[list[int]] = []
        for _ in range(_GENETIC_POPULATION):
            parent_one = ml._tournament_selection(population, fitness, rng)
            parent_two = ml._tournament_selection(population, fitness, rng)
            child = (
                ml._crossover(parent_one, parent_two, rng)
                if rng.random() > 0.2
                else list(parent_one)
            )
            if rng.random() < 0.1:
                child = ml._mutate(child, _MAX_NUMBER, rng)
            new_population.append(child)
        population = new_population

    final_fitness = [
        ml._calculate_fitness(individual, frequency, missing) for individual in population
    ]
    best_individual = population[final_fitness.index(max(final_fitness))]

    probabilities = {number: 0.0 for number in _NUMBER_RANGE}
    for index, individual in enumerate(population):
        weight = final_fitness[index]
        for number in individual:
            probabilities[number] += weight
    total_probability = sum(probabilities.values())
    if total_probability > 0:
        probabilities = {
            number: probability / total_probability
            for number, probability in probabilities.items()
        }
    return collaborative._ModelOutcome(
        tuple(sorted(best_individual)),
        probabilities,
        81.0,
    )


def _hot_cold_from_full_history(full_newest_first: tuple[CausalDrawRow, ...]) -> tuple[int, ...]:
    """Reproduce ``HotColdMixStrategy.predict`` under ``SPA1_SYNC=1``.

    ``getHotNumbers(10)`` and ``getColdNumbers(10)`` read
    ``this.dataProcessor.getData()`` — the full newest-first history supplied
    to ``AutoOptimizeStrategy.predict`` rather than ``trainData``.
    """

    frequency = _frequency_map(full_newest_first)
    hot = [
        number
        for number, _freq in sorted(frequency.items(), key=lambda item: (-item[1], item[0]))[:10]
    ]
    cold = [
        number
        for number, _freq in sorted(frequency.items(), key=lambda item: (item[1], item[0]))[:10]
    ]
    selected: set[int] = set()
    for i in range(3):
        if i < len(hot):
            selected.add(hot[i])
    for i in range(3):
        if len(selected) < _PICK_COUNT and i < len(cold) and cold[i] not in selected:
            selected.add(cold[i])
    remaining = hot[3:] + cold[3:]
    for number in remaining:
        if len(selected) >= _PICK_COUNT:
            break
        selected.add(number)
    for number in _NUMBER_RANGE:
        if len(selected) >= _PICK_COUNT:
            break
        selected.add(number)
    return tuple(sorted(selected))


def _collaborative_outcome_sync1(
    name: str,
    newest_first: tuple[CausalDrawRow, ...],
    rng: _RandomSource,
) -> Any:
    """Dispatch one collaborative expert under ``SPA1_SYNC=1`` semantics."""

    if name == "Combined":
        probabilities = _combined_probabilities_zero_missing(newest_first)
        return collaborative._ModelOutcome(_top_ticket(probabilities), probabilities, 85.0)
    if name == "FeatureWeighted":
        probabilities = _feature_weighted_probabilities_zero_missing(newest_first)
        return collaborative._ModelOutcome(_top_ticket(probabilities), probabilities, 82.0)
    if name == "RandomForest":
        return _ml_random_forest_zero_missing(newest_first, rng)
    if name == "GeneticAlgorithm":
        return _ml_genetic_zero_missing(newest_first, rng)
    return collaborative._model_outcome(name, newest_first, rng)


_PredictionFn = Callable[[tuple[CausalDrawRow, ...]], tuple[int, ...]]


@dataclass(slots=True)
class _Sync1EvaluationTask:
    """Cooperative donor ``Promise.allSettled`` task under ``SPA1_SYNC=1``."""

    strategy: str
    train_data: tuple[CausalDrawRow, ...]
    test_data: tuple[CausalDrawRow, ...]
    kind: Literal["simple", "weighted", "collaborative"]
    simple_predict: _PredictionFn | None
    weighted_predict: _PredictionFn | None
    rng: _RandomSource
    phase: int = 0
    test_index: int = 0
    pending_prediction: tuple[int, ...] | None = None
    success_count: int = 0
    total_hits: int = 0
    collaborative_results: list[collaborative._ExpertResult] = field(  # pyright: ignore[reportUnknownVariableType]
        default_factory=list
    )
    collaborative_wait: int = 0
    done: bool = False

    def step(self) -> None:
        if self.done:
            return
        if self.kind == "simple":
            if self.phase == 0:
                self._run_simple()
            else:
                self._score_and_continue()
        elif self.kind == "weighted":
            self._step_weighted()
        else:
            self._step_collaborative()

    def score(self) -> _CandidateScore:
        total_tests = len(self.test_data)
        if total_tests == 0:
            return _CandidateScore(self.strategy, 0.0, 0.0, 0)
        return _CandidateScore(
            self.strategy,
            self.success_count / total_tests,
            self.total_hits / total_tests,
            total_tests,
        )

    def _current_train_data(self) -> tuple[CausalDrawRow, ...]:
        if self.test_index == 0:
            return self.train_data
        return self.train_data + self.test_data[: self.test_index]

    def _native_current_train_data(self) -> tuple[CausalDrawRow, ...]:
        return tuple(reversed(self._current_train_data()))

    def _run_simple(self) -> None:
        self.pending_prediction = None
        if self.simple_predict is None:
            self.phase = 1
            return
        try:
            self.pending_prediction = self.simple_predict(self._native_current_train_data())
        except Exception:
            self.pending_prediction = None
        self.phase = 1

    def _begin_next_prediction(self) -> None:
        self.test_index += 1
        self.pending_prediction = None
        self.collaborative_results.clear()
        self.collaborative_wait = 0
        self.phase = 0
        if self.test_index >= len(self.test_data):
            self.done = True
            return
        if self.kind == "simple":
            self._run_simple()
        elif self.kind == "weighted":
            self.phase = 1
        else:
            self._append_collaborative_expert(0)
            self.phase = 1

    def _score_and_continue(self) -> None:
        if self.pending_prediction is not None:
            actual = self.test_data[self.test_index].numbers
            hits = sum(number in actual for number in self.pending_prediction)
            self.total_hits += hits
            if hits >= math.ceil(_PICK_COUNT * 0.5):
                self.success_count += 1
        self._begin_next_prediction()

    def _step_weighted(self) -> None:
        if self.phase == 0:
            self.pending_prediction = None
            self.phase = 1
            return
        if self.phase == 1:
            self.phase = 2
            return
        if self.phase == 2:
            self.phase = 3
            return
        if self.phase == 3:
            if self.weighted_predict is None:
                self.phase = 5
                return
            try:
                self.pending_prediction = self.weighted_predict(self._native_current_train_data())
                self.phase = 4
            except Exception:
                self.pending_prediction = None
                self.phase = 5
            return
        if self.phase in {4, 5, 6}:
            self.phase += 1
            return
        self._score_and_continue()

    def _append_collaborative_expert(self, index: int) -> None:
        group, name, weight = _COLLABORATIVE_EXPERTS[index]
        try:
            outcome = _collaborative_outcome_sync1(
                name,
                self._current_train_data(),
                self.rng,
            )
        except Exception:
            return
        self.collaborative_results.append(
            collaborative._ExpertResult(
                name=name,
                group=group,
                weight=weight,
                numbers=outcome.numbers,
                probabilities=outcome.probabilities,
                confidence=outcome.confidence,
            )
        )

    def _finish_collaborative(self) -> None:
        exploration_results = [
            r for r in self.collaborative_results if r.group in {"statistical", "probabilistic"}
        ]
        exploration_votes = collaborative._weighted_voting(exploration_results, _MAX_NUMBER)
        candidates_25 = collaborative._ranked_numbers(exploration_votes, 25)
        refinement_results = [
            r for r in self.collaborative_results if r.group in {"sequential", "feature"}
        ]
        candidates_15 = collaborative._refine_candidates(candidates_25, refinement_results, 15)
        final_votes = collaborative._weighted_voting(list(self.collaborative_results), _MAX_NUMBER)
        candidate_votes = {n: final_votes.get(n, 0.0) for n in candidates_15}
        final_numbers = collaborative._ranked_numbers(candidate_votes, _PICK_COUNT)
        optimized_numbers = collaborative._apply_constraints(final_numbers, candidate_votes)
        self.pending_prediction = tuple(sorted(optimized_numbers))

    def _step_collaborative(self) -> None:
        if self.collaborative_wait > 0:
            self.collaborative_wait -= 1
            return
        if self.phase <= len(_COLLABORATIVE_EXPERTS) - 1:
            expert_index = self.phase
            self._append_collaborative_expert(expert_index)
            if expert_index in {5, 9}:
                self.collaborative_wait = 1
                self.phase += 1
            elif expert_index == len(_COLLABORATIVE_EXPERTS) - 1:
                self._finish_collaborative()
                self.collaborative_wait = 3
                self.phase += 1
            else:
                self.phase += 1
            return
        self._score_and_continue()


class _Sync1AutoOptimizeRunner:
    """Single-call runner holding one draw-local RNG and full history."""

    def __init__(self, rng: _RandomSource, full_newest_first: tuple[CausalDrawRow, ...]) -> None:
        self._rng = rng
        self._full_newest_first = full_newest_first
        self._simple_adapters = {
            "frequency": BigLottoFrontendFrequencyAdapter(),
            "trend": BigLottoFrontendTrendAdapter(),
            "bayesian": BigLottoFrontendBayesianAdapter(),
            "montecarlo": BigLottoFrontendMonteCarloAdapter(rng),
            "markov": BigLottoFrontendMarkovAdapter(),
            "deviation": BigLottoFrontendDeviationAdapter(),
            "sum_range": BigLottoFrontendSumRangeAdapter(),
            "statistical": BigLottoFrontendStatisticalAnalysisAdapter(rng),
        }

    def _simple_predictor(self, strategy: str) -> _PredictionFn | None:
        if strategy in self._simple_adapters:
            adapter = self._simple_adapters[strategy]

            def predict_adapter(history: tuple[CausalDrawRow, ...]) -> tuple[int, ...]:
                return adapter.get_one_bet(history, LotteryType.BIG_LOTTO)[0]

            return predict_adapter
        if strategy == "hot_cold":
            full = self._full_newest_first

            def predict_hot_cold(history: tuple[CausalDrawRow, ...]) -> tuple[int, ...]:
                del history
                return _hot_cold_from_full_history(full)

            return predict_hot_cold
        if strategy == "ensemble_boosting":

            def predict_boosting(history: tuple[CausalDrawRow, ...]) -> tuple[int, ...]:
                return _top_ticket(_boosting_probabilities_zero_missing(tuple(reversed(history))))

            return predict_boosting
        if strategy == "ensemble_features":

            def predict_features(history: tuple[CausalDrawRow, ...]) -> tuple[int, ...]:
                return _top_ticket(
                    _feature_weighted_probabilities_zero_missing(tuple(reversed(history)))
                )

            return predict_features
        if strategy == "ml_forest":
            rng = self._rng

            def predict_forest(history: tuple[CausalDrawRow, ...]) -> tuple[int, ...]:
                return _ml_random_forest_zero_missing(tuple(reversed(history)), rng).numbers

            return predict_forest
        return None

    def _weighted_predictor(self) -> _PredictionFn:
        rng = self._rng

        def predict_weighted(history: tuple[CausalDrawRow, ...]) -> tuple[int, ...]:
            return _top_ticket(_weighted_probabilities_sync1(tuple(reversed(history)), rng))

        return predict_weighted

    def _collaborative_final(self, history: tuple[CausalDrawRow, ...]) -> tuple[int, ...]:
        newest_first = tuple(reversed(history))
        results: list[collaborative._ExpertResult] = []
        for group, name, weight in _COLLABORATIVE_EXPERTS:
            try:
                outcome = _collaborative_outcome_sync1(name, newest_first, self._rng)
            except Exception:
                continue
            results.append(
                collaborative._ExpertResult(
                    name=name,
                    group=group,
                    weight=weight,
                    numbers=outcome.numbers,
                    probabilities=outcome.probabilities,
                    confidence=outcome.confidence,
                )
            )
        exploration = [r for r in results if r.group in {"statistical", "probabilistic"}]
        cand_25 = collaborative._ranked_numbers(
            collaborative._weighted_voting(exploration, _MAX_NUMBER), 25
        )
        refinement = [r for r in results if r.group in {"sequential", "feature"}]
        cand_15 = collaborative._refine_candidates(cand_25, refinement, 15)
        final_votes = collaborative._weighted_voting(results, _MAX_NUMBER)
        cand_votes = {n: final_votes.get(n, 0.0) for n in cand_15}
        final_nums = collaborative._ranked_numbers(cand_votes, _PICK_COUNT)
        return tuple(sorted(collaborative._apply_constraints(final_nums, cand_votes)))

    def predict(self, bounded_oldest_first: tuple[CausalDrawRow, ...]) -> tuple[int, ...]:
        donor_data = tuple(reversed(bounded_oldest_first))
        test_size = min(10, math.floor(len(donor_data) * 0.2))
        train_data = donor_data[test_size:]
        test_data = donor_data[:test_size]
        # With MAX_DATA_SIZE=500 and test_size<=10, K-fold (needs >=15) is never triggered.
        assert not (len(test_data) >= _MIN_FOLD_SIZE * _K_FOLD_COUNT)

        task_list: list[_Sync1EvaluationTask] = []
        for strategy in _CANDIDATE_ORDER:
            kind: Literal["simple", "weighted", "collaborative"] = "simple"
            simple_fn = self._simple_predictor(strategy)
            weighted_fn: _PredictionFn | None = None
            if strategy == "ensemble_weighted":
                kind = "weighted"
                simple_fn = None
                weighted_fn = self._weighted_predictor()
            elif strategy == "collaborative_hybrid":
                kind = "collaborative"
                simple_fn = None
            task_list.append(
                _Sync1EvaluationTask(
                    strategy=strategy,
                    train_data=train_data,
                    test_data=test_data,
                    kind=kind,
                    simple_predict=simple_fn,
                    weighted_predict=weighted_fn,
                    rng=self._rng,
                )
            )
        tasks = deque(task_list)
        while tasks:
            task = tasks.popleft()
            task.step()
            if not task.done:
                tasks.append(task)
        scores = tuple(task.score() for task in task_list)
        if not scores:
            raise RejectPrediction(
                f"{AUTO_OPTIMIZE_SOURCE_PARITY_ID}: all legacy candidate evaluations failed"
            )
        winner = sorted(scores, key=cmp_to_key(_compare_scores))[0].strategy
        if winner == "ensemble_weighted":
            return self._weighted_predictor()(bounded_oldest_first)
        if winner == "collaborative_hybrid":
            return self._collaborative_final(bounded_oldest_first)
        predictor = self._simple_predictor(winner)
        if predictor is None:
            raise RejectPrediction(f"{AUTO_OPTIMIZE_SOURCE_PARITY_ID}: unknown winner {winner}")
        return predictor(bounded_oldest_first)


class BigLottoFrontendAutoOptimizeSourceParityAdapter(PortfolioBetAdapter):
    """Source-parity single-ticket ``AutoOptimizeStrategy`` (``de225cf6^``)."""

    strategy_id = AUTO_OPTIMIZE_SOURCE_PARITY_ID
    strategy_name = "大樂透 Frontend Auto Optimize Strategy（來源對齊修正版）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = _MIN_HISTORY
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 1

    def __init__(self, rng: _RandomSource | None = None) -> None:
        self._injected_rng = rng

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        del lottery_type
        bounded = history[-_MAX_DATA_SIZE:]
        rng: _RandomSource
        if self._injected_rng is not None:
            rng = self._injected_rng
        else:
            seed = auto_optimize_source_parity_draw_seed(self.strategy_id, bounded)
            local = random.Random()
            local.seed(seed, version=2)
            rng = local
        runner = _Sync1AutoOptimizeRunner(rng, tuple(reversed(history)))
        return (runner.predict(bounded),)


__all__ = [
    "ANTI_CONSENSUS_SOURCE_PARITY_ID",
    "AUTO_OPTIMIZE_SOURCE_PARITY_ID",
    "BACKTEST_APRIORI_SOURCE_PARITY_ID",
    "UNIFIED_ENSEMBLE_COMBINED_SOURCE_PARITY_ID",
    "BigLottoAntiConsensusSourceParityAdapter",
    "BigLottoBacktestAprioriSourceParityAdapter",
    "BigLottoFrontendAutoOptimizeSourceParityAdapter",
    "BigLottoFrontendUnifiedEnsembleCombinedSourceParityAdapter",
    "apriori_source_parity_draw_seed",
    "auto_optimize_source_parity_draw_seed",
]
