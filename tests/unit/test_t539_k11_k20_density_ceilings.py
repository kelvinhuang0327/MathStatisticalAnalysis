"""Check every new floor against direct counts, then the committed certificate."""

from __future__ import annotations

import json
import random
from fractions import Fraction
from itertools import combinations
from math import ceil, comb
from typing import Any, cast

import pytest

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.research import t539_k11_k20_density_ceilings_r1 as dense
from lottolab.research.other_lottery_bounds_r1 import T539, disjoint_optimum
from lottolab.research.t539_k11_k20_certificate import upper_bound

type Edges = set[tuple[int, int]]

# Proven optima: disjoint tickets for K1-K7, exhaustive certificates for K8-K10.
PROVEN_WINS = {
    **{k: disjoint_optimum(T539, k) for k in range(1, 8)},
    8: 432632,
    9: 3 * 150244,
    10: 3 * 156697,
}


def independent_sets(vertices: int, joined: Edges, size: int) -> int:
    later = [
        sum(1 << b for b in range(a + 1, vertices) if (a, b) not in joined) for a in range(vertices)
    ]

    def extend(mask: int, left: int) -> int:
        if left == 0:
            return 1
        total = 0
        while mask:
            low = mask & -mask
            mask -= low
            total += extend(mask & later[low.bit_length() - 1], left - 1)
        return total

    return extend((1 << vertices) - 1, size)


def assert_density_floors(vertices: int, joined: Edges) -> None:
    """``joined`` are the pairs that are *not* edges of the counted graph."""
    edges = comb(vertices, 2) - len(joined)
    for size in (3, 4, 5):
        actual = independent_sets(vertices, joined, size)
        lines = dense.polyline_floor(vertices, edges, size)
        theorem = dense.density_floor(vertices, edges, size)
        assert ceil(lines) <= theorem <= actual, (vertices, size, sorted(joined))


def test_density_floors_on_random_small_graphs() -> None:
    rng = random.Random(20261223)
    for _ in range(5000):
        vertices = rng.randint(5, 10)
        chance = rng.random() ** rng.choice((1, 2))
        joined = {pair for pair in combinations(range(vertices), 2) if rng.random() < chance}
        assert_density_floors(vertices, joined)


@pytest.mark.parametrize("vertices", range(5, 14))
def test_density_floors_on_balanced_multipartite_graphs(vertices: int) -> None:
    for parts in range(1, vertices + 1):
        joined = {(a, b) for a, b in combinations(range(vertices), 2) if a % parts == b % parts}
        assert_density_floors(vertices, joined)
        if vertices % parts == 0:  # both are equalities at the Turan points
            edges = comb(vertices, 2) - len(joined)
            exact = independent_sets(vertices, joined, 5)
            assert dense.polyline_floor(vertices, edges) == exact
            assert dense.density_floor(vertices, edges) == exact


def pairs_of(tickets: list[tuple[int, ...]]) -> Edges:
    return {pair for ticket in tickets for pair in combinations(sorted(ticket), 2)}


def test_ticket_recursion_on_random_small_ticket_sets() -> None:
    rng = random.Random(539)
    for _ in range(600):
        vertices = rng.randint(6, 16)
        k = rng.randint(1, 6)
        pool = list(range(vertices))
        rng.shuffle(pool)
        if rng.random() < 0.5:  # spread the numbers out: fewer joined pairs repeat
            tickets = [tuple(pool[(5 * t + i) % vertices] for i in range(5)) for t in range(k)]
        else:
            tickets = [tuple(rng.sample(pool, 5)) for _ in range(k)]
        actual = independent_sets(vertices, pairs_of(tickets), 5)
        assert dense.ticket_floor(k, vertices) <= actual, (vertices, tickets)


def test_ticket_recursion_on_every_pair_of_tickets_on_eight_numbers() -> None:
    every = list(combinations(range(8), 5))
    for first in every:
        for second in every:
            actual = independent_sets(8, pairs_of([first, second]), 5)
            assert dense.ticket_floor(2, 8) <= actual


def test_block_argument_covers_exactly_up_to_18_tickets() -> None:
    assert dense.smallest_total(39, 4, 0) == 90
    assert dense.smallest_total(30, 3, 2) == 72
    assert dense.smallest_total(31, 3, 2) > 74
    assert [k for k in range(1, 21) if dense.surely_loses(k)] == list(range(1, 19))


def test_no_floor_passes_a_proven_optimum() -> None:
    for k, wins in PROVEN_WINS.items():
        floor, _ = dense.losing_floor(k)
        assert wins <= dense.OUTCOMES - floor, k


def certificate() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(dense.DESTINATION.read_text(encoding="utf-8")))


def test_certificate_rows() -> None:
    data = certificate()
    assert [row["k"] for row in data["results"]] == list(dense.COUNTS)
    for row in data["results"]:
        k, bound = row["k"], row["upper_bound_winning_draws"]
        best = best_known_t539(k)
        assert best is not None
        assert row["best_known_winning_draws"] == best.probability * dense.OUTCOMES <= bound
        assert bound <= row["previous_upper_bound_winning_draws"] == upper_bound(k)[0]
        assert Fraction(row["upper_bound_exact"]) == Fraction(bound, dense.OUTCOMES)
    bounds = [row["upper_bound_winning_draws"] for row in data["results"]]
    assert bounds == sorted(bounds)
    assert bounds[1] / dense.OUTCOMES <= 0.9147  # K=12
    assert bounds[-2:] == [dense.OUTCOMES] * 2  # K19 and K20 are not bounded


def test_certificate_recomputes_at_k11_and_k18() -> None:
    rows = {row["k"]: row for row in certificate()["results"]}
    for k in (11, 18):
        floor, method = dense.losing_floor(k)
        assert rows[k]["upper_bound_winning_draws"] == dense.OUTCOMES - floor
        assert rows[k]["upper_bound_method"] == method


@pytest.mark.parametrize("edges", (-1, 11))
def test_invalid_floor_arguments(edges: int) -> None:
    with pytest.raises(ValueError):
        dense.density_floor(5, edges)
    with pytest.raises(ValueError):
        dense.polyline_floor(5, edges)
    with pytest.raises(ValueError):
        dense.ticket_floor(0)
