"""Which historical strategies beat chance once every test is counted (plan task B2).

The packaged multi-ticket records hold, for each strategy, ticket count and
history window, how many backtest draws won any official prize (普獎
included). Testing ~130 strategies at four ticket counts means hundreds of
tests, so a handful of "significant" results are expected from luck alone.
This module tests each one against two exact no-skill baselines and adjusts
for the number of tests:

* ``random``: the same number of independent random tickets. Beating it can
  come from layout alone (structural gain), which needs no prediction.
* ``best_known_layout``: the best-known layout with the same ticket count.
  No choice of numbers can beat a layout's own probability under a fair draw,
  so beating this baseline is the evidence that would point to prediction.

Holm controls the family-wise error rate under any dependence between tests
(all strategies share the same draws); Benjamini-Hochberg controls the false
discovery rate and is shown as the less strict view.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    best_known_layout,
    random_win_probability,
)
from lottolab.application.biglotto_multi_ticket_records import (
    B649HistoryWindow,
    B649MultiTicketRecord,
    B649MultiTicketRecordDataset,
)
from lottolab.application.win_rate_reliability import binomial_upper_tail

type Baseline = Literal["random", "best_known_layout"]
BASELINES: tuple[Baseline, ...] = ("random", "best_known_layout")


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


def benjamini_hochberg_adjust(p_values: Sequence[float]) -> tuple[float, ...]:
    """Benjamini-Hochberg step-up adjusted p-values (q-values), in input order."""
    count = len(p_values)
    order = sorted(range(count), key=lambda index: p_values[index], reverse=True)
    adjusted = [0.0] * count
    running = 1.0
    for position, index in enumerate(order):
        rank = count - position
        running = min(running, p_values[index] * count / rank)
        adjusted[index] = min(1.0, running)
    return tuple(adjusted)


@dataclass(frozen=True, slots=True)
class StrategyWinRate:
    """Any-prize wins of one strategy at one ticket count and window."""

    strategy_id: str
    method_family: str
    ticket_count: int
    successes: int
    trials: int

    @property
    def rate(self) -> float:
        return self.successes / self.trials


@dataclass(frozen=True, slots=True)
class ComparisonResult:
    """One strategy tested against one baseline, with adjusted p-values."""

    entry: StrategyWinRate
    baseline: Baseline
    baseline_probability: Fraction
    p_value: float
    holm_p_value: float
    bh_q_value: float

    @property
    def gain(self) -> float:
        return self.entry.rate - float(self.baseline_probability)


def collect_win_rates(
    dataset: B649MultiTicketRecordDataset,
    window: B649HistoryWindow = B649HistoryWindow.FULL,
) -> tuple[StrategyWinRate, ...]:
    """One entry per strategy and ticket count; aliases and gaps are skipped.

    Any-prize counts do not depend on the success criterion, so the first
    complete record per (strategy, ticket count) is used.
    """
    seen: set[tuple[str, int]] = set()
    entries: list[StrategyWinRate] = []
    for record in dataset.records:
        if record.window != window or record.duplicate_alias_target is not None:
            continue
        key = (record.strategy_id, record.prefix_count)
        if key in seen or not _complete(record):
            continue
        seen.add(key)
        assert record.official_any_prize_count is not None
        assert record.effective_backtest_draw_count is not None
        entries.append(
            StrategyWinRate(
                strategy_id=record.strategy_id,
                method_family=record.method_family,
                ticket_count=record.prefix_count,
                successes=record.official_any_prize_count,
                trials=record.effective_backtest_draw_count,
            )
        )
    return tuple(sorted(entries, key=lambda item: (item.ticket_count, item.strategy_id)))


def _complete(record: B649MultiTicketRecord) -> bool:
    return (
        record.official_any_prize_count is not None
        and record.effective_backtest_draw_count is not None
        and record.effective_backtest_draw_count > 0
        and record.window_complete is True
    )


def baseline_probability(baseline: Baseline, ticket_count: int) -> Fraction | None:
    """Exact per-draw any-prize probability of the baseline, if one is known."""
    if baseline == "random":
        return random_win_probability(OFFICIAL_ANY_PRIZE, ticket_count)
    choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
    return None if choice is None else choice.probability


def compare_against_baseline(
    entries: Sequence[StrategyWinRate], baseline: Baseline
) -> tuple[ComparisonResult, ...]:
    """One-sided exact binomial tests, adjusted over every entry with a baseline."""
    tested: list[tuple[StrategyWinRate, Fraction, float]] = []
    for entry in entries:
        probability = baseline_probability(baseline, entry.ticket_count)
        if probability is None:
            continue
        p_value = binomial_upper_tail(entry.successes, entry.trials, float(probability))
        tested.append((entry, probability, p_value))
    raw = [p_value for _, _, p_value in tested]
    holm = holm_adjust(raw)
    bh = benjamini_hochberg_adjust(raw)
    return tuple(
        ComparisonResult(
            entry=entry,
            baseline=baseline,
            baseline_probability=probability,
            p_value=p_value,
            holm_p_value=holm[index],
            bh_q_value=bh[index],
        )
        for index, (entry, probability, p_value) in enumerate(tested)
    )


@dataclass(frozen=True, slots=True)
class BaselineSummary:
    baseline: Baseline
    tests: int
    raw_significant: int
    holm_significant: int
    bh_significant: int
    expected_false_positives: float
    best: tuple[ComparisonResult, ...]


def summarize(
    results: Sequence[ComparisonResult], alpha: float = 0.05, top: int = 5
) -> BaselineSummary | None:
    if not results:
        return None
    ranked = sorted(results, key=lambda item: (item.p_value, -item.gain))
    return BaselineSummary(
        baseline=results[0].baseline,
        tests=len(results),
        raw_significant=sum(item.p_value <= alpha for item in results),
        holm_significant=sum(item.holm_p_value <= alpha for item in results),
        bh_significant=sum(item.bh_q_value <= alpha for item in results),
        expected_false_positives=alpha * len(results),
        best=tuple(ranked[:top]),
    )
