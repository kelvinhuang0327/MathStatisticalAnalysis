"""Sequential, anytime-valid monitoring of draw fairness (task T18).

The chi-square tests of N9 look at a fixed history once. This module watches
the draws one by one and keeps a running *e-value*: the wealth of a bettor who,
before each draw, bets that the numbers that have come up more often (over the
whole history, or over the last ``window`` draws) will come up again.

Under fair draws (every k-number set equally likely) each bet pays 1 on
average, so by Ville's inequality the chance that the wealth *ever* reaches
``1 / alpha`` is at most ``alpha``. With ``alpha = 0.05`` the alarm level is 20,
and the history can be checked after every draw without inflating the error.

The bet before draw t is a distribution over k-number sets with
``Q(S) proportional to prod_{i in S} w_i``, where ``w_i`` is number i's smoothed
count. ``Q(S) / P0(S) = C(n, k) * prod w_i / e_k(w)`` with ``e_k`` the k-th
elementary symmetric polynomial, so the bet is exactly fair under the null. The
reported e-value is the average over several bettors (different smoothing and
windows), which is again an e-process.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

DEFAULT_ALPHA: Final = 0.05
DEFAULT_SMOOTHING: Final = (10.0, 100.0, 1000.0)
DEFAULT_WINDOWS: Final = (None, 100)


@dataclass(frozen=True, slots=True)
class Bettor:
    smoothing: float
    window: int | None  # None: the whole history so far

    @property
    def label(self) -> str:
        span = "全期" if self.window is None else f"近 {self.window} 期"
        return f"{span}熱號,平滑 {self.smoothing:g}"


def log_elementary_symmetric(log_weights: Sequence[float], k: int) -> float:
    """log e_k(w) for positive weights given as logs, by the standard DP."""
    if not 0 <= k <= len(log_weights):
        raise ValueError("k must be between 0 and the number of weights")
    shift = max(log_weights) if log_weights else 0.0
    weights = [math.exp(value - shift) for value in log_weights]
    table = [1.0] + [0.0] * k
    for weight in weights:
        for j in range(k, 0, -1):
            table[j] += table[j - 1] * weight
    return math.log(table[k]) + k * shift


def log_bet_ratio(counts: Sequence[float], drawn: Sequence[int], smoothing: float) -> float:
    """log Q(S)/P0(S) for the drawn set S given each number's past count."""
    n = len(counts)
    k = len(drawn)
    log_weights = [math.log(count + smoothing) for count in counts]
    return (
        math.log(math.comb(n, k))
        + sum(log_weights[number - 1] for number in drawn)
        - log_elementary_symmetric(log_weights, k)
    )


@dataclass(frozen=True, slots=True)
class FairnessPoint:
    draw_index: int
    draw_date: date
    log_e: float


@dataclass(frozen=True, slots=True)
class FairnessReport:
    pool_size: int
    drawn: int
    draws: int
    first_date: date
    last_date: date
    alpha: float
    final_e: float
    max_e: float
    max_at: date
    first_alarm: date | None
    bettors: tuple[tuple[str, float, float], ...]  # label, final e, max e
    year_end: tuple[tuple[int, float], ...]  # year, running e at the year's last draw

    @property
    def threshold(self) -> float:
        return 1.0 / self.alpha

    @property
    def alarm(self) -> bool:
        return self.first_alarm is not None


def _log_mean_exp(values: Sequence[float]) -> float:
    top = max(values)
    return top + math.log(sum(math.exp(value - top) for value in values) / len(values))


def monitor(
    history: Sequence[tuple[date, Sequence[int]]],
    pool_size: int,
    drawn: int,
    *,
    alpha: float = DEFAULT_ALPHA,
    smoothing: Sequence[float] = DEFAULT_SMOOTHING,
    windows: Sequence[int | None] = DEFAULT_WINDOWS,
) -> FairnessReport:
    """Run the e-process over ``history`` (sorted by date) and summarise it."""
    if not 0.0 < alpha < 1.0:
        raise ValueError("alpha must be in (0, 1)")
    if not history:
        raise ValueError("no draws")
    if any(value <= 0 for value in smoothing) or not smoothing:
        raise ValueError("smoothing values must be positive")
    if any(window is not None and window < 1 for window in windows) or not windows:
        raise ValueError("windows must be positive or None")
    ordered = sorted(history, key=lambda item: item[0])
    for _, numbers in ordered:
        if len(numbers) != drawn or len(set(numbers)) != drawn:
            raise ValueError(f"every draw needs {drawn} different numbers")
        if any(not 1 <= number <= pool_size for number in numbers):
            raise ValueError(f"numbers must be between 1 and {pool_size}")
    bettors = [Bettor(value, window) for window in windows for value in smoothing]
    log_wealth = [0.0] * len(bettors)
    best = [0.0] * len(bettors)
    totals = [0] * pool_size
    log_threshold = math.log(1.0 / alpha)
    running = 0.0
    max_log = 0.0
    max_at = ordered[0][0]
    first_alarm: date | None = None
    year_end: dict[int, float] = {}
    for index, (draw_date, numbers) in enumerate(ordered):
        window_counts: dict[int | None, Sequence[float]] = {None: totals}
        for window in windows:
            if window is not None and window not in window_counts:
                recent = [0] * pool_size
                for _, past in ordered[max(0, index - window) : index]:
                    for number in past:
                        recent[number - 1] += 1
                window_counts[window] = recent
        for position, bettor in enumerate(bettors):
            counts = window_counts[bettor.window]
            log_wealth[position] += log_bet_ratio(counts, numbers, bettor.smoothing)
            best[position] = max(best[position], log_wealth[position])
        for number in numbers:
            totals[number - 1] += 1
        running = _log_mean_exp(log_wealth)
        if running > max_log:
            max_log, max_at = running, draw_date
        if first_alarm is None and running >= log_threshold:
            first_alarm = draw_date
        year_end[draw_date.year] = math.exp(running)
    return FairnessReport(
        pool_size=pool_size,
        drawn=drawn,
        draws=len(ordered),
        first_date=ordered[0][0],
        last_date=ordered[-1][0],
        alpha=alpha,
        final_e=math.exp(running),
        max_e=math.exp(max_log),
        max_at=max_at,
        first_alarm=first_alarm,
        bettors=tuple(
            (bettor.label, math.exp(log_wealth[i]), math.exp(best[i]))
            for i, bettor in enumerate(bettors)
        ),
        year_end=tuple(sorted(year_end.items())),
    )
