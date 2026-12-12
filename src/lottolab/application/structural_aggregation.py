"""Hedge over structural ("_layout") variants next to Hedge over originals (task T21).

T20 showed that following Hedge weights over the strategies does not beat random
tickets by more than chance. The structural variant of a portfolio keeps the
strategy's preferred numbers but moves them onto the best-known K-ticket layout,
so its exact win probability is never lower than the original's. This module
runs Hedge twice on the same draws, once over the originals and once over their
structural variants, and reports:

* the realised gain over random tickets of each run, and their paired per-draw
  difference with its t value;
* the *exact* gain of each run (the weighted exact win probability minus the
  random baseline), which has no luck of the draw in it.

``structural_ok`` is the plan's target: the structural run's exact gain is at
least the original run's. Wins count any official prize (含普獎) for Big Lotto
and any prize for 今彩539, as the official ranking does. Nothing here changes
the official ranking.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from typing import Final

from lottolab.application.biglotto_best_layout import remap_onto_layout
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    LayoutChoice,
    best_known_layout,
)
from lottolab.application.online_aggregation import AggregationResult, hedge
from lottolab.application.replay_official_ranking import iid_period_probability, score_period
from lottolab.application.spa_stepm import StrategySeries
from lottolab.application.t539_structural_variants import t539_structural_variant
from lottolab.research.b649_any_prize_fast_dp import covered_outcomes

BIG_LOTTO_OUTCOMES: Final = 601_304_088  # C(49,6) main draws x 43 special numbers
SUPPORTED_LOTTERIES: Final = ("BIG_LOTTO", "DAILY_539")

type Portfolio = tuple[tuple[int, ...], ...]


@dataclass(frozen=True, slots=True)
class Period:
    draw_id: str
    tickets: Portfolio
    winning_main: tuple[int, ...]
    winning_special: int | None = None


@dataclass(frozen=True, slots=True)
class StrategyPeriods:
    """One strategy's tickets per draw at its usual ticket count."""

    name: str
    ticket_count: int
    periods: tuple[Period, ...]


@dataclass(frozen=True, slots=True)
class StructuralAggregationResult:
    ticket_count: int
    strategies: int
    periods: int
    original: AggregationResult
    structural: AggregationResult
    paired_gain_pp: float  # structural minus original realised Hedge gain, per draw
    paired_t_stat: float

    @property
    def exact_difference_pp(self) -> float:
        assert self.original.exact_gain_pp is not None
        assert self.structural.exact_gain_pp is not None
        return self.structural.exact_gain_pp - self.original.exact_gain_pp

    @property
    def structural_ok(self) -> bool:
        return self.exact_difference_pp >= 0.0


def _sorted_portfolio(tickets: Sequence[Sequence[int]]) -> Portfolio:
    return tuple(sorted(tuple(sorted(ticket)) for ticket in tickets))


@cache
def _big_lotto_exact(portfolio: Portfolio) -> Fraction:
    return Fraction(covered_outcomes(portfolio), BIG_LOTTO_OUTCOMES)


@cache
def _big_lotto_layout(ticket_count: int) -> LayoutChoice | None:
    return best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)


@cache
def _structural(lottery: str, portfolio: Portfolio) -> tuple[Portfolio, Fraction, Fraction]:
    if lottery == "DAILY_539":
        variant = t539_structural_variant("strategy", portfolio)
        return variant.tickets, variant.original_probability, variant.structural_probability
    if lottery != "BIG_LOTTO":
        raise ValueError(f"unsupported lottery: {lottery}")
    original = _big_lotto_exact(_sorted_portfolio(portfolio))
    choice = _big_lotto_layout(len(portfolio))
    if choice is None:
        raise ValueError(f"no known layout for {len(portfolio)} tickets")
    if original >= choice.probability:
        return portfolio, original, original
    remapped = tuple(tuple(ticket) for ticket in remap_onto_layout(portfolio, choice.tickets))
    return remapped, original, _big_lotto_exact(_sorted_portfolio(remapped))


def structural_portfolio(
    lottery: str, tickets: Sequence[Sequence[int]]
) -> tuple[Portfolio, Fraction, Fraction]:
    """The structural tickets and the exact win probabilities of original and variant.

    The variant is never worse: when the original already reaches the best-known
    layout's probability, it is kept as it is.
    """
    # Keep the given order: the remap breaks ties by where a number first appears.
    return _structural(lottery, tuple(tuple(ticket) for ticket in tickets))


@dataclass(frozen=True, slots=True)
class PairedSeries:
    original: StrategySeries
    structural: StrategySeries
    original_exact: dict[str, float]
    structural_exact: dict[str, float]


def paired_series(lottery: str, item: StrategyPeriods) -> PairedSeries | str:
    """Wins and exact probabilities of a strategy and its variant, or why it is left out."""
    probability = iid_period_probability(lottery, item.ticket_count)
    if probability is None:
        return f"{item.ticket_count} 注沒有隨機基準"
    original_wins: dict[str, bool] = {}
    structural_wins: dict[str, bool] = {}
    original_exact: dict[str, float] = {}
    structural_exact: dict[str, float] = {}
    for period in item.periods:
        try:
            tickets, p_original, p_structural = structural_portfolio(lottery, period.tickets)
        except ValueError as exc:
            return str(exc)
        won = score_period(lottery, period.tickets, period.winning_main, period.winning_special)
        won_structural = score_period(lottery, tickets, period.winning_main, period.winning_special)
        if won is None or won_structural is None:
            continue
        original_wins[period.draw_id] = won
        structural_wins[period.draw_id] = won_structural
        original_exact[period.draw_id] = float(p_original)
        structural_exact[period.draw_id] = float(p_structural)
    if not original_wins:
        return "沒有可評分的期"
    baseline = float(probability)
    return PairedSeries(
        original=StrategySeries(item.name, item.ticket_count, baseline, original_wins),
        structural=StrategySeries(
            item.name + "_layout", item.ticket_count, baseline, structural_wins
        ),
        original_exact=original_exact,
        structural_exact=structural_exact,
    )


def _paired_t(differences: Sequence[float]) -> float:
    count = len(differences)
    mean = sum(differences) / count
    variance = sum((value - mean) ** 2 for value in differences) / (count - 1)
    return 0.0 if variance == 0 else mean / math.sqrt(variance / count)


def compare(
    pairs: Sequence[PairedSeries], *, learning_rate: float | None = None
) -> StructuralAggregationResult:
    """Hedge over originals and over variants of strategies sharing one ticket count."""
    original = hedge(
        [pair.original for pair in pairs],
        learning_rate=learning_rate,
        exact=[pair.original_exact for pair in pairs],
    )
    structural = hedge(
        [pair.structural for pair in pairs],
        learning_rate=original.learning_rate,
        exact=[pair.structural_exact for pair in pairs],
    )
    if original.draws != structural.draws:
        raise ValueError("original and structural runs must cover the same draws")
    differences = [s - o for o, s in zip(original.draw_gains, structural.draw_gains, strict=True)]
    return StructuralAggregationResult(
        ticket_count=original.ticket_count,
        strategies=original.strategies,
        periods=original.periods,
        original=original,
        structural=structural,
        paired_gain_pp=sum(differences) / len(differences) * 100,
        paired_t_stat=_paired_t(differences),
    )


def compare_by_ticket_count(
    lottery: str, items: Sequence[StrategyPeriods], *, coverage: float = 0.8
) -> tuple[list[StructuralAggregationResult], list[tuple[str, str]]]:
    """Run ``compare`` once per ticket count with two or more long-enough strategies."""
    if lottery not in SUPPORTED_LOTTERIES:
        raise ValueError(f"unsupported lottery: {lottery}")
    if not 0.0 < coverage <= 1.0:
        raise ValueError("coverage must be in (0, 1]")
    skipped: list[tuple[str, str]] = []
    groups: dict[int, list[PairedSeries]] = {}
    for item in items:
        pair = paired_series(lottery, item)
        if isinstance(pair, str):
            skipped.append((item.name, pair))
        else:
            groups.setdefault(item.ticket_count, []).append(pair)
    results: list[StructuralAggregationResult] = []
    for ticket_count, members in sorted(groups.items()):
        longest = max(len(pair.original.wins) for pair in members)
        kept = [pair for pair in members if len(pair.original.wins) >= coverage * longest]
        skipped.extend(
            (
                pair.original.name,
                f"只有 {len(pair.original.wins)} 期,少於同注數最長 {longest} 期的 {coverage:.0%}",
            )
            for pair in members
            if len(pair.original.wins) < coverage * longest
        )
        if len(kept) < 2:
            skipped.extend((pair.original.name, f"{ticket_count} 注只有一個策略") for pair in kept)
            continue
        try:
            results.append(compare(kept))
        except ValueError as exc:
            skipped.extend((pair.original.name, f"{ticket_count} 注:{exc}") for pair in kept)
    return results, skipped
