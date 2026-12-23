from __future__ import annotations

from fractions import Fraction
from math import comb
from typing import cast

import pytest

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, exact_win_probability
from lottolab.application.fixed_layout_reference_registration import (
    FIXED_LAYOUT_REFERENCE_SPECS,
    FixedLayoutReferenceImplementation,
    FixedLayoutReferenceSpec,
    fixed_layout_reference_bindings,
    verify_ticket_group_sha256,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.domain.draws import LotteryType

EXPECTED_RATES: dict[tuple[LotteryType, int], tuple[float, float]] = {
    (LotteryType.DAILY_539, 13): (89.88, 79.26),
    (LotteryType.DAILY_539, 14): (92.10, 81.62),
    (LotteryType.DAILY_539, 15): (93.88, 83.72),
    (LotteryType.DAILY_539, 16): (95.20, 85.57),
    (LotteryType.DAILY_539, 17): (95.94, 87.22),
    (LotteryType.DAILY_539, 18): (97.27, 88.67),
    (LotteryType.DAILY_539, 19): (97.92, 89.97),
    (LotteryType.DAILY_539, 20): (98.10, 91.11),
    (LotteryType.POWER_LOTTO, 11): (87.48, 74.82),
    (LotteryType.POWER_LOTTO, 12): (89.95, 77.79),
    (LotteryType.POWER_LOTTO, 13): (92.12, 80.40),
    (LotteryType.POWER_LOTTO, 14): (94.13, 82.71),
    (LotteryType.POWER_LOTTO, 15): (95.88, 84.75),
    (LotteryType.POWER_LOTTO, 16): (97.78, 86.55),
    (LotteryType.POWER_LOTTO, 17): (98.21, 88.13),
    (LotteryType.POWER_LOTTO, 18): (98.65, 89.53),
    (LotteryType.POWER_LOTTO, 19): (99.03, 90.76),
    (LotteryType.POWER_LOTTO, 20): (99.28, 91.85),
    (LotteryType.BIG_LOTTO, 9): (26.83, 24.65),
    (LotteryType.BIG_LOTTO, 11): (31.82, 29.24),
    (LotteryType.BIG_LOTTO, 12): (34.29, 31.43),
    (LotteryType.BIG_LOTTO, 13): (36.72, 33.55),
    (LotteryType.BIG_LOTTO, 14): (39.16, 35.61),
    (LotteryType.BIG_LOTTO, 15): (41.58, 37.60),
    (LotteryType.BIG_LOTTO, 16): (43.95, 39.53),
    (LotteryType.BIG_LOTTO, 17): (46.08, 41.40),
    (LotteryType.BIG_LOTTO, 18): (48.10, 43.22),
    (LotteryType.BIG_LOTTO, 19): (50.10, 44.97),
    (LotteryType.BIG_LOTTO, 20): (52.10, 46.68),
}


def _exact_and_random(spec: FixedLayoutReferenceSpec) -> tuple[Fraction, Fraction]:
    if spec.lottery_type is LotteryType.DAILY_539:
        tickets = tuple(cast(tuple[int, ...], ticket) for ticket in spec.tickets)
        exact = exact_t539_success_probability(tickets)
        single = exact_t539_success_probability(((1, 2, 3, 4, 5),))
        return exact, 1 - (1 - single) ** spec.ticket_count
    if spec.lottery_type is LotteryType.POWER_LOTTO:
        tickets = tuple(cast(tuple[tuple[int, ...], int], ticket) for ticket in spec.tickets)
        exact = exact_power_success(tickets)
        single = exact_power_success((((1, 2, 3, 4, 5, 6), 1),))
        return exact, 1 - (1 - single) ** spec.ticket_count

    main_draw_count = comb(49, 6)
    outright_draws = sum(comb(6, hits) * comb(43, 6 - hits) for hits in range(3, 7))
    two_main_draws = comb(6, 2) * comb(43, 4)
    single = Fraction(outright_draws, main_draw_count) + Fraction(
        two_main_draws * 4, main_draw_count * 43
    )
    return (
        exact_win_probability(
            tuple(cast(tuple[int, ...], ticket) for ticket in spec.tickets),
            OFFICIAL_ANY_PRIZE,
        ),
        1 - (1 - single) ** spec.ticket_count,
    )


def test_all_29_fixed_layout_rates_match_the_pinned_exact_and_random_baselines() -> None:
    assert len(FIXED_LAYOUT_REFERENCE_SPECS) == 29
    assert {(spec.lottery_type, spec.ticket_count) for spec in FIXED_LAYOUT_REFERENCE_SPECS} == set(
        EXPECTED_RATES
    )

    for spec in FIXED_LAYOUT_REFERENCE_SPECS:
        exact, random = _exact_and_random(spec)
        expected_exact, expected_random = EXPECTED_RATES[(spec.lottery_type, spec.ticket_count)]
        assert exact == spec.exact_probability
        assert random == spec.random_probability
        assert abs(float(exact * 100) - expected_exact) <= 0.01
        assert abs(float(random * 100) - expected_random) <= 0.01


def test_all_portfolios_are_legal_unique_and_bound_with_their_static_ticket_hash() -> None:
    expected_counts = {
        LotteryType.DAILY_539: 8,
        LotteryType.POWER_LOTTO: 10,
        LotteryType.BIG_LOTTO: 11,
    }
    assert {
        lottery: len(fixed_layout_reference_bindings(lottery)) for lottery in expected_counts
    } == expected_counts
    assert len({spec.tickets_sha256 for spec in FIXED_LAYOUT_REFERENCE_SPECS}) == 29

    for spec in FIXED_LAYOUT_REFERENCE_SPECS:
        assert len(spec.tickets) == spec.ticket_count
        assert "固定排法參考" in spec.strategy_name
        assert "非預測" in spec.strategy_name
        verify_ticket_group_sha256(spec.lottery_type, spec.tickets, spec.tickets_sha256)
        FixedLayoutReferenceImplementation(
            strategy_id=spec.strategy_id,
            strategy_name=spec.strategy_name,
            strategy_version=spec.strategy_version,
            lottery_type=spec.lottery_type,
            native_ticket_count=spec.ticket_count,
            tickets=spec.tickets,
            tickets_sha256=spec.tickets_sha256,
        )


def test_changing_a_ticket_number_fails_its_static_sha256_check() -> None:
    spec = next(
        spec
        for spec in FIXED_LAYOUT_REFERENCE_SPECS
        if spec.lottery_type is LotteryType.DAILY_539
    )
    first_ticket = spec.tickets[0]
    main_numbers = cast(tuple[int, ...], first_ticket)
    replacement = next(number for number in range(1, 40) if number not in main_numbers)
    changed_ticket = tuple(sorted((*main_numbers[:-1], replacement)))
    changed_portfolio = (changed_ticket, *spec.tickets[1:])

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        verify_ticket_group_sha256(
            spec.lottery_type,
            changed_portfolio,
            spec.tickets_sha256,
        )
