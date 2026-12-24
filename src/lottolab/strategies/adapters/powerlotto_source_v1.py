"""Source-parity helpers for POWER_LOTTO migrations.

These helpers are separate from frozen strategy implementations.  Their input
is the history in the order supplied by the original caller, which is not
necessarily chronological.
"""

from collections import Counter

from lottolab.strategies.adapters.powerlotto_biglotto_core import (
    MAXIMUM,
    MINIMUM,
    PICK_COUNT,
    deviation_ticket,
    frequency_ticket,
    hot_cold_mix_ticket,
    markov_ticket,
    statistical_ticket,
    ticket,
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
