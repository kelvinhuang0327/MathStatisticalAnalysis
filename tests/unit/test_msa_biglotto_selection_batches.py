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
    assert len(ids) == len(bindings) == len(set(ids))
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
