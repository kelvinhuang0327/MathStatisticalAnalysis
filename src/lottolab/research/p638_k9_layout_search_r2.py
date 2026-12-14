"""Seeded POWER_LOTTO K=9 layout search and K1-K9 bound audit, with no draw inputs.

Run with python -m lottolab.research.p638_k9_layout_search_r2 --starts N.
The objective is the exact count of (six-set, zone) outcomes that any ticket
wins. The search is heuristic: it never proves optimality. Every start is an
iterated local search: hill climb from a random or clustered start, then
perturb, climb again and keep the result when it does not lose coverage. The
climb, the perturbation and the clustered start are the K10-K20 R2 ones.

Bounds for K=9 come from two independent arguments.

* Chained removal bound (other_lottery_bounds_r1), started at the proven K=6
  optimum.
* Conditional union bound. A zone with m tickets leaves at least 38 - 6m labels
  that none of them holds. A draw of six of those labels with that zone wins
  only through three or more hits on one of the other K - m tickets, and each
  of those covers at most as many six-sets as a full ticket inside the set.
  The loss floors are summed over the eight zones and minimized over every
  split of K tickets into eight zone quotas.
"""

from __future__ import annotations

import argparse
import random
import time
from fractions import Fraction
from math import comb

from lottolab.application.other_lottery_layout_search import best_known_power, disjoint_power
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.research.other_lottery_bounds_r1 import POWER, chained_bounds, disjoint_optimum
from lottolab.research.p638_k10_k20_layout_search_r2 import (
    Layout,
    canonical,
    climb,
    clustered_start,
    coverage,
    perturb,
)

K = 9
OUTCOMES = 8 * comb(38, 6)
SEED = 1
CLIMB_PASSES = 8
ITERATIONS = 60
KICKS = (2, 3, 4, 6)
ZONE_KICK_RATE = 0.3
WIDE_SEED = 2
WIDE_KICKS = (4, 6, 9, 12)
# About 0.05 percentage points of the 22,085,448 outcomes.
WIDE_SLACK = 11_000


def chained_bound(count: int) -> Fraction:
    for ticket_count, bound, _ in chained_bounds(POWER):
        if ticket_count == count:
            return Fraction(bound, OUTCOMES)
    raise ValueError(f"no chained bound at K={count}")


def _loss_floor(count: int, quota: int) -> int:
    """Fewest losing six-sets for one zone holding ``quota`` of ``count`` tickets."""
    free = max(0, 38 - 6 * quota)
    if free < 6:
        return 0
    one_ticket = sum(comb(6, i) * comb(free - 6, 6 - i) for i in range(3, 7))
    return max(0, comb(free, 6) - (count - quota) * one_ticket)


def zone_quotas(count: int, zones: int = 8, cap: int | None = None) -> list[tuple[int, ...]]:
    """Every non-increasing split of ``count`` tickets over ``zones`` zones."""
    cap = count if cap is None else cap
    if zones == 1:
        return [(count,)] if count <= cap else []
    return [
        (first, *rest)
        for first in range(min(cap, count), -1, -1)
        for rest in zone_quotas(count - first, zones - 1, first)
    ]


def conditional_union_bound(count: int) -> tuple[Fraction, tuple[int, ...]]:
    """Bound and the zone quotas that attain it, by direct enumeration of quotas."""
    # Zones are interchangeable, so only non-increasing quotas are scored.
    loss, quotas = min(
        (sum(_loss_floor(count, q) for q in quotas), quotas) for quotas in zone_quotas(count)
    )
    return Fraction(OUTCOMES - loss, OUTCOMES), quotas


def random_start(rng: random.Random) -> Layout:
    """Every zone used once plus one random repeat; labels from shuffled rounds."""
    zones = [*range(1, 9), rng.randint(1, 8)]
    rng.shuffle(zones)
    labels: list[int] = []
    while len(labels) < 6 * K:
        block = list(range(1, 39))
        rng.shuffle(block)
        labels.extend(block)
    tickets: list[tuple[tuple[int, ...], int]] = []
    cursor = 0
    for zone in zones:
        chosen: list[int] = []
        while len(chosen) < 6:
            label = labels[cursor]
            cursor += 1
            if label not in chosen:
                chosen.append(label)
        tickets.append((tuple(sorted(chosen)), zone))
    return canonical(tuple(tickets))


def run_start(index: int, slack: int = 0, seed: int = SEED) -> tuple[int, Layout]:
    """One iterated local search, fully determined by its start index and seed.

    With ``slack`` > 0 the walk also accepts a local optimum that loses up to
    that many outcomes (threshold accepting); the best one seen is returned.
    """
    rng = random.Random(seed * 100_000 + index)
    start = random_start(rng) if index % 2 == 0 else clustered_start(K, rng)
    wins, layout = climb(start, rng, CLIMB_PASSES)
    best_wins, best = wins, layout
    kicks = KICKS if slack == 0 else WIDE_KICKS
    for _ in range(ITERATIONS):
        candidate = perturb(layout, rng, rng.choice(kicks))
        if rng.random() < ZONE_KICK_RATE:
            changed = list(candidate)
            i = rng.randrange(K)
            changed[i] = changed[i][0], rng.randint(1, 8)
            try:
                candidate = canonical(tuple(changed))
            except ValueError:
                continue
        score, found = climb(candidate, rng, CLIMB_PASSES)
        if score >= wins - slack:
            wins, layout = score, found
        if wins > best_wins:
            best_wins, best = wins, layout
    return best_wins, best


def audit_small_counts() -> list[str]:
    """K1-K6 must be the proven disjoint optimum; K7 must keep its stored value."""
    lines: list[str] = []
    for count in range(1, 8):
        best = best_known_power(count)
        if best is None:
            raise ValueError(f"missing best-known layout at K={count}")
        exact = exact_power_success(best.tickets)
        if exact != best.probability:
            raise ValueError(f"catalog probability mismatch at K={count}")
        if count <= 6:
            optimum = Fraction(disjoint_optimum(POWER, count), OUTCOMES)
            if exact != optimum or exact != exact_power_success(disjoint_power(count)):
                raise ValueError(f"K={count} is not the proven optimum")
        lines.append(f"K={count} source={best.source} p={exact} ({float(exact):.6%})")
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--starts", type=int, required=True)
    parser.add_argument("--wide-starts", type=int, default=0)
    args = parser.parse_args()
    for line in audit_small_counts():
        print(line)
    known = best_known_power(K)
    if known is None:
        raise ValueError("missing K=9 layout")
    baseline = canonical(known.tickets)
    base_wins = coverage(baseline).wins
    chained = chained_bound(K)
    union, quotas = conditional_union_bound(K)
    print(f"K=9 chained bound {chained} ({float(chained):.6%})")
    print(f"K=9 conditional union bound {union} ({float(union):.6%}) quotas={quotas}")
    print(f"K=9 baseline {Fraction(base_wins, OUTCOMES)} wins={base_wins}")
    best_wins, best = base_wins, baseline
    began = time.monotonic()
    plan = [(index, 0, SEED) for index in range(args.starts)]
    plan += [(index, WIDE_SLACK, WIDE_SEED) for index in range(args.wide_starts)]
    for index, slack, seed in plan:
        wins, layout = run_start(index, slack, seed)
        print(
            f"start={index} slack={slack} wins={wins} elapsed={time.monotonic() - began:.0f}s",
            flush=True,
        )
        if wins > best_wins:
            best_wins, best = wins, layout
    probability = Fraction(best_wins, OUTCOMES)
    if exact_power_success(best) != probability:
        raise AssertionError("search count and exact evaluator differ")
    status = "IMPROVED" if best_wins > base_wins else "NO_IMPROVEMENT"
    print(f"{status} best={probability} ({float(probability):.6%}) wins={best_wins}")
    print(f"delta_wins={best_wins - base_wins} gap_to_union_bound={float(union - probability):.6%}")
    print(f"layout={best}")


if __name__ == "__main__":
    main()
