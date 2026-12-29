from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import cast

import pytest
from tools import msa_regen_snapshots as regen

from lottolab.application.biglotto_borda_interleaved_k5 import BordaInterleavedTailK5
from lottolab.application.biglotto_consensus_k5 import ConsensusRankedSupplementK5
from lottolab.application.biglotto_structural_variants import structural_strategy_id
from lottolab.application.biglotto_tail_blocks_k5 import InterleavedRank30TailK5
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InsufficientHistory,
    InvalidOutput,
    TargetAwarePortfolioBetAdapter,
)

pytestmark = pytest.mark.synthetic


K5_STRATEGIES = {
    "research_cwmc_fixed_k5": "CWMC_V1",
    "research_cwmc_low_overlap_k5": "CWMC_V1",
    "research_cwmc_uniform_k5": "CWMC_V1",
    "research_cwmc_weighted_k5": "CWMC_V1",
    "research_cwmc_fixed_disjoint_k5_r2": "CWMC_POOL_V2",
    "research_cwmc_weighted_pool10_k5_r2": "CWMC_POOL_V2",
    "research_cwmc_uniform_pool10_k5_r2": "CWMC_POOL_V2",
    "research_cwmc_weighted_pool12_k5_r2": "CWMC_POOL_V2",
    "research_cwmc_uniform_pool12_k5_r2": "CWMC_POOL_V2",
    "research_cwmc_weighted_pool14_k5_r2": "CWMC_POOL_V2",
    "research_cwmc_uniform_pool14_k5_r2": "CWMC_POOL_V2",
    "research_cwmc_weighted_pool15_k5_r2": "CWMC_POOL_V2",
    "research_cwmc_weighted10_ranked_supplement_k5_r4": "CWMC_CROSS_V1",
    "research_cwmc_weighted_pool10_front12_partition_k5_r4": "CWMC_FRONT12_PARTITION_V1",
    "research_cwmc_uniform_pool15_k5_r2": "CWMC_POOL_V2",
    **{
        f"research_cwmc_{arm}_pool{width}_k5_r2_layout": "CWMC_POOL_V2+layout_v1"
        for arm in ("weighted", "uniform")
        for width in (10, 12, 14, 15)
    },
    "research_cwmc_rank30_consecutive_k5_r3": "CWMC_RANK30_V1",
    "research_cwmc_rank30_serpentine_k5_r3": "CWMC_RANK30_V1",
    "research_cwmc_consensus_borda10_ascending_k5_r6": "CWMC_CONSENSUS_V1",
    "research_cwmc_consensus_borda10_ranked_k5_r6": "CWMC_CONSENSUS_V1",
    "research_cwmc_rank30_interleaved_tail_k5_r6": "CWMC_RANK30_INTERLEAVED_TAIL_V1",
    "research_cwmc_borda10_interleaved_tail_k5_r8": "CWMC_BORDA10_INTERLEAVED_TAIL_V1",
    "research_k5_move10_swap360_751": "K5MOVE10_SWAP360_V1",
    "research_k5_pair10_overlap19_switch_251": "K5PAIR10_OVERLAP19_PRIOR251_V1",
    "research_cwmc_weighted_pool14_exchange_k5_r3": "CWMC_POOL_V2+SINGLE_EXCHANGE_V1",
    "research_cwmc_uniform_pool14_exchange_k5_r3": "CWMC_POOL_V2+SINGLE_EXCHANGE_V1",
    "research_cwmc_weighted_pool15_exchange_k5_r3": "CWMC_POOL_V2+SINGLE_EXCHANGE_V1",
    "research_cwmc_uniform_pool15_exchange_k5_r3": "CWMC_POOL_V2+SINGLE_EXCHANGE_V1",
}


def test_causal_k5_strategies_have_exact_native_bindings_and_no_derived_aliases() -> None:
    legacy_bindings, _legacy_accounts = native_strategy_inventory(LotteryType.BIG_LOTTO)
    research_ids = {
        strategy_id
        for strategy_id in K5_STRATEGIES
        if (
            "rank30" in strategy_id
            or "exchange_k5_r3" in strategy_id
            or strategy_id
            in {
                "research_cwmc_weighted10_ranked_supplement_k5_r4",
                "research_cwmc_weighted_pool10_front12_partition_k5_r4",
                "research_cwmc_consensus_borda10_ascending_k5_r6",
                "research_cwmc_consensus_borda10_ranked_k5_r6",
                "research_cwmc_rank30_interleaved_tail_k5_r6",
                "research_cwmc_borda10_interleaved_tail_k5_r8",
                "research_k5_move10_swap360_751",
                "research_k5_pair10_overlap19_switch_251",
            }
        )
    }
    assert not research_ids & {binding.strategy.strategy_id for binding in legacy_bindings}

    bindings, accounts = native_strategy_inventory(
        LotteryType.BIG_LOTTO,
        include_explicit_k5_research=True,
    )
    by_id = {binding.strategy.strategy_id: binding for binding in bindings}

    for strategy_id, version in K5_STRATEGIES.items():
        binding = by_id[strategy_id]
        assert binding.strategy.strategy_version == version
        assert binding.strategy.native_ticket_count == 5
        assert binding.strategy.min_history >= 751
        assert accounts[strategy_id]["status"] == "EXECUTABLE"
        assert accounts[strategy_id]["fingerprint"] == binding.strategy.fingerprint
        assert binding.strategy.fingerprint

    rank_and_exchange_ids = tuple(
        strategy_id
        for strategy_id in K5_STRATEGIES
        if (
            "rank30" in strategy_id
            or "exchange_k5_r3" in strategy_id
            or strategy_id
            in {
                "research_cwmc_weighted10_ranked_supplement_k5_r4",
                "research_cwmc_weighted_pool10_front12_partition_k5_r4",
                "research_cwmc_consensus_borda10_ascending_k5_r6",
                "research_cwmc_consensus_borda10_ranked_k5_r6",
                "research_cwmc_rank30_interleaved_tail_k5_r6",
                "research_cwmc_borda10_interleaved_tail_k5_r8",
                "research_k5_move10_swap360_751",
                "research_k5_pair10_overlap19_switch_251",
            }
        )
    )
    for strategy_id in rank_and_exchange_ids:
        assert structural_strategy_id(strategy_id) not in by_id
        assert accounts[strategy_id]["selection_layout_status"] == (
            "NOT_DERIVED_EXPLICIT_K5_RESEARCH_PORTFOLIO"
        )

    for strategy_id, required_sources in {
        "research_cwmc_weighted10_ranked_supplement_k5_r4": {
            "src/lottolab/application/biglotto_cross_k5.py",
            "src/lottolab/application/biglotto_wide_marginal_coverage.py",
            "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
        },
        "research_cwmc_weighted_pool10_front12_partition_k5_r4": {
            "src/lottolab/application/biglotto_front12_k5.py",
            "src/lottolab/application/biglotto_selection_layout.py",
            "src/lottolab/application/biglotto_searched_layouts.py",
            "src/lottolab/application/b649_sealed_geometry_portfolio.py",
            "src/lottolab/application/biglotto_wide_marginal_coverage.py",
            "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
        },
        "research_cwmc_consensus_borda10_ascending_k5_r6": {
            "src/lottolab/application/biglotto_consensus_k5.py",
            "src/lottolab/application/biglotto_cross_k5.py",
            "src/lottolab/application/biglotto_wide_marginal_coverage.py",
            "src/lottolab/application/biglotto_marginal_coverage.py",
            "src/lottolab/application/biglotto_best_layout.py",
            "src/lottolab/domain/era_scorer.py",
            "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
            "src/lottolab/strategies/adapters/base.py",
        },
        "research_cwmc_consensus_borda10_ranked_k5_r6": {
            "src/lottolab/application/biglotto_consensus_k5.py",
            "src/lottolab/application/biglotto_cross_k5.py",
            "src/lottolab/application/biglotto_wide_marginal_coverage.py",
            "src/lottolab/application/biglotto_marginal_coverage.py",
            "src/lottolab/application/biglotto_best_layout.py",
            "src/lottolab/domain/era_scorer.py",
            "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
            "src/lottolab/strategies/adapters/base.py",
        },
        "research_cwmc_borda10_interleaved_tail_k5_r8": {
            "src/lottolab/application/biglotto_borda_interleaved_k5.py",
            "src/lottolab/application/biglotto_consensus_k5.py",
            "src/lottolab/application/biglotto_cross_k5.py",
            "src/lottolab/application/biglotto_wide_marginal_coverage.py",
            "src/lottolab/application/biglotto_rank30_k5.py",
            "src/lottolab/application/biglotto_tail_blocks_k5.py",
            "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
        },
        "research_cwmc_rank30_interleaved_tail_k5_r6": {
            "src/lottolab/application/biglotto_tail_blocks_k5.py",
            "src/lottolab/application/biglotto_rank30_k5.py",
            "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
            "src/lottolab/strategies/adapters/base.py",
        },
        "research_k5_move10_swap360_751": {
            "src/lottolab/strategies/adapters/biglotto_move_pair10.py",
            "src/lottolab/application/biglotto_consensus_k5.py",
            "src/lottolab/application/biglotto_cross_k5.py",
            "src/lottolab/application/biglotto_wide_marginal_coverage.py",
            "src/lottolab/application/biglotto_best_layout.py",
            "src/lottolab/domain/era_scorer.py",
            "src/lottolab/strategies/adapters/base.py",
            "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
        },
        "research_k5_pair10_overlap19_switch_251": {
            "src/lottolab/strategies/adapters/biglotto_move_pair10.py",
            "src/lottolab/application/biglotto_rank30_k5.py",
            "src/lottolab/application/biglotto_wide_marginal_coverage.py",
            "src/lottolab/application/biglotto_best_layout.py",
            "src/lottolab/domain/prize_evaluation.py",
            "src/lottolab/domain/era_scorer.py",
            "src/lottolab/strategies/adapters/base.py",
            "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
        },
    }.items():
        source_hashes = accounts[strategy_id]["implementation_fingerprint_source_sha256"]
        assert required_sources <= set(source_hashes)
        assert all(len(digest) == 64 for digest in source_hashes.values())


def test_repeated_native_inventory_builds_include_all_explicit_k5_strategies() -> None:
    expected = {
        "research_cwmc_weighted10_ranked_supplement_k5_r4",
        "research_cwmc_weighted_pool10_front12_partition_k5_r4",
        "research_cwmc_consensus_borda10_ascending_k5_r6",
        "research_cwmc_consensus_borda10_ranked_k5_r6",
        "research_cwmc_rank30_interleaved_tail_k5_r6",
        "research_cwmc_borda10_interleaved_tail_k5_r8",
        "research_k5_move10_swap360_751",
        "research_k5_pair10_overlap19_switch_251",
    }
    first, _ = native_strategy_inventory(
        LotteryType.BIG_LOTTO, include_explicit_k5_research=True
    )
    second, _ = native_strategy_inventory(
        LotteryType.BIG_LOTTO, include_explicit_k5_research=True
    )

    assert expected <= {binding.strategy.strategy_id for binding in first}
    assert expected <= {binding.strategy.strategy_id for binding in second}
    first_identities = {
        (binding.strategy.strategy_id, binding.strategy.strategy_version) for binding in first
    }
    second_identities = {
        (binding.strategy.strategy_id, binding.strategy.strategy_version) for binding in second
    }
    first_keys = [
        (binding.strategy.strategy_id, binding.strategy.strategy_version) for binding in first
    ]
    duplicate_identities = sorted(
        identity for identity in set(first_keys) if first_keys.count(identity) > 1
    )
    assert not duplicate_identities, f"duplicate native identities: {duplicate_identities}"
    assert first_identities == second_identities


def test_inventory_id_version_and_fingerprint_match_identity_snapshot() -> None:
    inventory = load_replay_strategy_inventory()
    payload = {
        "strategies": [
            {
                "lottery_type": item.lottery_type.value,
                "strategy_id": item.strategy_id,
                "strategy_version": item.strategy_version,
                "backfill_native_binding_sources": [
                    {"source_locator": source.source_locator}
                    for source in item.backfill_native_binding_sources
                ],
            }
            for item in inventory.items
        ]
    }
    actual = regen.inventory_identity_records(payload)
    expected = regen.load_inventory_identity_snapshot(Path(__file__).resolve().parents[2])

    assert actual == expected, regen.format_identity_diff(expected, actual)


def test_replay_strategy_inventory_exposes_the_bound_k_for_all_causal_k5_ids() -> None:
    inventory = load_replay_strategy_inventory()
    k5_research_items = tuple(
        item
        for item in inventory.items
        if item.lottery_type is LotteryType.BIG_LOTTO
        and item.native_ticket_count == 5
        and item.strategy_id.startswith("research_")
    )
    by_identity = {
        (item.strategy_id, item.strategy_version): item
        for item in inventory.items
        if item.lottery_type is LotteryType.BIG_LOTTO
    }

    engine_k5_research_identities = {
        (binding.strategy.strategy_id, binding.strategy.strategy_version)
        for binding in native_strategy_inventory(
            LotteryType.BIG_LOTTO, include_explicit_k5_research=True
        )[0]
        if binding.strategy.native_ticket_count == 5
        and binding.strategy.strategy_id.startswith("research_")
    }
    inventory_k5_binding_identities = {
        (item.strategy_id, item.strategy_version)
        for item in k5_research_items
        if item.backfill_native_binding is True
    }
    assert inventory_k5_binding_identities == engine_k5_research_identities
    for strategy_id, version in K5_STRATEGIES.items():
        item = by_identity[(strategy_id, version)]
        assert item.native_ticket_count == 5
        assert item.backfill_native_binding is True
        assert item.execution_block_reason is None


def test_r9_ticket_count_does_not_change_other_direct_code_inventory_rows() -> None:
    inventory = load_replay_strategy_inventory()
    by_id = {item.strategy_id: item for item in inventory.items}

    r9 = by_id["research_k5_switch_r9_orthogonal_quick_251"]
    assert r9.native_ticket_count == 5

    existing_direct_bindings = {
        "research_biglotto__quick_ml_corrected_successor_v1",
        "research_biglotto__quick_ml_pattern_bounds_v1",
        "research_biglotto__k3_nonoverlap_optimizer_candidate_20261116",
        "research_biglotto__k3_nonoverlap_ecp_candidate_20261116",
    }
    assert all(
        by_id[strategy_id].native_ticket_count is None for strategy_id in existing_direct_bindings
    )


def test_strategy_fingerprints_include_generation_sources_and_numpy_runtime() -> None:
    bindings, accounts = native_strategy_inventory(
        LotteryType.BIG_LOTTO,
        include_explicit_k5_research=True,
    )
    by_id = {binding.strategy.strategy_id: binding.strategy for binding in bindings}

    for strategy_id in (
        "research_cwmc_rank30_consecutive_k5_r3",
        "research_cwmc_rank30_serpentine_k5_r3",
    ):
        source_hashes = accounts[strategy_id]["implementation_fingerprint_source_sha256"]
        assert "src/lottolab/application/biglotto_rank30_k5.py" in source_hashes
        assert (
            "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py"
            in source_hashes
        )
        assert by_id[strategy_id].fingerprint == accounts[strategy_id]["fingerprint"]

    for strategy_id in (
        "research_cwmc_weighted_pool14_exchange_k5_r3",
        "research_cwmc_uniform_pool14_exchange_k5_r3",
        "research_cwmc_weighted_pool15_exchange_k5_r3",
        "research_cwmc_uniform_pool15_exchange_k5_r3",
    ):
        source_hashes = accounts[strategy_id]["implementation_fingerprint_source_sha256"]
        dependencies = accounts[strategy_id][
            "implementation_fingerprint_runtime_dependencies"
        ]
        assert "src/lottolab/application/biglotto_swap_k5.py" in source_hashes
        assert "src/lottolab/application/biglotto_wide_marginal_coverage.py" in source_hashes
        assert "numpy" in dependencies
        assert by_id[strategy_id].fingerprint == accounts[strategy_id]["fingerprint"]


def _causal_history(count: int) -> tuple[CausalDrawRow, ...]:
    start = date(2000, 1, 1)
    return tuple(
        CausalDrawRow(
            draw=f"{index + 1:09d}",
            date=(start + timedelta(days=index)).isoformat(),
            numbers=tuple(((index * 11 + offset * 7) % 49) + 1 for offset in range(6)),
        )
        for index in range(count)
    )


def test_borda_interleaved_uses_frozen_parent_blocks_on_the_same_pool() -> None:
    history = _causal_history(751)
    lottery = LotteryType.BIG_LOTTO
    target = "000000752"
    strategy = BordaInterleavedTailK5()
    borda = ConsensusRankedSupplementK5().get_bets_for_target(history, lottery, target)
    interleaved = InterleavedRank30TailK5().get_bets_for_target(history, lottery, target)
    bets = strategy.get_bets_for_target(history, lottery, target)
    assert bets == (*borda[:2], *interleaved[2:])
    assert len(bets) == 5 and all(len(ticket) == 6 for ticket in bets)
    pool = {number for ticket in bets for number in ticket}
    assert len(pool) == 30
    assert pool == {n for ticket in borda for n in ticket}
    assert pool == {n for ticket in interleaved for n in ticket}
    with pytest.raises(InsufficientHistory):
        strategy.get_bets_for_target(history[1:], lottery, target)


def test_k5_bindings_ignore_earlier_history_and_reject_target_or_future_rows() -> None:
    bindings, _accounts = native_strategy_inventory(
        LotteryType.BIG_LOTTO,
        include_explicit_k5_research=True,
    )
    by_id = {
        binding.strategy.strategy_id: cast(
            TargetAwarePortfolioBetAdapter, binding.implementation
        )
        for binding in bindings
    }
    strategy_ids = (
        "research_cwmc_consensus_borda10_ascending_k5_r6",
        "research_cwmc_consensus_borda10_ranked_k5_r6",
        "research_cwmc_rank30_interleaved_tail_k5_r6",
        "research_cwmc_borda10_interleaved_tail_k5_r8",
    )
    full_history = _causal_history(800)
    recent_history = full_history[-751:]

    for strategy_id in strategy_ids:
        strategy = by_id[strategy_id]
        assert strategy.get_bets_for_target(
            recent_history, LotteryType.BIG_LOTTO, "000000801"
        ) == strategy.get_bets_for_target(
            full_history, LotteryType.BIG_LOTTO, "000000801"
        )

        for future_draw in (801, 802):
            history_with_future = (
                *full_history,
                CausalDrawRow(
                    draw=f"{future_draw:09d}",
                    date=(date(2000, 1, 1) + timedelta(days=future_draw - 1)).isoformat(),
                    numbers=(1, 2, 3, 4, 5, 6),
                ),
            )
            with pytest.raises(InvalidOutput, match="strictly prior"):
                strategy.get_bets_for_target(
                    history_with_future, LotteryType.BIG_LOTTO, "000000801"
                )
