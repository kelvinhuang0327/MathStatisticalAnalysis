"""Source-parity orthogonal strategy using the existing scalar pocketfft port."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import math

from lottolab.strategies.adapters.biglotto_quad_strike import _pocketfft_real_packed
from lottolab.strategies.adapters.powerlotto_wave1 import (
    P638FirstZoneTicketSet,
    P638HistoryRow,
    _acb_scores,
    _cold_ticket,
    _markov_ticket,
    _midfreq_scores,
    _ranked_ticket,
)


def _simd_magnitude(real: float, imag: float) -> float:
    larger, smaller = abs(real), abs(imag)
    if larger < smaller:
        larger, smaller = smaller, larger
    if larger == 0.0:
        return 0.0
    ratio = smaller / larger
    return larger * math.sqrt(math.fma(ratio, ratio, 1.0))


def _fourier_scores(history: tuple[P638HistoryRow, ...]) -> dict[int, float]:
    recent = history[-500:]
    size = len(recent)
    if size < 10:
        return {number: 0.0 for number in range(1, 39)}
    scores: dict[int, float] = {}
    for number in range(1, 39):
        raw = [float(number in row.numbers) for row in recent]
        if sum(raw) < 2:
            scores[number] = 0.0
            continue
        mean = sum(raw) / size
        packed = _pocketfft_real_packed(tuple(value - mean for value in raw))
        powers = [0.0]
        for index in range(1, size // 2 + 1):
            real = packed[2 * index - 1]
            imag = 0.0 if 2 * index >= size else packed[2 * index]
            powers.append(_simd_magnitude(real, imag) ** 2)
        dominant = max(range(1, len(powers)), key=lambda index: powers[index])
        period = 1.0 / (dominant / size)
        last_hit = max(index for index, value in enumerate(raw) if value)
        gap = (size - 1) - last_hit
        scores[number] = 1.0 / (abs(gap - period) + 1.0)
    return scores


def predict(history: tuple[P638HistoryRow, ...]) -> P638FirstZoneTicketSet:
    return (
        _ranked_ticket(_midfreq_scores(history)),
        _ranked_ticket(_fourier_scores(history)),
        _cold_ticket(history, 100),
        _markov_ticket(history, 30),
        _ranked_ticket(_acb_scores(history)),
    )
