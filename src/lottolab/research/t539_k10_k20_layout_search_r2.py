"""Deterministic graph search for 539 ticket structures; no draw data is used.

A ticket covers its ten number-pairs. A losing outcome is an independent
five-set in the graph formed by those pairs. Search scores are integer counts
of outcomes, hence comparisons are exact. This is a heuristic, not an optimality
proof. Run with ``python -m lottolab.research.t539_k10_k20_layout_search_r2``.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Sequence
from fractions import Fraction
from functools import cache
from itertools import combinations
from math import comb
from pathlib import Path

from lottolab.application.other_lottery_searched_layouts import (
    SEARCHED_T539_LAYOUTS_R2 as SEARCHED_T539_LAYOUTS,
)
from lottolab.application.t539_best_layout import (
    BEST_LAYOUT_TICKETS,
    exact_t539_success_probability,
)

type Layout = tuple[tuple[int, ...], ...]
OUTCOMES = comb(39, 5)
SINGLE = Fraction(65621, OUTCOMES)


def canonical(tickets: Sequence[Sequence[int]]) -> Layout:
    """Validate and order a collection of distinct legal tickets."""
    result = tuple(sorted(tuple(sorted(ticket)) for ticket in tickets))
    if len(set(result)) != len(result):
        raise ValueError("duplicate tickets")
    if any(
        len(t) != 5 or len(set(t)) != 5 or any(type(n) is not int or not 1 <= n <= 39 for n in t)
        for t in result
    ):
        raise ValueError("invalid ticket")
    return result


def score(tickets: Sequence[Sequence[int]]) -> int:
    """Count winning outcomes exactly using bitset independent-set recursion."""
    layout = canonical(tickets)
    adj = [0] * 39
    for ticket in layout:
        for a, b in combinations(ticket, 2):
            adj[a - 1] |= 1 << (b - 1)
            adj[b - 1] |= 1 << (a - 1)

    @cache
    def independent(mask: int, size: int) -> int:
        if size == 0:
            return 1
        if mask.bit_count() < size:
            return 0
        if size == 1:
            return mask.bit_count()
        vertex = mask & -mask
        tail = mask ^ vertex
        return independent(tail, size) + independent(tail & ~adj[vertex.bit_length() - 1], size - 1)

    return OUTCOMES - independent((1 << 39) - 1, 5)


def balanced_start(k: int, rng: random.Random) -> Layout:
    """Balance usage, preferring ticket pairs not already covered."""
    counts = [0] * 40
    edges: set[tuple[int, int]] = set()
    tickets: list[tuple[int, ...]] = []
    for _ in range(k):
        ticket: list[int] = []
        for _ in range(5):
            candidates = [n for n in range(1, 40) if n not in ticket]
            rng.shuffle(candidates)
            chosen = min(
                candidates,
                key=lambda n: (counts[n], sum(tuple(sorted((n, x))) in edges for x in ticket)),
            )
            ticket.append(chosen)
            counts[chosen] += 1
        edges.update(combinations(sorted(ticket), 2))
        tickets.append(tuple(ticket))
    return canonical(tickets)


def search(k: int, *, seed: int, evaluations: int = 5000) -> tuple[Layout, int]:
    """Search from a catalog and balanced start with replacement and swaps.

    Both neighbourhoods use exact score comparisons; accepted moves strictly
    improve the current state. The bounded number of candidate attempts and seed
    make this function reproducible.
    """
    if not 10 <= k <= 20 or evaluations < 2:
        raise ValueError("expected 10 <= k <= 20 and at least two evaluations")
    rng = random.Random(seed)
    baseline = BEST_LAYOUT_TICKETS[k] if k <= 12 else SEARCHED_T539_LAYOUTS[k][0]
    best = canonical(baseline)
    best_score = score(best)
    current = balanced_start(k, rng)
    current_score = score(current)
    if current_score > best_score:
        best, best_score = current, current_score
    else:
        current, current_score = best, best_score
    for iteration in range(evaluations - 2):
        if iteration and iteration % 1250 == 0:
            current = balanced_start(k, rng)
            current_score = score(current)
        rows = [list(row) for row in current]
        i = rng.randrange(k)
        a = rng.randrange(5)
        if iteration % 2:
            j = rng.randrange(k - 1)
            if j >= i:
                j += 1
            b = rng.randrange(5)
            if rows[j][b] in rows[i] or rows[i][a] in rows[j]:
                continue
            rows[i][a], rows[j][b] = rows[j][b], rows[i][a]
        else:
            new = rng.randint(1, 39)
            if new in rows[i]:
                continue
            rows[i][a] = new
        try:
            candidate = canonical(rows)
        except ValueError:
            continue
        value = score(candidate)
        if value > current_score:
            current, current_score = candidate, value
            if value > best_score:
                best, best_score = candidate, value
    return best, best_score


def digest(layout: Layout) -> str:
    normalized = json.loads(json.dumps(layout))
    return hashlib.sha256(json.dumps(normalized, separators=(",", ":")).encode()).hexdigest()


def build_results(evaluations: int = 5000) -> dict[str, object]:
    rows: list[dict[str, object]] = []
    for k in range(10, 21):
        layout, wins = search(k, seed=20261212 + k, evaluations=evaluations)
        probability = Fraction(wins, OUTCOMES)
        assert probability == exact_t539_success_probability(layout)
        iid = 1 - (1 - SINGLE) ** k
        previous = SEARCHED_T539_LAYOUTS[k][1] if k >= 13 else None
        rows.append(
            {
                "k": k,
                "tickets": layout,
                "probability": str(probability),
                "iid": str(iid),
                "old_probability": str(previous) if previous is not None else None,
                "structural_gain": str(probability - iid),
                "old_difference": str(probability - previous) if previous is not None else None,
                "status": "NEW_GAP_FILLED"
                if previous is None
                else "IMPROVED"
                if probability > previous
                else "UNCHANGED",
                "tickets_sha256": digest(layout),
            }
        )
        print(f"K={k} p={probability} status={rows[-1]['status']}", flush=True)
    return {
        "game": "DAILY_539",
        "event": "any ticket matches at least two",
        "method": "exact independent-set counting; deterministic heuristic",
        "candidate_attempt_budget_per_k": evaluations,
        "seed": "20261212 + K",
        "results": rows,
    }


if __name__ == "__main__":
    result = build_results()
    destination = (
        Path(__file__).resolve().parents[3] / "docs/research/t539-k10-k20-layout-search-r2.json"
    )
    destination.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
