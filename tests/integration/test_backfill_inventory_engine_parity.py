"""Cross-check exposed capabilities against the exact Backfill worker bindings."""

from pathlib import Path

import pytest
from tests.fixtures.biglotto_layout import LAYOUT_IDENTITIES

from lottolab.application.biglotto_ledger_layout_variants import LEDGER_LAYOUT_PARENT_IDS
from lottolab.application.fixed_layout_flr2_registration import fixed_layout_flr2_bindings
from lottolab.application.fixed_layout_flr5_registration import fixed_layout_flr5_bindings
from lottolab.application.fixed_layout_reference_registration import (
    FIXED_LAYOUT_REFERENCE_SPECS,
    fixed_layout_reference_bindings,
)
from lottolab.application.fixed_layout_reference_replay import (
    fixed_best_known_layout_reference_bindings,
)
from lottolab.application.historical_replay_adapters import ReplayStrategyBinding
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.native_source_replay import native_source_specs
from lottolab.application.other_lottery_layout_replay import (
    power_layout_bindings,
    t539_layout_bindings,
)
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.selection_ledger_replay import CAUSALITY_REJECTED, ledger_specs
from lottolab.domain.draws import LotteryType
from lottolab.domain.replay_strategy_inventory import ReplayExecutionCapability
from lottolab.interfaces.cli import replay_backfill as worker

pytestmark = pytest.mark.synthetic

_LAYOUT_IDENTITIES = set(LAYOUT_IDENTITIES) - {
    (
        f"{spec.strategy_id}_layout",
        f"{spec.strategy_version}+layout_v1",
    )
    for spec in FIXED_LAYOUT_REFERENCE_SPECS
    if spec.lottery_type is LotteryType.BIG_LOTTO and spec.ticket_count <= 10
}


def test_inventory_capabilities_match_real_worker_bindings() -> None:
    inventory = load_replay_strategy_inventory()
    rows = {(r.lottery_type, r.strategy_id, r.strategy_version): r for r in inventory.items}
    engine: dict[tuple[LotteryType, str, str], ReplayStrategyBinding] = {}
    for lottery in LotteryType:
        bindings, _ = native_strategy_inventory(
            lottery,
            include_explicit_k5_research=True,
        )
        engine.update(
            {(lottery, b.strategy.strategy_id, b.strategy.strategy_version): b for b in bindings}
        )
    expected_new_identities = {
        *(
            (LotteryType.BIG_LOTTO, f"research_cwmc_{arm}_k5", "CWMC_V1")
            for arm in ("weighted", "uniform", "low_overlap", "fixed")
        ),
        *(
            (
                LotteryType.BIG_LOTTO,
                f"research_cwmc_{arm}_pool{width}_k5_r2",
                "CWMC_POOL_V2",
            )
            for arm in ("weighted", "uniform")
            for width in (10, 12, 14, 15)
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_cwmc_fixed_disjoint_k5_r2",
            "CWMC_POOL_V2",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_cwmc_rank30_consecutive_k5_r3",
            "CWMC_RANK30_V1",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_cwmc_rank30_serpentine_k5_r3",
            "CWMC_RANK30_V1",
        ),
        *(
            (
                LotteryType.BIG_LOTTO,
                f"research_cwmc_{arm}_pool{width}_exchange_k5_r3",
                "CWMC_POOL_V2+SINGLE_EXCHANGE_V1",
            )
            for arm in ("weighted", "uniform")
            for width in (14, 15)
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_cwmc_weighted10_ranked_supplement_k5_r4",
            "CWMC_CROSS_V1",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_cwmc_weighted_pool10_front12_partition_k5_r4",
            "CWMC_FRONT12_PARTITION_V1",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_cwmc_consensus_borda10_ascending_k5_r6",
            "CWMC_CONSENSUS_V1",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_cwmc_consensus_borda10_ranked_k5_r6",
            "CWMC_CONSENSUS_V1",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_cwmc_rank30_interleaved_tail_k5_r6",
            "CWMC_RANK30_INTERLEAVED_TAIL_V1",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_cwmc_borda10_interleaved_tail_k5_r8",
            "CWMC_BORDA10_INTERLEAVED_TAIL_V1",
        ),
        (
            LotteryType.BIG_LOTTO,
            "biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor",
            "v1.0",
        ),
        *((LotteryType.BIG_LOTTO, sid, version) for sid, version in _LAYOUT_IDENTITIES),
        (
            LotteryType.BIG_LOTTO,
            "research_causal_renewal_hazard_k2",
            "FIXED_DISCRETE_RENEWAL_HAZARD_V1",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_causal_renewal_hazard_k3",
            "FIXED_DISCRETE_RENEWAL_HAZARD_V1",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_causal_renewal_hazard_k5",
            "FIXED_DISCRETE_RENEWAL_HAZARD_V1",
        ),
        (LotteryType.BIG_LOTTO, "research_conditional_transfer_entropy_k2", "EH02_V1"),
        (LotteryType.BIG_LOTTO, "research_conditional_transfer_entropy_k3", "EH02_V1"),
        (LotteryType.BIG_LOTTO, "research_conditional_transfer_entropy_k5", "EH02_V1"),
        (
            LotteryType.BIG_LOTTO,
            "research_causal_weighted_subset_odds_k2",
            "CAUSAL_WEIGHTED_SUBSET_ODDS_V1_1.0.0",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_causal_weighted_subset_odds_k3",
            "CAUSAL_WEIGHTED_SUBSET_ODDS_V1_1.0.0",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_biglotto__quick_ml_corrected_successor_v2",
            "v2",
        ),
        *(
            (LotteryType.BIG_LOTTO, f"{strategy_id}__disjoint_repair_v1", "v1")
            for strategy_id in (
                "legacy_biglotto__high_prize_trend_optimizer__0fc72409150e",
                "legacy_biglotto__predict_biglotto_115000002_zone_balance__8febca575f5d",
                "legacy_biglotto__predict_biglotto_echo_phase2__51c44b5c13d4",
                "legacy_biglotto__predict_biglotto_apriori__cda690ae84c2",
                "legacy_biglotto__test_pce__9c0cf22b4217",
                "legacy_biglotto__predict_biglotto_7bets_cluster__8f55b5d94669",
                "legacy_biglotto__social_wisdom_predictor__a00829b5d875",
                "legacy_biglotto__predict_biglotto_elite7__eb46a9856446",
            )
        ),
        (LotteryType.BIG_LOTTO, "research_biglotto__zone_momentum_complete_v1", "v1"),
        (
            LotteryType.BIG_LOTTO,
            "biglotto__test_cluster_cover__5b43959e7c55__rank_successor",
            "v1.0",
        ),
        (
            LotteryType.BIG_LOTTO,
            "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor",
            "v1.0",
        ),
        (
            LotteryType.BIG_LOTTO,
            "biglotto__test_ecp__c9d5ac6decdd__rank_successor",
            "v1.0",
        ),
    }
    other_lottery_layouts = {
        (lottery, b.strategy.strategy_id, b.strategy.strategy_version)
        for lottery, bindings in (
            (LotteryType.DAILY_539, t539_layout_bindings()),
            (LotteryType.POWER_LOTTO, power_layout_bindings()),
        )
        for b in bindings
    }
    fixed_layout_references = {
        (lottery, binding.strategy.strategy_id, binding.strategy.strategy_version)
        for lottery in (LotteryType.DAILY_539, LotteryType.POWER_LOTTO)
        for binding in (
            *fixed_best_known_layout_reference_bindings(lottery),
            *fixed_layout_flr2_bindings(lottery),
            *fixed_layout_reference_bindings(lottery),
        )
    }
    fixed_layout_references |= {
        (LotteryType.BIG_LOTTO, binding.strategy.strategy_id, binding.strategy.strategy_version)
        for binding in (
            *fixed_layout_reference_bindings(LotteryType.BIG_LOTTO),
            *fixed_layout_flr5_bindings(LotteryType.BIG_LOTTO),
        )
    }
    exposed = {key for key, row in rows.items() if row.backfill_runnable}
    engine_identities = set(engine)
    assert engine_identities <= set(rows)
    no_formal_history = {
        identity for identity in engine_identities if rows[identity].reconstructable is not True
    }
    assert exposed == engine_identities - no_formal_history
    assert all(rows[identity].backfill_native_binding is True for identity in engine_identities)
    for identity in no_formal_history:
        assert rows[identity].backfill_runnable is False
        assert rows[identity].execution_block_reason == "NO_RECONSTRUCTABLE_REPLAY_DATA"
    assert other_lottery_layouts <= exposed
    assert fixed_layout_references <= exposed
    assert expected_new_identities <= exposed
    assert expected_new_identities <= set(engine)
    ledger_identities = {
        (LotteryType.BIG_LOTTO, spec.strategy_id, spec.strategy_version)
        for spec in ledger_specs()
        if spec.strategy_id not in CAUSALITY_REJECTED
    }
    ledger_identities |= {
        (LotteryType.BIG_LOTTO, spec.strategy_id, spec.strategy_version)
        for spec in native_source_specs()
    }
    assert ledger_identities <= exposed
    ledger_layout_identities = {
        (LotteryType.BIG_LOTTO, strategy_id, version)
        for lottery, strategy_id, version in engine
        if lottery is LotteryType.BIG_LOTTO
        and strategy_id.removesuffix("_layout") in LEDGER_LAYOUT_PARENT_IDS
        and strategy_id.endswith("_layout")
    }
    ledger_layout_parent_versions = {
        **{spec.strategy_id: spec.strategy_version for spec in ledger_specs()},
        **{strategy_id: "v0.1" for strategy_id in LEDGER_LAYOUT_PARENT_IDS[-3:]},
    }
    expected_ledger_layout_identities = {
        (
            LotteryType.BIG_LOTTO,
            f"{strategy_id}_layout",
            f"{ledger_layout_parent_versions[strategy_id]}+layout_v1",
        )
        for strategy_id in LEDGER_LAYOUT_PARENT_IDS
    }
    assert ledger_layout_identities == expected_ledger_layout_identities
    assert ledger_layout_identities <= exposed
    for identity, binding in engine.items():
        row = rows[identity]
        assert row.backfill_native_binding is True
        assert row.wrapper_callable is True
        assert row.reconstructable is True
        assert row.execution_block_reason is None
        assert any(
            source.identity == identity
            and source.source_kind == "NATIVE_BACKFILL_ENGINE"
            and (
                f"fingerprint={binding.strategy.fingerprint}" in source.source_locator
                if identity not in ledger_identities
                else binding.strategy.fingerprint is None
                and "fingerprint=" not in source.source_locator
            )
            for source in row.backfill_native_binding_sources
        )


def test_versioned_seeded_wrappers_and_existing_history_identities_are_preserved() -> None:
    inventory = load_replay_strategy_inventory()
    rows = {(r.lottery_type, r.strategy_id, r.strategy_version): r for r in inventory.items}
    legacy_id = "legacy_biglotto__frontend_monte_carlo_strategy__9d8fe030546e"
    old = rows[(LotteryType.BIG_LOTTO, legacy_id, "v0.1")]
    seeded = rows[(LotteryType.BIG_LOTTO, legacy_id, "v0.1+seeded-replay-v1")]
    assert old.backfill_native_binding is None
    assert old.backfill_runnable is False
    assert old.execution_block_reason is not None
    assert old.execution_block_reason.startswith("NATIVE_BINDING_VERSION_MISMATCH")
    assert seeded.backfill_runnable is True
    graph = rows[(LotteryType.POWER_LOTTO, "power_graph_synergy_seed42_2bet", "v0.1-seed42")]
    assert graph.backfill_runnable is False
    assert graph.execution_capability is ReplayExecutionCapability.UNAVAILABLE
    assert graph.execution_block_reason == "NO_COMPLETE_SECOND_ZONE_REPLAY_SOURCE"
    for sid, version in (
        ("research_biglotto__k9_optimal_coverage_candidate", "v0.1-research"),
        ("research_biglotto__k30_fixed_random_control_20261119_r1", "v1.0.0"),
    ):
        assert (LotteryType.BIG_LOTTO, sid, version) in rows


def test_execution_identity_covers_native_binding_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "lottolab"
    paths = (
        "interfaces/cli/replay_backfill.py",
        "application/historical_replay_adapters.py",
        "application/native_replay_inventory.py",
        "application/selection_ledger_replay.py",
        "application/native_source_replay.py",
        "application/legacy_frozen_unified_core.py",
        "application/legacy_history_native_portfolios.py",
        "application/legacy_source_native_portfolios_wave24.py",
        "application/strategy_preserving_20_ticket.py",
        "strategies/data/l8a1_native_source_manifest_v1.json",
        *(f"application/{spec.module}.py" for spec in native_source_specs()),
        "application/use_cases/historical_replay_controller.py",
        "application/use_cases/replay_backfill.py",
        "infrastructure/persistence/replay_backfill_store.py",
    )
    for name in paths:
        file = package / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("initial\n")
    monkeypatch.setattr(worker, "__file__", str(package / paths[0]))
    before = worker.execution_source_identity()
    (package / "application/native_replay_inventory.py").write_text("changed\n")
    assert worker.execution_source_identity() != before


def test_evolution_ticket_validator_keeps_exact_builtin_container_rules() -> None:
    from lottolab.strategies.adapters.biglotto_evolution_causal import (
        _valid_ticket,  # pyright: ignore[reportPrivateUsage]
    )

    class ListSubclass(list[int]):
        pass

    assert _valid_ticket([1, 2, 3, 4, 5, 6])
    assert _valid_ticket((1, 2, 3, 4, 5, 6))
    assert not _valid_ticket(ListSubclass([1, 2, 3, 4, 5, 6]))
    assert not _valid_ticket([True, 2, 3, 4, 5, 6])
    assert not _valid_ticket([1, 2, 3, 4, 5, 5])
