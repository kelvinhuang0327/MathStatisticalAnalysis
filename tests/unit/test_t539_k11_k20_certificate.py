"""Check the bounds on small graphs, and the committed certificate against the catalog."""

from __future__ import annotations

import json
import random
from fractions import Fraction
from itertools import combinations, pairwise
from pathlib import Path
from typing import Any, cast

import pytest

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.application.other_lottery_searched_layouts import SEARCHED_T539_LAYOUTS_R2
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research import t539_k11_k20_certificate as cert
from lottolab.research.t539_full_history_layout_backtest_r1 import exact_binomial, holm


def certificate() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(cert.DESTINATION.read_text(encoding="utf-8")))


def independent_five_sets(vertices: int, edges: set[tuple[int, int]]) -> int:
    return sum(
        not any(pair in edges for pair in combinations(five, 2))
        for five in combinations(range(vertices), 5)
    )


def test_turan_bound_on_every_graph_with_six_vertices() -> None:
    edges = tuple(combinations(range(6), 2))
    draws = tuple(combinations(range(6), 5))
    draw_masks = [sum(1 << edges.index(edge) for edge in combinations(draw, 2)) for draw in draws]
    for graph in range(1 << len(edges)):
        actual = sum(not (graph & mask) for mask in draw_masks)
        for subset_size in (5, 6):
            assert cert.guaranteed_losing_draws(6, graph.bit_count(), subset_size) <= actual


def test_deletion_bound_on_all_six_and_sampled_eight_vertex_graphs() -> None:
    pairs = tuple(combinations(range(6), 2))
    six = cert.deletion_minorant(6)
    for graph in range(1 << len(pairs)):
        edges = {pair for bit, pair in enumerate(pairs) if graph >> bit & 1}
        assert independent_five_sets(6, edges) >= six[len(edges)]
    pairs = tuple(combinations(range(8), 2))
    eight = cert.deletion_minorant(8)
    rng = random.Random(20261214)
    for _ in range(1500):
        density = rng.random()
        edges = {pair for pair in pairs if rng.random() < density}
        assert independent_five_sets(8, edges) >= eight[len(edges)]


def test_deletion_minorant_is_convex_and_non_increasing() -> None:
    values = cert.deletion_minorant()
    assert values[0] == cert.OUTCOMES
    steps = [b - a for a, b in pairwise(values)]
    assert all(step <= 0 for step in steps)
    assert all(a <= b for a, b in pairwise(steps))
    assert cert.lower_hull([Fraction(3), Fraction(0), Fraction(2)]) == (3, Fraction(0), 2)
    assert cert.lower_hull([Fraction(0), Fraction(3), Fraction(2)]) == (0, 1, 2)


def test_chain_starts_from_the_proven_k10_optimum() -> None:
    assert cert.k10_optimum_wins() == 3 * 156697
    chain = cert.chain_upper_bounds()
    assert sorted(chain) == [11, 12]
    assert chain[11] < chain[12] < cert.OUTCOMES


def test_certificate_matches_catalog_and_recomputes_bounds() -> None:
    data = certificate()
    assert data["k10_optimum_winning_draws"] == cert.k10_optimum_wins()
    assert [row["k"] for row in data["results"]] == list(cert.COUNTS)
    for row in data["results"]:
        k = row["k"]
        best = best_known_t539(k)
        assert best is not None
        tickets = cast(list[list[int]], row["tickets"])
        assert tuple(map(tuple, tickets)) == best.tickets
        assert row["catalog_source"] == best.source
        assert Fraction(row["probability_exact"]) == best.probability
        assert row["enumerated_draws"] == cert.OUTCOMES
        assert Fraction(row["winning_draws"], cert.OUTCOMES) == best.probability
        bound, method = cert.upper_bound(k)
        old, size = cert.turan_upper_bound(k)
        assert (row["upper_bound_winning_draws"], row["upper_bound_method"]) == (bound, method)
        assert row["pr716_upper_bound_winning_draws"] == old
        assert row["pr716_witness_subset_size"] == size
        assert row["winning_draws"] <= bound <= old
        assert row["deletion_upper_bound"] == cert.deletion_upper_bound(k)
        assert row["chain_upper_bound"] == cert.chain_upper_bounds().get(k)
        gap = 100 * (Fraction(bound, cert.OUTCOMES) - best.probability)
        assert Fraction(row["gap_pp_exact"]) == gap
        proved = bound == row["winning_draws"]
        assert row["global_optimality"] == ("proved" if proved else "not proved")


def test_catalog_is_the_better_of_r2_and_the_search() -> None:
    data = certificate()
    search = cast(dict[str, Any], data["local_search"])
    assert search["starts_per_k"] == cert.SEARCH_STARTS == 4
    by_k = {row["k"]: row for row in search["results"]}
    for row in data["results"]:
        k = row["k"]
        found = by_k[k]
        assert len(found["starts"]) == cert.SEARCH_STARTS
        assert found["starts"][0]["start_kind"] == "catalog"
        assert found["evaluated"] == sum(start["evaluated"] for start in found["starts"])
        r2 = SEARCHED_T539_LAYOUTS_R2[k][1] * cert.OUTCOMES
        assert row["winning_draws"] == max(r2, found["best_value"])


def test_full_history_section_is_internally_exact() -> None:
    history = cast(dict[str, Any], certificate()["full_history"])
    summary = history["dataset_summary"]
    assert summary["holdout_or_later_rows_read"] == summary["formal_db_writes"] == 0
    rows = history["results"]
    assert [row["k"] for row in rows] == list(cert.COUNTS)
    raw: list[Fraction] = []
    for row in rows:
        best = best_known_t539(row["k"])
        assert best is not None
        assert Fraction(row["probability_exact"]) == best.probability
        assert row["evaluation_periods"] == 5846
        tails = exact_binomial(row["success_periods"], 5846, best.probability)
        assert row["p_two_sided"] == float(tails.two_sided)
        raw.append(tails.two_sided)
    for row, adjusted in zip(rows, holm(raw), strict=True):
        assert row["p_holm"] == float(adjusted)
        assert row["holm_rejects_at_5pct"] is (adjusted <= Fraction(1, 20))


def test_swap_search_improves_resumes_and_scores_exactly(tmp_path: Path) -> None:
    path = tmp_path / "k11_s1.json"
    first = cert.swap_search(11, 1, 0.5, path)
    assert first["done"] and first["best_value"] >= first["start_value"]
    tickets = tuple(tuple(t) for t in first["best_tickets"])
    assert len(tickets) == 11 and all(len(set(t)) == 5 for t in tickets)
    assert exact_t539_success_probability(tickets) == Fraction(first["best_value"], cert.OUTCOMES)
    assert cert.swap_search(11, 1, 0.5, path) == first


def test_invalid_bound_parameters() -> None:
    with pytest.raises(ValueError):
        cert.guaranteed_losing_draws(6, 16, 5)
    with pytest.raises(ValueError):
        cert.turan_upper_bound(21)
    with pytest.raises(ValueError):
        cert.deletion_upper_bound(0)
    with pytest.raises(ValueError):
        cert.deletion_minorant(4)
