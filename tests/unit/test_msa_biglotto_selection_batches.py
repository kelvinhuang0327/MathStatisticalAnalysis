"""Outcome-free planning preserves replay and selection identities."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from tools import msa_biglotto_selection_batches as planner

from lottolab.application.biglotto_radical_recorded_successor import (
    BigLottoRecordedRadicalSuccessor,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.biglotto_causal_weighted_subset_odds import WEIGHTED_SUBSET_IDS


def binding(sid: str, history: int = 1) -> Any:
    return SimpleNamespace(
        strategy=SimpleNamespace(strategy_id=sid, strategy_version="v1", min_history=history)
    )


def versioned_binding(sid: str, version: str, history: int = 1) -> Any:
    return SimpleNamespace(
        strategy=SimpleNamespace(
            strategy_id=sid, strategy_version=version, min_history=history
        )
    )


def sample() -> dict[str, Any]:
    start = date(2026, 2, 22)
    return {
        "draws": [
            {
                "draw_number": str(115000001 + i),
                "draw_date": (start + timedelta(days=i)).isoformat(),
            }
            for i in range(5)
        ],
        "latest": 4,
        "index_complete": True,
        "execution_version": "exec",
        "datasets": {"ordinary": "data", "cohort": "cohort"},
        "completed": [],
        "in_flight": [],
        "failed": [],
        "evidence_complete": True,
    }


def run(payload: dict[str, Any], items: tuple[Any, ...] | None = None) -> dict[str, Any]:
    if items is None:
        items = (binding("parent"), binding("parent_layout", 2))
    accounts: dict[str, Any] = {x.strategy.strategy_id: {} for x in items}
    for sid in accounts:
        if sid.endswith("_layout"):
            accounts[sid] = {"parent_strategy_id": sid.removesuffix("_layout")}
    return planner.plan(payload, items, accounts, 115000005)


def key(sid: str, number: str, execution: str = "exec", dataset: str = "data") -> dict[str, str]:
    return dict(
        zip(planner.KEYS, ("BIG_LOTTO", sid, "v1", execution, dataset, number), strict=True)
    )


def test_pairs_and_partial_completed_create_exact_ranges() -> None:
    payload = sample()
    payload["completed"] = [key("parent", "115000003")]
    payload["in_flight"] = [key("parent", "115000005")]
    result = run(payload)
    assert result == run(deepcopy(payload))
    pair = result["pairs"][0]
    assert pair["common"] == ["115000003", "115000004", "115000005"]
    assert pair["layout_unavailable"] == ["115000002"]
    assert pair["comparable_limit"] == 3
    parent = next(r for r in result["results"] if r["strategy_id"] == "parent")
    assert [c["state"] for c in parent["cells"]] == ["pending", "completed", "pending", "in_flight"]
    ranges = [
        b["target_draw_ids"] for b in result["batches"]["ordinary"] if b["strategy_id"] == "parent"
    ]
    assert ranges == [["115000002"], ["115000004"]]


@pytest.mark.parametrize(
    "field,value", [("execution_version", "different"), ("dataset_identity", "different")]
)
def test_other_identity_never_counts_as_completed(field: str, value: str) -> None:
    payload = sample()
    item = key("parent", "115000003")
    item[field] = value
    payload["completed"] = [item]
    result = run(payload)
    cell = result["results"][0]["cells"][1]
    assert cell["state"] == "identity_conflict"


def test_incomplete_identity_is_unknown() -> None:
    payload = sample()
    item = key("parent", "115000003")
    del item["dataset_identity"]
    payload["completed"] = [item]
    cell = run(payload)["results"][0]["cells"][1]
    assert cell["state"] == "evidence_insufficient"
    assert cell["identity_status"] == "UNKNOWN"


def test_radical_design_date_is_strict_and_layout_inherits() -> None:
    payload = sample()
    sid = BigLottoRecordedRadicalSuccessor.strategy_id
    items = (binding(sid), binding(sid + "_layout"))
    accounts = {sid: {}, sid + "_layout": {"parent_strategy_id": sid}}
    result = planner.plan(payload, items, accounts, 115000005)
    for entry in result["results"]:
        assert [c["state"] for c in entry["cells"]] == [
            "design_ineligible",
            "design_ineligible",
            "pending",
            "pending",
        ]


def test_missing_period_disables_scheduling() -> None:
    payload = sample()
    del payload["draws"][2]
    result = run(payload)
    assert result["index_gaps"] == ["115000004"]
    assert result["scheduled_cells"] == 0
    assert all(c["state"] == "evidence_insufficient" for r in result["results"] for c in r["cells"])


def test_mixed_roc_years_sorted_numerically() -> None:
    payload = sample()
    payload["draws"] = [
        {"draw_number": "100000001", "draw_date": "2011-01-02"},
        {"draw_number": "99000099", "draw_date": "2010-12-31"},
        {"draw_number": "100000002", "draw_date": "2011-01-04"},
    ]
    payload["latest"] = 2
    assert [c["draw_number"] for c in run(payload)["results"][0]["cells"]] == [
        "100000001",
        "100000002",
    ]


def test_weighted_cohort_never_in_ordinary_batch_without_proof() -> None:
    payload = sample()
    items = tuple(
        binding(sid + suffix) for sid in sorted(WEIGHTED_SUBSET_IDS) for suffix in ("", "_layout")
    )
    result = run(payload, items)
    assert result["category_counts"] == {"fixed_cohort": 4}
    assert not result["batches"]["ordinary"]
    assert not result["batches"]["cohort"]
    summary = planner.scope_summary(result, payload)
    assert summary["input_evidence"]["required_dataset_kinds"] == ["cohort"]
    assert summary["input_evidence"]["missing_inputs"] == ["pinned_fixed_cohort_draw_ids"]
    assert (
        summary["candidate_upper_bounds"]["weighted_fixed_cohort"]["evaluation_draws_at_most"]
        == 439
    )
    assert (
        summary["candidate_upper_bounds"]["weighted_fixed_cohort"][
            "separate_from_ordinary_selection_window"
        ]
        is True
    )
    assert summary["schedule"]["total_missing_cells"] == 0


@pytest.mark.parametrize(
    "fault", ["duplicate_draw", "above_cutoff", "duplicate_key", "extra_field", "bad_date"]
)
def test_invalid_inputs_rejected(fault: str) -> None:
    payload = sample()
    if fault == "duplicate_draw":
        payload["draws"].append(payload["draws"][0])
    elif fault == "above_cutoff":
        payload["draws"][-1]["draw_number"] = "115000006"
    elif fault == "duplicate_key":
        item = key("parent", "115000003")
        payload["completed"] = [item, item]
    elif fault == "extra_field":
        payload["draws"][0]["numbers"] = [1, 2, 3]
    else:
        payload["draws"][0]["draw_date"] = "2010-02-01"
    with pytest.raises(ValueError):
        run(payload)


def test_fixed_cohort_uses_pinned_index_and_warmup(monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    payload = sample()
    cohort = [item["draw_number"] for item in payload["draws"]]
    monkeypatch.setattr(planner, "COHORT_COUNT", len(cohort))
    monkeypatch.setattr(planner, "_WARMUP_COUNT", 3)
    monkeypatch.setattr(
        planner,
        "COHORT_DRAW_IDS_SHA256",
        hashlib.sha256("".join(f"{x}\n" for x in cohort).encode()).hexdigest(),
    )
    payload["cohort_ids"] = cohort
    sid = sorted(WEIGHTED_SUBSET_IDS)[0]
    result = run(payload, (binding(sid), binding(sid + "_layout")))
    assert result["cell_counts"] == {"cohort_ineligible": 4, "pending": 4}
    assert not result["batches"]["ordinary"]
    assert all(b["target_draw_ids"] == cohort[3:] for b in result["batches"]["cohort"])
    payload["cohort_ids"][0] = "115000099"
    with pytest.raises(ValueError, match="hash"):
        run(payload, (binding(sid),))


def test_index_and_identity_attestations_are_required() -> None:
    payload = sample()
    payload["index_complete"] = False
    assert run(payload)["scheduled_cells"] == 0
    payload["index_complete"] = True
    payload["evidence_complete"] = False
    assert run(payload)["scheduled_cells"] == 0
    payload["evidence_complete"] = True
    payload["execution_version"] = None
    assert run(payload)["scheduled_cells"] == 0


def test_failed_identity_is_not_rescheduled() -> None:
    payload = sample()
    payload["failed"] = [key("parent", "115000003")]
    result = run(payload)
    assert result["results"][0]["cells"][1]["state"] == "failed"
    assert all(
        "115000003" not in b["target_draw_ids"]
        for b in result["batches"]["ordinary"]
        if b["strategy_id"] == "parent"
    )
    payload["latest"] = 1
    payload["failed"] = [key("parent", "115000005")]
    assert run(payload)["results"][0]["category"] == "evidence_insufficient"


def test_unknown_pair_limit_and_missing_evidence_lists() -> None:
    payload = sample()
    payload["index_complete"] = False
    pair = run(payload)["pairs"][0]
    assert pair["comparable_limit"] is None
    assert pair["possible_comparable_limit"] == payload["latest"]
    assert not pair["parent_unavailable"]
    payload["index_complete"] = True
    del payload["failed"]
    with pytest.raises(ValueError, match="explicit"):
        run(payload)


def test_real_inventory_all_layouts_have_pairs() -> None:
    bindings, accounts = native_strategy_inventory(LotteryType.BIG_LOTTO)
    result = planner.plan(sample(), bindings, accounts, 115000005)
    ids = [entry["strategy_id"] for entry in result["results"]]
    assert len(ids) == result["plannable_inventory_count"] == len(set(ids))
    assert result["source_inventory_count"] == len(bindings)
    assert result["policy_excluded_count"] == 2
    layouts = {sid for sid in ids if sid.endswith("_layout")}
    assert {pair["layout_strategy_id"] for pair in result["pairs"]} == layouts
    assert all(pair.get("status") != "UNKNOWN" for pair in result["pairs"])


def test_duplicate_or_conflicting_evidence_is_rejected() -> None:
    payload = sample()
    item = key("parent", "115000003")
    payload["completed"] = [item]
    payload["in_flight"] = [item]
    with pytest.raises(ValueError, match="both"):
        run(payload)


def test_cutoff_inclusive_and_each_inventory_identity_once() -> None:
    payload = sample()
    result = run(payload)
    assert [r["strategy_id"] for r in result["results"]] == ["parent", "parent_layout"]
    assert result["results"][0]["cells"][-1]["draw_number"] == "115000005"
    with pytest.raises(ValueError, match="selection end"):
        planner.plan(payload, (binding("parent"),), {"parent": {}}, 115000004)
    with pytest.raises(ValueError, match="duplicate inventory"):
        run(payload, (binding("parent"), binding("parent")))


def test_cli_plans_without_database_or_network(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    import socket
    import sqlite3
    import sys

    file = tmp_path / "index.json"
    file.write_text(json.dumps(sample()), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["planner", "--input", str(file)])
    monkeypatch.setattr(planner, "execution_source_identity", lambda: "exec")

    def upper(*args: Any) -> int:
        return 115000005

    def inventory(*args: Any) -> tuple[tuple[Any, ...], dict[str, Any]]:
        return (binding("parent"),), {"parent": {}}

    monkeypatch.setattr(planner, "draw_upper_bound", upper)
    monkeypatch.setattr(planner, "native_strategy_inventory", inventory)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("database or network access")

    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    assert planner.main() == 0
    assert json.loads(capsys.readouterr().out)["scheduled_cells"] == 4
    file.write_text('{"draws": [], "draws": []}', encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        planner.main()
    assert exc.value.code == 2
    assert "duplicate JSON key" in capsys.readouterr().err
    stale_payload = sample()
    stale_payload["execution_version"] = "stale-execution"
    file.write_text(json.dumps(stale_payload), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        planner.main()
    assert exc.value.code == 2
    assert "does not match the current replay implementation" in capsys.readouterr().err


def test_scope_summary_reconciles_layout_cross_dimension_and_batches() -> None:
    payload = sample()
    payload["completed"] = [key("parent", "115000003")]
    payload["in_flight"] = [key("parent", "115000005")]
    summary = planner.scope_summary(run(payload), payload)

    assert summary["strategy_inventory"]["unique_strategy_versions"] == 2
    assert summary["strategy_inventory"]["layout_strategy_versions"] == 1
    assert summary["strategy_inventory"]["layout_is_cross_dimension"] is True
    assert summary["strategy_inventory"]["fixed_cohort_not_added_to_ordinary_count"] is True
    assert summary["strategy_inventory"]["mutually_exclusive_classes_from_plan"][
        "ordinary_executable"
    ] == {"strategy_versions": 2, "layouts": 1, "non_layouts": 1}
    assert summary["plan_cells"]["total"] == 8
    assert summary["plan_cells"]["mutually_exclusive_state_counts"] == {
        "completed": 1,
        "in_flight": 1,
        "insufficient_history": 1,
        "pending": 5,
    }
    assert summary["plan_cells"]["scope_groups_reconcile"] is True
    assert summary["schedule"] == {
        "ordinary_cells": 5,
        "fixed_cohort_cells": 0,
        "total_missing_cells": 5,
        "matches_plan_pending_cells": True,
        "empty_batches_do_not_prove_no_missing_work": False,
    }


def test_scope_summary_separates_missing_evidence_from_empty_schedule() -> None:
    payload = sample()
    payload["datasets"] = {"ordinary": None, "cohort": None}
    payload["evidence_complete"] = False
    summary = planner.scope_summary(run(payload), payload)

    assert summary["scope_status"] == "BLOCKED_OR_UNKNOWN_EVIDENCE"
    assert summary["schedule"]["total_missing_cells"] == 0
    assert summary["schedule"]["empty_batches_do_not_prove_no_missing_work"] is True
    assert summary["input_evidence"]["dataset_identity_present"] == {
        "ordinary": False,
        "cohort": False,
    }
    assert summary["input_evidence"]["missing_inputs"] == [
        "ordinary_dataset_identity",
        "complete_run_state_and_six_key_evidence",
    ]
    assert summary["input_evidence"]["required_dataset_kinds"] == ["ordinary"]
    assert (
        summary["plan_cells"]["mutually_exclusive_scope_groups"]["missing_identity_or_evidence"]
        == 7
    )
    assert (
        summary["candidate_upper_bounds"]["ordinary_selection_window"][
            "target_draws_per_strategy_version_at_most"
        ]
        == 4
    )


def test_scope_summary_keeps_fixed_cohort_upper_bound_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    payload = sample()
    cohort = [item["draw_number"] for item in payload["draws"]]
    monkeypatch.setattr(planner, "COHORT_COUNT", len(cohort))
    monkeypatch.setattr(planner, "_WARMUP_COUNT", 3)
    monkeypatch.setattr(
        planner,
        "COHORT_DRAW_IDS_SHA256",
        hashlib.sha256("".join(f"{item}\n" for item in cohort).encode()).hexdigest(),
    )
    payload["cohort_ids"] = cohort
    sid = sorted(WEIGHTED_SUBSET_IDS)[0]
    items = (binding(sid), binding(sid + "_layout"))
    accounts = {sid: {}, sid + "_layout": {"parent_strategy_id": sid}}
    result = planner.plan(payload, items, accounts, 115000005)
    summary = planner.scope_summary(result, payload)

    assert summary["strategy_inventory"]["mutually_exclusive_classes_from_plan"][
        "fixed_cohort"
    ] == {"strategy_versions": 2, "layouts": 1, "non_layouts": 1}
    assert (
        summary["candidate_upper_bounds"]["weighted_fixed_cohort"]["evaluation_draws_at_most"] == 2
    )
    assert (
        summary["candidate_upper_bounds"]["weighted_fixed_cohort"][
            "separate_from_ordinary_selection_window"
        ]
        is True
    )
    assert summary["schedule"]["fixed_cohort_cells"] == 4
    assert summary["schedule"]["ordinary_cells"] == 0


def test_scope_summary_counts_failed_and_identity_conflict_without_rescheduling() -> None:
    payload = sample()
    payload["completed"] = [key("parent", "115000002")]
    payload["in_flight"] = [key("parent", "115000003")]
    payload["failed"] = [
        key("parent", "115000004"),
        key("parent", "115000005", dataset="historical-dataset"),
    ]
    summary = planner.scope_summary(run(payload, (binding("parent"),)), payload)

    assert summary["plan_cells"]["mutually_exclusive_state_counts"] == {
        "completed": 1,
        "failed": 1,
        "identity_conflict": 1,
        "in_flight": 1,
    }
    assert summary["plan_cells"]["mutually_exclusive_scope_groups"]["failed_or_conflict"] == 2
    assert summary["schedule"]["total_missing_cells"] == 0
    assert summary["schedule"]["empty_batches_do_not_prove_no_missing_work"] is True
    assert summary["scope_status"] == "NO_PENDING_CELLS_IN_PLAN_SOURCE_COVERAGE_UNKNOWN"


def test_scope_summary_empty_inventory_stays_explicitly_empty() -> None:
    payload = sample()
    result = planner.plan(payload, (), {}, 115000005)
    summary = planner.scope_summary(result, payload)

    assert summary["scope_status"] == "EMPTY_SCOPE_REQUIRES_EXPLICIT_REVIEW"
    assert summary["strategy_inventory"]["unique_strategy_versions"] == 0
    assert summary["plan_cells"]["total"] == 0
    assert summary["schedule"]["total_missing_cells"] == 0
    assert summary["schedule"]["empty_batches_do_not_prove_no_missing_work"] is True


def test_scope_summary_rejects_nonconserving_plan() -> None:
    payload = sample()
    result = run(payload)
    result["scheduled_cells"] += 1
    with pytest.raises(ValueError, match="pending cells and batch targets"):
        planner.scope_summary(result, payload)


@pytest.mark.parametrize(
    "target_ids,expected_excluded",
    [
        (
            [
                "legacy_biglotto__evolution_engine__3df019c31ce4",
                "legacy_biglotto__evolution_engine__3df019c31ce4_layout",
            ],
            2,
        ),
        (["legacy_biglotto__evolution_engine__3df019c31ce4"], 1),
        (["legacy_biglotto__evolution_engine__3df019c31ce4_layout"], 1),
        ([], 0),
    ],
)
def test_policy_exclusion_is_exact_and_conserves_inventory(
    target_ids: list[str], expected_excluded: int
) -> None:
    parent_id = "legacy_biglotto__evolution_engine__3df019c31ce4"
    layout_id = f"{parent_id}_layout"
    gum_id = "legacy_biglotto__predict_evolutionary_gum__b3e96cf483b0"
    near_match_id = f"{parent_id}_candidate"
    target_versions = {
        parent_id: "v0.5",
        layout_id: "v0.5+layout_v1",
    }
    items = tuple(
        [
            versioned_binding(sid, target_versions[sid])
            for sid in target_ids
        ]
        + [binding(gum_id), binding(near_match_id)]
    )
    accounts: dict[str, Any] = {item.strategy.strategy_id: {} for item in items}
    if layout_id in accounts:
        accounts[layout_id] = {"parent_strategy_id": parent_id}

    payload = sample()
    result = planner.plan(payload, items, accounts, 115000005)
    summary = planner.scope_summary(result, payload)
    expected_ids = set(target_ids)

    assert result["source_inventory_count"] == len(items)
    assert result["policy_excluded_count"] == expected_excluded
    assert result["plannable_inventory_count"] == len(items) - expected_excluded
    assert result["inventory_count"] == result["plannable_inventory_count"]
    assert {item["strategy_id"] for item in result["policy_exclusions"]} == expected_ids
    assert {item["strategy_version"] for item in result["policy_exclusions"]} == {
        target_versions[sid] for sid in target_ids
    }
    assert not ({row["strategy_id"] for row in result["results"]} & expected_ids)
    assert not (
        {
            batch["strategy_id"]
            for group in result["batches"].values()
            for batch in group
        }
        & expected_ids
    )
    assert not (
        {
            value
            for pair in result["pairs"]
            for value in (pair.get("parent_strategy_id"), pair.get("layout_strategy_id"))
            if value
        }
        & expected_ids
    )
    assert summary["strategy_inventory"]["source_strategy_bindings"] == len(items)
    assert summary["strategy_inventory"]["policy_excluded_strategy_versions"] == expected_excluded
    assert (
        summary["strategy_inventory"]["plannable_strategy_versions"]
        == len(items) - expected_excluded
    )
    assert summary["strategy_inventory"]["policy_counts_reconcile"] is True
    assert summary["policy_exclusions"]["count"] == expected_excluded
    assert summary["policy_exclusions"]["excluded_ids_absent_from_plan_batches_and_pairs"] is True


def test_policy_exclusion_keeps_non_target_plan_and_schedule_unchanged() -> None:
    parent_id = "legacy_biglotto__evolution_engine__3df019c31ce4"
    layout_id = f"{parent_id}_layout"
    gum_id = "legacy_biglotto__predict_evolutionary_gum__b3e96cf483b0"
    near_match_id = f"{parent_id}_candidate"
    items = (
        versioned_binding(parent_id, "v0.5"),
        versioned_binding(layout_id, "v0.5+layout_v1"),
        binding(gum_id),
        binding(near_match_id),
    )
    accounts: dict[str, Any] = {item.strategy.strategy_id: {} for item in items}
    accounts[layout_id] = {"parent_strategy_id": parent_id}
    payload = sample()

    with_policy = planner.plan(payload, items, accounts, 115000005)
    non_target_items = (binding(gum_id), binding(near_match_id))
    without_targets = planner.plan(
        payload,
        non_target_items,
        {gum_id: {}, near_match_id: {}},
        115000005,
    )

    assert with_policy["results"] == without_targets["results"]
    assert with_policy["batches"] == without_targets["batches"]
    assert with_policy["scheduled_cells"] == without_targets["scheduled_cells"] == 8


def test_policy_exclusion_ignores_history_and_incomplete_evidence() -> None:
    parent_id = "legacy_biglotto__evolution_engine__3df019c31ce4"
    layout_id = f"{parent_id}_layout"
    gum_id = "legacy_biglotto__predict_evolutionary_gum__b3e96cf483b0"
    items = (binding(parent_id), binding(layout_id), binding(gum_id))
    accounts: dict[str, Any] = {item.strategy.strategy_id: {} for item in items}
    accounts[layout_id] = {"parent_strategy_id": parent_id}
    payload = sample()
    payload["completed"] = [key(parent_id, "115000002")]
    payload["failed"] = [key(layout_id, "115000003")]

    result = planner.plan(payload, items, accounts, 115000005)
    summary = planner.scope_summary(result, payload)

    assert result["policy_excluded_count"] == 2
    assert {row["strategy_id"] for row in result["results"]} == {gum_id}
    observed = summary["input_evidence"][
        "observed_evidence_rows_not_equivalent_to_current_plan_cells"
    ]
    assert observed == {
        "completed": 1,
        "in_flight": 0,
        "failed": 1,
    }

    payload["evidence_complete"] = False
    result = planner.plan(payload, items, accounts, 115000005)
    summary = planner.scope_summary(result, payload)
    assert result["policy_excluded_count"] == 2
    assert {row["strategy_id"] for row in result["results"]} == {gum_id}
    assert summary["strategy_inventory"]["policy_counts_reconcile"] is True
