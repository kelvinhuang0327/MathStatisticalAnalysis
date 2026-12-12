from __future__ import annotations

from fractions import Fraction

from lottolab.application.other_lottery_searched_layouts import SEARCHED_POWER_LAYOUTS
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.research.p638_k10_k20_layout_search_r1 import (
    HistoricalDraw,
    backtest_layout,
    exact_binomial_p_values,
    is_balanced_zone2,
    layout_probability_parts,
    pr594_crosscheck,
    relabel_tickets,
    search_power_layouts,
)


def test_probability_decomposition_matches_existing_exact_calculator() -> None:
    tickets = (
        ((1, 2, 3, 4, 5, 6), 1),
        ((1, 7, 8, 9, 10, 11), 1),
        ((12, 13, 14, 15, 16, 17), 8),
    )

    parts = layout_probability_parts(tickets)

    assert parts.total == exact_power_success(tickets)
    assert parts.main_zone_only + parts.zone2_increment == parts.total
    assert parts.main_zone_only > 0
    assert parts.zone2_increment > 0


def test_seeded_search_is_reproducible_balanced_and_monotonic() -> None:
    first = search_power_layouts(
        seed=20261211,
        max_evaluations_per_k=4,
        extension_candidates=8,
    )
    second = search_power_layouts(
        seed=20261211,
        max_evaluations_per_k=4,
        extension_candidates=8,
    )

    assert first == second
    assert tuple(result.ticket_count for result in first) == tuple(range(10, 21))
    previous = SEARCHED_POWER_LAYOUTS[9][1]
    for result in first:
        assert len(result.tickets) == result.ticket_count
        assert is_balanced_zone2(result.tickets)
        assert result.probability > previous
        parts = layout_probability_parts(result.tickets)
        assert parts.total == result.probability
        p_single = exact_power_success((result.tickets[0],))
        p_iid = 1 - (1 - p_single) ** result.ticket_count
        assert result.probability > p_iid
        previous = result.probability


def test_number_relabeling_preserves_exact_probability_decomposition() -> None:
    tickets = SEARCHED_POWER_LAYOUTS[8][0]

    assert layout_probability_parts(relabel_tickets(tickets)) == layout_probability_parts(
        tickets
    )


def test_pr594_k8_k9_exact_crosscheck_matches_stored_calculator() -> None:
    crosscheck = pr594_crosscheck()

    for ticket_count in (8, 9):
        tickets, stored_probability = SEARCHED_POWER_LAYOUTS[ticket_count]
        assert exact_power_success(tickets) == stored_probability
        assert crosscheck[str(ticket_count)]["p_layout"]["exact"] == (
            f"{stored_probability.numerator}/{stored_probability.denominator}"
        )
        assert crosscheck[str(ticket_count)]["gap_to_upper_bound"]["decimal"] > 0


def test_exact_binomial_tail_and_two_sided_values() -> None:
    values = exact_binomial_p_values(1, 1, Fraction(1, 2))

    assert values["one_sided_greater_or_equal"] == Fraction(1, 2)
    assert values["one_sided_less_or_equal"] == 1
    assert values["two_sided_probability_ordering"] == 1


def test_backtest_uses_official_evaluator_for_each_fixed_layout() -> None:
    tickets = (((1, 2, 3, 4, 5, 6), 8),)
    draws = (
        HistoricalDraw("1", "2026-01-01", (1, 2, 3, 4, 5, 6), 8),
        HistoricalDraw("2", "2026-01-02", (7, 8, 9, 10, 11, 12), 1),
    )

    result = backtest_layout(tickets, draws, Fraction(1, 2))

    assert result["success_periods"] == 1
    assert result["evaluation_periods"] == 2
    assert result["actual_success_rate"]["exact"] == "1/2"
    assert result["prediction_gain"]["exact"] == "0/1"
