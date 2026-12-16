"""Plan outcome-free BIG_LOTTO selection replays; never open a database.

Input is a JSON object with draws [{draw_number, draw_date}], latest,
index_complete, execution_version, datasets {ordinary, cohort}, completed,
in_flight, failed, and evidence_complete. Evidence records use the six replay keys;
missing keys are treated as unknown. Optional cohort_ids must be the complete
pinned cohort, in chronological order. All dates use ISO format. The caller is
responsible for obtaining a selection-only index and for attesting its coverage.
"""

from __future__ import annotations

# pyright: reportPrivateUsage=false
import argparse
import hashlib
import itertools
import json
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any, cast

from lottolab.application.biglotto_radical_recorded_successor import (
    RECORDED_DESIGN_DATE,
    BigLottoRecordedRadicalSuccessor,
)
from lottolab.application.biglotto_structural_variants import STRUCTURAL_SUFFIX
from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.use_cases.replay_backfill import requires_weighted_subset_cohort
from lottolab.domain.draws import LotteryType
from lottolab.interfaces.cli.replay_backfill import execution_source_identity
from lottolab.strategies.adapters.biglotto_causal_weighted_subset_odds import (
    _WARMUP_COUNT,
    COHORT_COUNT,
    COHORT_DRAW_IDS_SHA256,
)

KEYS = (
    "lottery_type",
    "strategy_id",
    "strategy_version",
    "execution_version",
    "dataset_identity",
    "target_draw_id",
)

SCHEDULING_EXCLUSION_REASONS = {
    "legacy_biglotto__evolution_engine__3df019c31ce4": (
        "Owner decision ADR-0006 (2026-12-15): Evolution Engine is formally excluded from replay."
    ),
    "legacy_biglotto__evolution_engine__3df019c31ce4_layout": (
        "Owner decision ADR-0006 (2026-12-15): Evolution Engine structural layout is formally "
        "excluded from replay."
    ),
}


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def _period(value: Any) -> int:
    value = _text(value, "draw_number")
    if (
        not value.isascii()
        or not value.isdigit()
        or len(value) not in (8, 9)
        or value[0] == "0"
        or int(value[-6:]) == 0
    ):
        raise ValueError("invalid draw number")
    return int(value)


def _records(raw: Any) -> list[dict[str, str | None]]:
    if not isinstance(raw, list):
        raise ValueError("evidence records must be a list")
    raw = cast(list[Any], raw)
    records: list[dict[str, str | None]] = []
    seen: set[tuple[str | None, ...]] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("invalid evidence record")
        item = cast(dict[str, Any], item)
        if set(item) - set(KEYS):
            raise ValueError("invalid evidence record")
        record: dict[str, str | None] = {}
        for key in KEYS:
            value = item.get(key)
            record[key] = None if value is None else _text(value, key)
        if record["target_draw_id"] is not None:
            _period(record["target_draw_id"])
        if all(value is None for value in record.values()):
            raise ValueError("empty evidence record")
        identity = tuple(record[k] for k in KEYS)
        if identity in seen:
            raise ValueError("duplicate evidence identity")
        seen.add(identity)
        records.append(record)
    return records


def _matches(record: dict[str, str | None], key: tuple[str, ...]) -> bool:
    return all(record[k] is None or record[k] == value for k, value in zip(KEYS, key, strict=True))


def plan(
    payload: dict[str, Any], bindings: tuple[Any, ...], accounts: dict[str, Any], selection_end: int
) -> dict[str, Any]:
    """Produce deterministic plans using only supplied indexes and identity evidence."""
    allowed = {
        "draws",
        "latest",
        "index_complete",
        "execution_version",
        "datasets",
        "completed",
        "in_flight",
        "failed",
        "evidence_complete",
        "cohort_ids",
    }
    if set(payload) - allowed:
        raise ValueError("unexpected input field (outcome data is forbidden)")
    raw_draws = payload.get("draws")
    if not isinstance(raw_draws, list) or not raw_draws:
        raise ValueError("draws must be a nonempty list")
    raw_draws = cast(list[Any], raw_draws)
    draws: list[tuple[date, int, str]] = []
    for row in raw_draws:
        if not isinstance(row, dict):
            raise ValueError("draw rows require only draw_number and draw_date")
        row = cast(dict[str, Any], row)
        if set(row) != {"draw_number", "draw_date"}:
            raise ValueError("draw rows require only draw_number and draw_date")
        number = _period(row["draw_number"])
        if number > selection_end:
            raise ValueError("draw exceeds selection end")
        day_text = _text(row["draw_date"], "draw_date")
        day = date.fromisoformat(day_text)
        if day.isoformat() != day_text:
            raise ValueError("draw date must be canonical ISO")
        if number // 1000000 != day.year - 1911:
            raise ValueError("draw number year does not match date")
        draws.append((day, number, _text(row["draw_number"], "draw_number")))
    draws.sort()
    if len({d[1] for d in draws}) != len(draws) or len({d[0] for d in draws}) != len(draws):
        raise ValueError("duplicate draw number or date")
    if any(a[1] >= b[1] for a, b in itertools.pairwise(draws)):
        raise ValueError("draw numbers conflict with date ordering")
    latest = payload.get("latest")
    if type(latest) is not int or latest < 1 or latest > len(draws):
        raise ValueError("latest must be positive and no larger than the index")
    if (
        type(payload.get("index_complete")) is not bool
        or type(payload.get("evidence_complete")) is not bool
    ):
        raise ValueError("index_complete and evidence_complete must be booleans")
    if payload["evidence_complete"] and not {"completed", "in_flight", "failed"} <= set(payload):
        raise ValueError(
            "complete evidence requires explicit completed, in_flight and failed lists"
        )
    gaps = [
        b[2]
        for a, b in itertools.pairwise(draws)
        if a[1] // 1000000 == b[1] // 1000000 and b[1] != a[1] + 1
    ]
    index_ok = payload["index_complete"] and not gaps
    execution = payload.get("execution_version")
    if execution is not None:
        execution = _text(execution, "execution_version")
    datasets = payload.get("datasets", {})
    if not isinstance(datasets, dict):
        raise ValueError("invalid datasets")
    datasets = cast(dict[str, Any], datasets)
    if set(datasets) - {"ordinary", "cohort"}:
        raise ValueError("invalid datasets")
    for value in datasets.values():
        if value is not None:
            _text(value, "dataset_identity")
    completed = _records(payload.get("completed", []))
    inflight = _records(payload.get("in_flight", []))
    failed = _records(payload.get("failed", []))
    evidence_records = completed + inflight + failed
    for evidence in evidence_records:
        target = evidence["target_draw_id"]
        if target is not None and _period(target) > selection_end:
            raise ValueError("evidence target exceeds selection end")
    exact_completed = {
        tuple(r[k] for k in KEYS) for r in completed if all(r[k] is not None for k in KEYS)
    }
    exact_inflight = {
        tuple(r[k] for k in KEYS) for r in inflight if all(r[k] is not None for k in KEYS)
    }
    exact_failed = {
        tuple(r[k] for k in KEYS) for r in failed if all(r[k] is not None for k in KEYS)
    }
    if (
        exact_completed & exact_inflight
        or exact_completed & exact_failed
        or exact_inflight & exact_failed
    ):
        raise ValueError("identity appears in both evidence categories")
    logical_evidence: dict[tuple[str | None, ...], set[tuple[str | None, str | None]]] = {}
    partial_evidence: list[dict[str, str | None]] = []
    for record in evidence_records:
        if all(record[k] is not None for k in KEYS):
            logical = tuple(record[k] for k in (KEYS[0], KEYS[1], KEYS[2], KEYS[5]))
            logical_evidence.setdefault(logical, set()).add(
                (record["execution_version"], record["dataset_identity"])
            )
        else:
            partial_evidence.append(record)
    cohort_ids = payload.get("cohort_ids")
    cohort_valid = False
    cohort_positions: dict[str, int] = {}
    if cohort_ids is not None:
        if not isinstance(cohort_ids, list):
            raise ValueError("cohort_ids must be a list of draw IDs")
        cohort_items = cast(list[Any], cohort_ids)
        if any(not isinstance(x, str) for x in cohort_items):
            raise ValueError("cohort_ids must be a list of draw IDs")
        cohort_ids = cast(list[str], cohort_items)
        if len(cohort_ids) != COHORT_COUNT or len(set(cohort_ids)) != len(cohort_ids):
            raise ValueError("invalid cohort size or duplicates")
        if (
            hashlib.sha256("".join(f"{x}\n" for x in cohort_ids).encode()).hexdigest()
            != COHORT_DRAW_IDS_SHA256
        ):
            raise ValueError("cohort ID hash mismatch")
        by_id = {d[2]: i for i, d in enumerate(draws)}
        if any(x not in by_id for x in cohort_ids) or [by_id[x] for x in cohort_ids] != sorted(
            by_id[x] for x in cohort_ids
        ):
            raise ValueError("cohort not present in chronological index")
        cohort_valid = True
        cohort_positions = {x: i for i, x in enumerate(cohort_ids)}
    targets = draws[-latest:]
    ordered_bindings = tuple(
        sorted(bindings, key=lambda b: (b.strategy.strategy_id, b.strategy.strategy_version))
    )
    source_ids = [binding.strategy.strategy_id for binding in ordered_bindings]
    if len(set(source_ids)) != len(source_ids):
        raise ValueError("duplicate inventory identity")
    policy_exclusions = [
        {
            "strategy_id": binding.strategy.strategy_id,
            "strategy_version": binding.strategy.strategy_version,
            "reason": SCHEDULING_EXCLUSION_REASONS[binding.strategy.strategy_id],
        }
        for binding in ordered_bindings
        if binding.strategy.strategy_id in SCHEDULING_EXCLUSION_REASONS
    ]
    excluded_ids = {item["strategy_id"] for item in policy_exclusions}
    plannable_bindings = tuple(
        binding for binding in ordered_bindings if binding.strategy.strategy_id not in excluded_ids
    )
    results: list[dict[str, Any]] = []
    eligible_by_id: dict[str, set[str]] = {}
    unknown_by_id: dict[str, set[str]] = {}
    batches: dict[str, list[dict[str, Any]]] = {"ordinary": [], "cohort": []}
    seen_ids: set[str] = set()
    inventory_ids = {binding.strategy.strategy_id for binding in plannable_bindings}
    min_history_by_id = {
        binding.strategy.strategy_id: binding.strategy.min_history
        for binding in plannable_bindings
    }
    for binding in plannable_bindings:
        strategy = binding.strategy
        sid, version = strategy.strategy_id, strategy.strategy_version
        if sid in seen_ids:
            raise ValueError("duplicate inventory identity")
        seen_ids.add(sid)
        metadata = accounts.get(sid)
        if not isinstance(metadata, dict):
            raise ValueError("missing inventory metadata")
        metadata = cast(dict[str, Any], metadata)
        implementation = getattr(binding, "implementation", None)
        inherited_parent = getattr(implementation, "parent_strategy_id", sid)
        parent = _text(metadata.get("parent_strategy_id", inherited_parent), "parent_strategy_id")
        weighted = requires_weighted_subset_cohort(sid) or requires_weighted_subset_cohort(parent)
        radical = parent == BigLottoRecordedRadicalSuccessor.strategy_id
        parent_unknown = sid.endswith(STRUCTURAL_SUFFIX) and (
            parent == sid or parent not in inventory_ids
        )
        effective_history = max(
            strategy.min_history,
            min_history_by_id.get(parent, 0) if sid.endswith(STRUCTURAL_SUFFIX) else 0,
        )
        kind = "cohort" if weighted else "ordinary"
        dataset = datasets.get(kind)
        cells: list[dict[str, str]] = []
        eligible: set[str] = set()
        unknown: set[str] = set()
        for position, draw in enumerate(draws):
            if position < len(draws) - latest:
                continue
            day, _, draw_id = draw
            if parent_unknown:
                state = "evidence_insufficient"
                unknown.add(draw_id)
            elif radical and day <= RECORDED_DESIGN_DATE:
                state = "design_ineligible"
            elif weighted and not cohort_valid:
                state = "evidence_insufficient"
                unknown.add(draw_id)
            elif weighted and (
                draw_id not in cohort_positions or cohort_positions[draw_id] < _WARMUP_COUNT
            ):
                state = "cohort_ineligible"
            elif not index_ok:
                state = "evidence_insufficient"
                unknown.add(draw_id)
            elif (cohort_positions[draw_id] if weighted else position) < effective_history:
                state = "insufficient_history"
            else:
                eligible.add(draw_id)
                if not execution or not dataset:
                    state = "evidence_insufficient"
                else:
                    key = (LotteryType.BIG_LOTTO.value, sid, version, execution, dataset, draw_id)
                    logical = (key[0], key[1], key[2], key[5])
                    conflicts = logical_evidence.get(logical, set()) - {(execution, dataset)}
                    if conflicts:
                        state = "identity_conflict"
                    elif key in exact_completed:
                        state = "completed"
                    elif key in exact_inflight:
                        state = "in_flight"
                    elif key in exact_failed:
                        state = "failed"
                    elif (
                        any(_matches(r, key) for r in partial_evidence)
                        or not payload["evidence_complete"]
                    ):
                        state = "evidence_insufficient"
                    else:
                        state = "pending"
            cells.append(
                {
                    "draw_number": draw_id,
                    "draw_date": day.isoformat(),
                    "state": state,
                    "identity_status": (
                        "UNKNOWN"
                        if state == "evidence_insufficient"
                        or not execution
                        or not dataset
                        or not payload["evidence_complete"]
                        else "KNOWN"
                    ),
                }
            )
        eligible_by_id[sid] = eligible
        unknown_by_id[sid] = unknown
        states = Counter(c["state"] for c in cells)
        if weighted:
            category = "fixed_cohort"
        elif states.get("pending"):
            category = "ordinary_executable"
        elif len(states) == 1:
            sole_state = next(iter(states))
            category = (
                "evidence_insufficient"
                if sole_state in {"failed", "identity_conflict"}
                else sole_state
            )
        else:
            category = "evidence_insufficient"
        results.append(
            {
                "strategy_id": sid,
                "strategy_version": version,
                "min_history": strategy.min_history,
                "effective_min_history": effective_history,
                "parent_strategy_id": parent,
                "binding_metadata": metadata,
                "category": category,
                "states": dict(sorted(states.items())),
                "cells": cells,
            }
        )
        # A date range is emitted only when every selected index row in the range is pending.
        run: list[dict[str, str]] = []
        for cell in [*cells, {"state": "end", "draw_date": "", "draw_number": ""}]:
            if cell["state"] == "pending":
                run.append(cell)
            elif run:
                batches[kind].append(
                    {
                        "strategy_id": sid,
                        "strategy_version": version,
                        "dataset_identity": dataset,
                        "execution_version": execution,
                        "target_draw_ids": [c["draw_number"] for c in run],
                        "parameters": [
                            "--lottery-type",
                            "BIG_LOTTO",
                            "--strategy-id",
                            sid,
                            "--start-date",
                            run[0]["draw_date"],
                            "--end-date",
                            run[-1]["draw_date"],
                            "--read-mode",
                            "experiment",
                        ]
                        + (
                            ["--weighted-subset-cohort-csv", "<PINNED_COHORT_CSV>"]
                            if weighted
                            else []
                        ),
                    }
                )
                run = []
    pairs: list[dict[str, Any]] = []
    for result in results:
        sid = result["strategy_id"]
        parent = result["parent_strategy_id"]
        if sid.endswith(STRUCTURAL_SUFFIX) and parent != sid and parent in eligible_by_id:
            a, b = eligible_by_id[parent], eligible_by_id[sid]
            ua, ub = unknown_by_id[parent], unknown_by_id[sid]
            order = [d[2] for d in targets]
            pairs.append(
                {
                    "parent_strategy_id": parent,
                    "layout_strategy_id": sid,
                    "common": [x for x in order if x in a & b],
                    "parent_only": [x for x in order if x in a - b],
                    "layout_only": [x for x in order if x in b - a],
                    "parent_unavailable": [x for x in order if x not in a | ua],
                    "layout_unavailable": [x for x in order if x not in b | ub],
                    "parent_unknown": [x for x in order if x in ua],
                    "layout_unknown": [x for x in order if x in ub],
                    "comparable_limit": None if ua or ub else len(a & b),
                    "possible_comparable_limit": len((a | ua) & (b | ub)),
                }
            )
        elif sid.endswith(STRUCTURAL_SUFFIX):
            pairs.append(
                {
                    "parent_strategy_id": None,
                    "layout_strategy_id": sid,
                    "status": "UNKNOWN",
                    "reason": "parent binding is unavailable",
                }
            )
    counts = Counter(r["category"] for r in results)
    cell_counts = Counter(c["state"] for r in results for c in r["cells"])
    return {
        "selection_end": selection_end,
        "index_gaps": gaps,
        "inventory_count": len(results),
        "source_inventory_count": len(ordered_bindings),
        "policy_excluded_count": len(policy_exclusions),
        "plannable_inventory_count": len(results),
        "policy_exclusions": policy_exclusions,
        "layout_count": sum(r["strategy_id"].endswith(STRUCTURAL_SUFFIX) for r in results),
        "category_counts": dict(sorted(counts.items())),
        "cell_counts": dict(sorted(cell_counts.items())),
        "scheduled_cells": cell_counts["pending"],
        "results": results,
        "pairs": pairs,
        "batches": batches,
        "limitations": [
            "Index completeness and six-key evidence, including failed cells, "
            "are caller attestations, not verified against a database.",
            "Dataset and execution identity must match the eventual replay snapshot; "
            "cohort CSV must match the pinned input hash.",
            "Date ranges require the replay source to have exactly the attested selection index; "
            "no source or output database is supplied.",
        ],
    }


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def scope_summary(plan_result: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Summarize existing plan rows without applying a second eligibility rule."""
    results = cast(list[dict[str, Any]], plan_result["results"])
    identities = [(row["strategy_id"], row["strategy_version"]) for row in results]
    if len(set(identities)) != len(identities):
        raise ValueError("plan contains duplicate strategy/version identity")
    policy_exclusions = cast(list[dict[str, str]], plan_result["policy_exclusions"])
    excluded_ids = [item["strategy_id"] for item in policy_exclusions]
    source_inventory_count = plan_result["source_inventory_count"]
    policy_excluded_count = plan_result["policy_excluded_count"]
    plannable_inventory_count = plan_result["plannable_inventory_count"]
    if (
        len(set(excluded_ids)) != len(excluded_ids)
        or policy_excluded_count != len(policy_exclusions)
        or plannable_inventory_count != plan_result["inventory_count"]
        or source_inventory_count != policy_excluded_count + plannable_inventory_count
    ):
        raise ValueError(
            "source inventory, policy exclusions and plannable inventory do not reconcile"
        )
    excluded_id_set = set(excluded_ids)
    if any(row["strategy_id"] in excluded_id_set for row in results):
        raise ValueError("policy-excluded strategy appears in plan rows")
    if any(
        batch["strategy_id"] in excluded_id_set
        for kind in ("ordinary", "cohort")
        for batch in cast(list[dict[str, Any]], plan_result["batches"][kind])
    ):
        raise ValueError("policy-excluded strategy appears in scheduled batches")
    if any(
        item.get(key) in excluded_id_set
        for item in cast(list[dict[str, Any]], plan_result["pairs"])
        for key in ("parent_strategy_id", "layout_strategy_id")
    ):
        raise ValueError("policy-excluded strategy appears in layout pairs")

    strategy_classes: Counter[str] = Counter()
    class_layouts: dict[str, Counter[str]] = {}
    cell_states: Counter[str] = Counter()
    pending_cells: set[tuple[str, str, str]] = set()
    total_cells = 0
    target_counts: Counter[int] = Counter()
    for row in results:
        category = row["category"]
        is_layout = row["strategy_id"].endswith(STRUCTURAL_SUFFIX)
        strategy_classes[category] += 1
        class_layouts.setdefault(category, Counter())["layout" if is_layout else "non_layout"] += 1
        cells = cast(list[dict[str, Any]], row["cells"])
        target_counts[len(cells)] += 1
        total_cells += len(cells)
        for cell in cells:
            state = cell["state"]
            cell_states[state] += 1
            if state == "pending":
                pending_cells.add(
                    (row["strategy_id"], row["strategy_version"], cell["draw_number"])
                )

    if sum(strategy_classes.values()) != plan_result["inventory_count"]:
        raise ValueError("strategy class counts do not reconcile with inventory")
    if dict(sorted(strategy_classes.items())) != plan_result["category_counts"]:
        raise ValueError("strategy class counts disagree with plan categories")
    if (
        sum(cell_states.values()) != total_cells
        or dict(sorted(cell_states.items())) != plan_result["cell_counts"]
    ):
        raise ValueError("cell state counts disagree with plan rows")

    scheduled_cells: set[tuple[str, str, str]] = set()
    batch_counts: dict[str, int] = {}
    for kind in ("ordinary", "cohort"):
        batches = cast(list[dict[str, Any]], plan_result["batches"][kind])
        kind_count = 0
        for batch in batches:
            for draw_id in batch["target_draw_ids"]:
                key = (batch["strategy_id"], batch["strategy_version"], draw_id)
                if key in scheduled_cells:
                    raise ValueError("scheduled cell appears in more than one batch")
                scheduled_cells.add(key)
                kind_count += 1
        batch_counts[kind] = kind_count
    if scheduled_cells != pending_cells or len(scheduled_cells) != plan_result["scheduled_cells"]:
        raise ValueError("pending cells and batch targets do not reconcile")

    evidence_lists = {
        name: cast(list[dict[str, Any]], payload.get(name, []))
        for name in ("completed", "in_flight", "failed")
    }
    evidence_counts = {name: len(rows) for name, rows in evidence_lists.items()}
    partial_evidence_count = sum(
        not all(row.get(key) is not None for key in KEYS)
        for rows in evidence_lists.values()
        for row in rows
    )

    datasets = cast(dict[str, Any], payload.get("datasets", {}))
    missing_inputs: list[str] = []
    if not payload["index_complete"] or plan_result["index_gaps"]:
        missing_inputs.append("complete_selection_index")
    if not payload.get("execution_version"):
        missing_inputs.append("execution_identity")
    required_dataset_kinds = {
        "cohort" if row["category"] == "fixed_cohort" else "ordinary" for row in results
    }
    for kind in sorted(required_dataset_kinds):
        if not datasets.get(kind):
            missing_inputs.append(f"{kind}_dataset_identity")
    if not payload["evidence_complete"]:
        missing_inputs.append("complete_run_state_and_six_key_evidence")
    has_fixed_cohort = any(row["category"] == "fixed_cohort" for row in results)
    cohort_ids_supplied = payload.get("cohort_ids") is not None
    if has_fixed_cohort and not cohort_ids_supplied:
        missing_inputs.append("pinned_fixed_cohort_draw_ids")

    pending_count = len(pending_cells)
    evidence_insufficient_count = cell_states["evidence_insufficient"]
    if pending_count:
        scope_status = "SCHEDULABLE_MISSING_CELLS_PRESENT"
    elif evidence_insufficient_count or missing_inputs:
        scope_status = "BLOCKED_OR_UNKNOWN_EVIDENCE"
    elif not results:
        scope_status = "EMPTY_SCOPE_REQUIRES_EXPLICIT_REVIEW"
    else:
        scope_status = "NO_PENDING_CELLS_IN_PLAN_SOURCE_COVERAGE_UNKNOWN"

    known_states = {
        "design_ineligible",
        "cohort_ineligible",
        "insufficient_history",
        "evidence_insufficient",
        "completed",
        "in_flight",
        "failed",
        "identity_conflict",
        "pending",
    }
    cell_groups = {
        "design_ineligible": cell_states["design_ineligible"],
        "warmup_or_period_limited": cell_states["cohort_ineligible"]
        + cell_states["insufficient_history"],
        "missing_identity_or_evidence": evidence_insufficient_count,
        "completed": cell_states["completed"],
        "in_flight": cell_states["in_flight"],
        "failed_or_conflict": cell_states["failed"] + cell_states["identity_conflict"],
        "schedulable_missing": cell_states["pending"],
        "unclassified": sum(
            count for state, count in cell_states.items() if state not in known_states
        ),
    }

    strategy_class_summary = {
        category: {
            "strategy_versions": count,
            "layouts": class_layouts.get(category, Counter())["layout"],
            "non_layouts": class_layouts.get(category, Counter())["non_layout"],
        }
        for category, count in sorted(strategy_classes.items())
    }
    return {
        "summary_version": 1,
        "selection_end": plan_result["selection_end"],
        "scope_status": scope_status,
        "strategy_inventory": {
            "unique_strategy_versions": len(identities),
            "source_strategy_bindings": source_inventory_count,
            "policy_excluded_strategy_versions": policy_excluded_count,
            "plannable_strategy_versions": plannable_inventory_count,
            "policy_counts_reconcile": source_inventory_count
            == policy_excluded_count + plannable_inventory_count,
            "layout_strategy_versions": sum(
                row["strategy_id"].endswith(STRUCTURAL_SUFFIX) for row in results
            ),
            "mutually_exclusive_classes_from_plan": strategy_class_summary,
            "classes_reconcile": sum(strategy_classes.values()) == len(identities),
            "layout_is_cross_dimension": True,
            "fixed_cohort_not_added_to_ordinary_count": True,
        },
        "policy_exclusions": {
            "count": policy_excluded_count,
            "items": policy_exclusions,
            "excluded_ids_absent_from_plan_batches_and_pairs": True,
        },
        "plan_cells": {
            "total": total_cells,
            "target_draws_per_strategy_version": {
                str(count): strategies for count, strategies in sorted(target_counts.items())
            },
            "mutually_exclusive_state_counts": dict(sorted(cell_states.items())),
            "mutually_exclusive_scope_groups": cell_groups,
            "state_counts_reconcile": sum(cell_states.values()) == total_cells,
            "scope_groups_reconcile": sum(cell_groups.values()) == total_cells,
        },
        "schedule": {
            "ordinary_cells": batch_counts["ordinary"],
            "fixed_cohort_cells": batch_counts["cohort"],
            "total_missing_cells": len(scheduled_cells),
            "matches_plan_pending_cells": len(scheduled_cells) == pending_count,
            "empty_batches_do_not_prove_no_missing_work": pending_count == 0,
        },
        "input_evidence": {
            "index_complete": payload["index_complete"],
            "index_gap_count": len(plan_result["index_gaps"]),
            "execution_identity_present": bool(payload.get("execution_version")),
            "dataset_identity_present": {
                "ordinary": bool(datasets.get("ordinary")),
                "cohort": bool(datasets.get("cohort")),
            },
            "run_state_evidence_complete": payload["evidence_complete"],
            "pinned_cohort_ids_supplied": cohort_ids_supplied,
            "source_discovery_and_formal_inflight_coverage": (
                "CALLER_ATTESTED_NOT_INDEPENDENTLY_VERIFIED"
                if payload["evidence_complete"]
                else "UNKNOWN"
            ),
            "required_dataset_kinds": sorted(required_dataset_kinds),
            "missing_inputs": missing_inputs,
            "observed_evidence_rows_not_equivalent_to_current_plan_cells": evidence_counts,
            "partial_evidence_rows": partial_evidence_count,
        },
        "candidate_upper_bounds": {
            "ordinary_selection_window": {
                "target_draws_per_strategy_version_at_most": payload["latest"],
                "condition": (
                    "This is only the selected window; per-strategy design/history, exact "
                    "source, dataset, execution, complete six-key and in-flight coverage "
                    "still apply."
                ),
            },
            "weighted_fixed_cohort": {
                "cohort_draws": COHORT_COUNT,
                "warmup_draws": _WARMUP_COUNT,
                "evaluation_draws_at_most": max(COHORT_COUNT - _WARMUP_COUNT, 0),
                "separate_from_ordinary_selection_window": True,
                "condition": (
                    "Requires the complete pinned cohort identity/hash and its warmup; never add "
                    "these cells to the ordinary window or relax the cutoff."
                ),
                "pinned_cohort_ids_supplied_and_plan_validated": cohort_ids_supplied,
            },
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        required=True,
        type=Path,
        help="Outcome-free selection-only JSON index and identity evidence",
    )
    parser.add_argument(
        "--scope-summary",
        action="store_true",
        help="Emit a compact, reconciled planning summary instead of the full plan",
    )
    args = parser.parse_args()
    try:
        payload = json.loads(
            args.input.read_text(encoding="utf-8"), object_pairs_hook=_unique_object
        )
        if not isinstance(payload, dict):
            raise ValueError("input must be a JSON object")
        payload = cast(dict[str, Any], payload)
        execution = payload.get("execution_version")
        if execution is not None and execution != execution_source_identity():
            raise ValueError("execution_version does not match the current replay implementation")
        upper = draw_upper_bound(LotteryType.BIG_LOTTO.value, DrawReadMode.EXPERIMENT)
        if upper is None:
            raise ValueError("selection end is not configured")
        bindings, accounts = native_strategy_inventory(LotteryType.BIG_LOTTO)
        planned = plan(payload, bindings, accounts, upper)
        output = scope_summary(planned, payload) if args.scope_summary else planned
        print(json.dumps(output, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 0
    except (ValueError, OSError, TypeError) as exc:
        parser.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
