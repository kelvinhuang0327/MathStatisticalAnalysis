"""Exact probability and remapping coverage for DAILY_539 best layouts."""

from __future__ import annotations

import random
from fractions import Fraction

import pytest
from typer.testing import CliRunner

from lottolab.application.t539_best_layout import (
    BEST_LAYOUT_SUCCESS_PROBABILITIES,
    BEST_LAYOUT_TICKETS,
    exact_t539_success_probability,
    remap_to_best_layout,
)
from lottolab.interfaces.cli.main import app


def test_best_layout_constants_match_exact_probability() -> None:
    assert set(BEST_LAYOUT_TICKETS) == set(BEST_LAYOUT_SUCCESS_PROBABILITIES)
    for ticket_count, tickets in BEST_LAYOUT_TICKETS.items():
        assert len(tickets) == ticket_count
        assert exact_t539_success_probability(tickets) == (
            BEST_LAYOUT_SUCCESS_PROBABILITIES[ticket_count]
        )


@pytest.mark.parametrize(
    ("tickets", "expected"),
    [
        (
            ((1, 11, 22, 25, 39), (5, 16, 17, 18, 24)),
            ((1, 11, 22, 25, 39), (5, 16, 17, 18, 24)),
        ),
        (
            ((5, 13, 25, 32, 34), (4, 22, 31, 37, 39)),
            ((5, 13, 25, 32, 34), (4, 22, 31, 37, 39)),
        ),
        (
            (
                (10, 13, 23, 27, 37),
                (1, 4, 19, 37, 39),
                (1, 13, 20, 37, 39),
            ),
            (
                (37, 13, 1, 39, 10),
                (23, 27, 4, 19, 20),
                (2, 3, 5, 6, 7),
            ),
        ),
    ],
)
def test_geometry_remap_examples_match(
    tickets: tuple[tuple[int, ...], ...], expected: tuple[tuple[int, ...], ...]
) -> None:
    assert remap_to_best_layout(tickets) == expected


def test_random_inputs_remap_to_exact_best_probability() -> None:
    generator = random.Random(5392026)
    for ticket_count, expected_probability in BEST_LAYOUT_SUCCESS_PROBABILITIES.items():
        for _ in range(50):
            tickets = tuple(
                tuple(generator.sample(range(1, 40), 5)) for _ in range(ticket_count)
            )
            rearranged = remap_to_best_layout(tickets)
            assert exact_t539_success_probability(rearranged) == expected_probability


@pytest.mark.parametrize(
    ("tickets", "message"),
    [
        (((1, 2, 3, 4, 5),) * 6, "unsupported ticket count 6"),
        (((1, 2, 3, 4), (6, 7, 8, 9, 10)), "exactly 5 numbers"),
        (((1, 2, 3, 4, 5, 6), (6, 7, 8, 9, 10)), "exactly 5 numbers"),
        (((1, 2, 3, 3, 5), (6, 7, 8, 9, 10)), "duplicate numbers"),
        (((0, 2, 3, 4, 5), (6, 7, 8, 9, 10)), "range 1-39"),
        (((1, 2, 3, 4, 40), (6, 7, 8, 9, 10)), "range 1-39"),
        (((1, 2, 3, 4, True), (6, 7, 8, 9, 10)), "must be integers"),
    ],
)
def test_invalid_inputs_raise_value_error(
    tickets: tuple[tuple[int, ...], ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        remap_to_best_layout(tickets)


def test_exact_probability_accepts_one_ticket() -> None:
    probability = exact_t539_success_probability(((1, 2, 3, 4, 5),))
    assert isinstance(probability, Fraction)
    assert Fraction(0, 1) < probability < Fraction(1, 1)


def test_cli_prints_tickets_and_exact_before_after_probabilities() -> None:
    result = CliRunner().invoke(
        app,
        [
            "t539-best-layout",
            "--ticket",
            "10,13,23,27,37",
            "--ticket",
            "1,4,19,37,39",
            "--ticket",
            "1,13,20,37,39",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Original tickets:" in result.output
    assert "Rearranged tickets:" in result.output
    assert "37, 13, 1, 39, 10" in result.output
    assert "23, 27, 4, 19, 20" in result.output
    assert "2, 3, 5, 6, 7" in result.output
    assert "Exact success probability before: 10/39 (25.641026%)" in result.output
    assert "Exact success probability after:  62521/191919 (32.576764%)" in result.output
