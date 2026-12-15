from __future__ import annotations

import itertools
import json
from fractions import Fraction
from math import comb
from typing import Any

from lottolab.research import p638_k9_tree_bound_r1 as d3


def _certificate() -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(d3.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    return payload


def _brute_both(universe: int, a: int, b: int, common: int) -> int:
    first = set(range(a))
    second = set(range(a - common, a - common + b))
    return sum(
        1
        for draw in itertools.combinations(range(universe), d3.PICK)
        if len(first.intersection(draw)) >= 3 and len(second.intersection(draw)) >= 3
    )


def test_draw_counts_match_brute_force() -> None:
    for a, b, common in [(6, 6, 0), (6, 6, 2), (5, 4, 1), (6, 3, 3), (4, 4, 4)]:
        assert d3.both_three_plus(13, a, b, common) == _brute_both(13, a, b, common)
    for size in range(d3.PICK + 1):
        assert d3.three_plus(13, size) == _brute_both(13, size, size, size)
    assert d3.three_plus(32, 6) == d3.FULL == 57032
    assert sum(comb(6, j) * comb(26, 6 - j) for j in range(3)) == comb(32, 6) - d3.FULL


def test_empty_triangle_correction_matches_small_brute_force() -> None:
    # Enumerate all triples of three-number tickets in an eight-number universe.
    tickets = [set(c) for c in itertools.combinations(range(8), 3)]
    draws = [set(c) for c in itertools.combinations(range(8), 6)]
    checked = 0
    for a, b, c in itertools.combinations(tickets, 3):
        if len(a & b) + len(a & c) + len(b & c) > 2:
            continue
        events = [
            {i for i, draw in enumerate(draws) if len(draw & ticket) >= 3}
            for ticket in (a, b, c)
        ]
        assert not (events[0] & events[1] & events[2])
        assert len(events[0] | events[1] | events[2]) == (
            sum(map(len, events))
            - sum(len(x & y) for x, y in itertools.combinations(events, 2))
        )
        checked += 1
    assert checked > 0


def test_triangle_correction_is_bounded_by_enumerated_union() -> None:
    import numpy as np

    layout, _ = d3.catalog_layout()
    zones = [zone for _, zone in layout]
    shared_zone = next(zone for zone in zones if zones.count(zone) == 2)
    order = sorted(range(d3.TICKETS), key=lambda t: zones[t] != shared_zone)
    tickets = [set(layout[t][0]) for t in order]
    matrix = d3.overlap_matrix(layout)
    w = 2
    remaining = sorted(set(range(1, d3.NUMBERS + 1)) - tickets[w])
    draws = np.array(list(itertools.combinations(remaining, d3.PICK)), dtype=np.int8)
    union = np.zeros(len(draws), dtype=bool)
    individual_total = 0
    for k, ticket in enumerate(tickets):
        if k == w:
            continue
        membership = np.zeros(d3.NUMBERS + 1, dtype=np.int8)
        membership[list(ticket)] = 1
        event = membership[draws].sum(axis=1) >= 3
        individual_total += int(event.sum())
        union |= event
    actual_correction = individual_total - int(union.sum())
    triangle = d3.triangle_correction(matrix, w)
    assert triangle > d3.zone_correction(matrix, matrix[w], d3.TICKETS, w)
    assert triangle <= d3.SCALE * actual_correction


def test_floor_never_exceeds_exact_loss() -> None:
    layout, probability = d3.catalog_layout()
    lost = d3.OUTCOMES - int(probability * d3.OUTCOMES)
    matrix = d3.overlap_matrix(layout)
    assert d3.matrix_ok(matrix)
    assert d3.floor_value(matrix) <= d3.SCALE * lost
    for row in _certificate()["spot_layouts"]:
        assert d3.floor_value(d3.overlap_matrix(row["layout"])) == row["floor_lost_outcomes_x7"]
        assert row["floor_lost_outcomes_x7"] <= d3.SCALE * row["exact_lost_outcomes"]


def test_constraints_reject_the_unrealisable_pattern() -> None:
    # Q2-style optimum without the capacity rule: ticket a would hold 3 + 3 + 2 numbers.
    matrix = [[6 if i == j else 0 for j in range(9)] for i in range(9)]
    for single, overlap in [(2, 3), (3, 3), (4, 2)]:
        for pair_ticket in (0, 1):
            matrix[pair_ticket][single] = matrix[single][pair_ticket] = overlap
    assert not d3.matrix_ok(matrix)
    assert d3.matrix_ok([list(row) for row in d3.SEED_MATRIX])


def test_search_below_smoke_target_finds_nothing() -> None:
    result = d3.minimise(d3.SCALE * d3.SMOKE_TARGET)
    assert result["matrix"] is None
    stored = _certificate()["smoke_search"]["nodes_per_pair_overlap"]
    assert result["nodes_per_pair_overlap"] == stored


def test_certificate_bound_and_check() -> None:
    payload = _certificate()
    bound = Fraction(payload["bound"]["probability"])
    previous = Fraction(payload["previous_bound"]["probability"])
    catalog = Fraction(payload["catalog"]["probability"])
    assert catalog < bound < previous
    assert d3.bound_probability(payload["search"]["min_floor_lost_outcomes_x7"]) == bound
    assert d3.check_certificate(full_search=False) == []
