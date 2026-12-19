#!/usr/bin/env python3
"""Select preregistered holdout candidates from ranking snapshots, offline."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any, cast

from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior

REPO_ROOT = Path(__file__).resolve().parents[1]
_BOUNDARIES_FILENAME = "holdout_" + "boundaries.json"
DEFAULT_BOUNDARIES = REPO_ROOT / "config" / _BOUNDARIES_FILENAME
LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")


def _json_file(path: Path, label: str) -> Any:
    try:
        return json.loads(path.read_bytes())
    except OSError as exc:
        raise ValueError(f"cannot read {label} {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in {label} {path}: {exc}") from exc


def _target_numbers(raw: object) -> list[int]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("target_ids must be a nonempty list")
    numbers: list[int] = []
    for value in cast(list[object], raw):
        if isinstance(value, bool):
            raise ValueError("target_ids contains a boolean")
        if isinstance(value, int):
            number = value
        elif isinstance(value, str) and value.isdecimal():
            number = int(value)
        else:
            raise ValueError("target_ids contains a non-integer draw id")
        numbers.append(number)
    if len(set(numbers)) != len(numbers):
        raise ValueError("target_ids contains duplicate draw ids")
    if numbers != sorted(numbers):
        raise ValueError("target_ids are not in ascending draw order")
    return numbers


def _selection_scope(rows: list[dict[str, Any]], selection_end: int) -> tuple[str, ...]:
    legal_scopes: list[tuple[str, ...]] = []
    for index, row in enumerate(rows):
        raw_targets = row.get("target_ids")
        if raw_targets is None:
            continue
        if not isinstance(raw_targets, list):
            continue
        try:
            numbers = _target_numbers(cast(object, raw_targets))
        except ValueError as exc:
            raise ValueError(f"ranking row {index} has invalid target_ids: {exc}") from exc
        # Filter each row before measuring its scope. A row crossing the boundary
        # may contribute its legal selection-period prefix, never its later ids.
        legal = tuple(str(number) for number in numbers if number <= selection_end)
        if legal:
            legal_scopes.append(legal)
    if not legal_scopes:
        raise ValueError("snapshot has no legal target ids at or before selection_end")
    maximum = max(len(scope) for scope in legal_scopes)
    maximum_scopes = {scope for scope in legal_scopes if len(scope) == maximum}
    if len(maximum_scopes) != 1:
        raise ValueError(
            "maximum legal selection target sets disagree; refusing ambiguous full scope"
        )
    # JSON round-trip the data that will be compared and emitted.
    full_scope = cast(list[str], json.loads(json.dumps(list(next(iter(maximum_scopes))))))
    return tuple(full_scope)


def _static_layout_bindings(lottery: str) -> dict[tuple[str, str | None], Any]:
    lottery_type = LotteryType[lottery]
    bindings, _accounts = native_strategy_inventory(lottery_type)
    return {
        (binding.strategy.strategy_id, binding.strategy.strategy_version): binding
        for binding in bindings
        if binding.strategy.strategy_id.endswith("_layout")
    }


def _int_field(row: dict[str, Any], field: str) -> int | None:
    value = row.get(field)
    if type(value) is int:
        return value
    return None


def _number_field(row: dict[str, Any], field: str) -> float | None:
    value = row.get(field)
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _candidate_result(
    row: dict[str, Any],
    *,
    selection_end: int,
    full_scope: tuple[str, ...],
    k: int,
    duplicate_count: int,
    bindings: dict[tuple[str, str | None], Any],
) -> dict[str, Any]:
    strategy_id = row.get("strategy_id")
    if not isinstance(strategy_id, str):
        strategy_id = "<missing strategy_id>"
    reasons: list[str] = []
    targets: list[int] = []
    raw_targets = row.get("target_ids")
    if raw_targets is None:
        reasons.append("missing target_ids; full selection coverage cannot be verified")
    else:
        try:
            targets = _target_numbers(raw_targets)
        except ValueError as exc:
            reasons.append(f"invalid target_ids: {exc}")
        if targets:
            if any(target > selection_end for target in targets):
                reasons.append("target_ids include a draw after selection_end")
            # Normalize through JSON before this equality check. The full target
            # list is also emitted and hashed as JSON data in the result.
            normalized = tuple(json.loads(json.dumps([str(number) for number in targets])))
            if normalized != full_scope:
                reasons.append(
                    f"target_ids do not cover full selection scope "
                    f"({len(normalized)} vs {len(full_scope)} periods)"
                )

    if duplicate_count > 1:
        reasons.append(f"ambiguous duplicate ranking rows for strategy_id ({duplicate_count})")
    if row.get("registered") is not True:
        reasons.append("registered is not true")
    if "evolution_engine" in strategy_id.casefold():
        reasons.append("evolution_engine is excluded by preregistered rule")
    if not strategy_id.endswith("_layout"):
        reasons.append("strategy is not a structural layout variant")

    version = row.get("strategy_version")
    binding = bindings.get((strategy_id, version if isinstance(version, str) else None))
    if binding is None:
        reasons.append("no matching static structural binding and version in repo inventory")
    elif binding.strategy.behavior is not ReplayBehavior.DETERMINISTIC:
        reasons.append("static structural binding is not deterministic")

    if row.get("ranking_exclusion_reason") is not None:
        reasons.append(f"official ranking exclusion: {row['ranking_exclusion_reason']}")

    ticket_count = _int_field(row, "ticket_count")
    if ticket_count != k:
        reasons.append(f"ticket_count is not fixed K={k}")
    if binding is not None and ticket_count != binding.strategy.native_ticket_count:
        reasons.append("ranking ticket_count does not match static strategy binding")

    successes = _int_field(row, "successes")
    evaluated = _int_field(row, "evaluated")
    missing = _int_field(row, "missing")
    if successes is None or evaluated is None or evaluated <= 0 or successes < 0:
        reasons.append("successes/evaluated are missing or invalid")
    elif successes > evaluated:
        reasons.append("successes exceed evaluated periods")
    if missing is None:
        reasons.append("missing count is absent; completeness cannot be verified")
    elif missing != 0:
        reasons.append(f"missing period count is {missing}")

    warmup = _int_field(row, "warmup_excluded_count")
    for field in ("unknown", "failed_count", "not_eligible_count"):
        count = _int_field(row, field)
        if count is None:
            reasons.append(f"{field} count is absent; completeness cannot be verified")
        elif count != 0:
            reasons.append(f"{field} count is {count}")
    if warmup is not None and warmup < 0:
        reasons.append("warmup_excluded_count is negative")
    if evaluated is not None and evaluated > 0:
        if warmup is None:
            if evaluated != len(full_scope):
                reasons.append(
                    "warmup is not separately reported; strict evaluated-period count "
                    "does not equal full selection scope"
                )
        elif warmup + evaluated != len(full_scope):
            reasons.append(
                "evaluated plus explicitly reported warmup periods do not cover full scope"
            )
    structural_gain = _number_field(row, "structural_gain")
    if structural_gain is None:
        reasons.append("structural_gain is missing or not finite")
    selection_rate = (
        successes / evaluated
        if successes is not None and evaluated is not None and evaluated > 0
        else None
    )
    return {
        "strategy_id": strategy_id,
        "strategy_name": row.get("strategy_name"),
        "strategy_version": version,
        "run_id": row.get("run_id"),
        "dataset_identity": row.get("dataset_identity"),
        "ticket_count": ticket_count,
        "registered": row.get("registered"),
        "replay_period_count": len(targets),
        "replay_period_max": max(targets) if targets else None,
        "successes": successes,
        "evaluated": evaluated,
        "warmup_excluded_count": warmup,
        "missing": missing,
        "structural_gain": structural_gain,
        "selection_rate": selection_rate,
        "eligible": not reasons,
        "exclusion_reasons": reasons,
    }


def select_candidates(
    snapshot_path: Path,
    *,
    lottery: str,
    boundaries_path: Path = DEFAULT_BOUNDARIES,
    k: int = 10,
    expected_selection_count: int | None = None,
) -> dict[str, Any]:
    """Build a deterministic selection report without opening draw databases."""

    if lottery not in LOTTERIES:
        raise ValueError(f"unsupported lottery: {lottery}")
    if k <= 0:
        raise ValueError("k must be a positive integer")
    snapshot_bytes = snapshot_path.read_bytes()
    try:
        snapshot_value = json.loads(snapshot_bytes)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid snapshot JSON {snapshot_path}: {exc}") from exc
    if not isinstance(snapshot_value, dict):
        raise ValueError("snapshot must be a JSON object")
    snapshot = cast(dict[str, Any], snapshot_value)
    rankings_value = snapshot.get("rankings")
    if not isinstance(rankings_value, dict):
        raise ValueError("snapshot rankings object is missing")
    rankings = cast(dict[str, Any], rankings_value)
    raw_rows = rankings.get(f"{lottery}/FULL")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError(f"{lottery}/FULL rows are missing or empty")
    if not all(isinstance(row, dict) for row in cast(list[object], raw_rows)):
        raise ValueError("snapshot contains a non-object ranking row")
    rows = cast(list[dict[str, Any]], raw_rows)

    boundary_data = _json_file(boundaries_path, "boundary configuration")
    if not isinstance(boundary_data, dict):
        raise ValueError("boundary configuration must be a JSON object")
    boundary_data = cast(dict[str, Any], boundary_data)
    lottery_boundaries = boundary_data.get(lottery)
    if not isinstance(lottery_boundaries, dict):
        raise ValueError(f"boundary configuration has no {lottery} object")
    lottery_boundaries = cast(dict[str, Any], lottery_boundaries)
    selection_end_raw = lottery_boundaries.get("selection_end")
    if isinstance(selection_end_raw, bool) or not isinstance(selection_end_raw, (str, int)):
        raise ValueError("selection_end is invalid")
    try:
        selection_end = int(selection_end_raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("selection_end is invalid") from exc
    full_scope = _selection_scope(rows, selection_end)
    if expected_selection_count is not None and len(full_scope) != expected_selection_count:
        raise ValueError(
            f"expected selection count {expected_selection_count}, "
            f"but snapshot scope has {len(full_scope)}"
        )

    # Only static source inventory is consulted to prove structural determinism.
    # No SQLite connection or historical outcome reader is imported or opened.
    bindings = _static_layout_bindings(lottery)
    strategy_counts: dict[str, int] = {}
    for row in rows:
        strategy_id = row.get("strategy_id")
        if isinstance(strategy_id, str):
            strategy_counts[strategy_id] = strategy_counts.get(strategy_id, 0) + 1
    candidate_source_rows = [
        row
        for row in rows
        if isinstance(row.get("strategy_id"), str)
        and (
            row["strategy_id"].endswith("_layout")
            or "evolution_engine" in row["strategy_id"].casefold()
        )
    ]
    candidates = [
        _candidate_result(
            row,
            selection_end=selection_end,
            full_scope=full_scope,
            k=k,
            duplicate_count=strategy_counts.get(str(row.get("strategy_id")), 0),
            bindings=bindings,
        )
        for row in candidate_source_rows
    ]
    eligible = [candidate for candidate in candidates if candidate["eligible"]]
    eligible.sort(
        key=lambda candidate: (
            -float(candidate["structural_gain"]),
            -float(candidate["selection_rate"]),
            str(candidate["strategy_id"]),
        )
    )
    for rank, candidate in enumerate(eligible, start=1):
        candidate["eligible_rank"] = rank
    target_list = cast(list[str], json.loads(json.dumps(list(full_scope))))
    target_hash = hashlib.sha256(
        json.dumps(target_list, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return json.loads(
        json.dumps(
            {
                "schema": "msa-holdout-candidate-selection-v1",
                "lottery": lottery,
                "window": "FULL",
                "selection_end": str(selection_end),
                "snapshot_path": str(snapshot_path),
                "snapshot_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
                "rules": {
                    "k": k,
                    "required_shape": "registered deterministic structural layout",
                    "required_replay": "full target scope and every target <= selection_end",
                    "full_selection_target_count": len(target_list),
                    "full_selection_targets_sha256": target_hash,
                    "full_selection_targets": target_list,
                    "excluded_engine": "evolution_engine",
                    "sort": [
                        "structural_gain descending",
                        "selection_rate descending",
                        "strategy_id ascending",
                    ],
                },
                "ranking_row_count": len(rows),
                "candidate_count": len(candidates),
                "eligible_count": len(eligible),
                "candidate_sort_status": (
                    "applied to eligible candidates only"
                    if eligible
                    else "not applied because no candidate met all eligibility criteria"
                ),
                "selected_candidate": eligible[0] if eligible else None,
                "eligible_candidates_in_rank_order": eligible,
                "all_candidates": sorted(candidates, key=lambda row: str(row["strategy_id"])),
            },
            ensure_ascii=False,
            allow_nan=False,
        )
    )


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lottery", choices=LOTTERIES, required=True)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--boundaries", type=Path, default=DEFAULT_BOUNDARIES)
    parser.add_argument("--k", type=_positive_int, default=10)
    parser.add_argument("--expected-selection-count", type=_positive_int)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        result = select_candidates(
            args.snapshot,
            lottery=args.lottery,
            boundaries_path=args.boundaries,
            k=args.k,
            expected_selection_count=args.expected_selection_count,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    rendered = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
