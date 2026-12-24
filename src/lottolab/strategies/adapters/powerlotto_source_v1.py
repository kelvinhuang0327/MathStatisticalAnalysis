"""Source-parity helpers for POWER_LOTTO migrations.

These helpers are separate from frozen strategy implementations.  Their input
is the history in the order supplied by the original caller, which is not
necessarily chronological.
"""

import math
from collections import Counter

from lottolab.strategies.adapters.powerlotto_biglotto_core import (
    MAXIMUM,
    MINIMUM,
    PICK_COUNT,
    deviation_ticket,
    frequency_ticket,
    hot_cold_mix_ticket,
    kill_numbers,
    markov_ticket,
    statistical_ticket,
    ticket,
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

