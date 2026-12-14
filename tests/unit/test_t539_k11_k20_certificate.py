"""Check the bound on independently enumerated small graphs and catalog data."""

from __future__ import annotations

import json
from fractions import Fraction
from itertools import combinations
from pathlib import Path
from typing import Any, cast

import pytest

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.research.t539_k11_k20_certificate import (
    OUTCOMES,
    guaranteed_losing_draws,
    upper_bound,
)


def test_bound_on_every_graph_with_six_vertices() -> None:
    edges = tuple(combinations(range(6), 2))
    draws = tuple(combinations(range(6), 5))
    draw_masks = [sum(1 << edges.index(edge) for edge in combinations(draw, 2)) for draw in draws]
    for graph in range(1 << len(edges)):
        actual = sum(not (graph & mask) for mask in draw_masks)
        for subset_size in (5, 6):
            assert guaranteed_losing_draws(6, graph.bit_count(), subset_size) <= actual


def test_certificate_matches_catalog_and_recomputes_bound() -> None:
    root = Path(__file__).resolve().parents[2]
    data = cast(dict[str, Any], json.loads(
        (root / "docs/research/t539-k11-k20-certificate.json").read_text()
    ))
    assert [row["k"] for row in data["results"]] == list(range(11, 21))
    for row in data["results"]:
        k = row["k"]
        best = best_known_t539(k)
        assert best is not None
        tickets = cast(list[list[int]], row["tickets"])
        assert tuple(map(tuple, tickets)) == best.tickets
        assert Fraction(row["probability_exact"]) == best.probability
        assert row["enumerated_draws"] == OUTCOMES
        assert Fraction(row["winning_draws"], OUTCOMES) == best.probability
        bound, size = upper_bound(k)
        assert (row["upper_bound_winning_draws"], row["witness_subset_size"]) == (bound, size)
        assert Fraction(row["gap_pp_exact"]) == 100 * (Fraction(bound, OUTCOMES) - best.probability)
        assert row["global_optimality"] == (
            "proved" if bound == row["winning_draws"] else "not proved"
        )


def test_invalid_bound_parameters() -> None:
    with pytest.raises(ValueError):
        guaranteed_losing_draws(6, 16, 5)
    with pytest.raises(ValueError):
        upper_bound(21)
