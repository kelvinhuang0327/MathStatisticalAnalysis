"""Walk-forward online aggregation of strategies with Hedge (task T20).

Before each draw, Hedge gives every strategy a weight from how much it has
beaten random tickets on the earlier draws only, then follows the weights.
Strategies are grouped by ticket count so that win rates are comparable; the
gain of a strategy on a draw is ``win - p_random(K)``.

Two ways to follow the weights are reported:

* ``hedge``: the weighted average gain, i.e. picking one strategy at random
  with the weights as probabilities (its expected result);
* ``leader``: always using the strategy with the highest weight so far.

Both are compared with zero (random tickets) and with the best single strategy
in hindsight, which no one could have picked in advance. Everything is
descriptive; nothing here changes the official ranking.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from lottolab.application.spa_stepm import StrategySeries


@dataclass(frozen=True, slots=True)
class AggregationResult:
    ticket_count: int
    strategies: int
    periods: int
    learning_rate: float
    hedge_mean_gain_pp: float
    hedge_t_stat: float
    leader_mean_gain_pp: float
    best_strategy: str
    best_mean_gain_pp: float
    regret_pp: float
    final_top: tuple[tuple[str, float], ...]  # five largest final weights
    # Per-draw detail, used to pair two Hedge runs on the same draws (task T21).
    draws: tuple[str, ...] = ()
    draw_gains: tuple[float, ...] = ()
    # With ``exact``: the Hedge pick's exact win probability minus random, averaged.
    exact_gain_pp: float | None = None


def _t_stat(values: Sequence[float]) -> float:
    count = len(values)
    mean = sum(values) / count
    variance = sum((value - mean) ** 2 for value in values) / (count - 1)
    return 0.0 if variance == 0 else mean / math.sqrt(variance / count)


def hedge(
    series: Sequence[StrategySeries],
    *,
    learning_rate: float | None = None,
    exact: Sequence[Mapping[str, float]] | None = None,
) -> AggregationResult:
    """Hedge over strategies that share one ticket count, on their common draws.

    ``exact``, when given, holds for each strategy (in the same order) its exact
    win probability per draw; the result then also reports the exact gain of
    following the weights, which has no luck of the draw in it.
    """
    if len(series) < 2:
        raise ValueError("need at least two strategies")
    counts = {item.ticket_count for item in series}
    if len(counts) != 1:
        raise ValueError("all strategies must use the same ticket count")
    common = set(series[0].wins)
    for item in series[1:]:
        common &= set(item.wins)
    draws = sorted(common)
    if len(draws) < 2:
        raise ValueError("need at least two shared draws")
    if exact is not None and (
        len(exact) != len(series) or any(draw not in item for item in exact for draw in draws)
    ):
        raise ValueError("exact must give every strategy a probability on every shared draw")
    names = [item.name for item in series]
    size = len(series)
    rate = math.sqrt(8.0 * math.log(size) / len(draws)) if learning_rate is None else learning_rate
    if rate <= 0:
        raise ValueError("learning rate must be positive")
    cumulative = [0.0] * size
    hedge_gains: list[float] = []
    leader_gains: list[float] = []
    exact_gains: list[float] = []
    for draw in draws:
        gains = [float(item.wins[draw]) - item.random_probability for item in series]
        top = max(cumulative)
        weights = [math.exp(rate * (value - top)) for value in cumulative]
        total = sum(weights)
        hedge_gains.append(sum(w * g for w, g in zip(weights, gains, strict=True)) / total)
        if exact is not None:
            exact_gains.append(
                sum(
                    w * (probabilities[draw] - item.random_probability)
                    for w, probabilities, item in zip(weights, exact, series, strict=True)
                )
                / total
            )
        leader = max(range(size), key=lambda i: (cumulative[i], -i))
        leader_gains.append(gains[leader])
        cumulative = [c + g for c, g in zip(cumulative, gains, strict=True)]
    periods = len(draws)
    best = max(range(size), key=lambda i: (cumulative[i], -i))
    top = max(cumulative)
    final = [math.exp(rate * (value - top)) for value in cumulative]
    final_total = sum(final)
    ranked = sorted(
        ((names[i], final[i] / final_total) for i in range(size)), key=lambda item: -item[1]
    )
    hedge_mean = sum(hedge_gains) / periods
    best_mean = cumulative[best] / periods
    return AggregationResult(
        ticket_count=series[0].ticket_count,
        strategies=size,
        periods=periods,
        learning_rate=rate,
        hedge_mean_gain_pp=hedge_mean * 100,
        hedge_t_stat=_t_stat(hedge_gains),
        leader_mean_gain_pp=sum(leader_gains) / periods * 100,
        best_strategy=names[best],
        best_mean_gain_pp=best_mean * 100,
        regret_pp=(best_mean - hedge_mean) * 100,
        final_top=tuple(ranked[:5]),
        draws=tuple(draws),
        draw_gains=tuple(hedge_gains),
        exact_gain_pp=None if exact is None else sum(exact_gains) / periods * 100,
    )


def by_ticket_count(
    series: Sequence[StrategySeries], *, coverage: float = 0.8
) -> tuple[list[AggregationResult], list[tuple[str, str]]]:
    """Run Hedge once per ticket count that has two or more long-enough strategies."""
    if not 0.0 < coverage <= 1.0:
        raise ValueError("coverage must be in (0, 1]")
    groups: dict[int, list[StrategySeries]] = {}
    for item in series:
        groups.setdefault(item.ticket_count, []).append(item)
    results: list[AggregationResult] = []
    skipped: list[tuple[str, str]] = []
    for ticket_count, members in sorted(groups.items()):
        longest = max(len(item.wins) for item in members)
        kept = [item for item in members if len(item.wins) >= coverage * longest]
        skipped.extend(
            (item.name, f"只有 {len(item.wins)} 期,少於同注數最長 {longest} 期的 {coverage:.0%}")
            for item in members
            if item not in kept
        )
        if len(kept) < 2:
            skipped.extend((item.name, f"{ticket_count} 注只有一個策略") for item in kept)
            continue
        try:
            results.append(hedge(kept))
        except ValueError as exc:
            skipped.extend((item.name, f"{ticket_count} 注:{exc}") for item in kept)
    return results, skipped
