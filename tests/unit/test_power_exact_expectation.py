"""Tests for the standalone dual-zone exact expectation engine."""

import json
from fractions import Fraction
from math import comb

import pytest

from lottolab.application import power_exact_expectation as expectation
from lottolab.application.other_lottery_win_probability_audit import random_win_probability
from lottolab.application.power_lotto_best_layout import BEST_LAYOUT_TICKETS
from lottolab.application.power_lotto_exact import exact_power_success

TICKET = ((1, 2, 3, 4, 5, 6), 1)


def test_single_matches_formula_and_baseline() -> None:
    result = expectation.exact_expectation([TICKET])
    expected = 8 * sum(comb(6, h) * comb(32, 6 - h) for h in range(3, 7))
    expected += sum(comb(6, h) * comb(32, 6 - h) for h in (1, 2))
    assert result.denominator == 22_085_448
    assert result.numerator == expected
    assert result.probability == Fraction(expected, 22_085_448)
    assert result.structural_gain == 0


def test_duplicate_cost_and_coverage() -> None:
    once = expectation.exact_expectation([TICKET])
    twice = expectation.exact_expectation([TICKET, TICKET])
    assert twice.numerator == once.numerator
    assert twice.ticket_count == 2
    assert twice.random_probability == random_win_probability("POWER_LOTTO", 2)
    assert twice.structural_gain < 0


def test_two_disjoint_tickets_against_independent_combinatorial_count() -> None:
    tickets = [TICKET, ((7, 8, 9, 10, 11, 12), 2)]
    numerator = 0
    for first in range(7):
        for second in range(7):
            other = 6 - first - second
            if not 0 <= other <= 26:
                continue
            weight = comb(6, first) * comb(6, second) * comb(26, other)
            for zone in range(1, 9):
                won = first >= 3 or second >= 3
                won |= first >= 1 and zone == 1
                won |= second >= 1 and zone == 2
                numerator += weight * int(won)
    assert expectation.exact_expectation(tickets).numerator == numerator


@pytest.mark.parametrize(
    "tickets",
    [
        [],
        [((0, 2, 3, 4, 5, 6), 1)],
        [((1, 2, 3, 4, 5, 39), 1)],
        [((1, 1, 3, 4, 5, 6), 1)],
        [((1, 2, 3, 4, 5, 6), 0)],
        [((1, 2, 3, 4, 5, 6), 9)],
        [((True, 2, 3, 4, 5, 6), 1)],
        [((1, 2, 3, 4, 5, 6), True)],
    ],
)
def test_invalid(tickets: object) -> None:
    with pytest.raises(ValueError):
        expectation.normalize_tickets(tickets)  # type: ignore[arg-type]


def test_geometry_and_probability_invariant() -> None:
    tickets = BEST_LAYOUT_TICKETS[10]
    remapped = tuple(
        (tuple(39 - n for n in numbers), 9 - zone) for numbers, zone in reversed(tickets)
    )
    key = expectation.geometry_key(tickets)
    assert key == expectation.geometry_key(remapped)
    assert json.loads(json.dumps(key)) == json.loads(json.dumps(expectation.geometry_key(remapped)))
    assert (
        expectation.exact_expectation(tickets).numerator
        == expectation.exact_expectation(remapped).numerator
    )


def test_distinct_zone_geometry_and_negative_controls() -> None:
    numbers = (1, 2, 3, 4, 5, 6)
    same = [(numbers, 1), (numbers, 1)]
    split = [(numbers, 1), (numbers, 2)]
    same_result = expectation.exact_expectation(same)
    split_result = expectation.exact_expectation(split)
    assert expectation.geometry_key(same) != expectation.geometry_key(split)
    assert split_result.numerator > same_result.numerator
    # Independent outcomes and excluding one-hit + zone both give wrong counts.
    assert split_result.probability != split_result.random_probability
    wrong = 8 * sum(comb(6, h) * comb(32, 6 - h) for h in range(3, 7))
    wrong += comb(6, 2) * comb(32, 4)
    assert same_result.numerator != wrong


def test_geometry_distinguishes_triple_overlap_from_pairwise_overlap() -> None:
    common = [((1, 2, 3, 4, 5, 6), 1), ((1, 7, 8, 9, 10, 11), 1)]
    triple = [*common, ((1, 12, 13, 14, 15, 16), 1)]
    triangle = [*common, ((2, 7, 12, 13, 14, 15), 1)]
    assert expectation.geometry_key(triple) != expectation.geometry_key(triangle)


@pytest.mark.parametrize("count", [2, 3, 5, 10])
def test_existing_layout_agrees_with_existing_engine(count: int) -> None:
    tickets = BEST_LAYOUT_TICKETS[count]
    assert expectation.exact_expectation(tickets).probability == exact_power_success(tickets)
