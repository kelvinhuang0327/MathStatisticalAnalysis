from __future__ import annotations

from fractions import Fraction
from itertools import combinations
from math import comb

from lottolab.application.fixed_layout_reference_replay import (
    FixedPowerLayoutReference,
    FixedT539LayoutReference,
    fixed_best_known_layout_reference_bindings,
)
from lottolab.application.other_lottery_layout_search import best_known_power, best_known_t539
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior
from lottolab.strategies.adapters.base import CausalDrawRow

T539_EXPECTED = {
    6: (60.31, 51.62, 8.69),
    8: (75.14, 62.02, 13.12),
    9: (78.29, 66.35, 11.94),
}
POWER_EXPECTED = {
    6: (63.77, 52.87, 10.90),
    7: (71.70, 58.42, 13.27),
    8: (78.89, 63.32, 15.57),
    9: (81.94, 67.64, 14.30),
    10: (84.84, 71.46, 13.39),
    11: (87.45, 74.82, 12.64),
    12: (89.90, 77.79, 12.11),
}


def _direct_t539_probability(tickets: tuple[tuple[int, ...], ...]) -> Fraction:
    ticket_masks = tuple(sum(1 << (number - 1) for number in ticket) for ticket in tickets)
    successful_draws = 0
    for numbers in combinations(range(1, 40), 5):
        draw_mask = sum(1 << (number - 1) for number in numbers)
        if any((draw_mask & ticket_mask).bit_count() >= 2 for ticket_mask in ticket_masks):
            successful_draws += 1
    return Fraction(successful_draws, comb(39, 5))


def _direct_power_probability(
    tickets: tuple[tuple[tuple[int, ...], int], ...],
) -> Fraction:
    ticket_masks = tuple(
        (sum(1 << (number - 1) for number in numbers), power_number)
        for numbers, power_number in tickets
    )
    successful_draws = 0
    for numbers in combinations(range(1, 39), 6):
        draw_mask = sum(1 << (number - 1) for number in numbers)
        any_three_or_more = False
        successful_power_numbers = 0
        for ticket_mask, power_number in ticket_masks:
            matches = (draw_mask & ticket_mask).bit_count()
            if matches >= 3:
                any_three_or_more = True
                break
            if matches >= 1:
                successful_power_numbers |= 1 << (power_number - 1)
        successful_draws += (
            8 if any_three_or_more else successful_power_numbers.bit_count()
        )
    return Fraction(successful_draws, 8 * comb(38, 6))


def test_fixed_layout_references_have_the_expected_exact_and_random_rates() -> None:
    t539_single = exact_t539_success_probability(((1, 2, 3, 4, 5),))
    for ticket_count, expected in T539_EXPECTED.items():
        layout = best_known_t539(ticket_count)
        assert layout is not None
        exact = exact_t539_success_probability(layout.tickets)
        random = 1 - (1 - t539_single) ** ticket_count
        actual = (float(exact * 100), float(random * 100), float((exact - random) * 100))
        assert tuple(round(value, 2) for value in actual) == expected

    power_single = exact_power_success((((1, 2, 3, 4, 5, 6), 1),))
    for ticket_count, expected in POWER_EXPECTED.items():
        layout = best_known_power(ticket_count)
        assert layout is not None
        exact = exact_power_success(layout.tickets)
        random = 1 - (1 - power_single) ** ticket_count
        actual = (float(exact * 100), float(random * 100), float((exact - random) * 100))
        assert tuple(round(value, 2) for value in actual) == expected


def test_all_ten_layout_probabilities_match_full_draw_enumeration() -> None:
    for ticket_count in T539_EXPECTED:
        layout = best_known_t539(ticket_count)
        assert layout is not None
        assert _direct_t539_probability(layout.tickets) == exact_t539_success_probability(
            layout.tickets
        )

    for ticket_count in POWER_EXPECTED:
        layout = best_known_power(ticket_count)
        assert layout is not None
        assert _direct_power_probability(layout.tickets) == exact_power_success(layout.tickets)


def test_bindings_emit_the_same_fixed_tickets_for_any_history() -> None:
    history = (CausalDrawRow(draw="dummy", date="2000-01-01", numbers=(1, 2, 3, 4, 5)),)
    for lottery_type in (LotteryType.DAILY_539, LotteryType.POWER_LOTTO):
        bindings = fixed_best_known_layout_reference_bindings(lottery_type)
        assert len(bindings) == (3 if lottery_type is LotteryType.DAILY_539 else 7)
        for binding in bindings:
            assert binding.strategy.behavior is ReplayBehavior.DETERMINISTIC
            assert binding.strategy.min_history == 0
            assert "非預測" in binding.strategy.strategy_name
            implementation = binding.implementation
            assert isinstance(
                implementation,
                FixedT539LayoutReference | FixedPowerLayoutReference,
            )
            if isinstance(implementation, FixedT539LayoutReference):
                assert all(tuple(sorted(ticket)) == ticket for ticket in implementation.tickets)
            else:
                assert all(
                    tuple(sorted(numbers)) == numbers
                    for numbers, _power_number in implementation.tickets
                )
            method = implementation.get_bets_with_emission
            assert method((), lottery_type) == method(history, lottery_type)
