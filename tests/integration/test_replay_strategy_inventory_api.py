from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.fixtures.biglotto_layout import LAYOUT_IDENTITIES, SELECTION_PARENTS
from tools import msa_regen_snapshots as regen

from lottolab.application.biglotto_ledger_layout_variants import LEDGER_LAYOUT_PARENT_IDS
from lottolab.application.fixed_layout_flr2_registration import FIXED_LAYOUT_FLR2_SPECS
from lottolab.application.fixed_layout_flr5_registration import FIXED_LAYOUT_FLR5_SPECS
from lottolab.application.fixed_layout_reference_registration import (
    FIXED_LAYOUT_REFERENCE_SPECS,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.interfaces.api.replay_backfill import create_replay_backfill_router
from lottolab.interfaces.api.replay_strategy_inventory import (
    create_replay_strategy_inventory_router,
)
from lottolab.strategies.adapters.powerlotto_wave3 import WAVE3_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave4 import WAVE4_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave6 import WAVE6_STRATEGIES

pytestmark = pytest.mark.synthetic

_BIGLOTTO_LAYOUT_IDENTITIES = set(LAYOUT_IDENTITIES) - {
    (
        f"{spec.strategy_id}_layout",
        f"{spec.strategy_version}+layout_v1",
    )
    for spec in FIXED_LAYOUT_REFERENCE_SPECS
    if spec.lottery_type.value == "BIG_LOTTO" and spec.ticket_count <= 10
}


class JsonTestClient(Protocol):
    def get(self, url: str, **kwargs: object) -> httpx.Response: ...


def _client() -> JsonTestClient:
    app = FastAPI()
    app.include_router(create_replay_strategy_inventory_router())
    return cast(JsonTestClient, TestClient(app))


def _multiseed_fixture() -> dict[str, Any]:
    fixture_path = Path(__file__).parent.parent / "fixtures" / "k30_multiseed_stage_sources.json"
    loaded = json.loads(fixture_path.read_text(encoding="utf-8"))
    return json.loads(json.dumps(loaded))


def test_replay_strategy_inventory_api_lists_separate_states_and_full_backfill_ids() -> None:
    client = _client()

    response = client.get("/api/v1/replay-strategy-inventory")

    assert response.status_code == 200
    payload = response.json()
    successor_versions = {
        "research_biglotto__zone_momentum_complete_v1": "v1",
        "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor": "v1.0",
        "biglotto__test_cluster_cover__5b43959e7c55__rank_successor": "v1.0",
        "biglotto__test_ecp__c9d5ac6decdd__rank_successor": "v1.0",
        "biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor": "v1.0",
    }
    successor_rows = [
        row for row in payload["strategies"] if row["strategy_id"] in successor_versions
    ]
    assert len(successor_rows) == len(successor_versions)
    assert {row["strategy_id"]: row["strategy_version"] for row in successor_rows} == (
        successor_versions
    )
    assert all(
        row["lottery_type"] == "BIG_LOTTO"
        and row["lifecycle_status"] == "ONLINE"
        and row["execution_capability"] == "EXECUTABLE"
        for row in successor_rows
    )
    native_identities = {
        (f"{prefix}_k{ticket_count}", version)
        for prefix, version in (
            ("research_causal_renewal_hazard", "FIXED_DISCRETE_RENEWAL_HAZARD_V1"),
            ("research_conditional_transfer_entropy", "EH02_V1"),
        )
        for ticket_count in (2, 3, 5)
    }
    native_identities.update(
        (f"research_causal_weighted_subset_odds_k{k}", "CAUSAL_WEIGHTED_SUBSET_ODDS_V1_1.0.0")
        for k in (2, 3)
    )
    native_identities.update(
        (f"{strategy_id}__disjoint_repair_v1", "v1")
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
    )
    native_identities.add(("research_biglotto__quick_ml_corrected_successor_v2", "v2"))
    native_identities.update(_BIGLOTTO_LAYOUT_IDENTITIES)
    native_identities.update(
        (f"research_cwmc_{arm}_k5", "CWMC_V1")
        for arm in ("weighted", "uniform", "low_overlap", "fixed")
    )
    native_identities.update(
        (f"research_cwmc_{arm}_pool{width}_k5_r2", "CWMC_POOL_V2")
        for arm in ("weighted", "uniform")
        for width in (10, 12, 14, 15)
    )
    native_identities.add(("research_cwmc_fixed_disjoint_k5_r2", "CWMC_POOL_V2"))
    native_identities.update(
        (f"research_cwmc_rank30_{allocation}_k5_r3", "CWMC_RANK30_V1")
        for allocation in ("consecutive", "serpentine")
    )
    native_identities.update(
        (f"research_cwmc_{arm}_pool{width}_exchange_k5_r3", "CWMC_POOL_V2+SINGLE_EXCHANGE_V1")
        for arm in ("weighted", "uniform")
        for width in (14, 15)
    )
    native_identities.add(
        ("biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor", "v1.0")
    )
    native_identities.add(
        ("biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor_layout", "v1.0+layout_v1")
    )
    eh5_ids = {
        "research_biglotto_eh03_k5_saved_portfolio_gate_v1",
        "research_biglotto_eh06_k5_event_kernel_gate_v1",
        "research_biglotto_eh07_k5_nvar_gate_v1",
        "research_biglotto_eh11_k5_saved_portfolio_gate_v1",
        "research_biglotto_eh12_k5_saved_portfolio_gate_v1",
    }
    fixed_small_layout_reference_ids = {
        spec.strategy_id
        for spec in FIXED_LAYOUT_REFERENCE_SPECS
        if spec.lottery_type.value == "BIG_LOTTO" and spec.ticket_count <= 10
    }
    actual_layout_counts = {
        (row["strategy_id"], row["strategy_version"]): row["native_ticket_count"]
        for row in payload["strategies"]
        if row["lottery_type"] == "BIG_LOTTO" and row["strategy_id"].endswith("_layout")
        and row["backfill_runnable"] and row["strategy_version"].endswith("+layout_v1")
    }
    expected_layout_counts = {
        (f"{sid}_layout", f"{parent.strategy_version}+layout_v1"): parent.native_ticket_count
        for sid, parent in SELECTION_PARENTS.items()
        if sid not in fixed_small_layout_reference_ids
    }
    ledger_parents = {
        binding.strategy.strategy_id: binding.strategy
        for binding in native_strategy_inventory(
            LotteryType.BIG_LOTTO, include_explicit_k5_research=True
        )[0]
        if binding.strategy.strategy_id in LEDGER_LAYOUT_PARENT_IDS
    }
    assert set(ledger_parents) == set(LEDGER_LAYOUT_PARENT_IDS)
    expected_layout_counts.update(
        {
            (f"{strategy_id}_layout", f"{parent.strategy_version}+layout_v1"): (
                parent.native_ticket_count
            )
            for strategy_id, parent in ledger_parents.items()
        }
    )
    expected_layout_counts[
        (
            "legacy_biglotto__backtest_apriori__2abb53765703__source_parity_v1_layout",
            "v1.0+layout_v1",
        )
    ] = 13
    assert actual_layout_counts == expected_layout_counts
    expected_identities = regen.load_inventory_identity_snapshot(
        Path(__file__).resolve().parents[2]
    )
    actual_identities = regen.inventory_identity_records(payload)
    assert actual_identities == expected_identities, regen.format_identity_diff(
        expected_identities, actual_identities
    )
    assert payload["total_has_history"] == 0
    assert payload["lifecycle_status_counts"]["ONLINE"] == len(
        [row for row in payload["strategies"] if row["lifecycle_status"] == "ONLINE"]
    )
    assert payload["strategy_count"] == payload["total_unique_strategies"] == len(
        expected_identities
    )
    assert len(payload["executable_strategy_ids"]) == payload["total_executable"]
    assert native_identities <= {
        (identity["strategy_id"], identity["strategy_version"])
        for identity in payload["executable_strategy_ids"]
        if identity["lottery_type"] == "BIG_LOTTO"
    }

    eh5_rows = [row for row in payload["strategies"] if row["strategy_id"] in eh5_ids]
    assert len(eh5_rows) == len(eh5_ids)
    assert {row["strategy_id"] for row in eh5_rows} == eh5_ids
    for row in eh5_rows:
        assert row["lottery_type"] == "BIG_LOTTO"
        assert row["strategy_version"] == "v1.0.0"
        assert row["native_ticket_count"] == 5
        assert row["source_kind"] == "HISTORICAL_RESEARCH_ARTIFACT"
        assert row["source_statuses"] == ["RESEARCH_STRATEGY", "UNVERIFIED"]
        assert row["replay_data_status"] == "REBUILDABLE"
        assert row["historical_data_count"] == 0
        assert row["historical_execution_count"] == 0
        assert row["execution_capability"] == "EXECUTABLE"
        assert row["adapter_mapping"] is not None
        assert row["backfill_native_binding"] is True
        assert row["backfill_runnable"] is True

    research_source_counts = [
        row
        for row in payload["source_counts"]
        if row["source_kind"] == "HISTORICAL_RESEARCH_ARTIFACT"
    ]
    assert len(research_source_counts) == 1
    assert research_source_counts[0]["source_identity_count"] == len(eh5_ids)
    assert research_source_counts[0]["source_row_count"] == len(eh5_ids)
    quick_ml_rows = [
        row
        for row in payload["strategies"]
        if row["strategy_id"] == "research_biglotto__quick_ml_pattern_bounds_v1"
    ]
    assert len(quick_ml_rows) == 1
    assert quick_ml_rows[0]["strategy_version"] == "v0.1-research"
    assert quick_ml_rows[0]["execution_capability"] == "EXECUTABLE"
    assert all(
        set(identity) == {"lottery_type", "strategy_id", "strategy_version"}
        for identity in payload["executable_strategy_ids"]
    )


    k9 = [
        row
        for row in payload["strategies"]
        if row["lottery_type"] == "BIG_LOTTO"
        and row["strategy_id"] == "research_biglotto__k9_optimal_coverage_candidate"
        and row["strategy_version"] == "v0.1-research"
    ]
    assert len(k9) == 1
    assert k9[0]["source_kind"] == "REPLAY_BACKFILL_IMPORTED_RESULT"
    assert k9[0]["replay_data_status"] == "NO_HISTORY"
    assert k9[0]["execution_capability"] == "UNAVAILABLE"
    assert k9[0]["source_statuses"] == ["RESEARCH_STRATEGY"]

    eh5_ids = {
        "research_biglotto_eh03_k5_saved_portfolio_gate_v1",
        "research_biglotto_eh06_k5_event_kernel_gate_v1",
        "research_biglotto_eh07_k5_nvar_gate_v1",
        "research_biglotto_eh11_k5_saved_portfolio_gate_v1",
        "research_biglotto_eh12_k5_saved_portfolio_gate_v1",
    }
    eh5_rows = [row for row in payload["strategies"] if row["strategy_id"] in eh5_ids]
    assert len(eh5_rows) == len(eh5_ids)
    assert {row["strategy_id"] for row in eh5_rows} == eh5_ids
    for row in eh5_rows:
        assert row["lottery_type"] == "BIG_LOTTO"
        assert row["strategy_version"] == "v1.0.0"
        assert row["native_ticket_count"] == 5
        assert row["source_kind"] == "HISTORICAL_RESEARCH_ARTIFACT"
        assert row["source_statuses"] == ["RESEARCH_STRATEGY", "UNVERIFIED"]
        assert row["replay_data_status"] == "REBUILDABLE"
        assert row["historical_data_count"] == 0
        assert row["historical_execution_count"] == 0
        assert row["execution_capability"] == "EXECUTABLE"
        assert row["adapter_mapping"] is not None
        assert row["backfill_native_binding"] is True
        assert row["backfill_runnable"] is True

    research_source_counts = [
        row
        for row in payload["source_counts"]
        if row["source_kind"] == "HISTORICAL_RESEARCH_ARTIFACT"
    ]
    assert len(research_source_counts) == 1
    assert research_source_counts[0]["source_identity_count"] == len(eh5_ids)
    assert research_source_counts[0]["source_row_count"] == len(eh5_ids)

    rejected = next(row for row in payload["strategies"] if row["replay_data_status"] == "REJECTED")
    assert rejected["lifecycle_status"] == "REJECTED"
    assert rejected["execution_capability"] == "UNAVAILABLE"
    assert rejected["historical_data_count"] == 0
    assert rejected["reconstruction_reason"].startswith("CLOSED_UNEXECUTABLE:")

    online_rows = [row for row in payload["strategies"] if row["lifecycle_status"] == "ONLINE"]
    assert len(online_rows) == payload["lifecycle_status_counts"]["ONLINE"]
    assert all(row["historical_data_count"] == 0 for row in online_rows)



def test_l8d1_history_only_identities_are_visible_and_new_power_specs_execute() -> None:
    response = _client().get("/api/v1/replay-strategy-inventory")

    assert response.status_code == 200
    payload = response.json()
    rows = [
        row
        for row in payload["strategies"]
        if row["source_locator"].startswith(
            "data/databases/replay-backfill.sqlite3#strategy_id="
        )
    ]
    identities = {
        (row["lottery_type"], row["strategy_id"], row["strategy_version"]) for row in rows
    }
    assert rows and len(rows) == len(identities), "duplicate history-only strategy identities"
    assert {row["lottery_type"] for row in rows} == {"BIG_LOTTO"}
    assert all(row["lifecycle_status"] == "UNREGISTERED_IDENTIFIED" for row in rows)
    assert all(row["replay_data_status"] == "NO_HISTORY" for row in rows)
    assert all(row["execution_capability"] == "UNAVAILABLE" for row in rows)
    assert all(row["adapter_mapping"] is None and not row["backfill_runnable"] for row in rows)
    assert all("歷史回放" in row["display_name"] for row in rows)
    assert all("period range " in row["display_name"] for row in rows)
    assert all(
        ("研究版" in row["display_name"])
        == row["strategy_id"].startswith("research_")
        for row in rows
    )
    wave3_to_wave6 = (*WAVE3_STRATEGIES, *WAVE4_STRATEGIES, *WAVE5_STRATEGIES, *WAVE6_STRATEGIES)
    by_identity = {
        (row["lottery_type"], row["strategy_id"], row["strategy_version"]): row
        for row in payload["strategies"]
    }
    for spec in wave3_to_wave6:
        row = by_identity[("POWER_LOTTO", spec.strategy_id, spec.strategy_version)]
        assert row["execution_capability"] == "EXECUTABLE"
        assert row["adapter_mapping"] is not None
        assert row["backfill_runnable"] is True
    replaced = {
        row["strategy_id"]: row["display_name"]
        for row in rows
        if "replaced by" in row["display_name"]
    }
    assert replaced == {
        "b649_new_horizon_minimax_disagreement_r1": (
            "b649_new_horizon_minimax_disagreement_r1 v0.1 "
            "(舊版歷史回放; period range 96000001-115000011 replaced by v0.2)"
        ),
        "legacy_biglotto__evolution_engine__3df019c31ce4": (
            "legacy_biglotto__evolution_engine__3df019c31ce4 v0.1 "
            "(舊版歷史回放; period range 102000056-115000011 replaced by v0.5)"
        ),
        "legacy_biglotto__frontend_auto_optimize_strategy__a121d28125c6": (
            "legacy_biglotto__frontend_auto_optimize_strategy__a121d28125c6 v0.1 "
            "(舊版歷史回放; period range 102000056-115000011 replaced by v0.2)"
        ),
    }


def test_replay_strategy_inventory_api_lists_each_registered_successor_once() -> None:
    expected_versions = {
        "research_biglotto__zone_momentum_complete_v1": "v1",
        "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor": "v1.0",
        "biglotto__test_cluster_cover__5b43959e7c55__rank_successor": "v1.0",
        "biglotto__test_ecp__c9d5ac6decdd__rank_successor": "v1.0",
    }
    response = _client().get("/api/v1/replay-strategy-inventory")

    assert response.status_code == 200
    payload = response.json()
    rows = [row for row in payload["strategies"] if row["strategy_id"] in expected_versions]
    assert len(rows) == len(expected_versions)
    assert {row["strategy_id"]: row["strategy_version"] for row in rows} == expected_versions
    assert all(
        row["lottery_type"] == "BIG_LOTTO"
        and row["lifecycle_status"] == "ONLINE"
        and row["execution_capability"] == "EXECUTABLE"
        for row in rows
    )


def test_replay_strategy_inventory_api_lists_fixed_layout_references() -> None:
    response = _client().get("/api/v1/replay-strategy-inventory")
    assert response.status_code == 200
    rows = response.json()["strategies"]
    expected = {
        (spec.lottery_type.value, spec.strategy_id, spec.strategy_version)
        for spec in (
            *FIXED_LAYOUT_REFERENCE_SPECS, *FIXED_LAYOUT_FLR2_SPECS, *FIXED_LAYOUT_FLR5_SPECS
        )
    }
    registered = {
        (row["lottery_type"], row["strategy_id"], row["strategy_version"]): row
        for row in rows
        if (row["lottery_type"], row["strategy_id"], row["strategy_version"]) in expected
    }

    assert set(registered) == expected
    assert all(row["backfill_runnable"] for row in registered.values())
    assert all("固定排法參考" in row["display_name"] for row in registered.values())
    assert all("非預測" in row["display_name"] for row in registered.values())


def test_power_lotto_fixed_random_controls_are_listed_without_claiming_history() -> None:
    class EmptyHistory:
        def strategy_history_snapshot(self, lottery_type: str, *, run_id: str | None = None):
            return {"run_id": None}

    store = cast(SQLiteBackfillStore, EmptyHistory())
    app = FastAPI()
    app.include_router(create_replay_backfill_router(store))
    client = cast(JsonTestClient, TestClient(app))
    response = client.get(
        "/api/v1/replay-backfill/strategies",
        params={
            "lottery_type": "POWER_LOTTO",
            "q": "research_powerlotto__historical_random_k",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    expected = {
        (
            f"research_powerlotto__historical_random_k{k}_20261119_r1",
            "v1.0.0",
            f"威力彩 K{k} 固定隨機控制",
        )
        for k in (1, 2, 3, 4, 5, 7, 10, 11, 12, 25)
    }
    rows = payload["items"]
    assert payload["total_count"] == len(rows) == len(expected)
    assert {
        (row["strategy_id"], row["strategy_version"], row["display_name"]) for row in rows
    } == expected
    for row in rows:
        assert row["lottery_type"] == "POWER_LOTTO"
        assert row["data_status"] == row["history_status"] == "NO_HISTORY"
        assert row["available_target_count"] == 0
        assert row["backfill_runnable"] is False


def test_replay_strategy_inventory_api_filters_by_lottery_strategy_and_data_status() -> None:
    client = _client()

    by_lottery = client.get(
        "/api/v1/replay-strategy-inventory",
        params={"lottery_type": "DAILY_539"},
    )
    assert by_lottery.status_code == 200
    expected_539 = {
        (row["strategy_id"], row["strategy_version"])
        for row in regen.load_inventory_identity_snapshot(Path(__file__).resolve().parents[2])
        if row["lottery_type"] == LotteryType.DAILY_539.value
    }
    actual_539 = {
        (row["strategy_id"], row["strategy_version"])
        for row in by_lottery.json()["strategies"]
    }
    assert actual_539 == expected_539
    assert by_lottery.json()["strategy_count"] == len(expected_539)

    by_strategy = client.get(
        "/api/v1/replay-strategy-inventory",
        params={"strategy_id": "research_biglotto__quick_ml_corrected_successor_v1"},
    )
    assert by_strategy.status_code == 200
    assert by_strategy.json()["strategy_count"] == 1
    successor = by_strategy.json()["strategies"][0]
    assert successor["lifecycle_status"] == "CODE_ONLY"
    assert successor["replay_data_status"] == "REBUILDABLE"
    assert successor["execution_capability"] == "EXECUTABLE"

    radical = client.get(
        "/api/v1/replay-strategy-inventory",
        params={"strategy_id": "research_biglotto__radical_recorded_causal_successor_v1"},
    )
    assert radical.status_code == 200
    assert radical.json()["strategy_count"] == 1
    row = radical.json()["strategies"][0]
    assert row["strategy_version"] == "v1"
    assert row["execution_capability"] == "EXECUTABLE"
    assert row["backfill_native_binding"] is True

    by_data_status = client.get(
        "/api/v1/replay-strategy-inventory",
        params={"replay_data_status": "REJECTED"},
    )
    assert by_data_status.status_code == 200
    assert by_data_status.json()["strategy_count"] == len(by_data_status.json()["strategies"])
    assert all(
        row["replay_data_status"] == "REJECTED" for row in by_data_status.json()["strategies"]
    )


def test_replay_strategy_inventory_api_rejects_invalid_filters() -> None:
    client = _client()

    invalid_lottery = client.get(
        "/api/v1/replay-strategy-inventory",
        params={"lottery_type": "UNKNOWN"},
    )
    invalid_data_status = client.get(
        "/api/v1/replay-strategy-inventory",
        params={"replay_data_status": "UNKNOWN"},
    )
    blank_strategy_id = client.get(
        "/api/v1/replay-strategy-inventory",
        params={"strategy_id": ""},
    )

    assert invalid_lottery.status_code == 422
    assert invalid_data_status.status_code == 422
    assert blank_strategy_id.status_code == 422


def test_k30_multiseed_inventory_api_lists_seed_set_without_formal_history() -> None:
    fixture = _multiseed_fixture()
    expected = {(row["strategy_id"], row["strategy_version"]) for row in fixture["seed_identities"]}
    response = _client().get("/api/v1/replay-strategy-inventory")
    assert response.status_code == 200
    payload = response.json()
    rows = [
        row
        for row in payload["strategies"]
        if row["strategy_id"].startswith("research_biglotto__k30_histseed_")
    ]
    assert {(row["strategy_id"], row["strategy_version"]) for row in rows} == expected
    assert len(rows) == len(expected) == len(fixture["seed_identities"])
    assert not expected.intersection(
        (row["strategy_id"], row["strategy_version"]) for row in payload["executable_strategy_ids"]
    )
    assert not expected.intersection(
        (row["strategy_id"], row["strategy_version"])
        for row in payload["backfill_runnable_strategy_ids"]
    )
    for row in rows:
        assert row["lottery_type"] == "BIG_LOTTO"
        assert row["source_kind"] == "REPLAY_BACKFILL_STAGE_CANDIDATE"
        assert row["replay_data_status"] == "NO_HISTORY"
        assert row["historical_data_count"] == 0
        assert row["execution_capability"] == "UNAVAILABLE"
        assert row["adapter_mapping"] is None
        assert row["backfill_native_binding"] is not True
        assert row["backfill_native_binding_sources"] == []
        assert row["backfill_runnable"] is False
        assert "RESEARCH_STRATEGY" in row["source_statuses"]
        assert all(
            source["source_status"] in {"VERIFIED", "UNVERIFIED", "UNKNOWN"}
            for source in row["alias_or_identity_mapping"]
            if source["source_kind"] == "REPLAY_BACKFILL_STAGE_CANDIDATE"
        )
    source_counts = [
        row
        for row in payload["source_counts"]
        if row["source_kind"] == "REPLAY_BACKFILL_STAGE_CANDIDATE"
    ]
    assert len(source_counts) == 1
    stage_source_rows = [
        source
        for row in payload["strategies"]
        for source in row["alias_or_identity_mapping"]
        if source["source_kind"] == "REPLAY_BACKFILL_STAGE_CANDIDATE"
    ]
    stage_source_identities = {
        (row["lottery_type"], source["strategy_id"], source["strategy_version"])
        for row in payload["strategies"]
        for source in row["alias_or_identity_mapping"]
        if source["source_kind"] == "REPLAY_BACKFILL_STAGE_CANDIDATE"
    }
    assert source_counts[0]["source_identity_count"] == len(stage_source_identities)
    assert source_counts[0]["source_row_count"] == len(stage_source_rows)


def test_k30_era_candidates_api_preserves_versions_and_unknown_provenance() -> None:
    expected = {
        "research_biglotto__k30_fixed_414665013": ("v1", "RESEARCH_STRATEGY"),
        "research_biglotto__k30_fixed_414671103": ("v1", "RESEARCH_STRATEGY"),
        "research_biglotto__k30_fixed_random_control_20261119_r1": ("v1.0.0", "CONTROL_BASELINE"),
    }
    client = _client()
    for strategy_id, (old_version, role) in expected.items():
        response = client.get(
            "/api/v1/replay-strategy-inventory", params={"strategy_id": strategy_id}
        )
        assert response.status_code == 200
        rows = response.json()["strategies"]
        assert {row["strategy_version"] for row in rows} == {old_version, "v1-era2014"}
        row = next(row for row in rows if row["strategy_version"] == "v1-era2014")
        assert row["lottery_type"] == "BIG_LOTTO"
        assert row["source_kind"] == "REPLAY_BACKFILL_STAGE_CANDIDATE"
        assert row["source_locator"] == (
            "inventory:k30-era2014-candidate?source_history_provenance_status=UNKNOWN"
        )
        assert row["source_statuses"] == [role, "UNKNOWN"]
        assert row["alias_or_identity_mapping"][0]["source_status"] == "UNKNOWN"
        assert row["replay_data_status"] == "NO_HISTORY"
        assert row["execution_capability"] == "UNAVAILABLE"
        assert row["historical_data_count"] == 0
        assert row["adapter_mapping"] is None
        assert not row["backfill_native_binding"]
        assert not row["backfill_runnable"]
