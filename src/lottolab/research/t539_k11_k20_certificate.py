"""Independent enumeration and graph-theoretic upper bounds for 539 layouts."""

from __future__ import annotations

import json
from fractions import Fraction
from itertools import combinations
from math import comb
from pathlib import Path

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.application.t539_best_layout import exact_t539_success_probability

OUTCOMES = comb(39, 5)
DESTINATION = Path(__file__).resolve().parents[3] / "docs/research/t539-k11-k20-certificate.json"


def guaranteed_losing_draws(vertices: int, edge_limit: int, subset_size: int) -> int:
    """Lower bound independent 5-sets from Turan's theorem and double counting.

    A graph without an independent 5-set has at least the edges of four
    balanced cliques. Count vertex subsets with fewer edges than that, using
    the maximum total edge incidences across all subsets. Each independent
    5-set occurs in exactly C(vertices-5, subset_size-5) such subsets.
    """
    if not 5 <= subset_size <= vertices or not 0 <= edge_limit <= comb(vertices, 2):
        raise ValueError("invalid graph size, edge limit, or subset size")
    q, r = divmod(subset_size, 4)
    threshold = r * comb(q + 1, 2) + (4 - r) * comb(q, 2)
    bad = edge_limit * comb(vertices - 2, subset_size - 2) // threshold
    good = max(0, comb(vertices, subset_size) - bad)
    containing = comb(vertices - 5, subset_size - 5)
    return (good + containing - 1) // containing


def upper_bound(k: int) -> tuple[int, int]:
    """Return an integer coverage upper bound and its witness subset size."""
    if not 1 <= k <= 20:
        raise ValueError("expected K from 1 to 20")
    edges = min(10 * k, comb(39, 2))
    lower, size = max((guaranteed_losing_draws(39, edges, s), s) for s in range(5, 40))
    return OUTCOMES - lower, size


def enumerate_wins(tickets: tuple[tuple[int, ...], ...]) -> int:
    """Visit all 575,757 draws, independently of the recursive exact scorer."""
    masks = tuple(sum(1 << (n - 1) for n in ticket) for ticket in tickets)
    total = 0
    for draw in combinations(range(39), 5):
        mask = sum(1 << n for n in draw)
        total += any((mask & ticket).bit_count() >= 2 for ticket in masks)
    return total


def build_certificate() -> dict[str, object]:
    rows: list[dict[str, object]] = []
    for k in range(11, 21):
        best = best_known_t539(k)
        if best is None:
            raise ValueError(f"missing catalog entry K={k}")
        wins = enumerate_wins(best.tickets)
        probability = Fraction(wins, OUTCOMES)
        if probability != best.probability or probability != exact_t539_success_probability(
            best.tickets
        ):
            raise ValueError(f"enumeration differs from catalog K={k}")
        bound, subset_size = upper_bound(k)
        if wins > bound:
            raise ValueError(f"catalog exceeds bound K={k}")
        rows.append(
            {
                "k": k,
                "tickets": best.tickets,
                "catalog_source": best.source,
                "enumerated_draws": OUTCOMES,
                "winning_draws": wins,
                "probability_exact": str(probability),
                "upper_bound_winning_draws": bound,
                "upper_bound_exact": str(Fraction(bound, OUTCOMES)),
                "gap_pp_exact": str(Fraction(100 * (bound - wins), OUTCOMES)),
                "witness_subset_size": subset_size,
                "global_optimality": "proved" if bound == wins else "not proved",
            }
        )
    return {
        "event": "at least one ticket matches two or more drawn numbers",
        "method": "Exhaust all C(39,5) draws; upper bound from Turan's theorem "
        "and double counting.",
        "edge_limit": "At most 10 distinct pair edges per ticket.",
        "upper_bound_scope": "All K-ticket sets, including duplicates; may be loose.",
        "results": rows,
    }


def main() -> None:
    payload = build_certificate()
    DESTINATION.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    main()
