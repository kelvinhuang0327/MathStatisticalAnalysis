from fractions import Fraction
from math import comb

import pytest

from lottolab.application.biglotto_searched_layouts_r4 import current_best_big_lotto
from lottolab.application.fixed_layout_flr6_r3_control_registration import (
    FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS,
)
from lottolab.application.fixed_layout_flr6_registration import (
    FIXED_LAYOUT_FLR6_SPECS,
    fixed_layout_flr6_bindings,
)
from lottolab.application.fixed_layout_reference_registration import (
    FixedLayoutReferenceImplementation,
    verify_ticket_group_sha256,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior

# Exhaustive count of winning 7-subsets of the 49 balls, including the special.
WINS = {25: 52788988, 35: 64951444, 40: 69758990, 54: 78935257}
FROZEN_TICKETS_SHA256 = {
    25: "7671cfc229ab5e93b4ff807142d979e2fd78226f3a0735d399d1f65d8fb2c251",
    35: "6f183a2c7105da2bd85c0d429c943efd9ad7b64101d350f5a9f5c67dd0750757",
    40: "8267043f3db760f8f9fa7116357081a7025b7df2813a9f7e49fdeda46cf09f1d",
    54: "ac0ec30ee98c10ec3bfaf3b569da65c236c110ca0d3b612e46d3e3b4a0bd5b87",
}


def test_flr6_frozen_references_stay_pinned_and_emit_without_draws() -> None:
    lottery = LotteryType.BIG_LOTTO
    bindings = fixed_layout_flr6_bindings(lottery)
    assert len(bindings) == len(FIXED_LAYOUT_FLR6_SPECS) == len(WINS)
    assert {s.ticket_count for s in FIXED_LAYOUT_FLR6_SPECS} == set(WINS)
    assert len({b.strategy.fingerprint for b in bindings}) == 4
    for spec, binding in zip(FIXED_LAYOUT_FLR6_SPECS, bindings, strict=True):
        k = spec.ticket_count
        source = current_best_big_lotto(k)
        assert source is not None
        assert spec.tickets_sha256 == FROZEN_TICKETS_SHA256[k]
        assert len(set(spec.tickets)) == k
        assert spec.exact_probability == Fraction(WINS[k], comb(49, 7))
        assert source.probability >= spec.exact_probability
        assert spec.random_probability < spec.exact_probability
        verify_ticket_group_sha256(lottery, spec.tickets, spec.tickets_sha256)
        assert binding.strategy.behavior == ReplayBehavior.DETERMINISTIC
        impl = binding.implementation
        assert isinstance(impl, FixedLayoutReferenceImplementation)
        bets = impl.get_bets_with_emission((), lottery)
        assert tuple(bet.legal_main_numbers for bet in bets) == spec.tickets
        with pytest.raises(ValueError, match="lottery type"):
            impl.get_bets_with_emission((), LotteryType.POWER_LOTTO)


def test_flr6_registered_once_without_derived_variants() -> None:
    lottery = LotteryType.BIG_LOTTO
    bindings, accounts = native_strategy_inventory(lottery, include_explicit_k5_research=True)
    ids = [b.strategy.strategy_id for b in bindings if "_flr6" in b.strategy.strategy_id]
    references = [s.strategy_id for s in FIXED_LAYOUT_FLR6_SPECS]
    controls = [s.strategy_id for s in FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS]
    assert sorted(ids) == sorted(references + controls)
    for key in references:
        assert accounts[key]["selection_layout_status"] == "NOT_DERIVED_FIXED_LAYOUT_REFERENCE"
    assert fixed_layout_flr6_bindings(LotteryType.DAILY_539) == ()
    assert fixed_layout_flr6_bindings(LotteryType.POWER_LOTTO) == ()
