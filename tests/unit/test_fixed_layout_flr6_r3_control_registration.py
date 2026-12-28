from __future__ import annotations

from fractions import Fraction
from math import comb

import pytest

from lottolab.application.biglotto_searched_layouts_r3 import (
    current_best_big_lotto as current_best_big_lotto_r3,
)
from lottolab.application.biglotto_searched_layouts_r4 import current_best_big_lotto
from lottolab.application.fixed_layout_flr6_r3_control_registration import (
    FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS,
    R3_CONTROL_SOURCES,
    R3_REFERENCE_COMMIT,
)
from lottolab.application.fixed_layout_reference_registration import verify_ticket_group_sha256
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.strategy_descriptors import StrategyDescriptor, strategy_descriptors
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import PortfolioBetAdapter, UnsupportedLotteryType

WINS = {25: 52_780_151, 35: 64_847_159, 40: 69_649_037, 54: 78_920_609}
TICKET_HASHES = {
    25: "da5cb40662ba1b874d3c0e55317e7eb7a8edec626368ecdf524461f29677edf1",
    35: "c856187b728b3622b98d7a8b7922b1dbfa14feb9f0fb54df52a66ecac02cb882",
    40: "33bddbdff46d3472e74a604a8e3ee236b4f67b1077ce52587ff19bf233a69c42",
    54: "2c4745381ef60d5588a1c77b177834b5b431a3f75ea8e2b5b7599b7e04cf0b54",
}


def test_r3_controls_are_immutable_exact_cost_peers() -> None:
    assert R3_REFERENCE_COMMIT == "95944071"
    assert len(FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS) == len(WINS) == 4
    assert {spec.ticket_count for spec in FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS} == set(WINS)
    descriptors = {
        descriptor.strategy_id: descriptor
        for descriptor in strategy_descriptors()
        if descriptor.strategy_id.startswith("research_biglotto_fixed_r3_control_k")
    }
    assert set(descriptors) == {spec.strategy_id for spec in FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS}

    for spec in FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS:
        count = spec.ticket_count
        r3 = current_best_big_lotto_r3(count)
        flr6 = current_best_big_lotto(count)
        descriptor = descriptors[spec.strategy_id]
        assert r3 is not None and flr6 is not None
        assert spec.tickets == r3.tickets
        assert spec.exact_probability == r3.probability == Fraction(WINS[count], comb(49, 7))
        assert spec.tickets_sha256 == TICKET_HASHES[count]
        assert len(spec.tickets) == count
        assert len(set(spec.tickets)) == count
        assert all(len(ticket) == 6 and len(set(ticket)) == 6 for ticket in spec.tickets)
        assert all(
            type(number) is int and 1 <= number <= 49
            for ticket in spec.tickets
            for number in ticket
        )
        assert spec.tickets != flr6.tickets
        assert spec.random_probability < spec.exact_probability
        assert R3_CONTROL_SOURCES[count] == r3.source
        verify_ticket_group_sha256(LotteryType.BIG_LOTTO, spec.tickets, spec.tickets_sha256)
        assert isinstance(descriptor, StrategyDescriptor)
        assert descriptor.lottery_type is LotteryType.BIG_LOTTO
        assert descriptor.ticket_count == count
        assert descriptor.version == spec.strategy_version
        assert descriptor.fingerprint_algorithm == "fixed_reference"
        implementation = descriptor.implementation()
        assert isinstance(implementation, PortfolioBetAdapter)
        bets = implementation.get_bets_with_emission((), LotteryType.BIG_LOTTO)
        assert tuple(bet.legal_main_numbers for bet in bets) == spec.tickets
        with pytest.raises(UnsupportedLotteryType, match="requested lottery type"):
            implementation.get_bets_with_emission((), LotteryType.POWER_LOTTO)


def test_r3_controls_are_registered_once_in_native_inventory() -> None:
    lottery = LotteryType.BIG_LOTTO
    bindings, accounts = native_strategy_inventory(lottery, include_explicit_k5_research=True)
    expected_ids = {spec.strategy_id for spec in FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS}
    actual_ids = {binding.strategy.strategy_id for binding in bindings} & expected_ids
    assert actual_ids == expected_ids
    bound_ids = [binding.strategy.strategy_id for binding in bindings]
    assert sum(strategy_id in expected_ids for strategy_id in bound_ids) == 4
    for strategy_id in expected_ids:
        assert (
            accounts[strategy_id]["source_module"]
            == "lottolab.application.strategy_descriptors.flr6_r3_controls"
        )
        assert (
            "src/lottolab/application/fixed_layout_flr6_r3_control_registration.py"
            in accounts[strategy_id]["implementation_fingerprint_source_sha256"]
        )
