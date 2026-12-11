"""Exact probability and remapping coverage for Power Lotto best layouts."""

from __future__ import annotations

import random
from fractions import Fraction

import pytest
from typer.testing import CliRunner

from lottolab.application.power_lotto_best_layout import (
    BEST_LAYOUT_SUCCESS_PROBABILITIES,
    BEST_LAYOUT_TICKETS,
    remap_to_best_layout,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.interfaces.cli.main import app

EXPECTED_PROBABILITIES = {
    2: Fraction(2551319, 11042724),
    3: Fraction(1250159, 3680908),
    4: Fraction(816439, 1840454),
    5: Fraction(2997895, 5521362),
    7: Fraction(1319525, 1840454),
    10: Fraction(18738271, 22085448),
    11: Fraction(459875, 525844),
    12: Fraction(1804955, 2007768),
    25: Fraction(7360545, 7361816),
}

HAND_COMPUTED_INPUT = (
    ((1, 2, 3, 4, 5, 6), 7),
    ((1, 2, 3, 7, 8, 9), 7),
    ((1, 10, 11, 12, 13, 14), 3),
    ((2, 15, 16, 17, 18, 19), 7),
)
HAND_COMPUTED_OUTPUT = (
    ((1, 11, 18, 20, 21, 24), 2),
    ((2, 5, 8, 12, 14, 23), 7),
    ((3, 4, 6, 10, 17, 19), 1),
    ((7, 9, 13, 15, 16, 22), 3),
)


def _geometry_key(tickets: tuple[tuple[tuple[int, ...], int], ...]) -> object:
    memberships = tuple(
        sorted(
            tuple(
                ticket_index
                for ticket_index, (numbers, _zone) in enumerate(tickets)
                if number in numbers
            )
            for number in range(1, 39)
        )
    )
    zone_classes: dict[int, int] = {}
    grouping: list[int] = []
    for _numbers, zone in tickets:
        if zone not in zone_classes:
            zone_classes[zone] = len(zone_classes)
        grouping.append(zone_classes[zone])
    return memberships, tuple(grouping)


def _random_portfolio(
    generator: random.Random, ticket_count: int
) -> tuple[tuple[tuple[int, ...], int], ...]:
    first = tuple(generator.sample(range(1, 39), 6))
    remaining = tuple(number for number in range(1, 39) if number not in first)
    overlapping = (*first[:3], *generator.sample(remaining, 3))
    mains = [first, overlapping]
    mains.extend(tuple(generator.sample(range(1, 39), 6)) for _ in range(ticket_count - 2))
    zones = [generator.randint(1, 8) for _ in range(ticket_count)]
    zones[1] = zones[0]
    return tuple(zip(mains, zones, strict=True))


def test_all_best_layouts_are_legal_and_match_exact_probabilities() -> None:
    assert set(BEST_LAYOUT_TICKETS) == set(EXPECTED_PROBABILITIES)
    assert dict(BEST_LAYOUT_SUCCESS_PROBABILITIES) == EXPECTED_PROBABILITIES

    for ticket_count, tickets in BEST_LAYOUT_TICKETS.items():
        assert len(tickets) == ticket_count
        for numbers, zone in tickets:
            assert len(numbers) == 6
            assert len(set(numbers)) == 6
            assert all(type(number) is int and 1 <= number <= 38 for number in numbers)
            assert type(zone) is int and 1 <= zone <= 8
        assert tickets == tuple(sorted(tickets, key=lambda ticket: (ticket[0], ticket[1])))
        assert exact_power_success(tickets) == EXPECTED_PROBABILITIES[ticket_count]


def test_random_portfolios_remap_to_best_geometry_and_probability() -> None:
    generator = random.Random(20261211)
    for ticket_count, best_layout in BEST_LAYOUT_TICKETS.items():
        expected_geometry = _geometry_key(best_layout)
        for _ in range(30):
            tickets = _random_portfolio(generator, ticket_count)
            assert set(tickets[0][0]) & set(tickets[1][0])
            assert tickets[0][1] == tickets[1][1]

            rearranged = remap_to_best_layout(tickets)
            assert _geometry_key(rearranged) == expected_geometry
            assert exact_power_success(rearranged) == EXPECTED_PROBABILITIES[ticket_count]


def test_hand_computed_four_ticket_example_matches_exact_results() -> None:
    before = exact_power_success(HAND_COMPUTED_INPUT)
    rearranged = remap_to_best_layout(HAND_COMPUTED_INPUT)
    after = exact_power_success(rearranged)

    assert before == Fraction(83095, 262922)
    assert rearranged == HAND_COMPUTED_OUTPUT
    assert after == EXPECTED_PROBABILITIES[4]


def test_duplicate_input_tickets_are_rearranged_and_exactly_scored() -> None:
    tickets = (((1, 2, 3, 4, 5, 6), 7),) * 4
    rearranged = remap_to_best_layout(tickets)

    assert _geometry_key(rearranged) == _geometry_key(BEST_LAYOUT_TICKETS[4])
    assert exact_power_success(tickets) == exact_power_success(tickets[:1])
    assert exact_power_success(rearranged) == EXPECTED_PROBABILITIES[4]


@pytest.mark.parametrize(
    "tickets",
    [
        (((1, 2, 3, 4, 5, 6), 1),),
        (),
        (((0, 2, 3, 4, 5, 6), 1), ((1, 2, 3, 4, 5, 6), 1)),
        (((1, 2, 3, 4, 5, 39), 1), ((1, 2, 3, 4, 5, 6), 1)),
        (((1, 2, 3, 4, 5, 5), 1), ((1, 2, 3, 4, 5, 6), 1)),
        (((1, 2, 3, 4, 5), 1), ((1, 2, 3, 4, 5, 6), 1)),
        (((1, 2, 3, 4, 5, True), 1), ((1, 2, 3, 4, 5, 6), 1)),
        (((1, 2, 3, 4, 5, 6), 0), ((1, 2, 3, 4, 5, 6), 1)),
        (((1, 2, 3, 4, 5, 6), 9), ((1, 2, 3, 4, 5, 6), 1)),
        (((1, 2, 3, 4, 5, 6), True), ((1, 2, 3, 4, 5, 6), 1)),
    ],
)
def test_invalid_inputs_raise_value_error(
    tickets: tuple[tuple[tuple[int, ...], int], ...],
) -> None:
    with pytest.raises(ValueError):
        remap_to_best_layout(tickets)


def test_cli_prints_hand_computed_tickets_and_exact_probabilities() -> None:
    result = CliRunner().invoke(
        app,
        [
            "power-lotto-best-layout",
            "--ticket",
            "1,2,3,4,5,6:7",
            "--ticket",
            "1,2,3,7,8,9:7",
            "--ticket",
            "1,10,11,12,13,14:3",
            "--ticket",
            "2,15,16,17,18,19:7",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Original tickets:" in result.output
    assert "Rearranged tickets:" in result.output
    assert "1: 1, 11, 18, 20, 21, 24 | 2" in result.output
    assert "Exact success probability before: 83095/262922 (31.604430%)" in result.output
    assert "Exact success probability after:  816439/1840454 (44.360739%)" in result.output
