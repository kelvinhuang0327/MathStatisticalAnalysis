from __future__ import annotations

from fractions import Fraction

from lottolab.application.fixed_layout_flr5_registration import (
    FIXED_LAYOUT_FLR5_SPECS,
    fixed_layout_flr5_bindings,
)
from lottolab.application.fixed_layout_reference_registration import verify_ticket_group_sha256
from lottolab.domain.draws import LotteryType

EXPECTED = {
    21: Fraction(46465211, 85900584),
    22: Fraction(6005696, 10737573),
    23: Fraction(49690339, 85900584),
    26: Fraction(18038311, 28633528),
    27: Fraction(602299, 933702),
    28: Fraction(4054057, 6135756),
    29: Fraction(58041455, 85900584),
    30: Fraction(2471586, 3579191),
    45: Fraction(73515713, 85900584),
    50: Fraction(12814743, 14316764),
}


def test_frozen_large_layouts_and_bindings() -> None:
    specs = FIXED_LAYOUT_FLR5_SPECS
    assert len(specs) == 10
    assert {spec.ticket_count: spec.exact_probability for spec in specs} == EXPECTED
    assert len({spec.strategy_id for spec in specs}) == 10
    for spec in specs:
        assert spec.lottery_type is LotteryType.BIG_LOTTO
        assert spec.strategy_version == "FIXED_BEST_KNOWN_LAYOUT_FLR5"
        assert len(spec.tickets) == spec.ticket_count
        assert all(
            word in spec.strategy_name for word in ("固定排法", "非預測", "已知最佳但未證明")
        )
        verify_ticket_group_sha256(spec.lottery_type, spec.tickets, spec.tickets_sha256)
    bindings = fixed_layout_flr5_bindings(LotteryType.BIG_LOTTO)
    assert [binding.strategy.strategy_id for binding in bindings] == [
        spec.strategy_id for spec in specs
    ]
    assert all(binding.strategy.fingerprint for binding in bindings)
    assert fixed_layout_flr5_bindings(LotteryType.DAILY_539) == ()
    assert fixed_layout_flr5_bindings(LotteryType.POWER_LOTTO) == ()
