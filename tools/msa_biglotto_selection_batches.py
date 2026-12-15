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
    results: list[dict[str, Any]] = []
    eligible_by_id: dict[str, set[str]] = {}
    unknown_by_id: dict[str, set[str]] = {}
    batches: dict[str, list[dict[str, Any]]] = {"ordinary": [], "cohort": []}
    seen_ids: set[str] = set()
    inventory_ids = {binding.strategy.strategy_id for binding in bindings}
    min_history_by_id = {
        binding.strategy.strategy_id: binding.strategy.min_history for binding in bindings
    }
    for binding in sorted(
        bindings, key=lambda b: (b.strategy.strategy_id, b.strategy.strategy_version)
    ):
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input",
        required=True,
        type=Path,
        help="Outcome-free selection-only JSON index and identity evidence",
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
        print(
            json.dumps(
                plan(payload, bindings, accounts, upper),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    except (ValueError, OSError, TypeError) as exc:
        parser.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
