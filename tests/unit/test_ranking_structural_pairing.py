"""Only an unambiguous structural comparison can replace an original in the view."""

import json
from typing import Any, cast

import pytest

from lottolab.application.biglotto_layout_replay import BigLottoHighPrizeTrendLayoutAdapter
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.replay_official_ranking import (
    STRUCTURAL_PAIRING_FIELDS,
    JsonObject,
    aggregate_ranking,
    link_structural_variants,
)
from lottolab.domain.draws import LotteryType
from lottolab.interfaces.api.replay_backfill import big_lotto_structural_layout_parents

_LAYOUT = BigLottoHighPrizeTrendLayoutAdapter
_PARENT = _LAYOUT.parent_adapter_type
_REGISTERED_BINDINGS, _ = native_strategy_inventory(
    LotteryType.BIG_LOTTO, include_explicit_k5_research=True
)
_REGISTERED_LAYOUT_BINDING = next(
    binding for binding in _REGISTERED_BINDINGS
    if binding.strategy.strategy_id == _LAYOUT.strategy_id
)
_REGISTERED_LAYOUT_VERSION = _REGISTERED_LAYOUT_BINDING.strategy.strategy_version
_REGISTERED_PARENT_VERSION = cast(
    Any, _REGISTERED_LAYOUT_BINDING.implementation
).parent.strategy_version
_LIVE_LAYOUT_PARENTS = big_lotto_structural_layout_parents()
_IDS = ["110000001", "110000002"]
_OTHER_IDS = ["110000003", "110000004"]


def _row(*, layout: bool = False, **overrides: Any) -> JsonObject:
    adapter = _LAYOUT if layout else _PARENT
    return {
        "strategy_id": adapter.strategy_id,
        "strategy_version": _REGISTERED_LAYOUT_VERSION if layout else _REGISTERED_PARENT_VERSION,
        "lottery_type": "BIG_LOTTO",
        "window": "FULL",
        "run_id": "layout-run" if layout else "parent-run",
        "dataset_identity": "dataset",
        "execution_version": "engine",
        "scope_status": "MANIFEST",
        "ticket_count": adapter.native_ticket_count,
        "target_ids": _IDS.copy(),
        "successes": 2 if layout else 1,
        "evaluated": 2,
        "rate": 1.0 if layout else 0.5,
        "rank": 1 if layout else 2,
        "baseline": 0.2,
        "delta": 0.8 if layout else 0.3,
        "exact_expectation": 0.21,
        **overrides,
    }


def _assert_unlinked(*rows: JsonObject) -> None:
    for row in rows:
        assert all(row[key] is None for key in STRUCTURAL_PAIRING_FIELDS)


def _link(
    rows: list[JsonObject], *, draw_evidence_by_row: dict[int, str | None] | None = None
) -> None:
    link_structural_variants(
        rows,
        draw_evidence_by_row=draw_evidence_by_row,
        structural_layout_parents=_LIVE_LAYOUT_PARENTS,
    )


def test_api_parent_map_uses_the_live_layout_binding() -> None:
    key = (
        _LAYOUT.strategy_id,
        _REGISTERED_LAYOUT_VERSION,
        _LAYOUT.native_ticket_count,
    )

    assert _LIVE_LAYOUT_PARENTS[key] == (
        _PARENT.strategy_id,
        _REGISTERED_PARENT_VERSION,
        _LAYOUT.native_ticket_count,
    )


def test_registered_pair_preserves_zero_rate_and_all_non_pairing_fields() -> None:
    parent = _row(rate=0.0, successes=0, delta=-0.2)
    child = _row(layout=True, target_ids=_IDS[::-1])
    rows = [child, parent]
    before = json.loads(json.dumps(rows))
    _link(rows)
    assert child["structural_parent_id"] == _PARENT.strategy_id
    assert child["original_rate"] == 0.0
    assert child["original_evaluated"] == 2
    assert parent["structural_variant_id"] == _LAYOUT.strategy_id
    assert parent["structural_parent_id"] is child["structural_variant_id"] is None
    remaining = [
        {k: v for k, v in row.items() if k not in STRUCTURAL_PAIRING_FIELDS} for row in rows
    ]
    assert json.loads(json.dumps(remaining)) == before


def test_different_dataset_pairs_only_with_identical_draw_evidence() -> None:
    parent = _row(dataset_identity="source-a")
    child = _row(layout=True, dataset_identity="source-b")
    evidence: dict[int, str | None] = {
        id(parent): "verified-draws",
        id(child): "verified-draws",
    }

    _link([parent, child], draw_evidence_by_row=evidence)

    assert child["structural_parent_id"] == _PARENT.strategy_id
    assert child["structural_comparison_note"] == "資料版本不同，開獎號碼已核對相同"  # noqa: RUF001
    assert parent["structural_variant_id"] == _LAYOUT.strategy_id


@pytest.mark.parametrize(
    "evidence",
    [None, "different-draws"],
)
def test_different_dataset_without_matching_draw_evidence_does_not_pair(
    evidence: str | None,
) -> None:
    parent = _row(dataset_identity="source-a")
    child = _row(layout=True, dataset_identity="source-b")
    draws: dict[int, str | None] = {id(parent): "verified-draws", id(child): evidence}

    _link([parent, child], draw_evidence_by_row=draws)

    _assert_unlinked(parent, child)


def test_different_execution_versions_never_pair_even_with_matching_draws() -> None:
    parent = _row()
    child = _row(layout=True, execution_version="other-engine")
    draws: dict[int, str | None] = {id(parent): "verified-draws", id(child): "verified-draws"}

    _link([parent, child], draw_evidence_by_row=draws)

    _assert_unlinked(parent, child)


def test_structural_pairing_ignores_matching_leading_warmup_ids():
    targets = ["warmup-1", "warmup-2", "evaluated-1", "evaluated-2"]
    parent = _row(
        target_ids=targets,
        evaluated=2,
        warmup_excluded_count=2,
        not_eligible_count=0,
    )
    child = _row(
        layout=True,
        target_ids=targets,
        evaluated=2,
        warmup_excluded_count=2,
        not_eligible_count=0,
    )

    _link([parent, child])

    assert child["structural_parent_id"] == _PARENT.strategy_id
    assert parent["structural_variant_id"] == _LAYOUT.strategy_id


def test_structural_pairing_rejects_rows_with_different_warmup_periods():
    targets = ["period-1", "period-2", "period-3", "period-4"]
    parent = _row(
        target_ids=targets,
        evaluated=3,
        warmup_excluded_count=1,
        not_eligible_count=0,
    )
    child = _row(
        layout=True,
        target_ids=targets,
        evaluated=2,
        warmup_excluded_count=2,
        not_eligible_count=0,
    )

    _link([parent, child])

    _assert_unlinked(parent, child)


def test_disjoint_two_ticket_rows_do_not_hide_the_original() -> None:
    parent = _row(strategy_id="X", ticket_count=2)
    child = _row(layout=True, strategy_id="X_layout", ticket_count=2, target_ids=_OTHER_IDS)
    _link([parent, child])
    _assert_unlinked(parent, child)


@pytest.mark.parametrize(
    "changes",
    [
        {"target_ids": _OTHER_IDS},
        {"target_ids": [_IDS[0], _OTHER_IDS[0]]},
        {"target_ids": _IDS[:1]},
        {"target_ids": [_IDS[0], _IDS[0]]},
        {"target_ids": None},
        {"evaluated": 0},
        {"evaluated": 1},
        {"ticket_count": 2},
        {"missing": 1},
        {"unknown": 1},
        {"missing_target_evidence": 1},
        {"conflicting_target_evidence": 1},
        {"scope_status": "OUTSIDE_MANIFEST"},
        {"rate": None},
        {"rate": float("nan")},
        {"rate": float("inf")},
        {"rate": -0.1},
        {"rate": 1.1},
        {"rate": False},
        {"strategy_version": "v2"},
        {"dataset_identity": "different"},
        {"dataset_identity": "UNKNOWN"},
        {"execution_version": "unresolved"},
        {"run_id": ""},
        {"lottery_type": "POWER_LOTTO"},
        {"window": "RECENT_50"},
    ],
)
@pytest.mark.parametrize("change_layout", [False, True])
def test_incomparable_rows_never_pair(changes: JsonObject, change_layout: bool) -> None:
    rows = [_row(), _row(layout=True)]
    rows[int(change_layout)].update(changes)
    _link(rows)
    _assert_unlinked(*rows)


def test_same_incomplete_target_lists_and_unregistered_suffix_are_insufficient() -> None:
    for targets in ([], _IDS[:1], ["", "2"], ["1", "1"], None):
        rows = [_row(target_ids=targets), _row(layout=True, target_ids=targets)]
        _link(rows)
        _assert_unlinked(*rows)
    rows = [_row(strategy_id="X"), _row(layout=True, strategy_id="X_layout")]
    _link(rows)
    _assert_unlinked(*rows)


def test_only_exact_parent_is_hidden_and_stale_pairings_are_cleared() -> None:
    parent = _row()
    child = _row(layout=True)
    longer = _row(run_id="longer", target_ids=_IDS + _OTHER_IDS, evaluated=4, rate=0.25)
    wrong_version = _row(strategy_version="v9", rate=0.0, successes=0)
    rows = [longer, wrong_version, child, parent]
    _link(rows)
    assert parent["structural_variant_id"] == _LAYOUT.strategy_id
    assert child["original_rate"] == 0.5
    _assert_unlinked(longer, wrong_version)

    parent["target_ids"] = _OTHER_IDS
    _link(rows)
    _assert_unlinked(*rows)


@pytest.mark.parametrize("duplicate_layout", [False, True])
def test_equivalent_candidates_on_either_side_are_ambiguous(duplicate_layout: bool) -> None:
    rows = [_row(), _row(layout=True), _row(layout=duplicate_layout, run_id="other")]
    _link(rows)
    _assert_unlinked(*rows)


@pytest.mark.parametrize(
    ("lottery", "strategy", "version", "count"),
    [
        ("DAILY_539", "acb_markov_midfreq_3bet", "v0.1", 3),
        ("POWER_LOTTO", "zonal_entropy_2bet", "v0.1-p638-wave1", 2),
    ],
)
def test_registered_version_suffix_is_specific_to_the_parent(
    lottery: str, strategy: str, version: str, count: int
) -> None:
    parent = _row(
        lottery_type=lottery, strategy_id=strategy, strategy_version=version, ticket_count=count
    )
    child = _row(
        layout=True,
        lottery_type=lottery,
        strategy_id=strategy + "_layout",
        strategy_version=version + "+layout_v1",
        ticket_count=count,
        rate=0.0,
        successes=0,
    )
    _link([parent, child])
    assert child["structural_parent_id"] == strategy
    assert parent["structural_variant_id"] == child["strategy_id"]
    child["strategy_version"] = "v1"
    _link([parent, child])
    _assert_unlinked(parent, child)


def test_aggregate_links_registered_rows_across_runs_only_for_identical_targets() -> None:
    targets: list[JsonObject] = []
    cells: list[JsonObject] = []
    for row in (_row(), _row(layout=True), _row(run_id="elsewhere", target_ids=_OTHER_IDS)):
        for draw in row["target_ids"]:
            target = {
                "run_id": row["run_id"],
                "target_draw_id": draw,
                "target_draw_date": "2021-01-01",
                "main": "[1,2,3,4,5,6]",
                "special": "[7]",
            }
            targets.append(target)
            cells.append(
                {
                    **target,
                    **{
                        k: row[k]
                        for k in (
                            "strategy_id",
                            "strategy_version",
                            "dataset_identity",
                            "execution_version",
                            "ticket_count",
                        )
                    },
                    "execution_status": "COMPLETE",
                    "ticket_evidence_valid": True,
                    "source_history_provenance_status": "VERIFIED",
                    "tickets": [
                        (i + 1, "[8,9,10,11,12,13]", "[]") for i in range(row["ticket_count"])
                    ],
                }
            )
    parent, child, other = aggregate_ranking(
        "BIG_LOTTO",
        "FULL",
        targets,
        cells,
        {},
        structural_layout_parents=_LIVE_LAYOUT_PARENTS,
    )
    assert parent["structural_variant_id"] == _LAYOUT.strategy_id
    assert child["original_rate"] == 0.0
    assert child["original_evaluated"] == 2
    _assert_unlinked(other)
