"""Reference checks for exact Power Lotto portfolio probabilities."""

import random
from fractions import Fraction

import pytest

from lottolab.application.power_lotto_exact import exact_power_success


@pytest.mark.parametrize(
    ("tickets", "expected"),
    [
        ((((1, 2, 3, 4, 5, 6), 1),), Fraction(15490, 131461)),
        (
            (((1, 2, 3, 4, 5, 6), 1), ((7, 8, 9, 10, 11, 12), 2)),
            Fraction(2551319, 11042724),
        ),
        (
            (((1, 2, 3, 4, 5, 6), 1), ((7, 8, 9, 10, 11, 12), 1)),
            Fraction(574759, 3155064),
        ),
        (
            (
                ((1, 2, 3, 4, 5, 6), 1),
                ((7, 8, 9, 10, 11, 12), 2),
                ((13, 14, 15, 16, 17, 18), 3),
            ),
            Fraction(1250159, 3680908),
        ),
        (
            (
                ((1, 2, 3, 4, 5, 6), 1),
                ((7, 8, 9, 10, 11, 12), 2),
                ((13, 14, 15, 16, 17, 18), 3),
                ((19, 20, 21, 22, 23, 24), 4),
            ),
            Fraction(816439, 1840454),
        ),
        (
            (((1, 2, 3, 6, 7, 11), 3), ((1, 2, 4, 6, 9, 10), 1)),
            Fraction(6833, 30932),
        ),
        (
            (
                ((2, 4, 7, 11, 13, 14), 3),
                ((1, 2, 4, 7, 10, 13), 3),
                ((1, 4, 7, 9, 10, 12), 1),
            ),
            Fraction(262649, 1051688),
        ),
        (
            (
                ((1, 2, 3, 4, 5, 6), 1),
                ((1, 2, 3, 4, 5, 6), 2),
                ((1, 2, 3, 7, 8, 9), 1),
            ),
            Fraction(31585, 131461),
        ),
        (
            (
                ((2, 4, 5, 9, 10, 13), 2),
                ((2, 5, 6, 8, 10, 12), 1),
                ((3, 6, 7, 8, 9, 12), 2),
                ((1, 2, 6, 9, 10, 11), 2),
                ((6, 8, 10, 11, 12, 14), 1),
                ((1, 2, 5, 8, 13, 14), 3),
                ((5, 8, 10, 11, 12, 13), 3),
            ),
            Fraction(9536413, 22085448),
        ),
    ],
)
def test_exact_power_success_matches_pinned_reference(
    tickets: tuple[tuple[tuple[int, ...], int], ...], expected: Fraction
) -> None:
    assert exact_power_success(tickets) == expected


def test_twenty_random_single_tickets_match_uniform_baseline() -> None:
    rng = random.Random(20261211)
    expected = Fraction(15490, 131461)
    for _ in range(20):
        numbers = tuple(sorted(rng.sample(range(1, 39), 6)))
        zone = rng.randint(1, 8)
        assert exact_power_success(((numbers, zone),)) == expected
