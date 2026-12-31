"""539 and Power Lotto structural variants in the native replay inventory."""

from __future__ import annotations

import random
from datetime import date, timedelta

import pytest

from lottolab.application.historical_replay_adapters import (
    Daily539ReplayAdapter,
    PowerLottoReplayAdapter,
    binding_from_implementation,
    t539_replay_bindings,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.other_lottery_layout_replay import (
    LAYOUT_VERSION_SUFFIX,
    PowerLayoutSpec,
    power_layout_bindings,
    t539_layout_bindings,
)
from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.application.power_lotto_best_layout import has_known_best_layout
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.spr4_power_layout import Spr4PowerLayout
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.application.t539_source_parity_registration import t539_source_parity_bindings
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior, ReplayDraw
from lottolab.strategies.adapters.daily539_spr4_source_parity import (
    Daily539MwscSourceParityAdapter,
)
from lottolab.strategies.adapters.powerlotto_source_fft import SOURCE_FFT_STRATEGIES
from lottolab.strategies.adapters.powerlotto_source_v1 import SOURCE_V1_STRATEGIES
from lottolab.strategies.adapters.powerlotto_spr4_source_parity import SPR4_SOURCE_STRATEGIES
from lottolab.strategies.adapters.powerlotto_warmup_successors import GSV2_POWER_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave1 import WAVE1_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave2 import WAVE2_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave3 import WAVE3_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave4 import WAVE4_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave6 import WAVE6_STRATEGIES

POWER_SPECS = (
    *WAVE1_STRATEGIES,
    *WAVE2_STRATEGIES,
    *WAVE3_STRATEGIES,
    *WAVE4_STRATEGIES,
    *WAVE5_STRATEGIES,
    *WAVE6_STRATEGIES,
    *SOURCE_FFT_STRATEGIES,
    *SOURCE_V1_STRATEGIES,
    *GSV2_POWER_STRATEGIES,
)


def _history(lottery: LotteryType, count: int, seed: int) -> tuple[ReplayDraw, ...]:
    rng = random.Random(seed)
    start = date(2020, 1, 1)
    draws: list[ReplayDraw] = []
    for index in range(count):
        if lottery is LotteryType.DAILY_539:
            main = tuple(sorted(rng.sample(range(1, 40), 5)))
            special = None
        else:
            main = tuple(sorted(rng.sample(range(1, 39), 6)))
            special = rng.randint(1, 8)
        draws.append(
            ReplayDraw(
                lottery_type=lottery,
                draw_number=f"{109000001 + index}",
                draw_date=start + timedelta(days=index),
                main_numbers=main,
                special_number=special,
            )
        )
    return tuple(draws)


def test_539_inventory_adds_one_variant_per_eligible_parent() -> None:
    parents = {binding.strategy.strategy_id: binding.strategy for binding in t539_replay_bindings()}
    expected = {
        strategy_id + "_layout"
        for strategy_id, strategy in parents.items()
        if strategy.behavior is ReplayBehavior.DETERMINISTIC
        and strategy.native_ticket_count >= 2
        and best_known_t539(strategy.native_ticket_count) is not None
    }
    repairs = {
        binding.strategy.strategy_id: binding.strategy for binding in t539_source_parity_bindings()
    }
    assert len(repairs) == 19
    assert not (parents.keys() & repairs.keys())
    spr4_parent = binding_from_implementation(Daily539MwscSourceParityAdapter()).strategy
    assert spr4_parent.strategy_id not in parents and spr4_parent.strategy_id not in repairs
    repairs[spr4_parent.strategy_id] = spr4_parent
    parents.update(repairs)
    expected.update(strategy_id + "_layout" for strategy_id in repairs)
    bindings, accounts = native_strategy_inventory(LotteryType.DAILY_539)
    layouts = {
        b.strategy.strategy_id: b.strategy
        for b in bindings
        if b.strategy.strategy_id.endswith("_layout")
    }
    assert set(layouts) == expected
    assert len(expected) >= 30
    for strategy_id, strategy in layouts.items():
        parent = parents[strategy_id.removesuffix("_layout")]
        assert strategy.native_ticket_count == parent.native_ticket_count
        assert strategy.min_history == parent.min_history
        assert strategy.strategy_version == parent.strategy_version + LAYOUT_VERSION_SUFFIX
        assert strategy.behavior is ReplayBehavior.DETERMINISTIC
        assert strategy.fingerprint
        assert accounts[strategy_id]["status"] == "EXECUTABLE"
    assert len({s.fingerprint for s in layouts.values()}) == len(layouts)


def test_power_inventory_adds_one_variant_per_eligible_spec() -> None:
    specs = {spec.strategy_id: spec for spec in POWER_SPECS}
    spr4_specs = {spec.strategy_id: spec for spec in SPR4_SOURCE_STRATEGIES}
    assert not (specs.keys() & spr4_specs.keys())
    specs.update(spr4_specs)
    expected = {
        strategy_id + "_layout"
        for strategy_id, spec in specs.items()
        if spec.native_ticket_count >= 2 and has_known_best_layout(spec.native_ticket_count)
    }
    bindings, accounts = native_strategy_inventory(LotteryType.POWER_LOTTO)
    layouts = {
        b.strategy.strategy_id: b for b in bindings if b.strategy.strategy_id.endswith("_layout")
    }
    assert set(layouts) == expected
    assert len(expected) >= 15
    for strategy_id, binding in layouts.items():
        parent = specs[strategy_id.removesuffix("_layout")]
        expected_type = Spr4PowerLayout if parent.strategy_id in spr4_specs else PowerLayoutSpec
        assert isinstance(binding.implementation, expected_type)
        assert binding.strategy.native_ticket_count == parent.native_ticket_count
        assert binding.strategy.strategy_version == parent.strategy_version + LAYOUT_VERSION_SUFFIX
        assert accounts[strategy_id]["status"] == "EXECUTABLE"
    assert len({b.strategy.fingerprint for b in layouts.values()}) == len(layouts)


def test_power_wave3_through_wave6_specs_are_executable_replay_bindings() -> None:
    specs = (*WAVE3_STRATEGIES, *WAVE4_STRATEGIES, *WAVE5_STRATEGIES, *WAVE6_STRATEGIES)
    assert len({spec.strategy_id for spec in specs}) == len(specs)
    bindings, accounts = native_strategy_inventory(LotteryType.POWER_LOTTO)
    bindings_by_id = {binding.strategy.strategy_id: binding for binding in bindings}

    for spec in specs:
        binding = bindings_by_id[spec.strategy_id]
        assert binding.implementation is spec
        assert binding.strategy.strategy_version == spec.strategy_version
        assert accounts[spec.strategy_id]["status"] == "EXECUTABLE"


def test_fingerprints_are_stable_between_calls() -> None:
    first = {b.strategy.strategy_id: b.strategy.fingerprint for b in t539_layout_bindings()}
    second = {b.strategy.strategy_id: b.strategy.fingerprint for b in t539_layout_bindings()}
    assert first == second
    power_first = {b.strategy.strategy_id: b.strategy.fingerprint for b in power_layout_bindings()}
    power_second = {b.strategy.strategy_id: b.strategy.fingerprint for b in power_layout_bindings()}
    assert power_first == power_second


@pytest.mark.parametrize(
    "parent_id", ["midfreq_acb_2bet", "daily539_f4cold_3bet", "daily539_f4cold_5bet"]
)
def test_539_variant_replays_the_parent_onto_the_best_layout(parent_id: str) -> None:
    parent_binding = next(b for b in t539_replay_bindings() if b.strategy.strategy_id == parent_id)
    layout_binding = next(
        b for b in t539_layout_bindings() if b.strategy.strategy_id == parent_id + "_layout"
    )
    adapter = Daily539ReplayAdapter((parent_binding, layout_binding))
    history = _history(LotteryType.DAILY_539, max(400, parent_binding.strategy.min_history + 5), 7)
    target = history[-1]
    parent_tickets = adapter.generate(parent_binding.strategy, history[:-1], target)
    layout_tickets = adapter.generate(layout_binding.strategy, history[:-1], target)
    original = tuple(ticket.main_numbers for ticket in parent_tickets)
    remapped = tuple(ticket.main_numbers for ticket in layout_tickets)
    assert len(remapped) == len(original)
    choice = best_known_t539(len(original))
    assert choice is not None
    assert exact_t539_success_probability(remapped) == max(
        choice.probability, exact_t539_success_probability(original)
    )
    first_parent_number = original[0][0]
    assert any(first_parent_number in ticket for ticket in remapped)


@pytest.mark.parametrize("parent_id", ["zonal_entropy_2bet", "midfreq_fourier_mk_3bet"])
def test_power_variant_moves_both_zones_onto_the_best_layout(parent_id: str) -> None:
    from lottolab.application.historical_replay_adapters import binding_from_p638_spec

    spec = next(s for s in POWER_SPECS if s.strategy_id == parent_id)
    parent_binding = binding_from_p638_spec(spec)
    layout_binding = next(
        b for b in power_layout_bindings() if b.strategy.strategy_id == parent_id + "_layout"
    )
    adapter = PowerLottoReplayAdapter((parent_binding, layout_binding))
    history = _history(LotteryType.POWER_LOTTO, max(400, spec.min_history + 5), 11)
    target = history[-1]
    parent_tickets = adapter.generate(parent_binding.strategy, history[:-1], target)
    layout_tickets = adapter.generate(layout_binding.strategy, history[:-1], target)
    original = tuple((t.main_numbers, t.special_number) for t in parent_tickets)
    remapped = tuple((t.main_numbers, t.special_number) for t in layout_tickets)
    assert all(type(zone) is int for _main, zone in remapped)
    assert len({zone for _main, zone in remapped}) == len(remapped)
    assert exact_power_success(remapped) > exact_power_success(original)  # type: ignore[arg-type]
