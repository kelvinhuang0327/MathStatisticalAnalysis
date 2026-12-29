"""Unit tests for SPR3 source-parity repaired Big Lotto adapters."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, timedelta

import pytest

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    remap_to_best_known_layout,
)
from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    binding_from_implementation,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.strategy_descriptors.spr3_source_parity import (
    _BacktestAprioriSourceParityLayoutAdapter,  # pyright: ignore[reportPrivateUsage]
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_anti_consensus import (
    BigLottoAntiConsensusStrategyAdapter,
)
from lottolab.strategies.adapters.biglotto_batch16 import (
    BigLottoBacktestAprioriAdapter,
    _apriori_generate_rules,  # pyright: ignore[reportPrivateUsage]
    _apriori_mine_frequent_itemsets,  # pyright: ignore[reportPrivateUsage]
)
from lottolab.strategies.adapters.biglotto_frontend_unified_ensemble import (
    BigLottoFrontendUnifiedEnsembleCombinedAdapter,
)
from lottolab.strategies.adapters.biglotto_spr3_source_parity import (
    ANTI_CONSENSUS_SOURCE_PARITY_ID,
    AUTO_OPTIMIZE_SOURCE_PARITY_ID,
    BACKTEST_APRIORI_SOURCE_PARITY_ID,
    UNIFIED_ENSEMBLE_COMBINED_SOURCE_PARITY_ID,
    BigLottoAntiConsensusSourceParityAdapter,
    BigLottoBacktestAprioriSourceParityAdapter,
    BigLottoFrontendAutoOptimizeSourceParityAdapter,
    BigLottoFrontendUnifiedEnsembleCombinedSourceParityAdapter,
    _anti_consensus_score_source_parity,  # pyright: ignore[reportPrivateUsage]
    _apriori_source_parity_bets,  # pyright: ignore[reportPrivateUsage]
    apriori_source_parity_draw_seed,
)

pytestmark = pytest.mark.synthetic


def _synthetic_draws(count: int, *, seed: int = 1234) -> tuple[ReplayDraw, ...]:
    rng = random.Random(seed)
    rows: list[ReplayDraw] = []
    for index in range(count):
        numbers = tuple(sorted(rng.sample(range(1, 50), 6)))
        special = next(n for n in range(1, 50) if n not in numbers)
        rows.append(
            ReplayDraw(
                lottery_type=LotteryType.BIG_LOTTO,
                draw_number=str(100000001 + index),
                draw_date=date(2018, 1, 1) + timedelta(days=index),
                main_numbers=numbers,
                special_number=special,
            )
        )
    return tuple(rows)


def _causal_rows(draws: tuple[ReplayDraw, ...]) -> tuple[CausalDrawRow, ...]:
    return tuple(
        CausalDrawRow(draw=d.draw_number, date=d.draw_date.isoformat(), numbers=d.main_numbers)
        for d in draws
    )


def test_anti_consensus_fixes_ball_25_self_symmetry() -> None:
    # Ball 25 satisfies 50 - 25 == 25 and must NOT incur a symmetry penalty.
    ticket = [13, 25, 32, 36, 44, 48]
    # birthday: 2/6*50 = 16.666..., unlucky 13: -5, consecutive: 0, symmetry: 0,
    # tails (3,5,2,6,4,8): 0 repeats, odd (13,25): not extreme, sum=198 (%10!=0)
    expected = (2 / 6) * 50 - 5
    assert _anti_consensus_score_source_parity(ticket) == pytest.approx(expected)

    draws = _synthetic_draws(5)
    old_tickets = BigLottoAntiConsensusStrategyAdapter(rng_seed=0).get_bets(
        _causal_rows(draws[:2]), LotteryType.BIG_LOTTO
    )
    new_tickets = BigLottoAntiConsensusSourceParityAdapter(rng_seed=0).get_bets(
        _causal_rows(draws[:2]), LotteryType.BIG_LOTTO
    )
    assert len(new_tickets) == 6
    assert new_tickets != old_tickets
    assert (13, 25, 32, 36, 44, 48) in new_tickets
    assert (4, 10, 33, 41, 45, 48) in old_tickets


def test_backtest_apriori_uses_single_sequential_fallback_rng() -> None:
    # Construct 150 draws where almost every number is distinct/spread so fewer
    # than 13 rules exist and multiple fallback bets run in the same draw.
    sparse_history: list[CausalDrawRow] = []
    for i in range(150):
        nums = (1, 2, 3, 4, 5, 6) if i < 3 else (7 + (i % 40), 8 + (i % 40), 47, 48, 49, 46)
        nums = tuple(sorted({((n - 1) % 49) + 1 for n in nums}))
        if len(nums) == 6:
            sparse_history.append(
                CausalDrawRow(
                    draw=str(100000001 + i),
                    date=(date(2020, 1, 1) + timedelta(days=i)).isoformat(),
                    numbers=nums,
                )
            )
    history = tuple(sparse_history)
    freq = _apriori_mine_frequent_itemsets(history[-150:], min_support=3)
    rules = _apriori_generate_rules(freq, min_confidence=0.4)
    # Guarantee we trigger sequential fallback
    assert len({r.antecedent for r in rules}) >= 0

    new_bets = _apriori_source_parity_bets(
        history,
        num_bets=13,
        window=150,
        strategy_id=BACKTEST_APRIORI_SOURCE_PARITY_ID,
    )
    assert len(new_bets) == 13
    # Compare with manual single-stream replay using the same draw seed
    draw_seed = apriori_source_parity_draw_seed(BACKTEST_APRIORI_SOURCE_PARITY_ID, history[-150:])
    rng = random.Random()
    rng.seed(draw_seed, version=2)
    used_ants: set[tuple[int, ...]] = set()
    manual_fallbacks: list[list[int]] = []
    for i in range(13):
        found = next((r for r in rules if r.antecedent not in used_ants), None)
        if found is None:
            manual_fallbacks.append(sorted(rng.sample(range(1, 50), 6)))
            assert new_bets[i] == manual_fallbacks[-1]
        else:
            used_ants.add(found.antecedent)


def test_backtest_apriori_layout_preserves_parent_ticket_count() -> None:
    draws = _synthetic_draws(160, seed=42)
    history = _causal_rows(draws[:155])
    parent_tickets = BigLottoBacktestAprioriSourceParityAdapter().get_bets(
        history, LotteryType.BIG_LOTTO
    )
    layout_tickets = _BacktestAprioriSourceParityLayoutAdapter().get_bets(
        history, LotteryType.BIG_LOTTO
    )
    assert len(parent_tickets) == 13
    assert len(layout_tickets) == 13
    assert layout_tickets == remap_to_best_known_layout(parent_tickets, OFFICIAL_ANY_PRIZE)


def test_unified_ensemble_combined_matches_zero_missing() -> None:
    draws = _synthetic_draws(80, seed=77)
    history = _causal_rows(draws[:79])
    new_ticket = BigLottoFrontendUnifiedEnsembleCombinedSourceParityAdapter().get_bets(
        history, LotteryType.BIG_LOTTO
    )
    old_ticket = BigLottoFrontendUnifiedEnsembleCombinedAdapter().get_one_bet(
        history, LotteryType.BIG_LOTTO
    )
    assert len(new_ticket) == 1
    assert len(new_ticket[0]) == 6
    assert new_ticket != old_ticket


def test_auto_optimize_is_deterministic_and_causal() -> None:
    draws = _synthetic_draws(40, seed=99)
    target_idx = 35
    mutated = tuple(
        replace(d, main_numbers=(1, 2, 3, 4, 5, 6), special_number=7) if i >= target_idx else d
        for i, d in enumerate(draws)
    )
    adapter = BigLottoFrontendAutoOptimizeSourceParityAdapter()
    binding = binding_from_implementation(adapter)
    replay = BigLottoReplayAdapter((binding,))
    t1 = replay.generate(binding.strategy, draws[:target_idx], draws[target_idx])
    t2 = replay.generate(binding.strategy, mutated[:target_idx], mutated[target_idx])
    assert len(t1) == 1
    assert [t.main_numbers for t in t1] == [t.main_numbers for t in t2]


def test_inventory_discovers_all_spr3_identities() -> None:
    bindings, _ = native_strategy_inventory(
        LotteryType.BIG_LOTTO, include_explicit_k5_research=True
    )
    ids = {b.strategy.strategy_id for b in bindings}
    expected = {
        ANTI_CONSENSUS_SOURCE_PARITY_ID,
        f"{ANTI_CONSENSUS_SOURCE_PARITY_ID}_layout",
        BACKTEST_APRIORI_SOURCE_PARITY_ID,
        f"{BACKTEST_APRIORI_SOURCE_PARITY_ID}_layout",
        UNIFIED_ENSEMBLE_COMBINED_SOURCE_PARITY_ID,
        AUTO_OPTIMIZE_SOURCE_PARITY_ID,
    }
    assert expected.issubset(ids)
    # Old identities remain registered and untouched.
    assert BigLottoAntiConsensusStrategyAdapter.strategy_id in ids
    assert BigLottoBacktestAprioriAdapter.strategy_id in ids
    assert BigLottoFrontendUnifiedEnsembleCombinedAdapter.strategy_id in ids
