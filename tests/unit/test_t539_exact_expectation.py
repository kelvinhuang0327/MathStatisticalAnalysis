"""Independent draw-space checks for the Daily 539 expectation engine."""
from __future__ import annotations

import json
import random
from fractions import Fraction
from itertools import combinations
from math import comb

import pytest

from lottolab.application import t539_exact_expectation as engine
from lottolab.application.t539_best_layout import BEST_LAYOUT_TICKETS


def brute_force(rows: tuple[tuple[int, ...], ...]) -> int:
    pairs = {pair for row in rows for pair in combinations(sorted(row), 2)}
    return sum(any(pair in pairs for pair in combinations(draw, 2))
               for draw in combinations(range(1, 40), 5))


def sample(count: int) -> tuple[tuple[int, ...], ...]:
    if count <= 5:
        if count == 1:
            return ((1, 2, 3, 4, 5),)
        if count == 2:
            return ((1, 2, 3, 4, 5),) * 2
        if count == 3:
            return BEST_LAYOUT_TICKETS[3]
        return BEST_LAYOUT_TICKETS[5]
    if count == 10:
        return BEST_LAYOUT_TICKETS[10]
    return BEST_LAYOUT_TICKETS[25][:count]


@pytest.mark.parametrize("count", [1, 2, 3, 5, 8, 10, 20, 25])
def test_integer_numerator_matches_independent_full_enumeration(count: int) -> None:
    rows = sample(count)
    result = engine.exact_expectation(rows)
    assert result.denominator == 575757
    assert result.winning_draws == brute_force(rows)
    assert result.random_probability == 1 - Fraction(comb(34, 5) + 5 * comb(34, 4), 575757) ** count
    assert result.structural_gain == result.probability - result.random_probability


def test_random_relabel_ticket_order_and_json_roundtrip() -> None:
    rng = random.Random(539)
    rows = BEST_LAYOUT_TICKETS[10] + (BEST_LAYOUT_TICKETS[10][0],)
    key = engine.canonical_geometry_key(rows)
    expected = engine.exact_expectation(rows)
    assert json.loads(json.dumps(key)) == key
    assert json.loads(json.dumps(json.loads(key))) == json.loads(key)
    for _ in range(5):
        labels = list(range(1, 40))
        rng.shuffle(labels)
        changed = [tuple(labels[n - 1] for n in row) for row in rows]
        rng.shuffle(changed)
        assert engine.canonical_geometry_key(changed) == key
        assert engine.exact_expectation(changed).winning_draws == expected.winning_draws


def test_empty_and_paid_duplicates() -> None:
    assert engine.exact_expectation(()).winning_draws == 0
    assert engine.exact_expectation(()).denominator == 575757
    assert engine.exact_expectation(()).random_probability == 0
    row = ((1, 2, 3, 4, 5),)
    single = engine.exact_expectation(row)
    repeated = engine.exact_expectation(row * 100)
    assert repeated.ticket_count == 100
    assert repeated.winning_draws == single.winning_draws
    assert repeated.random_probability > single.random_probability


@pytest.mark.parametrize("ticket", [(1, 2, 3, 4), (1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 4),
                                     (0, 1, 2, 3, 4), (1, 2, 3, 4, 40),
                                     (True, 2, 3, 4, 5)])
def test_invalid_ticket_rejected(ticket: tuple[int, ...]) -> None:
    with pytest.raises(ValueError):
        engine.exact_expectation((ticket,))


def test_too_many_tickets_rejected() -> None:
    with pytest.raises(ValueError):
        engine.exact_expectation(((1, 2, 3, 4, 5),) * 101)


def test_both_routes_produce_same_integer(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = BEST_LAYOUT_TICKETS[3]
    expected = engine.exact_expectation(rows)
    assert expected.method == "grouped"
    engine.clear_expectation_cache()
    def force_full_enumeration(classes: tuple[tuple[int, int], ...]) -> int:
        del classes
        return 300_001

    monkeypatch.setattr(engine, "_composition_count", force_full_enumeration)
    actual = engine.exact_expectation(rows)
    assert actual.method == "enumerated"
    assert actual.winning_draws == expected.winning_draws
    engine.clear_expectation_cache()


def test_mutated_formula_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = ((1, 2, 3, 4, 5),)
    engine.clear_expectation_cache()
    with monkeypatch.context() as mutation:
        mutation.setattr(engine, "_SINGLE_FAILURE", comb(34, 5) + 5 * comb(34, 4) + 1)
        wrong = engine.exact_expectation(rows)
        with pytest.raises(AssertionError):
            assert wrong.random_probability == Fraction(brute_force(rows), 575757)
    engine.clear_expectation_cache()


def test_high_symmetry_star_geometry_is_canonical() -> None:
    rows = tuple((1, 2, 3, 4, n) for n in range(5, 40))
    relabelled = tuple(tuple(40 - n for n in row) for row in reversed(rows))
    assert engine.canonical_geometry_key(rows) == engine.canonical_geometry_key(relabelled)
