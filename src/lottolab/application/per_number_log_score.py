"""Per-number log score of a strategy's tickets against uniform (plan task N7).

Win rates compare ticket sets; the log score asks a sharper question: do a
strategy's chosen numbers carry any information about which numbers are drawn?

Each period the tickets become a forecast ``q_n`` that number ``n`` is drawn:

    q_n = m * ((1 - w) / N + w * c_n / (m * K))

where ``N`` is the pool size, ``m`` the main numbers drawn, ``K`` the ticket
count, ``c_n`` how many tickets hold ``n`` and ``w`` a fixed weight (0.5, set
before looking at any result). The forecast sums to ``m`` like the draw, never
reaches 0 or 1, and reduces to the uniform ``m / N`` at ``w = 0``.

The period score is the Bernoulli log likelihood summed over the pool. The
difference from the uniform forecast's score is averaged over periods; its
standard error uses Newey-West (Bartlett kernel) so serial dependence does not
overstate precision. The Diebold-Mariano statistic ``mean / se`` gives a
one-sided p-value for "better than uniform", and Holm adjusts across every
strategy tested. Under a fair draw no strategy can beat uniform in
expectation, so this is a falsification test, not a ranking.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Final

DEFAULT_WEIGHT: Final = 0.5
Z_95_TWO_SIDED: Final = 1.959963984540054
SIGNIFICANCE: Final = 0.05


@dataclass(frozen=True, slots=True)
class NumberGame:
    lottery_type: str
    pool: int
    drawn: int


BIG_LOTTO: Final = NumberGame("BIG_LOTTO", 49, 6)
DAILY_539: Final = NumberGame("DAILY_539", 39, 5)
GAMES: Final = {game.lottery_type: game for game in (BIG_LOTTO, DAILY_539)}


def forecast(
    tickets: Sequence[Sequence[int]], game: NumberGame, weight: float = DEFAULT_WEIGHT
) -> tuple[float, ...]:
    """Probability that each number 1..pool is drawn, from the tickets."""
    if not tickets:
        raise ValueError("need at least one ticket")
    if not 0.0 <= weight < 1.0:
        raise ValueError("weight must be in [0, 1)")
    counts: Counter[int] = Counter()
    for ticket in tickets:
        if len(set(ticket)) != len(ticket) or any(not 1 <= n <= game.pool for n in ticket):
            raise ValueError(f"invalid ticket {tuple(ticket)!r}")
        counts.update(ticket)
    total = sum(counts.values())
    return tuple(
        game.drawn * ((1.0 - weight) / game.pool + weight * counts[number] / total)
        for number in range(1, game.pool + 1)
    )


def log_score(probabilities: Sequence[float], drawn: Sequence[int]) -> float:
    """Bernoulli log likelihood of the drawn numbers under per-number probabilities."""
    hit = set(drawn)
    return sum(
        math.log(p if number in hit else 1.0 - p) for number, p in enumerate(probabilities, start=1)
    )


def uniform_log_score(game: NumberGame) -> float:
    p = game.drawn / game.pool
    return game.drawn * math.log(p) + (game.pool - game.drawn) * math.log(1.0 - p)


def score_difference(
    tickets: Sequence[Sequence[int]],
    drawn: Sequence[int],
    game: NumberGame,
    weight: float = DEFAULT_WEIGHT,
) -> float:
    """One period's log score of the strategy minus that of the uniform forecast."""
    if len(set(drawn)) != game.drawn or any(not 1 <= n <= game.pool for n in drawn):
        raise ValueError(f"invalid draw {tuple(drawn)!r}")
    return log_score(forecast(tickets, game, weight), drawn) - uniform_log_score(game)


def newey_west_lag(periods: int) -> int:
    """Rule-of-thumb truncation lag floor(4 (n / 100) ** (2 / 9))."""
    return int(4 * (periods / 100) ** (2 / 9)) if periods > 0 else 0


def newey_west_variance(values: Sequence[float], lag: int | None = None) -> float:
    """Long-run variance of the mean's terms (Bartlett kernel), not divided by n."""
    count = len(values)
    if count < 2:
        raise ValueError("need at least two periods")
    lag = newey_west_lag(count) if lag is None else lag
    mean = sum(values) / count
    centred = [value - mean for value in values]
    variance = sum(x * x for x in centred) / count
    for k in range(1, min(lag, count - 1) + 1):
        covariance = sum(centred[t] * centred[t - k] for t in range(k, count)) / count
        variance += 2.0 * (1.0 - k / (lag + 1)) * covariance
    return max(variance, 0.0)


def _upper_normal_tail(z: float) -> float:
    return 0.5 * math.erfc(z / math.sqrt(2.0))


@dataclass(frozen=True, slots=True)
class LogScoreResult:
    strategy_id: str
    strategy_version: str
    ticket_count: int
    periods: int
    mean_difference: float
    standard_error: float
    lag: int
    p_value: float
    p_holm: float | None = None

    @property
    def ci_low(self) -> float:
        return self.mean_difference - Z_95_TWO_SIDED * self.standard_error

    @property
    def ci_high(self) -> float:
        return self.mean_difference + Z_95_TWO_SIDED * self.standard_error

    @property
    def dm_statistic(self) -> float:
        if self.standard_error == 0.0:
            return 0.0
        return self.mean_difference / self.standard_error

    @property
    def significant(self) -> bool:
        return self.p_holm is not None and self.p_holm < SIGNIFICANCE


def evaluate(
    strategy_id: str,
    strategy_version: str,
    ticket_count: int,
    differences: Sequence[float],
) -> LogScoreResult:
    """Mean difference, Newey-West standard error and one-sided DM p-value."""
    count = len(differences)
    lag = newey_west_lag(count)
    error = math.sqrt(newey_west_variance(differences, lag) / count)
    mean = sum(differences) / count
    p_value = (0.0 if mean > 0 else 1.0) if error == 0.0 else _upper_normal_tail(mean / error)
    return LogScoreResult(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        ticket_count=ticket_count,
        periods=count,
        mean_difference=mean,
        standard_error=error,
        lag=lag,
        p_value=p_value,
    )


def holm_adjust(p_values: Sequence[float]) -> tuple[float, ...]:
    """Holm step-down adjusted p-values, in the input order."""
    count = len(p_values)
    order = sorted(range(count), key=lambda index: p_values[index])
    adjusted = [0.0] * count
    running = 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (count - rank) * p_values[index]))
        adjusted[index] = running
    return tuple(adjusted)


def with_holm(results: Sequence[LogScoreResult]) -> list[LogScoreResult]:
    """The same results with Holm-adjusted p-values across all of them."""
    adjusted = holm_adjust([result.p_value for result in results])
    return [replace(result, p_holm=p) for result, p in zip(results, adjusted, strict=True)]
