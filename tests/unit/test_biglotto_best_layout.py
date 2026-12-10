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
    exact_portfolio_probability,
    portfolio_geometry_key,
)
from lottolab.interfaces.cli.main import app


def test_best_layout_probabilities_match_exact_probability() -> None:
    assert set(BEST_LAYOUT_TICKETS) == set(BEST_LAYOUT_SUCCESS_PROBABILITIES)
    for ticket_count, tickets in BEST_LAYOUT_TICKETS.items():
        assert len(tickets) == ticket_count
        assert exact_portfolio_probability(tickets) == (
            BEST_LAYOUT_SUCCESS_PROBABILITIES[ticket_count]
        )


def test_random_portfolios_remap_to_the_best_geometry_for_each_count() -> None:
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
    # 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48. The k=10 layout
    # order is 7, 9, 10, 21, 23, 34, 36, 38, 43, 46, 47, 1, 2, 3, 4, 5, 6,
    # 8, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 22, 24, 25, 26, 27, 28,
    # 29, 30, 31, 32, 33, 35, 37, 39, 40, 41, 42, 44, 45, 48, 49.
    tickets = ((49, 2, 10, 4, 7, 1),) * 10
    expected = (
        (11, 18, 24, 27, 34, 47),
        (5, 12, 29, 39, 41, 43),
        (6, 7, 13, 22, 25, 44),
        (7, 10, 14, 19, 20, 35),
        (4, 8, 15, 28, 33, 49),
        (2, 8, 9, 10, 16, 21),
        (3, 9, 17, 31, 46, 49),
        (2, 3, 26, 30, 32, 38),
        (1, 23, 36, 37, 40, 48),
        (1, 4, 5, 6, 42, 45),
    )

    assert remap_to_best_layout(tickets) == expected


@pytest.mark.parametrize(
    ("tickets", "message"),
    [
        (((1, 2, 3, 4, 5, 6),) * 9, "unsupported ticket count 9"),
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
