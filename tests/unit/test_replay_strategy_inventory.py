from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Collection
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import pytest
from tests.fixtures.biglotto_layout import LAYOUT_IDENTITIES

from lottolab.application.biglotto_ledger_layout_variants import LEDGER_LAYOUT_PARENT_IDS
from lottolab.application.fixed_layout_reference_registration import (
    FIXED_LAYOUT_REFERENCE_SPECS,
    fixed_layout_reference_bindings,
)
from lottolab.application.fixed_layout_reference_replay import (
    fixed_best_known_layout_reference_bindings,
)
from lottolab.application.historical_replay_adapters import (
    PowerLottoReplayAdapter,
    binding_from_implementation,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.native_source_replay import native_source_specs
from lottolab.application.other_lottery_layout_replay import (
    power_layout_bindings,
    t539_layout_bindings,
)
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.selection_ledger_replay import CAUSALITY_REJECTED, ledger_specs
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior, ReplayDraw
from lottolab.domain.replay_strategy_inventory import (
    ReplayDataStatus,
    ReplayExecutionCapability,
    ReplayLifecycleStatus,
    ReplayStrategyIdentityMapping,
    ReplayStrategyInventory,
    ReplayStrategyInventoryItem,
)

_NATIVE_K235_IDENTITIES = {
    (LotteryType.BIG_LOTTO, f"{prefix}_k{ticket_count}", version)
    for prefix, version in (
        ("research_causal_renewal_hazard", "FIXED_DISCRETE_RENEWAL_HAZARD_V1"),
        ("research_conditional_transfer_entropy", "EH02_V1"),
    )
    for ticket_count in (2, 3, 5)
}
_COVERAGE_IDENTITIES = (
    {
        (LotteryType.BIG_LOTTO, f"research_cwmc_{arm}_k5", "CWMC_V1")
        for arm in ("weighted", "uniform", "low_overlap", "fixed")
    }
    | {
        (LotteryType.BIG_LOTTO, f"research_cwmc_{arm}_pool{width}_k5_r2", "CWMC_POOL_V2")
        for arm in ("weighted", "uniform")
        for width in (10, 12, 14, 15)
    }
    | {(LotteryType.BIG_LOTTO, "research_cwmc_fixed_disjoint_k5_r2", "CWMC_POOL_V2")}
)
_RANK30_EXCHANGE_IDENTITIES = {
    (LotteryType.BIG_LOTTO, f"research_cwmc_rank30_{allocation}_k5_r3", "CWMC_RANK30_V1")
    for allocation in ("consecutive", "serpentine")
} | {
    (
        LotteryType.BIG_LOTTO,
        f"research_cwmc_{arm}_pool{width}_exchange_k5_r3",
        "CWMC_POOL_V2+SINGLE_EXCHANGE_V1",
    )
    for arm in ("weighted", "uniform")
    for width in (14, 15)
}
_K5_EXPLICIT_RESEARCH_IDENTITIES = {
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
}
_WEIGHTED_SUBSET_IDENTITIES = {
    (
        LotteryType.BIG_LOTTO,
        f"research_causal_weighted_subset_odds_k{ticket_count}",
        "CAUSAL_WEIGHTED_SUBSET_ODDS_V1_1.0.0",
    )
    for ticket_count in (2, 3)
}
_DISJOINT_REPAIR_IDENTITIES = {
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
}
_SOURCE_ORDER_PARENT_IDS = {
    'biglotto__3bet_optimizer__2835d6cb20c5__rank_successor',
    'biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor',
    'biglotto__test_cluster_cover__5b43959e7c55__rank_successor',
    'biglotto__test_ecp__c9d5ac6decdd__rank_successor',
    'legacy_biglotto__auto_optimizer_alpha__7eaa9572e384',
    'legacy_biglotto__backtest_radical_strategy__e54cc0812bc6',
    'legacy_biglotto__biglotto_2bet_final__7eaedb330a07',
    'legacy_biglotto__biglotto_2bet_optimizer__898ac9e38876',
    'legacy_biglotto__biglotto_2bet_optimizer_v2__783226366ac3',
    'legacy_biglotto__biglotto_3bet_optimizer__2835d6cb20c5',
    'legacy_biglotto__biglotto_tme_optimizer__62c6cb676bad',
    'legacy_biglotto__hpsb_optimizer__cf5cd7d971e8',
    'legacy_biglotto__predict_biglotto_115000007_2bets__3dc7842c0511',
    'legacy_biglotto__predict_biglotto_7bets__778d3a46678e',
    'legacy_biglotto__predict_biglotto_radical__1f1c6e060b19',
    'legacy_biglotto__research_variant_history__149648f9fffc',
    'legacy_biglotto__test_4bet_dcb__3c7e3e661ad8',
    'legacy_biglotto__test_asm__d39a233a4c75',
    'legacy_biglotto__test_cag__7ca5343dfedd',
    'legacy_biglotto__test_cluster_cover__5b43959e7c55',
    'legacy_biglotto__test_dcb__c3299c25ca59',
    'legacy_biglotto__test_dm_dms_biglotto__bad71858012d',
    'legacy_biglotto__test_dms__b63442289bd5',
    'legacy_biglotto__test_dms_biglotto__10e39919c3a1',
    'legacy_biglotto__test_ecp__c9d5ac6decdd',
    'legacy_biglotto__test_pce__9c0cf22b4217',
    'legacy_biglotto__test_pce__9c0cf22b4217__disjoint_repair_v1',
    'legacy_biglotto__test_zdp__e80cc7e95453',
    'legacy_biglotto__verify_gemini_2bet_claim__d5ca233aa776',
    'legacy_biglotto__verify_gemini_3bet_claim__05734b9e2afe',
}
_SOURCE_ORDER_LAYOUT_PARENT_IDS = {
    'biglotto__3bet_optimizer__2835d6cb20c5__rank_successor',
    'biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor',
    'biglotto__test_cluster_cover__5b43959e7c55__rank_successor',
    'biglotto__test_ecp__c9d5ac6decdd__rank_successor',
    'legacy_biglotto__auto_optimizer_alpha__7eaa9572e384',
    'legacy_biglotto__backtest_radical_strategy__e54cc0812bc6',
    'legacy_biglotto__biglotto_2bet_final__7eaedb330a07',
    'legacy_biglotto__biglotto_2bet_optimizer__898ac9e38876',
    'legacy_biglotto__biglotto_2bet_optimizer_v2__783226366ac3',
    'legacy_biglotto__biglotto_3bet_optimizer__2835d6cb20c5',
    'legacy_biglotto__biglotto_tme_optimizer__62c6cb676bad',
    'legacy_biglotto__hpsb_optimizer__cf5cd7d971e8',
    'legacy_biglotto__predict_biglotto_115000007_2bets__3dc7842c0511',
    'legacy_biglotto__test_4bet_dcb__3c7e3e661ad8',
    'legacy_biglotto__test_asm__d39a233a4c75',
    'legacy_biglotto__test_cag__7ca5343dfedd',
    'legacy_biglotto__test_cluster_cover__5b43959e7c55',
    'legacy_biglotto__test_dcb__c3299c25ca59',
    'legacy_biglotto__test_dm_dms_biglotto__bad71858012d',
    'legacy_biglotto__test_dms__b63442289bd5',
    'legacy_biglotto__test_dms_biglotto__10e39919c3a1',
    'legacy_biglotto__test_ecp__c9d5ac6decdd',
    'legacy_biglotto__test_pce__9c0cf22b4217',
    'legacy_biglotto__test_pce__9c0cf22b4217__disjoint_repair_v1',
    'legacy_biglotto__test_zdp__e80cc7e95453',
    'legacy_biglotto__verify_gemini_2bet_claim__d5ca233aa776',
}
_STR4_FIXED_SMALL_LAYOUT_SPECS = tuple(
    spec
    for spec in FIXED_LAYOUT_REFERENCE_SPECS
    if spec.lottery_type is LotteryType.BIG_LOTTO and spec.ticket_count <= 10
)
_LAYOUT_IDENTITIES = {
    (LotteryType.BIG_LOTTO, sid, version) for sid, version in LAYOUT_IDENTITIES
} - {
    (
        LotteryType.BIG_LOTTO,
        f"{spec.strategy_id}_layout",
        f"{spec.strategy_version}+layout_v1",
    )
    for spec in _STR4_FIXED_SMALL_LAYOUT_SPECS
}
_UNIFIED_SUCCESSOR_IDENTITIES = {
    (
        LotteryType.BIG_LOTTO,
        "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor",
        "v1.0",
    ),
    (
        LotteryType.BIG_LOTTO,
        "biglotto__test_cluster_cover__5b43959e7c55__rank_successor",
        "v1.0",
    ),
    (
        LotteryType.BIG_LOTTO,
        "biglotto__test_ecp__c9d5ac6decdd__rank_successor",
        "v1.0",
    ),
}
# The DCB rank successor catalog parent. Its derived selection layout is already
# counted through ``_LAYOUT_IDENTITIES``.
_DCB_SUCCESSOR_ID = "biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor"
_DCB_SUCCESSOR_IDENTITIES = {(LotteryType.BIG_LOTTO, _DCB_SUCCESSOR_ID, "v1.0")}
_DCB_LAYOUT_IDENTITY = (
    LotteryType.BIG_LOTTO,
    f"{_DCB_SUCCESSOR_ID}_layout",
    "v1.0+layout_v1",
)
_REGISTERED_SUCCESSOR_IDS = {
    "research_biglotto__zone_momentum_complete_v1",
    *(strategy_id for _lottery, strategy_id, _version in _UNIFIED_SUCCESSOR_IDENTITIES),
    _DCB_SUCCESSOR_ID,
}
_QUICK_ML_V2_IDENTITIES = {
    (LotteryType.BIG_LOTTO, "research_biglotto__quick_ml_corrected_successor_v2", "v2")
}
# 539 and Power Lotto structural ("_layout") variants of deterministic parents.
_OTHER_LOTTERY_LAYOUT_IDENTITIES = {
    (lottery, binding.strategy.strategy_id, binding.strategy.strategy_version)
    for lottery, bindings in (
        (LotteryType.DAILY_539, t539_layout_bindings()),
        (LotteryType.POWER_LOTTO, power_layout_bindings()),
    )
    for binding in bindings
}
_STR4_FIXED_REFERENCE_IDENTITIES = {
    (lottery, binding.strategy.strategy_id, binding.strategy.strategy_version)
    for lottery in LotteryType
    for binding in fixed_layout_reference_bindings(lottery)
}
_FIXED_REFERENCE_IDENTITIES = {
    (lottery, binding.strategy.strategy_id, binding.strategy.strategy_version)
    for lottery in (LotteryType.DAILY_539, LotteryType.POWER_LOTTO)
    for binding in fixed_best_known_layout_reference_bindings(lottery)
} | _STR4_FIXED_REFERENCE_IDENTITIES

# LGV1: best-layout variants of fourteen listed parents above ten tickets. The
# last three parents are catalog adapters; the first eleven are ledger extracts.
_LEDGER_LAYOUT_PARENT_VERSIONS = {
    **{spec.strategy_id: spec.strategy_version for spec in ledger_specs()},
    **{strategy_id: "v0.1" for strategy_id in LEDGER_LAYOUT_PARENT_IDS[-3:]},
}
_LEDGER_LAYOUT_IDENTITIES = {
    (
        LotteryType.BIG_LOTTO,
        f"{strategy_id}_layout",
        f"{_LEDGER_LAYOUT_PARENT_VERSIONS[strategy_id]}+layout_v1",
    )
    for strategy_id in LEDGER_LAYOUT_PARENT_IDS
}


def _catalog_bound_count() -> int:
    # Frozen ledgers and native producers, minus the ledgers that are not causal.
    return len(ledger_specs()) - len(CAUSALITY_REJECTED) + len(native_source_specs())


def _source_order_variant_identities(
    inventory: ReplayStrategyInventory,
) -> set[tuple[LotteryType, str, str | None]]:
    by_id = {item.strategy_id: item for item in inventory.items}
    native_bindings, _accounts = native_strategy_inventory(
        LotteryType.BIG_LOTTO, include_explicit_k5_research=True
    )
    native_by_id = {binding.strategy.strategy_id: binding for binding in native_bindings}
    expected_ids = {
        f"{parent_id}__source_order_v1" for parent_id in _SOURCE_ORDER_PARENT_IDS
    } | {
        f"{parent_id}__source_order_v1_layout"
        for parent_id in _SOURCE_ORDER_LAYOUT_PARENT_IDS
    }
    actual_ids = {strategy_id for strategy_id in by_id if "__source_order_v1" in strategy_id}
    assert actual_ids == expected_ids
    assert len(_SOURCE_ORDER_PARENT_IDS) == 30
    assert len(_SOURCE_ORDER_LAYOUT_PARENT_IDS) == 26
    for parent_id in _SOURCE_ORDER_PARENT_IDS:
        parent = native_by_id[parent_id].strategy
        variant = by_id[f"{parent_id}__source_order_v1"]
        assert variant.strategy_version == f"{parent.strategy_version}+source_order_v1"
    for parent_id in _SOURCE_ORDER_LAYOUT_PARENT_IDS:
        parent = native_by_id[parent_id].strategy
        variant = by_id[f"{parent_id}__source_order_v1"]
        layout = by_id[f"{parent_id}__source_order_v1_layout"]
        if parent.native_ticket_count > 20:
            base_layout = native_by_id[f"{parent_id}_layout"].strategy
            expected_layout_version = f"{base_layout.strategy_version}+source_order_v1"
        else:
            expected_layout_version = f"{variant.strategy_version}+layout_v1"
        assert layout.strategy_version == expected_layout_version
    return {
        (item.lottery_type, item.strategy_id, item.strategy_version)
        for strategy_id, item in by_id.items()
        if strategy_id in expected_ids
    }


def _version_fingerprint_snapshot_sha256(
    inventory: ReplayStrategyInventory,
    excluded: Collection[tuple[LotteryType, str, str | None]],
) -> str:
    rows: list[dict[str, str | None]] = []
    for item in inventory.items:
        identity = (item.lottery_type, item.strategy_id, item.strategy_version)
        if identity in excluded:
            continue
        fingerprint = None
        for evidence in item.backfill_native_binding_sources:
            marker = "fingerprint="
            if marker in evidence.source_locator:
                fingerprint = evidence.source_locator.split(marker, 1)[1].split(";", 1)[0]
                break
        rows.append(
            {
                "lottery_type": item.lottery_type.value,
                "strategy_id": item.strategy_id,
                "strategy_version": item.strategy_version,
                "fingerprint": fingerprint,
            }
        )
    rows.sort(
        key=lambda row: (
            row["lottery_type"] or "",
            row["strategy_id"] or "",
            row["strategy_version"] or "",
        )
    )
    normalized = json.loads(json.dumps(rows))
    encoded = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def test_inventory_conserves_sources_and_executable_identities() -> None:
    inventory = load_replay_strategy_inventory()
    source_order_identities = _source_order_variant_identities(inventory)
    source_counts = {source.source_kind: source for source in inventory.source_counts}
    seed_identity_set = _seed_identity_tuples()
    seed_identity_count = len(seed_identity_set)
    actual_identity_set = {
        (item.lottery_type, item.strategy_id, item.strategy_version) for item in inventory.items
    }
    l8d1_history_identities = {
        (item.lottery_type, item.strategy_id, item.strategy_version)
        for item in inventory.items
        if "Registered for history lookup only" in item.reconstruction_reason
    }
    era_identities = {
        (LotteryType.BIG_LOTTO, strategy_id, "v1-era2014")
        for strategy_id in (
            "research_biglotto__k30_fixed_414665013",
            "research_biglotto__k30_fixed_414671103",
            "research_biglotto__k30_fixed_random_control_20261119_r1",
        )
    }
    eh5_identities = {
        (LotteryType.BIG_LOTTO, strategy_id, "v1.0.0")
        for strategy_id in (
            "research_biglotto_eh03_k5_saved_portfolio_gate_v1",
            "research_biglotto_eh06_k5_event_kernel_gate_v1",
            "research_biglotto_eh07_k5_nvar_gate_v1",
            "research_biglotto_eh11_k5_saved_portfolio_gate_v1",
            "research_biglotto_eh12_k5_saved_portfolio_gate_v1",
        )
    }
    native_identities = (
        _NATIVE_K235_IDENTITIES
        | _WEIGHTED_SUBSET_IDENTITIES
        | _COVERAGE_IDENTITIES
        | _RANK30_EXCHANGE_IDENTITIES
        | _K5_EXPLICIT_RESEARCH_IDENTITIES
        | _DISJOINT_REPAIR_IDENTITIES
        | _LAYOUT_IDENTITIES
        | _QUICK_ML_V2_IDENTITIES
        | _LEDGER_LAYOUT_IDENTITIES
        | source_order_identities
    )
    native_identity_count = len(native_identities)
    added_identities = (
        seed_identity_set
        | era_identities
        | native_identities
        | eh5_identities
        | _UNIFIED_SUCCESSOR_IDENTITIES
        | _DCB_SUCCESSOR_IDENTITIES
        | _OTHER_LOTTERY_LAYOUT_IDENTITIES
        | _FIXED_REFERENCE_IDENTITIES
        | l8d1_history_identities
    )
    preserved_main_identities = actual_identity_set - added_identities
    expected_unique_count = _BASE_MAIN_IDENTITY_COUNT + len(added_identities)

    assert seed_identity_count == 1000
    assert len(era_identities) == 3
    assert len(_NATIVE_K235_IDENTITIES) == 6
    assert len(_WEIGHTED_SUBSET_IDENTITIES) == 2
    assert len(_RANK30_EXCHANGE_IDENTITIES) == 6
    assert len(_DISJOINT_REPAIR_IDENTITIES) == 8
    assert len(_UNIFIED_SUCCESSOR_IDENTITIES) == 3
    assert len(_LAYOUT_IDENTITIES) == (
        145 + len(_COVERAGE_IDENTITIES) + len(_SOURCE_ORDER_LAYOUT_PARENT_IDS) - 1
    )
    assert native_identity_count == (
        162
        + 2 * len(_COVERAGE_IDENTITIES)
        + len(_RANK30_EXCHANGE_IDENTITIES)
        + len(_K5_EXPLICIT_RESEARCH_IDENTITIES)
        + len(_LEDGER_LAYOUT_IDENTITIES)
        + len(source_order_identities)
    )
    assert len(_LEDGER_LAYOUT_IDENTITIES) == 14
    assert len(_OTHER_LOTTERY_LAYOUT_IDENTITIES) == 51
    assert len(_FIXED_REFERENCE_IDENTITIES) == 39
    assert len(eh5_identities) == 5
    assert len(l8d1_history_identities) == 55
    assert len(added_identities) == (
        seed_identity_count
        + len(era_identities)
        + native_identity_count
        + len(eh5_identities)
        + len(_UNIFIED_SUCCESSOR_IDENTITIES)
        + len(_DCB_SUCCESSOR_IDENTITIES)
        + len(_OTHER_LOTTERY_LAYOUT_IDENTITIES)
        + len(_FIXED_REFERENCE_IDENTITIES)
        + len(l8d1_history_identities)
    )
    # Quick ML v2 adds a duplicate source row; the four registered successors
    # add eight source rows for three new identities (Zone Momentum was known).
    # The DCB successor parent has two source rows: catalog and adapter code.
    assert inventory.total_discovered_strategies == (
        765 + len(added_identities) + 6 + 1 + _catalog_bound_count()
    )
    assert inventory.total_unique_strategies == expected_unique_count
    assert len(actual_identity_set) == len(inventory.items) == expected_unique_count
    assert actual_identity_set == preserved_main_identities | added_identities
    assert len(preserved_main_identities) == _BASE_MAIN_IDENTITY_COUNT
    assert _identity_set_sha256(preserved_main_identities) == (
        "d57aff547491e137fa31bdd509177ad64abdaa18311a07914cf9c46780653809"
    )
    assert (
        _version_fingerprint_snapshot_sha256(
            inventory,
            _FIXED_REFERENCE_IDENTITIES
            | l8d1_history_identities
            | _DCB_SUCCESSOR_IDENTITIES
            | {_DCB_LAYOUT_IDENTITY}
            | _LEDGER_LAYOUT_IDENTITIES
            | source_order_identities,
        )
        == "7383f6ff8051fdb56bb6d47ae6edf73bf8eec1d16fc96defbf9740704320d911"
    )
    assert len(inventory.executable_items) == (
        224
        + native_identity_count
        + 4
        + len(_DCB_SUCCESSOR_IDENTITIES)
        + len(_OTHER_LOTTERY_LAYOUT_IDENTITIES)
        + _catalog_bound_count()
        + len(_FIXED_REFERENCE_IDENTITIES)
    )
    assert inventory.unresolved_source_count == 10
    assert source_counts["PRODUCTION_CATALOG"].source_identity_count == 143
    assert source_counts["B649_RESEARCH_CATALOG"].source_identity_count == 221
    assert source_counts["B649_REPLAY_BATCH_REGISTRY"].source_identity_count == 11
    assert source_counts["T539_REPLAY_ADAPTER"].source_identity_count == 62
    assert source_counts["P638_REPLAY_ADAPTER"].source_identity_count == 23
    assert source_counts[
        "NATIVE_BACKFILL_ENGINE"
    ].source_identity_count == 10 + native_identity_count + len(
        _OTHER_LOTTERY_LAYOUT_IDENTITIES
    ) + len(_FIXED_REFERENCE_IDENTITIES) + _catalog_bound_count()
    assert source_counts["STRATEGY_ADAPTER_CODE"].source_identity_count == 112
    assert source_counts["STRATEGY_ADAPTER_CODE"].source_row_count == 113
    assert source_counts["REPLAY_BACKFILL_IMPORTED_RESULT"].source_identity_count == (
        50 + len(l8d1_history_identities)
    )
    assert source_counts["REPLAY_BACKFILL_IMPORTED_RESULT"].source_row_count == (
        50 + len(l8d1_history_identities)
    )
    assert source_counts["HISTORICAL_RESEARCH_ARTIFACT"].source_identity_count == 5
    assert source_counts["HISTORICAL_RESEARCH_ARTIFACT"].source_row_count == 5
    assert source_counts["HISTORICAL_RESEARCH_ARTIFACT"].source_identity_count == 5
    assert source_counts["HISTORICAL_RESEARCH_ARTIFACT"].source_row_count == 5
    assert (
        source_counts["REPLAY_BACKFILL_STAGE_CANDIDATE"].source_identity_count
        == seed_identity_count + 3
    )
    assert source_counts["REPLAY_BACKFILL_STAGE_CANDIDATE"].source_row_count == 1203

    lottery_counts = Counter(item.lottery_type for item in inventory.items)
    executable_by_lottery = Counter(item.lottery_type for item in inventory.executable_items)
    fixed_reference_counts = Counter(
        lottery for lottery, _strategy_id, _version in _STR4_FIXED_REFERENCE_IDENTITIES
    )
    assert lottery_counts == {
        LotteryType.BIG_LOTTO: (
            417
            + seed_identity_count
            + native_identity_count
            + len(eh5_identities)
            + len(_UNIFIED_SUCCESSOR_IDENTITIES)
            + len(_DCB_SUCCESSOR_IDENTITIES)
            + 8
            + fixed_reference_counts[LotteryType.BIG_LOTTO]
        ),
        LotteryType.DAILY_539: 62 + 35 + 3 + fixed_reference_counts[LotteryType.DAILY_539],
        LotteryType.POWER_LOTTO: (
            34 + 16 + 7 + 47 + fixed_reference_counts[LotteryType.POWER_LOTTO]
        ),
    }
    assert executable_by_lottery == {
        LotteryType.BIG_LOTTO: 139
        + native_identity_count
        + 4
        + len(_DCB_SUCCESSOR_IDENTITIES)
        + _catalog_bound_count()
        + fixed_reference_counts[LotteryType.BIG_LOTTO],
        LotteryType.DAILY_539: 62 + 35 + 3 + fixed_reference_counts[LotteryType.DAILY_539],
        LotteryType.POWER_LOTTO: (
            23 + 16 + 7 + fixed_reference_counts[LotteryType.POWER_LOTTO]
        ),
    }

    research_sources = [
        source
        for item in inventory.items
        for source in item.alias_or_identity_mapping
        if source.source_kind == "B649_RESEARCH_CATALOG"
    ]
    assert len(research_sources) == 221
    assert (
        len({(source.strategy_id, source.strategy_version) for source in research_sources}) == 221
    )
    assert all(
        source.source_locator.startswith("src/lottolab/strategies/data/")
        for source in research_sources
    )

    for item in inventory.executable_items:
        assert item.adapter_mapping is not None
        assert item.adapter_mapping.strategy_id == item.strategy_id
        assert item.adapter_mapping.strategy_version == item.strategy_version


def test_inventory_keeps_status_dimensions_and_unavailable_cases_separate() -> None:
    inventory = load_replay_strategy_inventory()
    source_order_identities = _source_order_variant_identities(inventory)
    l8d1_history_count = sum(
        "Registered for history lookup only" in item.reconstruction_reason
        for item in inventory.items
    )
    by_data_status = Counter(item.replay_data_status for item in inventory.items)
    assert by_data_status == {
        ReplayDataStatus.REBUILDABLE: 224
        + len(
            _NATIVE_K235_IDENTITIES
            | _WEIGHTED_SUBSET_IDENTITIES
            | _COVERAGE_IDENTITIES
            | _RANK30_EXCHANGE_IDENTITIES
                | _K5_EXPLICIT_RESEARCH_IDENTITIES
            | _DISJOINT_REPAIR_IDENTITIES
            | _LAYOUT_IDENTITIES
            | _QUICK_ML_V2_IDENTITIES
            | _DCB_SUCCESSOR_IDENTITIES
            | _LEDGER_LAYOUT_IDENTITIES
            | _OTHER_LOTTERY_LAYOUT_IDENTITIES
            | _FIXED_REFERENCE_IDENTITIES
            | source_order_identities
        )
        + 4
        + _catalog_bound_count(),
        ReplayDataStatus.ARTIFACT_ONLY: 135 - _catalog_bound_count(),
        ReplayDataStatus.REJECTED: 74,
        ReplayDataStatus.NO_HISTORY: 75
        + len(_seed_identity_tuples())
        + len(
            {
                "research_biglotto_eh03_k5_saved_portfolio_gate_v1",
                "research_biglotto_eh06_k5_event_kernel_gate_v1",
                "research_biglotto_eh07_k5_nvar_gate_v1",
                "research_biglotto_eh11_k5_saved_portfolio_gate_v1",
                "research_biglotto_eh12_k5_saved_portfolio_gate_v1",
            }
        )
        + l8d1_history_count
        - 1,
        ReplayDataStatus.CODE_ONLY: 5,
    }

    rejected = [
        item for item in inventory.items if item.replay_data_status is ReplayDataStatus.REJECTED
    ]
    assert len(rejected) == 74
    assert all(item.lifecycle_status is ReplayLifecycleStatus.REJECTED for item in rejected)
    assert all(
        item.execution_capability is ReplayExecutionCapability.UNAVAILABLE for item in rejected
    )
    assert all("CLOSED_UNEXECUTABLE:" in item.reconstruction_reason for item in rejected)

    artifact_only = [
        item
        for item in inventory.items
        if item.replay_data_status is ReplayDataStatus.ARTIFACT_ONLY
    ]
    assert len(artifact_only) == 135 - _catalog_bound_count()
    assert all(item.historical_data_count == 0 for item in artifact_only)
    assert all(
        item.execution_capability is not ReplayExecutionCapability.EXECUTABLE
        for item in artifact_only
    )
    assert all(item.historical_execution_count > 0 for item in artifact_only)

    code_only_lifecycle = [
        item for item in inventory.items if item.lifecycle_status is ReplayLifecycleStatus.CODE_ONLY
    ]
    assert {(i.strategy_id, i.strategy_version) for i in code_only_lifecycle} == {
        ("research_biglotto__quick_ml_corrected_successor_v1", "v1"),
        ("research_biglotto__quick_ml_pattern_bounds_v1", "v0.1-research"),
        ("legacy_biglotto__evolution_engine__3df019c31ce4", "v0.2"),
        ("research_biglotto__k30_geometry_exact_swap_history_v1", "v1"),
        ("research_biglotto__k3_nonoverlap_optimizer_candidate_20261116", "v1.0.0"),
        ("research_biglotto__k3_nonoverlap_ecp_candidate_20261116", "v1.0.0"),
        ("legacy_biglotto__evolution_engine__3df019c31ce4", "v0.5-prefix-isolated-r1"),
        ("tasklocal_evolution_h1_duplicate_completion_20261105", "h1-prefix-isolated-r1"),
        ("tasklocal_evolution_h2_uniform_cover_20261105", "h2-prefix-isolated-r1"),
    }
    code_only_replay_data = [
        item
        for item in code_only_lifecycle
        if item.replay_data_status is ReplayDataStatus.CODE_ONLY
    ]
    assert len(code_only_replay_data) == 5
    assert all(
        i.execution_capability is ReplayExecutionCapability.UNAVAILABLE
        for i in code_only_replay_data
    )
    executable_code_only = [
        item
        for item in code_only_lifecycle
        if item.replay_data_status is ReplayDataStatus.REBUILDABLE
    ]
    assert {item.strategy_id for item in executable_code_only} == {
        "research_biglotto__quick_ml_corrected_successor_v1",
        "research_biglotto__quick_ml_pattern_bounds_v1",
        "research_biglotto__k3_nonoverlap_optimizer_candidate_20261116",
        "research_biglotto__k3_nonoverlap_ecp_candidate_20261116",
    }
    assert all(
        item.execution_capability is ReplayExecutionCapability.EXECUTABLE
        for item in executable_code_only
    )

    online = [
        item for item in inventory.items if item.lifecycle_status is ReplayLifecycleStatus.ONLINE
    ]
    assert len(online) == 143
    assert all(item.historical_data_count == 0 for item in online)
    assert all(item.replay_data_status is not ReplayDataStatus.HAS_HISTORY for item in online)

    unresolved_batch_items = [
        item for item in inventory.items if item.source_kind == "B649_REPLAY_BATCH_REGISTRY"
    ]
    exact_symbol_mappings = [
        source
        for item in inventory.items
        for source in item.alias_or_identity_mapping
        if source.mapping_kind == "EXACT_SOURCE_SYMBOL_MATCH"
    ]
    assert len(unresolved_batch_items) == 9
    assert all(item.strategy_version is None for item in unresolved_batch_items)
    assert len(exact_symbol_mappings) == 2

    duplicate_aliases = [
        source
        for item in inventory.items
        for source in item.alias_or_identity_mapping
        if source.mapping_kind.startswith("DUPLICATE_ALIAS_TARGET:")
    ]
    assert len(duplicate_aliases) == 12
    assert all(
        source.mapping_kind.removeprefix("DUPLICATE_ALIAS_TARGET:") for source in duplicate_aliases
    )

    same_id_versions: dict[tuple[LotteryType, str], set[str | None]] = defaultdict(set)
    for item in inventory.items:
        same_id_versions[(item.lottery_type, item.strategy_id)].add(item.strategy_version)
    split_versions = {
        key: versions for key, versions in same_id_versions.items() if len(versions) > 1
    }
    assert split_versions[(LotteryType.BIG_LOTTO, "biglotto_deviation_2bet")] == {None, "v0.1"}

    assert all(item.reconstruction_reason.strip() for item in inventory.items)
    assert all(
        item.execution_capability is ReplayExecutionCapability.EXECUTABLE
        or item.adapter_mapping is None
        for item in inventory.items
    )
    assert inventory.source_integrity_issues == ()


def test_zone_and_unified_successors_each_have_one_executable_inventory_identity() -> None:
    inventory = load_replay_strategy_inventory()
    rows = [item for item in inventory.items if item.strategy_id in _REGISTERED_SUCCESSOR_IDS]

    assert Counter(item.strategy_id for item in rows) == Counter(
        {strategy_id: 1 for strategy_id in _REGISTERED_SUCCESSOR_IDS}
    )
    assert {(item.lottery_type, item.strategy_id, item.strategy_version) for item in rows} == {
        (LotteryType.BIG_LOTTO, "research_biglotto__zone_momentum_complete_v1", "v1"),
        *_UNIFIED_SUCCESSOR_IDENTITIES,
        (LotteryType.BIG_LOTTO, _DCB_SUCCESSOR_ID, "v1.0"),
    }
    assert all(item.execution_capability is ReplayExecutionCapability.EXECUTABLE for item in rows)


@pytest.mark.parametrize(
    ("strategy_id", "version"),
    [
        ("legacy_biglotto__test_ecp__c9d5ac6decdd", "v0.2"),
        ("legacy_biglotto__biglotto_3bet_optimizer__2835d6cb20c5", "v0.2"),
        ("research_biglotto__radical_gap_complete_v2", "v2"),
    ],
)
def test_staged_research_identity_is_not_executable_or_claimed_imported(
    strategy_id: str, version: str
) -> None:
    matches = [
        item
        for item in load_replay_strategy_inventory().items
        if item.lottery_type is LotteryType.BIG_LOTTO
        and item.strategy_id == strategy_id
        and item.strategy_version == version
    ]
    assert len(matches) == 1
    assert matches[0].replay_data_status is ReplayDataStatus.NO_HISTORY
    assert matches[0].execution_capability is ReplayExecutionCapability.UNAVAILABLE
    assert matches[0].adapter_mapping is None


def test_online_lifecycle_can_coexist_with_no_history() -> None:
    source = ReplayStrategyIdentityMapping(
        source_kind="TEST",
        source_locator="test://strategy",
        strategy_id="online-without-history",
        strategy_version="v1",
        mapping_kind="EXACT_TEST_IDENTITY",
    )
    item = ReplayStrategyInventoryItem(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="online-without-history",
        display_name="Online without history",
        strategy_version="v1",
        source_kind="TEST",
        source_locator="test://strategy",
        lifecycle_status=ReplayLifecycleStatus.ONLINE,
        replay_data_status=ReplayDataStatus.NO_HISTORY,
        execution_capability=ReplayExecutionCapability.UNAVAILABLE,
        reconstruction_reason="No retained data or adapter is available.",
        historical_data_count=0,
        alias_or_identity_mapping=(source,),
    )

    assert item.lifecycle_status is ReplayLifecycleStatus.ONLINE
    assert item.replay_data_status is ReplayDataStatus.NO_HISTORY
    assert item.execution_capability is ReplayExecutionCapability.UNAVAILABLE


def test_code_only_and_has_history_contracts_require_explicit_evidence() -> None:
    source = ReplayStrategyIdentityMapping(
        source_kind="TEST_CODE",
        source_locator="src/test_only_strategy.py#TestOnlyStrategy",
        strategy_id="test_code_only",
        strategy_version="v1",
        mapping_kind="DIRECT_CODE_IDENTITY",
    )
    code_only = ReplayStrategyInventoryItem(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="test_code_only",
        display_name="Unbound source-only strategy",
        strategy_version="v1",
        source_kind="CODE_ONLY",
        source_locator=source.source_locator,
        lifecycle_status=ReplayLifecycleStatus.CODE_ONLY,
        replay_data_status=ReplayDataStatus.CODE_ONLY,
        execution_capability=ReplayExecutionCapability.UNAVAILABLE,
        reconstruction_reason="The identity is known from source, but no Replay adapter exists.",
        historical_data_count=0,
        alias_or_identity_mapping=(source,),
    )
    assert code_only.replay_data_status is ReplayDataStatus.CODE_ONLY
    assert code_only.execution_capability is ReplayExecutionCapability.UNAVAILABLE

    with pytest.raises(ValueError, match="HAS_HISTORY requires"):
        ReplayStrategyInventoryItem(
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id="test_code_only",
            display_name="Unverified history",
            strategy_version="v1",
            source_kind="CODE_ONLY",
            source_locator=source.source_locator,
            lifecycle_status=ReplayLifecycleStatus.ONLINE,
            replay_data_status=ReplayDataStatus.HAS_HISTORY,
            execution_capability=ReplayExecutionCapability.UNAVAILABLE,
            reconstruction_reason="No row-level records were found.",
            historical_data_count=0,
            alias_or_identity_mapping=(source,),
        )

    with pytest.raises(ValueError, match="require a concrete adapter_mapping"):
        ReplayStrategyInventoryItem(
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id="test_code_only",
            display_name="Unbound executable",
            strategy_version="v1",
            source_kind="CODE_ONLY",
            source_locator=source.source_locator,
            lifecycle_status=ReplayLifecycleStatus.CODE_ONLY,
            replay_data_status=ReplayDataStatus.RECONSTRUCTABLE,
            execution_capability=ReplayExecutionCapability.EXECUTABLE,
            reconstruction_reason="No deterministic adapter exists.",
            historical_data_count=0,
            alias_or_identity_mapping=(source,),
        )


class _PowerLottoGetOneBetAdapter:
    strategy_id = "test_power_get_one_bet"
    strategy_name = "Test P638 one-bet adapter"
    strategy_version = "v1"
    min_history = 0

    def get_one_bet(self, rows: object, lottery_type: LotteryType) -> tuple[tuple[int, ...], int]:
        assert rows == ()
        assert lottery_type is LotteryType.POWER_LOTTO
        return (1, 2, 3, 4, 5, 6), 7


def test_powerlotto_wrapper_preserves_second_zone_for_generic_adapter() -> None:
    implementation = _PowerLottoGetOneBetAdapter()
    binding = binding_from_implementation(
        implementation,
        behavior=ReplayBehavior.DETERMINISTIC,
    )
    adapter = PowerLottoReplayAdapter((binding,))
    target = ReplayDraw(
        lottery_type=LotteryType.POWER_LOTTO,
        draw_number="1",
        draw_date=date(2026, 1, 1),
        main_numbers=(1, 2, 3, 4, 5, 6),
        special_number=7,
    )

    tickets = adapter.generate(binding.strategy, (), target)

    assert len(tickets) == 1
    assert tickets[0].main_numbers == (1, 2, 3, 4, 5, 6)
    assert tickets[0].special_number == 7


_BASE_MAIN_IDENTITY_COUNT = 510


def _multiseed_fixture() -> dict[str, Any]:
    fixture_path = Path(__file__).parent.parent / "fixtures" / "k30_multiseed_stage_sources.json"
    return json.loads(json.dumps(json.loads(fixture_path.read_text(encoding="utf-8"))))


def _seed_identity_tuples() -> set[tuple[LotteryType, str, str | None]]:
    fixture = _multiseed_fixture()
    return {
        (LotteryType.BIG_LOTTO, row["strategy_id"], row["strategy_version"])
        for row in fixture["seed_identities"]
    }


def _identity_set_sha256(
    identities: set[tuple[LotteryType, str, str | None]],
) -> str:
    rows = sorted(
        ((lottery.value, strategy_id, version) for lottery, strategy_id, version in identities),
        key=lambda row: (row[0], row[1], row[2] or ""),
    )
    round_tripped = json.loads(json.dumps(rows, ensure_ascii=False))
    payload = json.dumps(round_tripped, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def _candidate_multiseed_rows() -> list[dict[str, Any]]:
    fixture = _multiseed_fixture()
    inventory = load_replay_strategy_inventory()
    rows: list[dict[str, Any]] = []
    for item in inventory.items:
        if not item.strategy_id.startswith("research_biglotto__k30_histseed_"):
            continue
        for source in item.alias_or_identity_mapping:
            if source.source_kind != "REPLAY_BACKFILL_STAGE_CANDIDATE":
                continue
            stage_group, query = source.source_locator.removeprefix("replay-backfill-stage:").split(
                "/MERGE_PENDING.json#", 1
            )
            values = dict(parse_qsl(query, keep_blank_values=True))
            if "run_id" in values:
                run_ids = [values["run_id"]]
                run_binding = None
            elif "initial_run_id" in values:
                run_ids = [
                    values["initial_run_id"],
                    values["continuation_shared_run_id"],
                ]
                run_binding = {
                    "binding_status": "VERIFIED_PER_STRATEGY_PARTITION",
                    "initial_run_id": values["initial_run_id"],
                    "continuation_shared_run_id": values["continuation_shared_run_id"],
                    "initial_targets_per_strategy": int(
                        values["initial_targets_per_strategy"].split("/", 1)[0]
                    ),
                    "initial_expected_targets_per_strategy": int(
                        values["initial_targets_per_strategy"].split("/", 1)[1]
                    ),
                    "continuation_shared_targets_per_strategy": int(
                        values["continuation_shared_targets_per_strategy"]
                    ),
                    "overlap_cells_across_25_strategies": int(values["overlap_cells"]),
                    "link_verified": values["link_verified"] == "true",
                    "source_result_sha256": values["run_partition_source_sha256"],
                    "manifest_sha256": fixture["manifest_sha256_by_stage"][stage_group],
                }
            else:
                run_ids = values["run_ids"].split(",")
                run_binding = None
            draw_start, draw_end = values["target_draw_range"].split("..", 1)
            rows.append(
                {
                    "strategy_id": source.strategy_id,
                    "strategy_version": source.strategy_version,
                    "stage_group": stage_group,
                    "run_ids": run_ids,
                    "target_draw_range": [draw_start, draw_end],
                    "source_history_provenance_status": values["source_history_provenance_status"],
                    "run_binding": run_binding,
                }
            )
    return rows


def _validate_multiseed_projection(
    *,
    seed_identities: list[dict[str, Any]],
    source_records: list[dict[str, Any]],
    manifest_sha256_by_stage: dict[str, str],
    frozen_root_seed_sha256: str,
    run_partition_resolution: dict[str, Any],
    candidate_rows: list[dict[str, Any]],
) -> None:
    fixture = _multiseed_fixture()
    if frozen_root_seed_sha256 != fixture["frozen_root_seed_sha256"]:
        raise ValueError("frozen seed source hash mismatch")
    expected_partition = fixture["run_partition_resolution"]
    if run_partition_resolution != expected_partition:
        raise ValueError("run partition evidence mismatch")
    if (
        run_partition_resolution["run_ids"]
        != [
            run_partition_resolution["initial_run_id"],
            run_partition_resolution["continuation_shared_run_id"],
        ]
        or run_partition_resolution["initial_run_status"] != "COMPLETED"
        or run_partition_resolution["continuation_run_status"] != "COMPLETED"
        or run_partition_resolution["initial_run_complete_targets_per_strategy"]
        != run_partition_resolution["initial_run_expected_targets_per_strategy"]
        or run_partition_resolution["manifest_cells_per_strategy"]
        != run_partition_resolution["initial_run_complete_targets_per_strategy"]
        or run_partition_resolution["strategy_count"] != 25
        or run_partition_resolution["continuation_shared_targets_per_strategy"] != 568
        or run_partition_resolution["overlap_cells_across_25_strategies"]
        != run_partition_resolution["strategy_count"]
        * run_partition_resolution["continuation_shared_targets_per_strategy"]
        or run_partition_resolution["target_draw_range"] != ["96000001", "115000056"]
        or run_partition_resolution["manifest_sha256"]
        != manifest_sha256_by_stage.get(run_partition_resolution["stage_group"])
        or run_partition_resolution["source_result_sha256"]
        != "85a6349318e12674e07851daa960799da3075adc3965b39fb777492554024847"
        or run_partition_resolution["link_verified"] is not True
    ):
        raise ValueError("run partition evidence mismatch")
    partition_rows = [
        row
        for row in source_records
        if row["stage_group"] == run_partition_resolution["stage_group"]
    ]
    if len(partition_rows) != run_partition_resolution["strategy_count"]:
        raise ValueError("run partition strategy count mismatch")
    expected_binding = {
        "binding_status": "VERIFIED_PER_STRATEGY_PARTITION",
        "initial_run_id": run_partition_resolution["initial_run_id"],
        "continuation_shared_run_id": run_partition_resolution["continuation_shared_run_id"],
        "initial_targets_per_strategy": run_partition_resolution[
            "initial_run_complete_targets_per_strategy"
        ],
        "initial_expected_targets_per_strategy": run_partition_resolution[
            "initial_run_expected_targets_per_strategy"
        ],
        "continuation_shared_targets_per_strategy": run_partition_resolution[
            "continuation_shared_targets_per_strategy"
        ],
        "overlap_cells_across_25_strategies": run_partition_resolution[
            "overlap_cells_across_25_strategies"
        ],
        "link_verified": True,
        "source_result_sha256": run_partition_resolution["source_result_sha256"],
        "manifest_sha256": run_partition_resolution["manifest_sha256"],
    }
    if any(
        row["run_ids"] != run_partition_resolution["run_ids"]
        or row["run_binding"] != expected_binding
        or row["target_draw_range"] != run_partition_resolution["target_draw_range"]
        for row in partition_rows
    ):
        raise ValueError("run partition binding mismatch")
    identity_keys = [(row["strategy_id"], row["strategy_version"]) for row in seed_identities]
    if len(identity_keys) != len(set(identity_keys)):
        raise ValueError("duplicate seed identity")
    if len(seed_identities) != fixture["seed_identity_count"]:
        raise ValueError("seed identity count mismatch")
    allowed_identities = set(identity_keys)

    expected_sources: list[tuple[Any, ...]] = []
    for row in source_records:
        stage_group = row["stage_group"]
        if stage_group not in manifest_sha256_by_stage:
            raise ValueError("missing stage manifest")
        if manifest_sha256_by_stage[stage_group] != row["manifest_sha256"]:
            raise ValueError("stage manifest hash mismatch")
        identity = (row["strategy_id"], row["strategy_version"])
        if identity not in allowed_identities:
            raise ValueError("source record references an unknown seed identity")
        expected_sources.append(
            (
                row["strategy_id"],
                row["strategy_version"],
                stage_group,
                tuple(row["run_ids"]),
                tuple(row["target_draw_range"]),
                row["source_history_provenance_status"],
                json.dumps(row.get("run_binding"), sort_keys=True, separators=(",", ":")),
            )
        )
    if len(expected_sources) != fixture["source_record_count"]:
        raise ValueError("source record count mismatch")
    if len(expected_sources) != len(set(expected_sources)):
        raise ValueError("duplicate source record")

    candidate_sources = [
        (
            row["strategy_id"],
            row["strategy_version"],
            row["stage_group"],
            tuple(row["run_ids"]),
            tuple(row["target_draw_range"]),
            row["source_history_provenance_status"],
            json.dumps(row.get("run_binding"), sort_keys=True, separators=(",", ":")),
        )
        for row in candidate_rows
    ]
    if len(candidate_sources) != len(set(candidate_sources)):
        raise ValueError("duplicate candidate source record")
    if Counter(candidate_sources) != Counter(expected_sources):
        raise ValueError("candidate source mapping mismatch")


def _source_locator(row: dict[str, Any]) -> str:
    run_ids = row["run_ids"]
    if len(run_ids) == 1:
        run_binding = f"run_id={run_ids[0]}"
    elif row.get("run_binding", {}).get("binding_status") == ("VERIFIED_PER_STRATEGY_PARTITION"):
        binding = row["run_binding"]
        run_binding = (
            f"initial_run_id={binding['initial_run_id']}"
            f"&continuation_shared_run_id={binding['continuation_shared_run_id']}"
            f"&initial_targets_per_strategy="
            f"{binding['initial_targets_per_strategy']}"
            f"/{binding['initial_expected_targets_per_strategy']}"
            f"&continuation_shared_targets_per_strategy="
            f"{binding['continuation_shared_targets_per_strategy']}"
            f"&overlap_cells={binding['overlap_cells_across_25_strategies']}"
            f"&link_verified=true"
            f"&run_partition_source_sha256={binding['source_result_sha256']}"
        )
    else:
        run_binding = f"run_ids={','.join(run_ids)}&seed_to_run_binding=UNRESOLVED"
    start, end = row["target_draw_range"]
    return (
        f"replay-backfill-stage:{row['stage_group']}/MERGE_PENDING.json#{run_binding}"
        f"&target_draw_range={start}..{end}"
        f"&source_history_provenance_status={row['source_history_provenance_status']}"
    )


def test_k30_multiseed_candidates_keep_exact_stage_identity_and_status_separate() -> None:
    fixture = _multiseed_fixture()
    round_tripped_fixture = json.loads(json.dumps(fixture))
    _validate_multiseed_projection(
        seed_identities=round_tripped_fixture["seed_identities"],
        source_records=round_tripped_fixture["source_records"],
        manifest_sha256_by_stage=round_tripped_fixture["manifest_sha256_by_stage"],
        frozen_root_seed_sha256=round_tripped_fixture["frozen_root_seed_sha256"],
        run_partition_resolution=round_tripped_fixture["run_partition_resolution"],
        candidate_rows=_candidate_multiseed_rows(),
    )

    expected_ids = {
        (row["strategy_id"], row["strategy_version"])
        for row in round_tripped_fixture["seed_identities"]
    }
    inventory = load_replay_strategy_inventory()
    items = {
        (item.strategy_id, item.strategy_version): item
        for item in inventory.items
        if item.strategy_id.startswith("research_biglotto__k30_histseed_")
    }
    assert set(items) == expected_ids
    assert len(items) == round_tripped_fixture["seed_identity_count"] == 1000
    assert {version for _, version in expected_ids} == {"v1"}
    assert round_tripped_fixture["completion_windows"] == {
        "recent50_complete_seed_count": 1000,
        "full_history_complete_seed_count": 200,
        "full_history_unfinished_seed_count": 800,
        "full_history_receipt_status": "PASS",
        "recent50_receipt_status": "PASS",
    }
    expected_sources: dict[tuple[Any, Any], set[tuple[str, str | None]]] = defaultdict(set)
    for row in round_tripped_fixture["source_records"]:
        expected_sources[(row["strategy_id"], row["strategy_version"])].add(
            (
                _source_locator(row),
                row["source_history_provenance_status"],
            )
        )
    for identity, item in items.items():
        assert item.replay_data_status is ReplayDataStatus.NO_HISTORY
        assert item.historical_data_count == 0
        assert item.execution_capability is ReplayExecutionCapability.UNAVAILABLE
        assert item.adapter_mapping is None
        assert item.backfill_runnable is False
        assert "RESEARCH_STRATEGY" in item.source_statuses
        actual_sources = {
            (source.source_locator, source.source_status)
            for source in item.alias_or_identity_mapping
            if source.source_kind == "REPLAY_BACKFILL_STAGE_CANDIDATE"
        }
        assert actual_sources == expected_sources[identity]
        assert all(
            source_status in item.source_statuses
            for _, source_status in actual_sources
            if source_status is not None
        )


def test_k30_multiseed_source_validation_rejects_corrupt_evidence() -> None:
    fixture = _multiseed_fixture()
    seed_identities = fixture["seed_identities"]
    source_records = fixture["source_records"]
    manifest_hashes = fixture["manifest_sha256_by_stage"]
    valid: dict[str, Any] = {
        "seed_identities": seed_identities,
        "source_records": source_records,
        "manifest_sha256_by_stage": manifest_hashes,
        "frozen_root_seed_sha256": fixture["frozen_root_seed_sha256"],
        "run_partition_resolution": fixture["run_partition_resolution"],
        "candidate_rows": _candidate_multiseed_rows(),
    }
    _validate_multiseed_projection(**valid)

    duplicate = dict(valid)
    duplicate["seed_identities"] = [*seed_identities, seed_identities[0]]
    with pytest.raises(ValueError, match="duplicate seed identity"):
        _validate_multiseed_projection(**duplicate)

    for field, replacement in (
        ("strategy_version", "wrong-version"),
        ("run_ids", ["wrong-run"]),
        ("target_draw_range", ["wrong-start", "wrong-end"]),
    ):
        altered = dict(valid)
        rows = [dict(row) for row in valid["candidate_rows"]]
        rows[0][field] = replacement
        altered["candidate_rows"] = rows
        with pytest.raises(ValueError, match="candidate source mapping mismatch"):
            _validate_multiseed_projection(**altered)

    missing_manifest = dict(valid)
    hashes = dict(manifest_hashes)
    del hashes[source_records[0]["stage_group"]]
    missing_manifest["manifest_sha256_by_stage"] = hashes
    with pytest.raises(ValueError, match="missing stage manifest"):
        _validate_multiseed_projection(**missing_manifest)

    wrong_seed_hash = dict(valid)
    wrong_seed_hash["frozen_root_seed_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="frozen seed source hash mismatch"):
        _validate_multiseed_projection(**wrong_seed_hash)

    wrong_manifest_sha = dict(valid)
    wrong_manifest_hashes = dict(manifest_hashes)
    wrong_manifest_hashes[source_records[0]["stage_group"]] = "0" * 64
    wrong_manifest_sha["manifest_sha256_by_stage"] = wrong_manifest_hashes
    with pytest.raises(ValueError, match="stage manifest hash mismatch"):
        _validate_multiseed_projection(**wrong_manifest_sha)

    wrong_source_sha = dict(valid)
    wrong_source_sha["run_partition_resolution"] = dict(valid["run_partition_resolution"])
    wrong_source_sha["run_partition_resolution"]["source_result_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="run partition evidence mismatch"):
        _validate_multiseed_projection(**wrong_source_sha)

    wrong_partition = dict(valid)
    wrong_partition["run_partition_resolution"] = dict(valid["run_partition_resolution"])
    wrong_partition["run_partition_resolution"]["continuation_shared_targets_per_strategy"] = 567
    with pytest.raises(ValueError, match="run partition evidence mismatch"):
        _validate_multiseed_projection(**wrong_partition)

    wrong_seed_run = dict(valid)
    wrong_run_rows = [dict(row) for row in valid["candidate_rows"]]
    partition_row = next(
        row
        for row in wrong_run_rows
        if row["stage_group"] == valid["run_partition_resolution"]["stage_group"]
    )
    partition_row["run_binding"] = dict(partition_row["run_binding"])
    partition_row["run_binding"]["initial_run_id"] = "wrong-run"
    wrong_seed_run["candidate_rows"] = wrong_run_rows
    with pytest.raises(ValueError, match="candidate source mapping mismatch"):
        _validate_multiseed_projection(**wrong_seed_run)

    inventory = load_replay_strategy_inventory()
    seed_item = next(
        item
        for item in inventory.items
        if item.strategy_id.startswith("research_biglotto__k30_histseed_")
    )
    with pytest.raises(ValueError, match="HAS_HISTORY requires"):
        replace(
            seed_item,
            replay_data_status=ReplayDataStatus.HAS_HISTORY,
            historical_data_count=0,
        )

    foreign_adapter = next(
        item.adapter_mapping
        for item in inventory.items
        if item.execution_capability is ReplayExecutionCapability.EXECUTABLE
    )
    with pytest.raises(ValueError, match="adapter_mapping identity"):
        replace(
            seed_item,
            execution_capability=ReplayExecutionCapability.EXECUTABLE,
            adapter_mapping=foreign_adapter,
        )


def test_existing_k30_controls_and_fifteen_historical_controls_remain_unavailable() -> None:
    inventory = load_replay_strategy_inventory()
    identities = {(item.strategy_id, item.strategy_version): item for item in inventory.items}
    historical_controls = {
        (f"research_biglotto__historical_random_k{k}_20261119_r1", "v1.0.0")
        for k in (1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 25, 40, 54)
    }
    k30_controls = {
        ("research_biglotto__k30_fixed_414665013", "v1"),
        ("research_biglotto__k30_fixed_414671103", "v1"),
        ("research_biglotto__k30_fixed_random_control_20261119_r1", "v1.0.0"),
    }
    assert historical_controls | k30_controls <= identities.keys()
    for identity in historical_controls | k30_controls:
        item = identities[identity]
        assert item.execution_capability is ReplayExecutionCapability.UNAVAILABLE
        assert item.adapter_mapping is None
        with pytest.raises(ValueError, match="require a concrete adapter_mapping"):
            replace(
                item,
                replay_data_status=ReplayDataStatus.RECONSTRUCTABLE,
                execution_capability=ReplayExecutionCapability.EXECUTABLE,
            )
