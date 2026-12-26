"""Source-parity helpers for POWER_LOTTO migrations.

These helpers are separate from frozen strategy implementations.  Their input
is the history in the order supplied by the original caller, which is not
necessarily chronological.
"""

import math
import random
from collections import Counter, defaultdict
from collections.abc import Callable
from functools import lru_cache
from itertools import combinations

from lottolab.strategies.adapters.powerlotto_biglotto_core import (
    MAXIMUM,
    MINIMUM,
    PICK_COUNT,
    bayesian_ticket,
    deviation_ticket,
    frequency_ticket,
    hot_cold_mix_ticket,
    kill_numbers,
    markov_ticket,
    repeat_booster_ticket,
    statistical_ticket,
    ticket,
    trend_ticket,
    weighted_candidates,
)
from lottolab.strategies.adapters.powerlotto_wave1 import (
    P638FirstZoneTicketSet,
    P638HistoryRow,
    P638StrategySpec,
)


def source_engine_history(
    history: tuple[P638HistoryRow, ...],
) -> tuple[P638HistoryRow, ...]:
    """Apply the donor engine's exact string-based history-order check.

    Draw identifiers of differing lengths can make this order differ from date
    order; preserving that behavior is necessary for source parity.
    """
    if len(history) > 1 and history[0].draw > history[-1].draw:
        return tuple(reversed(history))
    return history


def source_markov_ticket(history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
    """Apply the original Markov ordering rule before the shared algorithm."""
    return markov_ticket(source_engine_history(history))


def source_zone_balance_ticket(history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
    """Preserve the donor's ordering and range-dependent zone count."""
    history = source_engine_history(history)
    frequency = Counter(number for draw in history for number in draw.numbers)
    pairs = [(number, frequency.get(number, 0)) for number in range(MINIMUM, MAXIMUM + 1)]
    sorted_pairs = sorted(pairs, key=lambda pair: pair[1], reverse=True)
    number_range = MAXIMUM - MINIMUM + 1
    zone_count = 2 if number_range <= 20 else 3 if number_range <= 40 else 4
    zone_size, remainder = divmod(len(sorted_pairs), zone_count)
    zones: list[tuple[int, ...]] = []
    offset = 0
    for index in range(zone_count):
        size = zone_size + (1 if index < remainder else 0)
        zone = tuple(sorted(pair[0] for pair in sorted_pairs[offset : offset + size]))
        if zone:
            zones.append(zone)
        offset += size

    def zone_counts(window: tuple[P638HistoryRow, ...]) -> list[int]:
        counts = [0] * len(zones)
        for draw in window:
            for number in draw.numbers:
                for index, zone in enumerate(zones):
                    if zone[0] <= number <= zone[-1]:
                        counts[index] += 1
                        break
        return counts

    counts = zone_counts(history[-80:])
    recent = zone_counts(history[-20:])
    total, recent_total = sum(counts) or 1, sum(recent) or 1
    targets = [
        round((counts[i] / total * 0.7 + recent[i] / recent_total * 0.3) * PICK_COUNT)
        for i in range(len(zones))
    ]
    while sum(targets) < PICK_COUNT:
        targets[targets.index(min(targets))] += 1
    while sum(targets) > PICK_COUNT:
        targets[targets.index(max(targets))] -= 1
    recent_frequency = Counter(number for draw in history[-30:] for number in draw.numbers)
    predicted: list[int] = []
    for index, zone in enumerate(zones):
        scored = [
            (number, frequency.get(number, 0) * 0.6 + recent_frequency.get(number, 0) * 0.4)
            for number in zone
        ]
        scored.sort(key=lambda item: item[1], reverse=True)
        predicted.extend(number for number, _score in scored[: targets[index]])
    return ticket(predicted)


def _tme_optimizer_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    """Fix the Markov input order while retaining the existing statistical settings."""
    return (
        statistical_ticket(history),
        deviation_ticket(history),
        source_markov_ticket(history),
        hot_cold_mix_ticket(history),
    )


TME_OPTIMIZER_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_tme_optimizer_4bet__source_v1",
    strategy_version="v1-source-order-p638",
    native_ticket_count=4,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source-order correction for the original TME optimizer; "
        "existing product statistical settings are retained and can differ from the donor. "
        "Not registered for replay pending source-parity acceptance."
    ),
    _predictor=_tme_optimizer_source_v1,
)


def _variant_history_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    rows: list[tuple[int, ...]] = []
    for method, window in (
        ("deviation", 50), ("deviation", 100), ("deviation", 200),
        ("statistical", 50), ("statistical", 100), ("statistical", 200),
        ("markov", 50), ("markov", 100), ("markov", 200),
        ("frequency", 50), ("zone_balance", 100),
    ):
        sample = history[-window:]
        if method == "deviation":
            rows.append(deviation_ticket(sample))
        elif method == "statistical":
            try:
                rows.append(statistical_ticket(sample))
            except ValueError as exc:
                if str(exc) != "FROZEN_STATISTICAL_FREQUENCY_FALLBACK_REQUIRED":
                    raise
                rows.append(frequency_ticket(sample))
        elif method == "markov":
            rows.append(source_markov_ticket(sample))
        elif method == "frequency":
            rows.append(frequency_ticket(sample))
        else:
            rows.append(source_zone_balance_ticket(sample))
    return tuple(rows)


VARIANT_HISTORY_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_variant_history_11bet__source_v1",
    strategy_version="v1-source-order-zones-p638",
    native_ticket_count=11,
    min_history=20,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source-order and range-dependent zone-count correction for "
        "research_variant_history; not registered for replay pending source-parity acceptance."
    ),
    _predictor=_variant_history_source_v1,
)


def _bayesian_desc_ticket(history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
    total_draws = len(history)
    long_term = Counter(number for draw in history for number in draw.numbers)
    recent = history[:20] if total_draws > 20 else history
    recent_frequency = Counter(number for draw in recent for number in draw.numbers)
    if len(recent) < 5:
        stability = 0.5
    else:
        values = list(Counter(number for draw in recent for number in draw.numbers).values())
        if len(values) < 2:
            stability = 0.5
        else:
            mean = sum(values) / len(values)
            variance = sum((value - mean) ** 2 for value in values) / len(values)
            stability = 0.5 if mean == 0 else 1 / (1 + math.sqrt(variance) / mean)
    if total_draws < 50:
        likelihood_weight, prior_weight = 0.75, 0.25
    elif total_draws < 100:
        likelihood_weight, prior_weight = (0.65, 0.35) if stability > 0.7 else (0.55, 0.45)
    else:
        likelihood_weight, prior_weight = (0.6, 0.4) if stability > 0.7 else (0.5, 0.5)
    scores: dict[int, float] = {}
    for number in range(MINIMUM, MAXIMUM + 1):
        prior = long_term.get(number, 0) / (total_draws * PICK_COUNT)
        if prior == 0:
            prior = 1 / (total_draws * PICK_COUNT * 10)
        likelihood = recent_frequency.get(number, 0) / len(recent)
        scores[number] = likelihood * likelihood_weight + prior * prior_weight
    return ticket(sorted(scores, key=lambda number: scores[number], reverse=True)[:PICK_COUNT])


def _negative_excluded(history_desc: tuple[P638HistoryRow, ...]) -> set[int]:
    cold_frequency = Counter(
        number for draw in history_desc[: min(100, len(history_desc))] for number in draw.numbers
    )
    counts = [(number, cold_frequency.get(number, 0)) for number in range(MINIMUM, MAXIMUM + 1)]
    counts.sort(key=lambda item: item[1])
    cold = {number for number, _value in counts[: int(MAXIMUM * 20 / 100)]}
    last_seen = {number: 9999 for number in range(MINIMUM, MAXIMUM + 1)}
    for index, draw in enumerate(history_desc[: min(50, len(history_desc))]):
        for number in draw.numbers:
            if last_seen[number] > index:
                last_seen[number] = index
    overdue = {number for number, gap in last_seen.items() if gap >= 15}
    recent_frequency = Counter(number for draw in history_desc[:20] for number in draw.numbers)
    recent_cold = {
        number for number in range(MINIMUM, MAXIMUM + 1) if recent_frequency.get(number, 0) < 2
    }
    return (cold & overdue) | (cold & recent_cold)


def _filter_prediction(
    prediction: tuple[int, ...],
    excluded: set[int],
    history_desc: tuple[P638HistoryRow, ...],
) -> tuple[int, ...]:
    frequency = Counter(number for draw in history_desc[:50] for number in draw.numbers)
    available = [
        number
        for number in range(MINIMUM, MAXIMUM + 1)
        if number not in excluded and number not in prediction
    ]
    available.sort(key=lambda number: -frequency.get(number, 0))
    replacements = iter(available)
    result: list[int] = []
    for number in prediction:
        if number in excluded:
            result.append(next(replacements, number))
        else:
            result.append(number)
    return ticket(sorted(set(result))[: len(prediction)])


def _enhanced_dual_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    history_desc = tuple(reversed(history))
    excluded = _negative_excluded(history_desc)
    first = source_zone_balance_ticket(history_desc[:500])
    second = _bayesian_desc_ticket(history[-300:])
    if excluded:
        first = _filter_prediction(first, excluded, history_desc)
        second = _filter_prediction(second, excluded, history_desc)
    return (ticket(first), ticket(second))


ENHANCED_DUAL_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_enhanced_dual_2bet__source_v1",
    strategy_version="v1-source-order-zones-p638",
    native_ticket_count=2,
    min_history=100,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source history order and range-dependent zone-count correction "
        "for enhanced dual; not registered for replay pending source-parity acceptance."
    ),
    _predictor=_enhanced_dual_source_v1,
)


def _zone_balance_five_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    return tuple(
        source_zone_balance_ticket(history[-window:]) for window in (500, 100, 200, 300, 500)
    )


ZONE_BALANCE_FIVE_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_zone_balance_5bet__source_v1",
    strategy_version="v1-source-order-zones-p638",
    native_ticket_count=5,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source history order and range-dependent zone-count correction "
        "for zone balance five; not registered for replay pending source-parity acceptance."
    ),
    _predictor=_zone_balance_five_source_v1,
)


def _asm_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    candidates = weighted_candidates(
        (
            (deviation_ticket(history), 2.0),
            (source_markov_ticket(history), 1.5),
            (statistical_ticket(history), 1.0),
        ),
        limit=18,
        excluded=kill_numbers(history, 10),
    )
    return tuple(
        ticket([candidates[index] for index in indices])
        for indices in ((0, 1, 2, 3, 4, 5), (0, 1, 6, 7, 8, 9), (2, 3, 4, 10, 11, 12))
    )


ASM_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_asm_3bet__source_v1",
    strategy_version="v1-source-order-p638",
    native_ticket_count=3,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source-order correction for ASM; existing product statistical settings "
        "are retained and can differ from the donor. Not registered pending acceptance."
    ),
    _predictor=_asm_source_v1,
)


def _two_bet_optimizer_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    source_history = tuple(reversed(history))
    candidates = weighted_candidates(
        (
            (deviation_ticket(source_history), 2.0),
            (source_markov_ticket(source_history), 1.5),
            (statistical_ticket(source_history), 1.0),
        ),
        limit=12,
    )
    return (ticket(candidates[:PICK_COUNT]), ticket(candidates[3 : 3 + PICK_COUNT]))


TWO_BET_OPTIMIZER_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_two_bet_optimizer_2bet__source_v1",
    strategy_version="v1-source-order-p638", native_ticket_count=2, min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source prediction-call history-order correction; the donor backtest "
        "uses a different order. Existing statistical settings retained. "
        "Not registered pending acceptance."
    ),
    _predictor=_two_bet_optimizer_source_v1,
)



def _cag_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    candidates = weighted_candidates(
        (
            (deviation_ticket(history), 2.0),
            (source_markov_ticket(history), 1.5),
            (statistical_ticket(history), 1.0),
        ),
        limit=18,
        excluded=kill_numbers(history, 10),
    )
    matrix: defaultdict[int, Counter[int]] = defaultdict(Counter)
    for draw in history[-200:]:
        for left, right in combinations(draw.numbers, 2):
            matrix[left][right] += 1
            matrix[right][left] += 1
    pool = set(candidates)
    rows: list[tuple[int, ...]] = []
    for anchor in candidates[:3]:
        companions = [
            (candidate, matrix[anchor][candidate]) for candidate in pool if candidate != anchor
        ]
        companions.sort(key=lambda entry: (entry[1], -candidates.index(entry[0])), reverse=True)
        rows.append(ticket([anchor, *(entry[0] for entry in companions[: PICK_COUNT - 1])]))
    return tuple(rows)


CAG_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_cag_3bet__source_v1",
    strategy_version="v1-source-order-p638",
    native_ticket_count=3,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source-order correction for CAG; existing product statistical settings "
        "are retained and can differ from the donor. Not registered pending acceptance."
    ),
    _predictor=_cag_source_v1,
)


_TicketPredictor = Callable[[tuple[P638HistoryRow, ...]], tuple[int, ...]]


@lru_cache(maxsize=4096)
def _source_engine_output(method: str, history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
    methods: dict[str, _TicketPredictor] = {
        "frequency": frequency_ticket,
        "bayesian": bayesian_ticket,
        "markov": source_markov_ticket,
        "trend": trend_ticket,
        "deviation": deviation_ticket,
        "statistical": statistical_ticket,
        "zone_balance": source_zone_balance_ticket,
        "hot_cold_mix": hot_cold_mix_ticket,
    }
    return methods[method](history)


def _dms_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    method_order = (
        "frequency", "bayesian", "markov", "trend", "deviation", "statistical",
        "zone_balance", "hot_cold_mix",
    )
    performance: Counter[str] = Counter()
    for index in range(10, 30):
        offset = 30 - index
        actual = set(history[-offset].numbers)
        past = history[:-offset]
        for method in method_order:
            try:
                performance[method] += len(set(_source_engine_output(method, past)) & actual)
            except Exception:
                continue
    selected = [method for method, _score in performance.most_common(3)]
    rows: list[tuple[int, ...]] = []
    for method in selected:
        try:
            rows.append(_source_engine_output(method, history))
        except Exception:
            continue
    while len(rows) < 3:
        rows.append(statistical_ticket(history))
    return tuple(rows)


DMS_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_dms_3bet__source_v1",
    strategy_version="v1-source-order-zones-p638",
    native_ticket_count=3,
    min_history=20,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source engine order and zone-count correction for DMS; "
        "existing product settings retained. Not registered pending acceptance."
    ),
    _predictor=_dms_source_v1,
)


def _hpsb_apply_zdp(candidates: list[int]) -> tuple[int, ...]:
    first_cut = MAXIMUM // 3
    second_cut = 2 * (MAXIMUM // 3)
    zones = {
        "low": (MINIMUM, first_cut),
        "mid": (first_cut + 1, second_cut),
        "high": (second_cut + 1, MAXIMUM),
    }
    high_maximum = 2 if MAXIMUM - second_cut < 10 else 3
    selected: list[int] = []
    counts: Counter[str] = Counter()
    for number in candidates:
        if len(selected) >= PICK_COUNT:
            break
        target = next(
            (name for name, (start, end) in zones.items() if start <= number <= end),
            None,
        )
        maximum = high_maximum if target == "high" else 3
        if target is None or counts[target] < maximum:
            selected.append(number)
            if target is not None:
                counts[target] += 1
    if len(selected) < PICK_COUNT:
        selected.extend(number for number in candidates if number not in selected)
    return ticket(selected[:PICK_COUNT])


def _hpsb_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    methods: tuple[tuple[str, _TicketPredictor], ...] = (
        ("hot_cold_mix", hot_cold_mix_ticket),
        ("markov", source_markov_ticket),
        ("deviation", deviation_ticket),
        ("trend", trend_ticket),
        ("statistical", statistical_ticket),
    )
    if len(history) < 20:
        votes: defaultdict[int, float] = defaultdict(float)
        for predictor, weight in (
            (statistical_ticket, 1.5),
            (source_markov_ticket, 2.0),
            (repeat_booster_ticket, 1.2),
            (bayesian_ticket, 1.5),
            (hot_cold_mix_ticket, 1.2),
            (deviation_ticket, 0.8),
        ):
            try:
                for rank, number in enumerate(predictor(history)):
                    votes[number] += weight * (0.8 + 0.2 * ((PICK_COUNT - rank) / PICK_COUNT))
            except ValueError:
                continue
        candidates = sorted(votes, key=lambda number: votes[number], reverse=True)
        return (_hpsb_apply_zdp(candidates),)
    performance: Counter[str] = Counter()
    for name, predictor in methods:
        for offset in range(15):
            index = len(history) - 15 + offset
            if index <= 0:
                continue
            try:
                if len(set(predictor(history[:index])) & set(history[index].numbers)) >= 3:
                    performance[name] += 1
            except ValueError:
                continue
    chosen_name = performance.most_common(1)[0][0] if performance else "hot_cold_mix"
    methods_by_name: dict[str, _TicketPredictor] = dict(methods)
    chosen = methods_by_name[chosen_name]
    return (_hpsb_apply_zdp(list(chosen(history))),)



HPSB_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_hpsb_1bet__source_v1",
    strategy_version="v1-source-order-p638",
    native_ticket_count=1,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source Markov-order correction for HPSB; existing product settings "
        "retained. Not registered pending acceptance."
    ),
    _predictor=_hpsb_source_v1,
)


def _auto_optimizer_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    methods = (
        source_zone_balance_ticket,
        bayesian_ticket,
        trend_ticket,
        frequency_ticket,
        deviation_ticket,
    )
    return tuple(
        method(history[-window:]) for method in methods for window in (50, 100, 200, 300, 500)
    )


AUTO_OPTIMIZER_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_auto_optimizer_alpha_25bet__source_v1",
    strategy_version="v1-source-order-zones-p638",
    native_ticket_count=25,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source order and range-dependent zone correction for auto optimizer; "
        "existing product settings retained. Not registered pending acceptance."
    ),
    _predictor=_auto_optimizer_source_v1,
)


def source_frequency_ticket(history: tuple[P638HistoryRow, ...]) -> tuple[int, ...]:
    if not history:
        raise ValueError("FROZEN_FREQUENCY_REQUIRES_HISTORY")
    basic = Counter(number for draw in history for number in draw.numbers)
    theoretical = len(history) * PICK_COUNT / (MAXIMUM - MINIMUM + 1)
    gaps: dict[int, int] = {}
    for number in range(MINIMUM, MAXIMUM + 1):
        for index, draw in enumerate(history):
            if number in draw.numbers:
                gaps[number] = index
                break
        else:
            gaps[number] = len(history)
    weighted: defaultdict[int, float] = defaultdict(float)
    total_weight = 0.0
    ascending = history[0].date < history[-1].date
    recent = reversed(history[-200:]) if ascending else iter(history[:200])
    for age, draw in enumerate(recent):
        for number in draw.numbers:
            ratio = basic.get(number, 0) / theoretical if theoretical else 0.0
            if ratio > 1.3:
                decay = 0.018
            elif ratio > 1.1:
                decay = 0.013
            elif ratio < 0.7:
                decay = 0.007
            elif ratio < 0.9:
                decay = 0.009
            else:
                decay = 0.01
            weight = math.exp(-decay * age)
            weighted[number] += weight
            total_weight += weight
    maximum_gap = max(gaps.values()) if gaps else 1
    average_weight = total_weight / (MAXIMUM - MINIMUM + 1)
    scores = {
        number: 0.4 * (weighted.get(number, 0.0) / average_weight if total_weight > 0 else 0.0)
        + 0.6 * (gaps[number] / maximum_gap if maximum_gap > 0 else 0.0)
        for number in range(MINIMUM, MAXIMUM + 1)
    }
    return ticket(sorted(scores, key=lambda number: scores[number], reverse=True)[:PICK_COUNT])


def _two_bet_optimizer_v2_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    source_history = tuple(reversed(history))
    candidates = weighted_candidates(
        (
            (deviation_ticket(source_history), 1.5),
            (source_markov_ticket(source_history), 1.5),
            (statistical_ticket(source_history), 1.2),
            (bayesian_ticket(source_history), 1.0),
            (source_frequency_ticket(source_history), 1.0),
        ),
        limit=18,
    )
    return (ticket(candidates[:PICK_COUNT]), ticket(candidates[4 : 4 + PICK_COUNT]))


TWO_BET_OPTIMIZER_V2_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_two_bet_optimizer_v2_2bet__source_v1",
    strategy_version="v1-source-order-frequency-p638",
    native_ticket_count=2,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source prediction-call history and frequency-order correction; "
        "existing product statistical settings retained. Not registered pending acceptance."
    ),
    _predictor=_two_bet_optimizer_v2_source_v1,
)


def _two_bet_elite_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    source_history = tuple(reversed(history))
    candidates = weighted_candidates(
        (
            (deviation_ticket(source_history), 2.5),
            (source_markov_ticket(source_history), 2.0),
            (statistical_ticket(source_history), 1.5),
            (source_zone_balance_ticket(source_history), 1.5),
            (source_frequency_ticket(source_history), 1.0),
        ),
        limit=20,
        excluded=kill_numbers(source_history, 8),
    )
    second = (
        candidates[PICK_COUNT : 2 * PICK_COUNT]
        if len(candidates) >= 2 * PICK_COUNT
        else candidates[:PICK_COUNT]
    )
    return (ticket(candidates[:PICK_COUNT]), ticket(second))


TWO_BET_ELITE_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_two_bet_elite_2bet__source_v1",
    strategy_version="v1-source-order-engines-p638",
    native_ticket_count=2,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source prediction-call history and engine-order correction; "
        "existing product statistical settings retained. Not registered pending acceptance."
    ),
    _predictor=_two_bet_elite_source_v1,
)


def _gemini_v1_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    source_history = tuple(reversed(history))
    candidates = weighted_candidates(
        (
            (deviation_ticket(source_history), 2.5),
            (source_markov_ticket(source_history), 1.5),
            (statistical_ticket(source_history), 1.0),
        ),
        limit=12,
    )
    return (ticket(candidates[:PICK_COUNT]), ticket(candidates[3 : 3 + PICK_COUNT]))


GEMINI_V1_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_gemini_v1_2bet__source_v1",
    strategy_version="v1-source-causal-order-p638",
    native_ticket_count=2,
    min_history=50,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental causal source-order correction for Gemini V1; product method weights and "
        "statistical settings retained. Not registered pending acceptance."
    ),
    _predictor=_gemini_v1_source_v1,
)


def _zdp_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    top_30 = weighted_candidates(
        (
            (deviation_ticket(history), 1.5),
            (source_markov_ticket(history), 1.5),
            (statistical_ticket(history), 2.0),
        ),
        limit=30,
        excluded=kill_numbers(history, 10),
    )
    first_cut = MAXIMUM // 3
    second_cut = 2 * (MAXIMUM // 3)
    low = [number for number in top_30 if MINIMUM <= number <= first_cut]
    middle = [number for number in top_30 if first_cut < number <= second_cut]
    high = [number for number in top_30 if second_cut < number <= MAXIMUM]
    rows: list[tuple[int, ...]] = []
    for heavy, others in ((low, middle + high), (middle, low + high), (high, low + middle)):
        rng = random.Random(42)
        row = list(heavy[:4])
        for number in others:
            if len(row) >= PICK_COUNT:
                break
            if number not in row:
                row.append(number)
        while len(row) < PICK_COUNT:
            row.append(rng.randint(MINIMUM, MAXIMUM))
        rows.append(ticket(row))
    return tuple(rows)



ZDP_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_zdp_3bet__source_v1",
    strategy_version="v1-source-markov-order-p638",
    native_ticket_count=3,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source Markov-order correction for ZDP; product zone and statistical "
        "settings retained. Not registered pending acceptance."
    ),
    _predictor=_zdp_source_v1,
)


_BATCH15_METHOD_ORDER = ("hot_cold_mix", "markov", "deviation", "trend", "statistical")


def _batch15_audit(history: tuple[P638HistoryRow, ...]) -> list[tuple[str, int]]:
    performance: list[tuple[str, int]] = []
    for method in _BATCH15_METHOD_ORDER:
        hits = 0
        for offset in range(15):
            index = len(history) - 15 + offset
            if index <= 0:
                continue
            try:
                predicted = _source_engine_output(method, history[:index])
            except ValueError:
                continue
            if len(set(predicted) & set(history[index].numbers)) >= 3:
                hits += 1
        performance.append((method, hits))
    return performance


def _dm_dms_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    ranked = sorted(_batch15_audit(history), key=lambda row: row[1], reverse=True)
    rows: list[tuple[int, ...]] = []
    for method, _hits in ranked[:2]:
        try:
            rows.append(_source_engine_output(method, history))
        except ValueError:
            continue
    return tuple(rows)


def _dms_solo_source_v1(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    if len(history) <= 50:
        return (hot_cold_mix_ticket(history),)
    performance = _batch15_audit(history)
    best = max(performance, key=lambda row: row[1])[0]
    return (_source_engine_output(best, history),)


DM_DMS_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_dm_dms_2bet__source_v1",
    strategy_version="v1-source-draw-order-p638",
    native_ticket_count=2,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source draw-aware engine ordering for DM-DMS; product settings retained. "
        "Not registered pending acceptance."
    ),
    _predictor=_dm_dms_source_v1,
    source_native_closure_ticket_counts=(0, 1),
)

DMS_SOLO_SOURCE_V1 = P638StrategySpec(
    strategy_id="power_biglotto_dms_1bet__source_v1",
    strategy_version="v1-source-draw-order-p638",
    native_ticket_count=1,
    min_history=1,
    source_paths=("src/lottolab/strategies/adapters/powerlotto_source_v1.py",),
    provenance=(
        "Experimental source draw-aware engine ordering for DMS solo; product settings retained. "
        "Not registered pending acceptance."
    ),
    _predictor=_dms_solo_source_v1,
)


SOURCE_V1_STRATEGIES: tuple[P638StrategySpec, ...] = (
    TME_OPTIMIZER_SOURCE_V1,
    VARIANT_HISTORY_SOURCE_V1,
    ENHANCED_DUAL_SOURCE_V1,
    ZONE_BALANCE_FIVE_SOURCE_V1,
    ASM_SOURCE_V1,
    TWO_BET_OPTIMIZER_SOURCE_V1,
    CAG_SOURCE_V1,
    DMS_SOURCE_V1,
    HPSB_SOURCE_V1,
    AUTO_OPTIMIZER_SOURCE_V1,
    TWO_BET_OPTIMIZER_V2_SOURCE_V1,
    TWO_BET_ELITE_SOURCE_V1,
    GEMINI_V1_SOURCE_V1,
    ZDP_SOURCE_V1,
    DM_DMS_SOURCE_V1,
    DMS_SOLO_SOURCE_V1,
)
