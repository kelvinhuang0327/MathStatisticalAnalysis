from __future__ import annotations

from fractions import Fraction
from typing import cast

from lottolab.application.fixed_layout_flr2_registration import (
    FIXED_LAYOUT_FLR2_SPECS,
    fixed_layout_flr2_bindings,
)
from lottolab.application.fixed_layout_reference_registration import (
    FixedLayoutReferenceImplementation,
    FixedLayoutReferenceSpec,
    verify_ticket_group_sha256,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.domain.draws import LotteryType

EXPECTED_EXACT: dict[tuple[LotteryType, int], Fraction] = {
    (LotteryType.DAILY_539, 16): Fraction(548144, 575757),
    (LotteryType.DAILY_539, 17): Fraction(14978, 15561),
    (LotteryType.DAILY_539, 19): Fraction(564730, 575757),
    (LotteryType.DAILY_539, 20): Fraction(81293, 82251),
    (LotteryType.POWER_LOTTO, 11): Fraction(6441223, 7361816),
    (LotteryType.POWER_LOTTO, 12): Fraction(2484509, 2760681),
    (LotteryType.POWER_LOTTO, 15): Fraction(3028129, 3155064),
    (LotteryType.POWER_LOTTO, 16): Fraction(7198575, 7361816),
    (LotteryType.POWER_LOTTO, 17): Fraction(904340, 920227),
    (LotteryType.POWER_LOTTO, 18): Fraction(53401, 54131),
    (LotteryType.POWER_LOTTO, 20): Fraction(10964293, 11042724),
}


def _exact_and_random(spec: FixedLayoutReferenceSpec) -> tuple[Fraction, Fraction]:
    if spec.lottery_type is LotteryType.DAILY_539:
        tickets = tuple(cast(tuple[int, ...], ticket) for ticket in spec.tickets)
        exact = exact_t539_success_probability(tickets)
        single = exact_t539_success_probability(((1, 2, 3, 4, 5),))
    else:
        tickets = tuple(cast(tuple[tuple[int, ...], int], ticket) for ticket in spec.tickets)
        exact = exact_power_success(tickets)
        single = exact_power_success((((1, 2, 3, 4, 5, 6), 1),))
    return exact, 1 - (1 - single) ** spec.ticket_count


def test_flr2_pins_the_eleven_exact_best_known_layouts() -> None:
    assert len(FIXED_LAYOUT_FLR2_SPECS) == 11
    assert {(spec.lottery_type, spec.ticket_count) for spec in FIXED_LAYOUT_FLR2_SPECS} == set(
        EXPECTED_EXACT
    )
    assert all(
        spec.strategy_version == "FIXED_BEST_KNOWN_LAYOUT_FLR2"
        for spec in FIXED_LAYOUT_FLR2_SPECS
    )
    assert len({spec.strategy_id for spec in FIXED_LAYOUT_FLR2_SPECS}) == 11

    for spec in FIXED_LAYOUT_FLR2_SPECS:
        exact, random = _exact_and_random(spec)
        assert exact == EXPECTED_EXACT[(spec.lottery_type, spec.ticket_count)]
        assert spec.exact_probability == exact
        assert spec.random_probability == random
        assert "固定排法參考" in spec.strategy_name
        assert "非預測" in spec.strategy_name
        assert "已知最佳但未證明" in spec.strategy_name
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


def test_flr2_bindings_are_distinct_and_complete_per_lottery() -> None:
    for lottery_type, expected_count in (
        (LotteryType.DAILY_539, 4),
        (LotteryType.POWER_LOTTO, 7),
    ):
        bindings = fixed_layout_flr2_bindings(lottery_type)
        assert len(bindings) == expected_count
        assert {binding.strategy.strategy_id for binding in bindings} == {
            spec.strategy_id
            for spec in FIXED_LAYOUT_FLR2_SPECS
            if spec.lottery_type is lottery_type
        }
        assert all(binding.strategy.fingerprint for binding in bindings)
        assert all(binding.strategy.behavior.value == "DETERMINISTIC" for binding in bindings)
