"""Bit-exact equivalence tests for the sparse Evolution Fourier path."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import math
import random
import struct

import pytest

from lottolab.strategies.adapters import biglotto_batch16 as module


def _dense_fourier_phase(
    draws: list[list[int]], top_k: int
) -> tuple[list[list[float]], list[list[float]]]:
    """Frozen dense implementation used as an independent regression oracle."""
    bmat = module._evo_build_binary_matrix(draws)
    n = len(draws)
    phases = [[0.0] * top_k for _ in range(module._MAX_NUM)]
    magnitudes = [[0.0] * top_k for _ in range(module._MAX_NUM)]
    max_bin = n // 2
    if n == 0 or max_bin < 1:
        return phases, magnitudes

    cos_table = [[0.0] * n for _ in range(max_bin + 1)]
    sin_table = [[0.0] * n for _ in range(max_bin + 1)]
    for k in range(1, max_bin + 1):
        angle_step = 2.0 * math.pi * k / n
        for t in range(n):
            angle = angle_step * t
            cos_table[k][t] = math.cos(angle)
            sin_table[k][t] = math.sin(angle)

    for j in range(module._MAX_NUM):
        series = [float(bmat[t][j]) for t in range(n)]
        bin_real = [0.0] * (max_bin + 1)
        bin_imag = [0.0] * (max_bin + 1)
        bin_mag = [0.0] * (max_bin + 1)
        for k in range(1, max_bin + 1):
            cos_row = cos_table[k]
            sin_row = sin_table[k]
            real = sum(series[t] * cos_row[t] for t in range(n))
            imag = -sum(series[t] * sin_row[t] for t in range(n))
            bin_real[k] = real
            bin_imag[k] = imag
            bin_mag[k] = math.hypot(real, imag)
        ranked_bins = sorted(range(1, max_bin + 1), key=lambda k: bin_mag[k])
        ranked_bins = ranked_bins[-top_k:]
        ranked_bins.reverse()
        for ki, k in enumerate(ranked_bins):
            phases[j][ki] = math.atan2(bin_imag[k], bin_real[k])
            magnitudes[j][ki] = bin_mag[k]
    return phases, magnitudes


def _bits(rows: list[list[float]]) -> tuple[tuple[bytes, ...], ...]:
    return tuple(tuple(struct.pack("!d", value) for value in row) for row in rows)


def _histories() -> list[list[list[int]]]:
    rng = random.Random(20261215)
    return [
        [],
        [[1, 2, 3, 4, 5, 6]],
        [[1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6]],
        [[1, 2, 3, 4, 5, 6], [7, 8, 9, 10, 11, 12], [1, 7, 13, 19, 25, 31]],
        [[number for number in range(1, 7)] for _ in range(9)],
        [[1, 1, 2, 3, 4, 5], [2, 6, 7, 8, 9, 10], [1, 11, 12, 13, 14, 15]],
        [sorted(rng.sample(range(1, 50), 6)) for _ in range(17)],
        [[1, 2, 3, 4, 5, 6] if index % 2 else [44, 45, 46, 47, 48, 49] for index in range(24)],
    ]


@pytest.mark.parametrize("top_k", [1, 2, 3, 5])
@pytest.mark.parametrize("draws", _histories())
def test_sparse_fourier_is_bit_exact_to_dense_reference(
    draws: list[list[int]], top_k: int
) -> None:
    expected_phases, expected_magnitudes = _dense_fourier_phase(draws, top_k)
    actual_phases, actual_magnitudes = module._evo_fourier_phase(draws, top_k)

    assert _bits(actual_phases) == _bits(expected_phases)
    assert _bits(actual_magnitudes) == _bits(expected_magnitudes)


@pytest.mark.parametrize("top_k", [1, 2, 3, 5])
@pytest.mark.parametrize("draws", _histories())
def test_fourier_cycle_prediction_is_identical_to_dense_reference(
    draws: list[list[int]], top_k: int
) -> None:
    phases, magnitudes = _dense_fourier_phase(draws, top_k)
    scores = [0.0] * module._MAX_NUM
    for j in range(module._MAX_NUM):
        for k in range(top_k):
            scores[j] += magnitudes[j][k] * max(0.0, math.cos(phases[j][k]))
    expected = sorted(range(module._MAX_NUM), key=lambda index: scores[index])[-6:]
    expected_ticket = sorted(index + 1 for index in expected)

    assert module._FourierCycleStrategy(top_k).predict(draws) == expected_ticket
