"""Are the drawn numbers uniform? Per-number chi-square checks (plan task N9).

Every strategy that "favours" some numbers bets that the draw is not uniform.
This module tests that directly on the draw history, for the whole history,
for equal segments and for each calendar year.

For ``n`` draws of ``m`` numbers from ``1..N`` each number is expected
``E = n m / N`` times. Because a draw has no repeats, the counts are
negatively correlated, so the Pearson sum is rescaled:

    T = (N - 1) / (N - m) * sum_k (c_k - E) ** 2 / E  ~  chi-square(N - 1)

Under a uniform draw the segment and year p-values are themselves uniform on
(0, 1); a Kolmogorov-Smirnov test checks that, and Holm adjusts the smallest.
Only main numbers are tested (Big Lotto's special number is drawn from the
remaining 43 and is left out).
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

SIGNIFICANCE: Final = 0.05


@dataclass(frozen=True, slots=True)
class Pool:
    lottery_type: str
    size: int
    drawn: int


POOLS: Final = {
    "BIG_LOTTO": Pool("BIG_LOTTO", 49, 6),
    "DAILY_539": Pool("DAILY_539", 39, 5),
}


def _regularized_upper_gamma(a: float, x: float) -> float:
    """Q(a, x) = Gamma(a, x) / Gamma(a), by series or continued fraction."""
    if x < 0 or a <= 0:
        raise ValueError("need a > 0 and x >= 0")
    if x == 0:
        return 1.0
    log_prefactor = a * math.log(x) - x - math.lgamma(a)
    if x < a + 1:
        term = total = 1.0 / a
        denominator = a
        for _ in range(10_000):
            denominator += 1
            term *= x / denominator
            total += term
            if abs(term) < abs(total) * 1e-15:
                break
        return max(0.0, 1.0 - total * math.exp(log_prefactor))
    tiny = 1e-300
    b = x + 1 - a
    c = 1 / tiny
    d = 1 / b
    h = d
    for i in range(1, 10_000):
        an = -i * (i - a)
        b += 2
        d = an * d + b
        d = tiny if abs(d) < tiny else d
        c = b + an / c
        c = tiny if abs(c) < tiny else c
        d = 1 / d
        step = d * c
        h *= step
        if abs(step - 1) < 1e-15:
            break
    return min(1.0, h * math.exp(log_prefactor))


def chi_square_sf(statistic: float, degrees: int) -> float:
    """P(X >= statistic) for X ~ chi-square(degrees)."""
    if degrees <= 0:
        raise ValueError("degrees must be positive")
    return _regularized_upper_gamma(degrees / 2, max(statistic, 0.0) / 2)


@dataclass(frozen=True, slots=True)
class UniformityTest:
    label: str
    draws: int
    statistic: float
    degrees: int
    p_value: float
    most_frequent: tuple[int, int]
    least_frequent: tuple[int, int]

    @property
    def deviates(self) -> bool:
        return self.p_value < SIGNIFICANCE


def chi_square_test(label: str, draws: Sequence[Sequence[int]], pool: Pool) -> UniformityTest:
    if not draws:
        raise ValueError("need at least one draw")
    counts: Counter[int] = Counter()
    for numbers in draws:
        if len(set(numbers)) != pool.drawn or any(not 1 <= n <= pool.size for n in numbers):
            raise ValueError(f"invalid draw {tuple(numbers)!r}")
        counts.update(numbers)
    expected = len(draws) * pool.drawn / pool.size
    pearson = sum((counts[k] - expected) ** 2 for k in range(1, pool.size + 1)) / expected
    statistic = (pool.size - 1) / (pool.size - pool.drawn) * pearson
    ordered = sorted(range(1, pool.size + 1), key=lambda k: (-counts[k], k))
    return UniformityTest(
        label=label,
        draws=len(draws),
        statistic=statistic,
        degrees=pool.size - 1,
        p_value=chi_square_sf(statistic, pool.size - 1),
        most_frequent=(ordered[0], counts[ordered[0]]),
        least_frequent=(ordered[-1], counts[ordered[-1]]),
    )


def kolmogorov_sf(statistic: float, sample_size: int) -> float:
    """Asymptotic P(D_n >= statistic) for the one-sample KS test (Stephens' correction)."""
    if sample_size <= 0:
        raise ValueError("sample_size must be positive")
    root = math.sqrt(sample_size)
    t = (root + 0.12 + 0.11 / root) * statistic
    if t <= 0:
        return 1.0
    total = sum((-1) ** (j - 1) * math.exp(-2 * j * j * t * t) for j in range(1, 101))
    return min(1.0, max(0.0, 2 * total))


def ks_uniform(p_values: Sequence[float]) -> tuple[float, float]:
    """KS statistic and p-value of the p-values against Uniform(0, 1)."""
    ordered = sorted(p_values)
    n = len(ordered)
    if n == 0:
        raise ValueError("need at least one p-value")
    statistic = max(max((i + 1) / n - p, p - i / n) for i, p in enumerate(ordered))
    return statistic, kolmogorov_sf(statistic, n)


def holm_minimum(p_values: Sequence[float]) -> float:
    """Holm-adjusted value of the smallest p-value (= Bonferroni for the minimum)."""
    return min(1.0, len(p_values) * min(p_values)) if p_values else 1.0


@dataclass(frozen=True, slots=True)
class GroupSummary:
    name: str
    tests: tuple[UniformityTest, ...]
    ks_statistic: float
    ks_p_value: float
    below_significance: int
    holm_min_p: float

    @property
    def expected_below(self) -> float:
        return SIGNIFICANCE * len(self.tests)

    @property
    def deviates(self) -> bool:
        return self.ks_p_value < SIGNIFICANCE or self.holm_min_p < SIGNIFICANCE


def summarise(name: str, tests: Sequence[UniformityTest]) -> GroupSummary:
    p_values = [test.p_value for test in tests]
    statistic, p_value = ks_uniform(p_values)
    return GroupSummary(
        name=name,
        tests=tuple(tests),
        ks_statistic=statistic,
        ks_p_value=p_value,
        below_significance=sum(p < SIGNIFICANCE for p in p_values),
        holm_min_p=holm_minimum(p_values),
    )


@dataclass(frozen=True, slots=True)
class UniformityReport:
    lottery_type: str
    first_date: date
    last_date: date
    full: UniformityTest
    segments: GroupSummary
    years: GroupSummary

    @property
    def deviates(self) -> bool:
        return self.full.deviates or self.segments.deviates or self.years.deviates


def uniformity_report(
    pool: Pool,
    history: Sequence[tuple[date, Sequence[int]]],
    segments: int = 10,
    min_year_draws: int = 50,
) -> UniformityReport:
    """Full-history, equal-segment and per-year tests of one lottery's draws."""
    if segments < 2:
        raise ValueError("need at least two segments")
    if len(history) < segments:
        raise ValueError("fewer draws than segments")
    ordered = sorted(history, key=lambda item: item[0])
    numbers = [draw for _, draw in ordered]
    full = chi_square_test("全期", numbers, pool)
    size = len(numbers)
    segment_tests = [
        chi_square_test(
            f"第 {index + 1} 段",
            numbers[index * size // segments : (index + 1) * size // segments],
            pool,
        )
        for index in range(segments)
    ]
    by_year: dict[int, list[Sequence[int]]] = {}
    for day, draw in ordered:
        by_year.setdefault(day.year, []).append(draw)
    year_tests = [
        chi_square_test(str(year), draws, pool)
        for year, draws in sorted(by_year.items())
        if len(draws) >= min_year_draws
    ]
    if not year_tests:
        raise ValueError(f"no year has {min_year_draws} or more draws")
    return UniformityReport(
        lottery_type=pool.lottery_type,
        first_date=ordered[0][0],
        last_date=ordered[-1][0],
        full=full,
        segments=summarise("等分段", segment_tests),
        years=summarise("年度", year_tests),
    )
