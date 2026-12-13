"""Exact probability and remapping coverage for Big Lotto best layouts."""

from __future__ import annotations

import random

import pytest
from typer.testing import CliRunner

from lottolab.application.biglotto_best_layout import (
    BEST_LAYOUT_SUCCESS_PROBABILITIES,
    BEST_LAYOUT_TICKETS,
    remap_to_best_layout,
)
from lottolab.application.replay_official_ranking import (
    exact_ranked_portfolio_probability,
    portfolio_geometry_key,
)
from lottolab.interfaces.cli.main import app

EXPECTED_TICKET_COUNTS = (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 25, 30, 40, 54)


def test_best_layout_probabilities_match_exact_probability() -> None:
    assert set(BEST_LAYOUT_TICKETS) == set(EXPECTED_TICKET_COUNTS)
    assert set(BEST_LAYOUT_TICKETS) == set(BEST_LAYOUT_SUCCESS_PROBABILITIES)
    for ticket_count, tickets in BEST_LAYOUT_TICKETS.items():
        assert len(tickets) == ticket_count
        assert exact_ranked_portfolio_probability(tickets) == (
            BEST_LAYOUT_SUCCESS_PROBABILITIES[ticket_count]
        )


def test_random_portfolios_remap_to_the_best_geometry_for_each_count() -> None:
    assert set(BEST_LAYOUT_TICKETS) == set(EXPECTED_TICKET_COUNTS)
    generator = random.Random(20261210)
    for ticket_count, best_layout in BEST_LAYOUT_TICKETS.items():
        expected_geometry = portfolio_geometry_key(best_layout)
        for _ in range(30):
            tickets = tuple(
                tuple(generator.sample(range(1, 50), 6))
                for _ in range(ticket_count)
            )
            rearranged = remap_to_best_layout(tickets)
            assert portfolio_geometry_key(rearranged) == expected_geometry


def test_hand_computed_tie_breaking_example_maps_each_ticket() -> None:
    # Input is ten copies of (49, 2, 10, 4, 7, 1). Its strategy order is
    # 49, 2, 10, 4, 7, 1, 3, 5, 6, 8, 9, 11, 12, 13, 14, 15, 16, 17, 18,
    # 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35,
    # 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48. Applying the
    # stated frequency and tie-break rules independently to the new k=10
    # snapshot gives layout order 7, 8, 9, 13, 24, 28, 33, 36, 44, 47, 49,
    # 1, 2, 3, 4, 5, 6, 10, 11, 12, 14, 15, 16, 17, 18, 19, 20, 21, 22,
    # 23, 25, 26, 27, 29, 30, 31, 32, 34, 35, 37, 38, 39, 40, 41, 42, 43,
    # 45, 46, 48. Mapping those positions yields the expected tickets below.
    tickets = ((49, 2, 10, 4, 7, 1),) * 10
    expected = (
        (11, 19, 22, 25, 37, 43),
        (7, 12, 20, 21, 42, 48),
        (7, 8, 13, 29, 30, 32),
        (1, 5, 9, 14, 24, 28),
        (1, 3, 10, 15, 17, 41),
        (2, 5, 6, 10, 16, 49),
        (3, 4, 9, 40, 47, 49),
        (2, 8, 27, 31, 44, 45),
        (4, 6, 18, 26, 35, 39),
        (23, 33, 34, 36, 38, 46),
    )

    assert remap_to_best_layout(tickets) == expected


@pytest.mark.parametrize(
    ("tickets", "message"),
    [
        (((1, 2, 3, 4, 5, 6),), "unsupported ticket count 1"),
        (((1, 2, 3, 4, 5, 6),) * 14, "unsupported ticket count 14"),
        (((1, 2, 3, 4, 5),) * 10, "exactly 6 numbers"),
        (((1, 2, 3, 4, 5, 6, 7),) * 10, "exactly 6 numbers"),
        (((1, 2, 3, 4, 5, 5),) * 10, "duplicate numbers"),
        (((0, 2, 3, 4, 5, 6),) * 10, "range 1-49"),
        (((1, 2, 3, 4, 5, 50),) * 10, "range 1-49"),
        (((1, 2, 3, 4, 5, True),) * 10, "must be integers"),
        ((), "unsupported ticket count 0"),
    ],
)
def test_invalid_inputs_raise_value_error(
    tickets: tuple[tuple[int, ...], ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        remap_to_best_layout(tickets)


def test_cli_displays_k13_exact_probabilities_before_and_after() -> None:
    expected_probability = BEST_LAYOUT_SUCCESS_PROBABILITIES[13]
    result = CliRunner().invoke(
        app,
        [
            "biglotto-best-layout",
            *[
                argument
                for ticket in BEST_LAYOUT_TICKETS[13]
                for argument in ("--ticket", ",".join(map(str, ticket)))
            ],
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Original tickets:" in result.output
    assert "Rearranged tickets:" in result.output
    probability_text = (
        f"{expected_probability.numerator}/{expected_probability.denominator} "
        f"({float(expected_probability * 100):.6f}%)"
    )
    assert f"Exact success probability before: {probability_text}" in result.output
    assert f"Exact success probability after:  {probability_text}" in result.output
