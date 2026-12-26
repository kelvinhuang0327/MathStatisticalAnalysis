"""Source-default MWSC for POWER_LOTTO, without changing the older port."""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np
    from numpy.typing import NDArray

from lottolab.strategies.adapters.powerlotto_biglotto_core import kill_numbers, ticket
from lottolab.strategies.adapters.powerlotto_source_v1 import source_markov_ticket
from lottolab.strategies.adapters.powerlotto_wave1 import (
    P638FirstZoneTicketSet,
    P638HistoryRow,
    P638StrategySpec,
)

_MINIMUM = 1
_MAXIMUM = 38
_PICK_COUNT = 6
type _History = tuple[P638HistoryRow, ...]
type _Ticket = tuple[int, ...]


def _source_frequency(history: _History) -> _Ticket:
    """Frozen frequency fallback, including NumPy's scalar arithmetic."""
    import numpy as np

    if not history:
        raise ValueError("source frequency requires history")
    basic = Counter(number for draw in history for number in draw.numbers)
    theoretical = len(history) * _PICK_COUNT / _MAXIMUM
    gaps: dict[int, int] = {}
    for number in range(_MINIMUM, _MAXIMUM + 1):
        gaps[number] = next(
            (index for index, draw in enumerate(history) if number in draw.numbers),
            len(history),
        )
    recent = reversed(history[-200:]) if history[0].date < history[-1].date else iter(history[:200])
    weighted: defaultdict[int, np.float64] = defaultdict(np.float64)
    total_weight = np.float64(0)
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
            weight = np.exp(-decay * age)
            weighted[number] += weight
            total_weight += weight
    maximum_gap = max(gaps.values()) if gaps else 1
    scores: dict[int, float | np.float64] = {}
    for number in range(_MINIMUM, _MAXIMUM + 1):
        frequency = weighted.get(number, 0) / (total_weight / _MAXIMUM) if total_weight > 0 else 0
        gap = gaps.get(number, 0) / maximum_gap if maximum_gap > 0 else 0
        scores[number] = 0.4 * frequency + 0.6 * gap
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    return ticket(tuple(number for number, _ in ranked[:_PICK_COUNT]))


def _source_deviation(history: _History) -> _Ticket:
    """Keep the donor's NumPy operations and evaluation order for tied scores."""
    import numpy as np

    scores: NDArray[np.float64] = np.zeros(_MAXIMUM + 1, dtype=np.float64)
    all_numbers = [number for draw in history for number in draw.numbers]
    frequency = Counter(all_numbers)
    expected_frequency = len(history) * _PICK_COUNT / _MAXIMUM
    squared = 0.0
    for number in range(_MINIMUM, _MAXIMUM + 1):
        difference = frequency.get(number, 0) - expected_frequency
        squared += difference * difference
    std_dev = np.sqrt(squared / _MAXIMUM)
    for number in range(_MINIMUM, _MAXIMUM + 1):
        z = (frequency.get(number, 0) - expected_frequency) / std_dev if std_dev > 0 else 0
        if z < -1.5:
            scores[number] += 0.8 + abs(z) * 0.1
        elif z > 2.0:
            scores[number] += 0.2
        elif 0.5 < z < 1.5:
            scores[number] += 0.6 + z * 0.1
        else:
            scores[number] += 0.4
    frequency_scores = scores.copy()
    frequency_scores = frequency_scores / (np.max(frequency_scores) + 1e-10)
    scores = frequency_scores * 0.30

    zone_size = _MAXIMUM // 5
    zones: dict[int, list[int]] = {}
    for zone in range(1, 6):
        start = _MINIMUM + (zone - 1) * zone_size
        end = _MAXIMUM if zone == 5 else _MINIMUM + zone * zone_size - 1
        zones[zone] = list(range(start, end + 1))
    zone_counts = dict.fromkeys(zones, 0)
    for draw in history:
        for number in draw.numbers:
            for zone, zone_numbers in zones.items():
                if number in zone_numbers:
                    zone_counts[zone] += 1
    for zone, zone_numbers in zones.items():
        expected = len(history) * _PICK_COUNT * len(zone_numbers) / _MAXIMUM
        score = max(0, expected - zone_counts[zone])
        for number in zone_numbers:
            scores[number] += score * 0.25 / len(zone_numbers)

    expected_odd = len(all_numbers) / 2
    odd_deviation = expected_odd - sum(number % 2 == 1 for number in all_numbers)
    for number in range(_MINIMUM, _MAXIMUM + 1):
        if number % 2 == 1:
            if odd_deviation > 0:
                scores[number] += 0.20 * (odd_deviation / expected_odd)
        elif odd_deviation < 0:
            scores[number] += 0.20 * (abs(odd_deviation) / expected_odd)
    midpoint = (_MINIMUM + _MAXIMUM) // 2
    expected_small = len(all_numbers) / 2
    small_deviation = expected_small - sum(number <= midpoint for number in all_numbers)
    for number in range(_MINIMUM, _MAXIMUM + 1):
        if number <= midpoint:
            if small_deviation > 0:
                scores[number] += 0.15 * (small_deviation / expected_small)
        elif small_deviation < 0:
            scores[number] += 0.15 * (abs(small_deviation) / expected_small)
    gaps: dict[int, int] = {}
    for number in range(_MINIMUM, _MAXIMUM + 1):
        gaps[number] = next(
            (index for index, draw in enumerate(history) if number in draw.numbers),
            len(history),
        )
    maximum_gap = max(gaps.values()) if gaps else 1
    for number in range(_MINIMUM, _MAXIMUM + 1):
        gap_score = gaps.get(number, 0) / maximum_gap if maximum_gap > 0 else 0
        scores[number] += gap_score * 0.10
    valid_scores = [(number, scores[number]) for number in range(_MINIMUM, _MAXIMUM + 1)]
    ranked = sorted(valid_scores, key=lambda item: item[1], reverse=True)
    return ticket(tuple(number for number, _ in ranked[:_PICK_COUNT]))


def _source_statistical_conditions(numbers: list[int]) -> bool:
    theoretical_min = _MINIMUM * _PICK_COUNT + _PICK_COUNT * (_PICK_COUNT - 1) / 2
    theoretical_max = _MAXIMUM * _PICK_COUNT - _PICK_COUNT * (_PICK_COUNT - 1) / 2
    ideal = (theoretical_min + theoretical_max) / 2
    allowed = (theoretical_max - theoretical_min) * 0.6
    if not ideal - allowed / 2 <= sum(numbers) <= ideal + allowed / 2:
        return False
    ordered = sorted(numbers)
    differences = {
        ordered[right] - ordered[left]
        for left in range(len(ordered))
        for right in range(left + 1, len(ordered))
    }
    ac = len(differences) - (len(numbers) - 1)
    minimum_ac = max(_PICK_COUNT - 1, int(_MAXIMUM * 0.15))
    maximum_ac = min(_PICK_COUNT * (_PICK_COUNT - 1) / 2, int(_MAXIMUM * 0.35))
    return (
        minimum_ac <= ac <= maximum_ac
        and abs(sum(number % 2 == 1 for number in numbers) - round(_PICK_COUNT / 2)) <= 3
        and max(numbers) - min(numbers) >= int(_MAXIMUM * 0.4)
        and len({number % 10 for number in numbers}) >= 3
    )


def _source_statistical(history: _History) -> _Ticket:
    """Use the source's default parameters and per-window random seed."""
    import numpy as np

    frequency = Counter(number for draw in history for number in draw.numbers)
    pool: list[int] = []
    for number in range(_MINIMUM, _MAXIMUM + 1):
        weight = int(np.power(max(1, frequency.get(number, 0)), 0.5) * 10)
        pool.extend([number] * weight)
    rng = random.Random(len(history))
    valid: list[list[int]] = []
    for _ in range(2000):
        if len(valid) >= 20:
            break
        combination: set[int] = set()
        while len(combination) < _PICK_COUNT:
            combination.add(rng.choice(pool))
        candidate = list(combination)
        if _source_statistical_conditions(candidate):
            valid.append(candidate)
    if not valid:
        return _source_frequency(history)
    best = max(valid, key=lambda candidate: sum(frequency.get(n, 0) for n in candidate))
    return ticket(best)


def _predict_mwsc(history: _History) -> P638FirstZoneTicketSet:
    # Fail explicitly if the optional numerical runtime is unavailable; the
    # donor-method exception handler below must not turn that into short tickets.
    import numpy as np

    _ = np.__version__
    consensus: Counter[int] = Counter()
    methods: tuple[Callable[[_History], _Ticket], ...] = (
        _source_statistical,
        _source_deviation,
        source_markov_ticket,
    )
    for window in (10, 20, 50, 100):
        sample = history[-window:]
        for method in methods:
            try:
                consensus.update(method(sample))
            except Exception:  # The original skips an individual failed engine method.
                continue
    for number in kill_numbers(history, 10):
        consensus[number] = -9999
    top = [number for number, _ in consensus.most_common(18)]
    if len(top) < 14:
        # The donor emits a short portfolio; do not invent replacement numbers.
        return ()
    return tuple(ticket(top[start:end]) for start, end in ((0, 6), (4, 10), (8, 14)))


MWSC_SOURCE_PARITY_V1 = P638StrategySpec(
    strategy_id="power_biglotto_mwsc_3bet__source_parity_v1",
    strategy_version="v1-source-default-numpy-p638",
    native_ticket_count=3,
    min_history=1,
    source_paths=(
        "src/lottolab/application/powerlotto_mwsc_source_parity.py",
        "src/lottolab/strategies/adapters/powerlotto_biglotto_core.py",
        "src/lottolab/strategies/adapters/powerlotto_source_v1.py",
        "src/lottolab/strategies/adapters/powerlotto_wave1.py",
        "src/lottolab/strategies/adapters/base.py",
        "src/lottolab/strategies/powerlotto_second_zone.py",
    ),
    provenance=(
        "Frozen tools/test_mwsc.py and UnifiedPredictionEngine default statistical settings; "
        "NumPy score arithmetic and original chronological caller, P638 first-zone bounds. "
        "Second-zone composition follows the existing P638 replay contract."
    ),
    _predictor=_predict_mwsc,
    source_native_closure_ticket_counts=(0,),
)
