from __future__ import annotations

from fractions import Fraction
from typing import cast

from lottolab.application.fixed_layout_flr3_registration import (
    FIXED_LAYOUT_FLR3_SPECS,
    fixed_layout_flr3_bindings,
)
from lottolab.application.fixed_layout_reference_registration import (
    FixedLayoutReferenceImplementation,
    FixedLayoutReferenceSpec,
    verify_ticket_group_sha256,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.domain.draws import LotteryType

EXPECTED = {
    (LotteryType.DAILY_539, 21): Fraction(9091, 9139),
    (LotteryType.DAILY_539, 22): Fraction(191759, 191919),
    (LotteryType.DAILY_539, 23): Fraction(1),
    (LotteryType.DAILY_539, 24): Fraction(1),
    (LotteryType.POWER_LOTTO, 21): Fraction(3141911, 3155064),
    (LotteryType.POWER_LOTTO, 22): Fraction(2753075, 2760681),
    (LotteryType.POWER_LOTTO, 23): Fraction(3150055, 3155064),
    (LotteryType.POWER_LOTTO, 24): Fraction(920061, 920227),
}


def _exact_and_random(spec: FixedLayoutReferenceSpec) -> tuple[Fraction, Fraction]:
    if spec.lottery_type is LotteryType.DAILY_539:
        tickets = tuple(cast(tuple[int, ...], ticket) for ticket in spec.tickets)
        single = exact_t539_success_probability(((1, 2, 3, 4, 5),))
        exact = exact_t539_success_probability(tickets)
    else:
        tickets = tuple(cast(tuple[tuple[int, ...], int], ticket) for ticket in spec.tickets)
        single = exact_power_success((((1, 2, 3, 4, 5, 6), 1),))
        exact = exact_power_success(tickets)
    return exact, 1 - (1 - single) ** spec.ticket_count


def test_flr3_pins_all_eight_certified_layouts() -> None:
    assert len(FIXED_LAYOUT_FLR3_SPECS) == 8
    assert {(spec.lottery_type, spec.ticket_count) for spec in FIXED_LAYOUT_FLR3_SPECS} == set(
        EXPECTED
    )
    assert len({spec.strategy_id for spec in FIXED_LAYOUT_FLR3_SPECS}) == 8
    for spec in FIXED_LAYOUT_FLR3_SPECS:
        exact, random = _exact_and_random(spec)
        assert exact == EXPECTED[(spec.lottery_type, spec.ticket_count)]
        assert spec.exact_probability == exact
        assert spec.random_probability == random
        assert spec.strategy_version == "FIXED_BEST_KNOWN_LAYOUT_FLR3"
        assert "固定排法參考" in spec.strategy_name
        assert "非預測" in spec.strategy_name
        if spec.lottery_type is LotteryType.DAILY_539 and spec.ticket_count >= 23:
            assert "任何開獎都至少中一張" in spec.strategy_name
        else:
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


def test_flr3_bindings_are_complete_and_deterministic() -> None:
    for lottery_type in (LotteryType.DAILY_539, LotteryType.POWER_LOTTO):
        bindings = fixed_layout_flr3_bindings(lottery_type)
        assert len(bindings) == 4
        assert all(binding.strategy.fingerprint for binding in bindings)
        assert all(binding.strategy.behavior.value == "DETERMINISTIC" for binding in bindings)
