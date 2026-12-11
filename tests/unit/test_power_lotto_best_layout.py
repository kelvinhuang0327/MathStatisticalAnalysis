"""Exact probability and remapping coverage for Power Lotto best layouts."""

from __future__ import annotations

from fractions import Fraction

import pytest
from typer.testing import CliRunner

from lottolab.application.power_lotto_best_layout import (
    BEST_LAYOUT_PROVEN_OPTIMAL_TICKET_COUNTS,
    BEST_LAYOUT_SUCCESS_PROBABILITIES,
    BEST_LAYOUT_TICKETS,
    BEST_LAYOUT_UPPER_BOUNDS,
    has_known_best_layout,
    remap_to_best_layout,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.interfaces.cli.main import app

EXPECTED_REPORT_PROBABILITIES = {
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


def test_every_snapshot_matches_report_exact_probabilities() -> None:
    assert set(BEST_LAYOUT_TICKETS) == set(EXPECTED_REPORT_PROBABILITIES)
    assert BEST_LAYOUT_SUCCESS_PROBABILITIES == EXPECTED_REPORT_PROBABILITIES
    for ticket_count, tickets in BEST_LAYOUT_TICKETS.items():
        assert len(tickets) == ticket_count
        assert exact_power_success(tickets) == EXPECTED_REPORT_PROBABILITIES[ticket_count]


def test_known_layout_proof_status_and_bounds_match_report() -> None:
    assert frozenset({2, 3, 4, 5, 7}) == BEST_LAYOUT_PROVEN_OPTIMAL_TICKET_COUNTS
    assert {
        10: Fraction(4919975, 5521362),
        11: Fraction(2550761, 2760681),
        12: Fraction(2621261, 2760681),
        25: Fraction(1, 1),
    } == BEST_LAYOUT_UPPER_BOUNDS


def test_remapping_preserves_preference_order_and_improves_exact_rate() -> None:
    tickets = (
        ((10, 11, 12, 13, 14, 15), 8),
        ((10, 11, 12, 13, 14, 16), 8),
    )

    rearranged = remap_to_best_layout(tickets)

    assert rearranged == (
        ((10, 11, 12, 13, 14, 15), 8),
        ((1, 2, 3, 4, 5, 16), 1),
    )
    assert exact_power_success(tickets) < exact_power_success(rearranged)
    assert exact_power_success(rearranged) == BEST_LAYOUT_SUCCESS_PROBABILITIES[2]


def test_unknown_ticket_count_returns_original_tickets_unchanged() -> None:
    tickets = (((1, 2, 3, 4, 5, 6), 1),) * 6

    assert not has_known_best_layout(6)
    assert remap_to_best_layout(tickets) == tickets
    assert exact_power_success(tickets) == exact_power_success(
        remap_to_best_layout(tickets)
    )


@pytest.mark.parametrize(
    ("tickets", "message"),
    [
        ((), "at least one ticket"),
        ((((1, 2, 3, 4, 5), 1),), "exactly 6 zone-1 numbers"),
        ((((1, 2, 3, 4, 5, 5), 1),), "must be distinct"),
        ((((0, 2, 3, 4, 5, 6), 1),), "range 1..38"),
        ((((1, 2, 3, 4, 5, 6), 9),), "zone 2 must be an integer in 1..8"),
        ((((1, 2, 3, 4, 5, 6), True),), "zone 2 must be an integer in 1..8"),
    ],
)
def test_invalid_inputs_raise_value_error(
    tickets: tuple[tuple[tuple[int, ...], int], ...], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        remap_to_best_layout(tickets)


def test_cli_displays_exact_probabilities_and_proven_status() -> None:
    result = CliRunner().invoke(
        app,
        [
            "power-lotto-best-layout",
            "--ticket",
            "1,2,3,4,5,6,1",
            "--ticket",
            "7,8,9,10,11,12,1",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "globally optimal (proven) for 2 tickets" in result.output
    assert "Exact success probability before: 574759/3155064 (18.217031%)" in result.output
    assert "Exact success probability after:  2551319/11042724 (23.104073%)" in result.output


def test_cli_marks_unknown_layout_and_returns_original_ticket() -> None:
    result = CliRunner().invoke(
        app,
        ["power-lotto-best-layout", "--ticket", "1,2,3,4,5,6,1"],
    )

    assert result.exit_code == 0, result.output
    assert "Known layout: unavailable for 1 tickets" in result.output
    assert "1, 2, 3, 4, 5, 6; zone 2: 1" in result.output
    assert "Exact success probability before: 15490/131461 (11.782962%)" in result.output
    assert "Exact success probability after:  15490/131461 (11.782962%)" in result.output
