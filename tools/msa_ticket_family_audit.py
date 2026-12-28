#!/usr/bin/env python3
"""Independently audit replay ticket families, comparison ranks, and Holm values."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import cast

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    draw_upper_bound,
    selection_upper_bound,
)
from lottolab.application.holdout.read_guard import guard_draw_read

LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
WINDOWS = ("FULL", "RECENT_50")
EXPECTED_ENDS = {
    "BIG_LOTTO": 115000011,
    "DAILY_539": 115000102,
    "POWER_LOTTO": 114000065,
}
ABS_TOL = 1e-12
REL_TOL = 1e-9


@dataclass(frozen=True, slots=True)
class Identity:
    run_id: str
    strategy_id: str
    strategy_version: str
    execution_version: str
    dataset_identity: str

    def json(self) -> dict[str, str]:
        return {
            "run_id": self.run_id,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "execution_version": self.execution_version,
            "dataset_identity": self.dataset_identity,
        }


@dataclass(frozen=True, slots=True)
class SummaryRow:
    identity: Identity
    source_row_number: int
    lottery: str
    window: str
    ranked: bool
    ticket_count: int
    target_ids: tuple[int, ...]
    all_target_ids: tuple[int, ...]
    warmup_excluded_count: int
    successes: int
    evaluated: int
    structural_gain: float | None
    raw_p: float | None
    product_rank: int | None
    product_group_size: int | None
    product_holm: float | None
    product_group_id: str | None


@dataclass(frozen=True, slots=True)
class Ticket:
    main: tuple[int, ...]
    special: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class TicketEvidence:
    identity: Identity
    lottery: str
    target_id: int
    draw_date: str
    draw_main: tuple[int, ...]
    draw_special: tuple[int, ...]
    tickets: tuple[Ticket, ...]


@dataclass(frozen=True, slots=True)
class RowDifference:
    lottery: str
    window: str
    identity: Identity
    source_row_number: int
    family_number: int
    ticket_group_number: int
    expected_rank: int | None
    product_rank: int | None
    expected_group_size: int
    product_group_size: int | None
    family_holm: float | None
    product_holm: float | None
    row_holm: float | None
    rank_error: int | None
    group_size_error: int | None
    product_holm_abs_diff: float | None
    family_vs_row_abs_diff: float | None


def _roundtrip(value: object) -> object:
    return json.loads(json.dumps(value, sort_keys=True, allow_nan=False))


def _json_digest(value: object) -> str:
    normalized = _roundtrip(value)
    encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _probability(value: object, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number or null")
    result = float(value)
    if not math.isfinite(result) or not 0 <= result <= 1:
        raise ValueError(f"{field} must be finite and between zero and one")
    return result


def holm_adjust(values: list[float | None] | tuple[float | None, ...]) -> tuple[float | None, ...]:
    """Holm step-down adjustment; missing p-values occupy a 1.0 slot."""
    count = len(values)
    ordered = sorted(
        range(count), key=lambda index: (1.0 if values[index] is None else values[index], index)
    )
    adjusted = [0.0] * count
    running = 0.0
    for rank, index in enumerate(ordered):
        value = values[index]
        raw: float = 1.0 if value is None else value
        running = max(running, min(1.0, (count - rank) * raw))
        adjusted[index] = running
    return tuple(None if values[index] is None else adjusted[index] for index in range(count))


def _integer(value: object, field: str, *, minimum: int = 0) -> int:
    if type(value) is int:
        result = value
    elif isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
        result = int(value.strip())
    else:
        raise ValueError(f"{field} must be a non-negative integer")
    if result < minimum:
        raise ValueError(f"{field} must be at least {minimum}")
    return result


def _number_tuple(value: object, field: str) -> tuple[int, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field} is not valid JSON") from exc
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a number array")
    numbers: list[int] = []
    for item in cast(list[object], value):
        if type(item) is not int:
            raise ValueError(f"{field} contains a non-integer")
        numbers.append(item)
    return tuple(numbers)


def _bounded_ids(value: object, *, lottery: str, end: int) -> tuple[int, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("target_ids must be a non-empty array")
    ids = tuple(_integer(item, "target_ids", minimum=1) for item in cast(list[object], value))
    if len(ids) != len(set(ids)):
        raise ValueError("target_ids contains a duplicate")
    if any(draw_id > end for draw_id in ids):
        raise ValueError(f"target_ids crosses {lottery} selection upper bound {end}")
    return tuple(sorted(ids))


def _identity(raw: dict[str, object]) -> Identity:
    values: list[str] = []
    for key in (
        "run_id",
        "strategy_id",
        "strategy_version",
        "execution_version",
        "dataset_identity",
    ):
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"missing complete identity field {key}")
        values.append(value)
    return Identity(*values)


def read_experiment(path: Path, *, lottery: str, window: str, end: int) -> list[SummaryRow]:
    """Read only bounded experiment rows; reject a file with any future target id."""
    parsed: object = json.loads(path.read_text(encoding="utf-8"))
    envelope: dict[str, object] = (
        cast(dict[str, object], parsed) if isinstance(parsed, dict) else {}
    )
    envelope_lottery = envelope.get("lottery_type", envelope.get("lottery"))
    envelope_window = envelope.get("window")
    if envelope_lottery not in (None, lottery) or envelope_window not in (None, window):
        raise ValueError(f"{path}: response envelope lottery/window mismatch")
    if isinstance(parsed, list):
        raw_rows = cast(list[object], parsed)
    elif envelope:
        items = envelope.get("items")
        rows_value = envelope.get("rows")
        if isinstance(items, list):
            raw_rows = cast(list[object], items)
        elif isinstance(rows_value, list):
            raw_rows = cast(list[object], rows_value)
        else:
            raise ValueError(f"{path}: experiment response must contain a row array")
    else:
        raise ValueError(f"{path}: experiment response must contain a row array")
    rows: list[SummaryRow] = []
    for source_row_number, raw in enumerate(raw_rows, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: row is not an object")
        row = cast(dict[str, object], raw)
        row_lottery = row.get("lottery_type", row.get("lottery", envelope_lottery or lottery))
        row_window = row.get("window", envelope_window or window)
        if row_lottery != lottery or row_window != window:
            raise ValueError(f"{path}: lottery/window identity mismatch")
        if row.get("selection_end_upper_bound") not in (None, end, str(end)):
            raise ValueError(f"{path}: selection upper bound mismatch")
        # Validate the complete draw set before consuming p-values or rankings.
        ranked = row.get("rank") is not None
        raw_target_ids = row.get("target_ids")
        if ranked:
            all_target_ids = _bounded_ids(raw_target_ids, lottery=lottery, end=end)
        elif raw_target_ids is None:
            all_target_ids = ()
        elif isinstance(raw_target_ids, list):
            unranked_ids = cast(list[object], raw_target_ids)
            all_target_ids = (
                _bounded_ids(unranked_ids, lottery=lottery, end=end) if unranked_ids else ()
            )
        else:
            raise ValueError("unranked target_ids must be an array or null")
        identity = _identity(row)
        raw_warmup = row.get("warmup_excluded_count")
        warmup_excluded_count = (
            _integer(raw_warmup, "warmup_excluded_count") if raw_warmup is not None else 0
        )
        if warmup_excluded_count > len(all_target_ids):
            raise ValueError(f"{path}: warmup count exceeds target count for {identity}")
        target_ids = all_target_ids[warmup_excluded_count:]
        ticket_count = _integer(row.get("ticket_count"), "ticket_count", minimum=1) if ranked else 0
        raw_successes = row.get("successes")
        raw_evaluated = row.get("evaluated")
        successes = (
            0 if raw_successes is None and not ranked else _integer(raw_successes, "successes")
        )
        evaluated = (
            0 if raw_evaluated is None and not ranked else _integer(raw_evaluated, "evaluated")
        )
        if successes > evaluated or (ranked and (evaluated == 0 or evaluated != len(target_ids))):
            raise ValueError(f"{path}: success/evaluated/target count mismatch for {identity}")
        structural = row.get("structural_gain")
        if structural is not None and (
            isinstance(structural, bool) or not isinstance(structural, (int, float))
        ):
            raise ValueError("structural_gain must be a number or null")
        raw_rank = row.get("comparison_rank")
        product_rank = (
            None if raw_rank is None else _integer(raw_rank, "comparison_rank", minimum=1)
        )
        raw_size = row.get("comparison_group_size")
        product_size = (
            None if raw_size is None else _integer(raw_size, "comparison_group_size", minimum=1)
        )
        group_id = row.get("comparison_group_id")
        if group_id is not None and not isinstance(group_id, str):
            raise ValueError("comparison_group_id must be text or null")
        rows.append(
            SummaryRow(
                identity,
                source_row_number,
                lottery,
                window,
                ranked,
                ticket_count,
                target_ids,
                all_target_ids,
                warmup_excluded_count,
                successes,
                evaluated,
                None if structural is None else float(structural),
                _probability(row.get("predictive_gain_p_value"), "predictive_gain_p_value"),
                product_rank,
                product_size,
                _probability(row.get("comparison_p_holm"), "comparison_p_holm"),
                group_id,
            )
        )
    return rows


def _validate_ticket(lottery: str, ticket: Ticket) -> None:
    main_count, main_max = {
        "BIG_LOTTO": (6, 49),
        "DAILY_539": (5, 39),
        "POWER_LOTTO": (6, 38),
    }[lottery]
    if len(ticket.main) != main_count or len(set(ticket.main)) != main_count:
        raise ValueError(f"{lottery}: invalid paid ticket main numbers")
    if any(number < 1 or number > main_max for number in ticket.main):
        raise ValueError(f"{lottery}: paid ticket main number out of range")
    if lottery == "POWER_LOTTO":
        if len(ticket.special) != 1 or any(number < 1 or number > 8 for number in ticket.special):
            raise ValueError("POWER_LOTTO: invalid second-area ticket number")
    elif ticket.special:
        raise ValueError(f"{lottery}: unexpected paid ticket second area")


def _validate_draw(lottery: str, main: tuple[int, ...], special: tuple[int, ...]) -> None:
    main_count, main_max = {
        "BIG_LOTTO": (6, 49),
        "DAILY_539": (5, 39),
        "POWER_LOTTO": (6, 38),
    }[lottery]
    if len(main) != main_count or len(set(main)) != main_count:
        raise ValueError(f"{lottery}: invalid official main draw")
    if any(number < 1 or number > main_max for number in main):
        raise ValueError(f"{lottery}: official main draw number out of range")
    expected_special = 0 if lottery == "DAILY_539" else 1
    special_max = 49 if lottery == "BIG_LOTTO" else 8
    if len(special) != expected_special or any(
        number < 1 or number > special_max for number in special
    ):
        raise ValueError(f"{lottery}: invalid official second area")


def _within_tolerance(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return left is right
    return math.isclose(left, right, rel_tol=REL_TOL, abs_tol=ABS_TOL)


def _rank_order(row: SummaryRow) -> tuple[object, ...]:
    structural = row.structural_gain
    return (
        -Fraction(row.successes, row.evaluated),
        structural is None,
        0.0 if structural is None else -structural,
        row.identity.strategy_id,
        row.identity.strategy_version,
        row.identity.execution_version,
        row.identity.dataset_identity,
        row.identity.run_id,
    )


def ticket_key(evidence: TicketEvidence) -> tuple[object, ...]:
    return tuple(
        (
            evidence.target_id,
            tuple(
                sorted(
                    (tuple(sorted(ticket.main)), tuple(sorted(ticket.special)))
                    for ticket in evidence.tickets
                )
            ),
        ),
    )


def _draw_key(evidence: TicketEvidence) -> tuple[object, ...]:
    return (
        evidence.target_id,
        evidence.draw_date,
        tuple(sorted(evidence.draw_main)),
        tuple(sorted(evidence.draw_special)),
    )


def _summary_signature(row: SummaryRow) -> tuple[object, ...]:
    return (
        row.lottery,
        row.window,
        row.ranked,
        row.ticket_count,
        row.target_ids,
        row.all_target_ids,
        row.warmup_excluded_count,
        row.successes,
        row.evaluated,
        row.structural_gain,
        row.raw_p,
        row.product_rank,
        row.product_group_size,
        row.product_holm,
        row.product_group_id,
    )


def _compare_cell(
    rows: list[SummaryRow], evidence_rows: list[TicketEvidence]
) -> tuple[dict[str, object], list[RowDifference]]:
    identity_groups: dict[Identity, list[SummaryRow]] = defaultdict(list)
    for row in rows:
        identity_groups[row.identity].append(row)
    duplicate_identity_rows = sum(len(group) - 1 for group in identity_groups.values())
    duplicate_identity_conflicts = sum(
        len({_summary_signature(row) for row in group}) > 1
        for group in identity_groups.values()
        if len(group) > 1
    )
    duplicate_identity_scope_variants = 0
    duplicate_identity_result_variants = 0
    for group in identity_groups.values():
        if len(group) <= 1:
            continue
        scope_groups: dict[tuple[int, tuple[int, ...]], set[tuple[object, ...]]] = defaultdict(set)
        for row in group:
            scope = (row.ticket_count, row.target_ids)
            scope_groups[scope].add((row.successes, row.evaluated, row.structural_gain, row.raw_p))
        if len(scope_groups) > 1:
            duplicate_identity_scope_variants += 1
        if any(len(results) > 1 for results in scope_groups.values()):
            duplicate_identity_result_variants += 1
    by_identity: dict[Identity, dict[int, TicketEvidence]] = defaultdict(dict)
    expected_ids_by_identity: dict[Identity, set[int]] = defaultdict(set)
    for row in rows:
        if row.ranked:
            expected_ids_by_identity[row.identity].update(row.target_ids)
    for evidence in evidence_rows:
        if evidence.lottery not in LOTTERIES:
            raise ValueError("ticket evidence has an invalid lottery")
        identity_draws = by_identity[evidence.identity]
        if evidence.target_id in identity_draws:
            raise ValueError(
                f"duplicate ticket evidence cell: {evidence.identity}/{evidence.target_id}"
            )
        _validate_draw(evidence.lottery, evidence.draw_main, evidence.draw_special)
        for ticket in evidence.tickets:
            _validate_ticket(evidence.lottery, ticket)
        identity_draws[evidence.target_id] = evidence

    families: dict[tuple[object, ...], list[tuple[SummaryRow, tuple[object, ...]]]] = defaultdict(
        list
    )
    for row in rows:
        if not row.ranked:
            continue
        per_draw = by_identity.get(row.identity, {})
        missing = [draw_id for draw_id in row.target_ids if draw_id not in per_draw]
        extra = sorted(set(per_draw) - expected_ids_by_identity[row.identity])
        if missing or extra:
            raise ValueError(
                "evidence target mismatch for "
                f"{row.identity}: missing={missing[:1]} extra={extra[:1]}"
            )
        draw_evidence: list[tuple[object, ...]] = []
        portfolio: list[tuple[object, ...]] = []
        for draw_id in row.target_ids:
            item = per_draw[draw_id]
            if item.lottery != row.lottery or len(item.tickets) != row.ticket_count:
                raise ValueError(f"ticket count or lottery mismatch for {row.identity}/{draw_id}")
            draw_evidence.append(_draw_key(item))
            portfolio.append(
                (
                    draw_id,
                    tuple(
                        sorted(
                            (tuple(sorted(t.main)), tuple(sorted(t.special))) for t in item.tickets
                        )
                    ),
                )
            )
        evidence_id = _json_digest(draw_evidence)
        family_key = (row.lottery, row.window, row.ticket_count, row.target_ids, evidence_id)
        families[family_key].append((row, tuple(portfolio)))

    differences: list[RowDifference] = []
    group_id_owner: dict[str, tuple[object, ...]] = {}
    totals: dict[str, object] = {
        "lottery": rows[0].lottery if rows else None,
        "window": rows[0].window if rows else None,
        "rows": len(rows),
        "duplicate_identity_rows": duplicate_identity_rows,
        "duplicate_identity_conflicts": duplicate_identity_conflicts,
        "duplicate_identity_scope_variants": duplicate_identity_scope_variants,
        "duplicate_identity_result_variants": duplicate_identity_result_variants,
        "comparable_rows": sum(row.ranked for row in rows),
        "excluded_rows": sum(not row.ranked for row in rows),
        "assigned_rows": 0,
        "row_assignment_errors": 0,
        "families": len(families),
        "ticket_groups": 0,
        "single_row_single_ticket_group": 0,
        "multi_row_single_ticket_group": 0,
        "rank_errors": 0,
        "max_absolute_rank_error": 0,
        "group_size_errors": 0,
        "max_absolute_group_size_error": 0,
        "product_group_id_errors": 0,
        "product_holm_changed_rows": 0,
        "product_holm_max_abs_diff": 0.0,
        "row_once_changed_p_rows": 0,
        "row_once_max_abs_diff": 0.0,
    }
    ordered_families = sorted(families.items(), key=lambda item: repr(item[0]))
    for family_number, (family_key, members) in enumerate(ordered_families, 1):
        groups: dict[tuple[object, ...], list[SummaryRow]] = defaultdict(list)
        for row, signature in members:
            groups[signature].append(row)
        ordered_groups = sorted(
            ((sorted(group, key=_rank_order), signature) for signature, group in groups.items()),
            key=lambda item: _rank_order(item[0][0]),
        )
        group_count = len(ordered_groups)
        totals["ticket_groups"] = cast(int, totals["ticket_groups"]) + group_count
        all_rows = [row for group, _ in ordered_groups for row in group]
        totals["assigned_rows"] = cast(int, totals["assigned_rows"]) + len(all_rows)
        family_p = holm_adjust([group[0].raw_p for group, _ in ordered_groups])
        row_p_by_identity = {
            id(row): p
            for row, p in zip(all_rows, holm_adjust([row.raw_p for row in all_rows]), strict=True)
        }
        singleton = len(all_rows) == 1 and group_count == 1
        if singleton:
            totals["single_row_single_ticket_group"] = (
                cast(int, totals["single_row_single_ticket_group"]) + 1
            )
        elif group_count == 1:
            totals["multi_row_single_ticket_group"] = (
                cast(int, totals["multi_row_single_ticket_group"]) + 1
            )

        family_group_ids = {
            row.product_group_id for row in all_rows if row.product_group_id is not None
        }
        expected_product_group_id = (
            None
            if singleton
            else (next(iter(family_group_ids)) if len(family_group_ids) == 1 else None)
        )
        if singleton:
            if family_group_ids:
                totals["product_group_id_errors"] = cast(int, totals["product_group_id_errors"]) + 1
        elif len(family_group_ids) != 1:
            totals["product_group_id_errors"] = cast(int, totals["product_group_id_errors"]) + 1
        if expected_product_group_id is not None:
            owner = group_id_owner.get(expected_product_group_id)
            if owner is not None and owner != family_key:
                totals["product_group_id_errors"] = cast(int, totals["product_group_id_errors"]) + 1
            group_id_owner[expected_product_group_id] = family_key

        # Every member of one exact paid-ticket multiset shares its expected comparison rank.
        for position, (group, _signature) in enumerate(ordered_groups, 1):
            representative_p = family_p[position - 1]
            for row in group:
                expected_rank = None if singleton else position
                rank_error = None
                if row.product_rank != expected_rank:
                    rank_error = (
                        None
                        if row.product_rank is None or expected_rank is None
                        else abs(row.product_rank - expected_rank)
                    )
                    totals["rank_errors"] = cast(int, totals["rank_errors"]) + 1
                    if rank_error is not None:
                        totals["max_absolute_rank_error"] = max(
                            cast(int, totals["max_absolute_rank_error"]), rank_error
                        )
                size_error = (
                    None
                    if row.product_group_size == group_count
                    else (
                        None
                        if row.product_group_size is None
                        else abs(row.product_group_size - group_count)
                    )
                )
                if row.product_group_size != group_count:
                    totals["group_size_errors"] = cast(int, totals["group_size_errors"]) + 1
                    if size_error is not None:
                        totals["max_absolute_group_size_error"] = max(
                            cast(int, totals["max_absolute_group_size_error"]), size_error
                        )
                expected_p = None if singleton or row.raw_p is None else representative_p
                product_diff = None
                if not _within_tolerance(row.product_holm, expected_p):
                    totals["product_holm_changed_rows"] = (
                        cast(int, totals["product_holm_changed_rows"]) + 1
                    )
                    if row.product_holm is not None and expected_p is not None:
                        product_diff = abs(row.product_holm - expected_p)
                        totals["product_holm_max_abs_diff"] = max(
                            cast(float, totals["product_holm_max_abs_diff"]), product_diff
                        )
                row_holm = row_p_by_identity[id(row)]
                scenario_diff = None
                if row.raw_p is not None and row_holm is not None and expected_p is not None:
                    scenario_diff = abs(expected_p - row_holm)
                    if not _within_tolerance(expected_p, row_holm):
                        totals["row_once_changed_p_rows"] = (
                            cast(int, totals["row_once_changed_p_rows"]) + 1
                        )
                        totals["row_once_max_abs_diff"] = max(
                            cast(float, totals["row_once_max_abs_diff"]), scenario_diff
                        )
                differences.append(
                    RowDifference(
                        row.lottery,
                        row.window,
                        row.identity,
                        row.source_row_number,
                        family_number,
                        position,
                        expected_rank,
                        row.product_rank,
                        group_count,
                        row.product_group_size,
                        expected_p,
                        row.product_holm,
                        row_holm,
                        rank_error,
                        size_error,
                        product_diff,
                        scenario_diff,
                    )
                )
    return totals, differences


def compare_cell(
    rows: list[SummaryRow], evidence: list[TicketEvidence]
) -> tuple[dict[str, object], list[RowDifference]]:
    if not rows:
        raise ValueError("experiment cell has no rows")
    if len({(row.lottery, row.window) for row in rows}) != 1:
        raise ValueError("mixed lottery/window input")
    return _compare_cell(rows, evidence)


def write_outputs(
    output_dir: Path, summaries: list[dict[str, object]], differences: list[RowDifference]
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    summary_path = output_dir / "holm.csv"
    columns = list(summaries[0]) if summaries else []
    with summary_path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(summaries)
    difference_path = output_dir / "differences.jsonl"
    with difference_path.open("w", encoding="utf-8") as stream:
        for row in differences:
            value = {
                "lottery": row.lottery,
                "window": row.window,
                "identity": row.identity.json(),
                "source_row_number": row.source_row_number,
                "family_number": row.family_number,
                "ticket_group_number": row.ticket_group_number,
                "expected_rank": row.expected_rank,
                "product_rank": row.product_rank,
                "expected_group_size": row.expected_group_size,
                "product_group_size": row.product_group_size,
                "family_holm": row.family_holm,
                "product_holm": row.product_holm,
                "row_once_holm": row.row_holm,
                "rank_error": row.rank_error,
                "group_size_error": row.group_size_error,
                "product_holm_abs_diff": row.product_holm_abs_diff,
                "family_vs_row_once_abs_diff": row.family_vs_row_abs_diff,
            }
            json.dump(
                _roundtrip(value), stream, ensure_ascii=False, sort_keys=True, allow_nan=False
            )
            stream.write("\n")


def _open_ro(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _chunked(values: tuple[int, ...], size: int = 400) -> list[tuple[int, ...]]:
    return [values[offset : offset + size] for offset in range(0, len(values), size)]


def read_target_audit(path: Path, *, lottery: str, end: int) -> Counter[int]:
    """Read bounded target IDs from the saved per-row target audit."""
    counts: Counter[int] = Counter()
    with path.open("r", encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            try:
                parsed: object = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}: invalid JSON at line {line_number}") from exc
            if not isinstance(parsed, dict):
                raise ValueError(f"{path}: target audit row {line_number} is not an object")
            row = cast(dict[str, object], parsed)
            if row.get("lottery_type") != lottery:
                raise ValueError(f"{path}: target audit lottery mismatch at line {line_number}")
            draw_id = _integer(row.get("target_draw_id"), "target_draw_id", minimum=1)
            if draw_id > end:
                raise ValueError(f"{path}: target audit crosses selection upper bound {end}")
            counts[draw_id] += 1
    return counts


def load_database_evidence(
    summaries: list[SummaryRow], *, database: Path, draw_database: Path
) -> dict[tuple[str, str], list[TicketEvidence]]:
    """Read exact experiment cells and actual draws from two read-only scoped sources."""
    output: dict[tuple[str, str], list[TicketEvidence]] = defaultdict(list)
    backfill = _open_ro(database)
    draws = _open_ro(draw_database)
    try:
        required = {
            "replay_backfill_runs",
            "replay_backfill_targets",
            "replay_backfill_cells",
            "replay_backfill_run_cells",
            "replay_backfill_tickets",
        }
        tables = {
            str(row[0])
            for row in backfill.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not required <= tables:
            raise ValueError(
                f"read-only clone is missing replay tables: {sorted(required - tables)}"
            )
        draw_tables = {
            str(row[0])
            for row in draws.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "draws" not in draw_tables:
            raise ValueError("endpoint-limited draw source has no draws table")

        draw_cache: dict[
            tuple[str, int], tuple[str, tuple[int, ...], tuple[int, ...], str | None]
        ] = {}
        loaded_cells: set[tuple[str, str, Identity, int]] = set()
        for summary in summaries:
            key = (summary.lottery, summary.window)
            if not summary.ranked:
                continue
            identity = summary.identity
            end = draw_upper_bound(summary.lottery, DrawReadMode.EXPERIMENT)
            if end != EXPECTED_ENDS[summary.lottery]:
                raise ValueError(f"configured experiment draw bound changed for {summary.lottery}")
            if selection_upper_bound(summary.lottery) != end:
                raise ValueError(f"configured selection upper bound changed for {summary.lottery}")
            target_ids = tuple(
                _integer(draw_id, "guarded target_draw_id", minimum=1)
                for draw_id in guard_draw_read(
                    summary.lottery,
                    tuple(str(draw_id) for draw_id in summary.target_ids),
                    entry_point="tools/msa_ticket_family_audit.py",
                )
            )
            if target_ids != summary.target_ids:
                raise ValueError(f"holdout guard changed target IDs for {identity}")
            ticket_rows: dict[int, dict[str, object]] = {}
            for chunk in _chunked(target_ids):
                placeholders = ",".join("?" for _ in chunk)
                query = (
                    "SELECT c.cell_identity,c.target_draw_id,c.target_draw_date,c.execution_status,"
                    "c.lottery_type,c.strategy_id,c.strategy_version,c.execution_version,c.dataset_identity,"
                    "t.actual_main_numbers_json,t.actual_special_numbers_json,t.source_identity "
                    "FROM replay_backfill_run_cells r "
                    "JOIN replay_backfill_cells c USING(cell_identity) "
                    "LEFT JOIN replay_backfill_targets t "
                    "ON t.run_id=r.run_id AND t.target_draw_id=c.target_draw_id "
                    "WHERE r.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
                    "AND c.strategy_version=? AND c.execution_version=? "
                    "AND c.dataset_identity=? AND CAST(c.target_draw_id AS INTEGER)<=? "
                    f"AND c.target_draw_id IN ({placeholders}) "
                    "ORDER BY CAST(c.target_draw_id AS INTEGER)"
                )
                parameters: tuple[object, ...] = (
                    identity.run_id,
                    summary.lottery,
                    identity.strategy_id,
                    identity.strategy_version,
                    identity.execution_version,
                    identity.dataset_identity,
                    end,
                    *tuple(str(draw_id) for draw_id in chunk),
                )
                for record in backfill.execute(query, parameters):
                    draw_id = _integer(record[1], "stored target_draw_id", minimum=1)
                    if draw_id in ticket_rows:
                        raise ValueError(f"duplicate DB cell for {identity}/{draw_id}")
                    if record[3] != "COMPLETE":
                        raise ValueError(f"non-COMPLETE prediction cell for {identity}/{draw_id}")
                    if (record[4], record[5], record[6], record[7], record[8]) != (
                        summary.lottery,
                        identity.strategy_id,
                        identity.strategy_version,
                        identity.execution_version,
                        identity.dataset_identity,
                    ):
                        raise ValueError(f"stored identity mismatch for {identity}/{draw_id}")
                    if record[9] is None or record[10] is None:
                        raise ValueError(
                            f"missing run-scoped draw evidence for {identity}/{draw_id}"
                        )
                    ticket_rows[draw_id] = {
                        "cell_identity": str(record[0]),
                        "draw_date": str(record[2]),
                        "draw_main": _number_tuple(record[9], "actual_main_numbers_json"),
                        "draw_special": _number_tuple(record[10], "actual_special_numbers_json"),
                    }
            if set(ticket_rows) != set(target_ids):
                missing = sorted(set(target_ids) - set(ticket_rows))
                raise ValueError(f"DB evidence mismatch for {identity}; missing={missing[:1]}")

            all_cells = [str(value["cell_identity"]) for value in ticket_rows.values()]
            ticket_by_cell: dict[str, list[tuple[int, Ticket]]] = defaultdict(list)
            for chunk_cells in (
                all_cells[offset : offset + 400] for offset in range(0, len(all_cells), 400)
            ):
                placeholders = ",".join("?" for _ in chunk_cells)
                query = (
                    "SELECT cell_identity,ticket_position,main_numbers_json,special_numbers_json "
                    f"FROM replay_backfill_tickets WHERE cell_identity IN ({placeholders}) "
                    "ORDER BY cell_identity,ticket_position"
                )
                for record in backfill.execute(query, chunk_cells):
                    cell = str(record[0])
                    position = _integer(record[1], "ticket_position", minimum=1)
                    ticket = Ticket(
                        tuple(sorted(_number_tuple(record[2], "main_numbers_json"))),
                        tuple(sorted(_number_tuple(record[3], "special_numbers_json"))),
                    )
                    ticket_by_cell[cell].append((position, ticket))

            for draw_id, value in ticket_rows.items():
                cell = str(value["cell_identity"])
                located = ticket_by_cell.get(cell, [])
                positions = tuple(position for position, _ in located)
                if positions != tuple(range(1, summary.ticket_count + 1)):
                    raise ValueError(f"ticket positions/count mismatch for {identity}/{draw_id}")
                draw_key = (summary.lottery, draw_id)
                draw_value = draw_cache.get(draw_key)
                if draw_value is None:
                    found = draws.execute(
                        "SELECT draw_date,main_numbers_json,special_numbers_json,"
                        "normalized_record_hash FROM draws "
                        "WHERE lottery_type=? AND CAST(draw_number AS INTEGER)<=? "
                        "AND draw_number=?",
                        (summary.lottery, end, str(draw_id)),
                    ).fetchall()
                    if len(found) != 1:
                        raise ValueError(
                            f"restricted draw source missing/duplicate {summary.lottery}/{draw_id}"
                        )
                    found_row = found[0]
                    draw_value = (
                        str(found_row[0]),
                        _number_tuple(found_row[1], "draw main_numbers_json"),
                        _number_tuple(found_row[2], "draw special_numbers_json"),
                        None if found_row[3] is None else str(found_row[3]),
                    )
                    draw_cache[draw_key] = draw_value
                if (
                    str(value["draw_date"]),
                    cast(tuple[int, ...], value["draw_main"]),
                    cast(tuple[int, ...], value["draw_special"]),
                ) != draw_value[:3]:
                    raise ValueError(
                        "run draw evidence disagrees with restricted source for "
                        f"{identity}/{draw_id}"
                    )
                evidence = TicketEvidence(
                    identity,
                    summary.lottery,
                    draw_id,
                    draw_value[0],
                    draw_value[1],
                    draw_value[2],
                    tuple(ticket for _, ticket in located),
                )
                cell_key = (*key, identity, draw_id)
                if cell_key not in loaded_cells:
                    loaded_cells.add(cell_key)
                    output[key].append(evidence)
    finally:
        backfill.close()
        draws.close()
    return output


def run_audit(
    experiment_paths: list[Path],
    target_audit_paths: list[Path],
    database: Path,
    draw_database: Path,
    output_dir: Path,
) -> list[dict[str, object]]:
    summaries: list[SummaryRow] = []
    for path in experiment_paths:
        match = re.fullmatch(
            r"(BIG_LOTTO|DAILY_539|POWER_LOTTO)_(FULL|RECENT_50)_experiment\.json", path.name
        )
        if match is None:
            raise ValueError(f"experiment filename does not identify a cell: {path.name}")
        lottery, window = match.groups()
        end = EXPECTED_ENDS[lottery]
        if selection_upper_bound(lottery) != end:
            raise ValueError(f"configured selection upper bound changed for {lottery}")
        summaries.extend(read_experiment(path, lottery=lottery, window=window, end=end))
    cells: dict[tuple[str, str], list[SummaryRow]] = defaultdict(list)
    for row in summaries:
        cells[(row.lottery, row.window)].append(row)
    expected_cells = {(lottery, window) for lottery in LOTTERIES for window in WINDOWS}
    if set(cells) != expected_cells:
        raise ValueError(f"expected six complete cells; got {sorted(cells)}")
    target_audits: dict[tuple[str, str], Counter[int]] = {}
    for path in target_audit_paths:
        match = re.fullmatch(
            r"(BIG_LOTTO|DAILY_539|POWER_LOTTO)_(FULL|RECENT_50)_bounded-target-audit\.jsonl",
            path.name,
        )
        if match is None:
            raise ValueError(f"target audit filename does not identify a cell: {path.name}")
        lottery, window = match.groups()
        cell = (lottery, window)
        if cell in target_audits:
            raise ValueError(f"duplicate target audit input for {cell}")
        target_audits[cell] = read_target_audit(path, lottery=lottery, end=EXPECTED_ENDS[lottery])
    if set(target_audits) != expected_cells:
        raise ValueError(f"expected six target audit files; got {sorted(target_audits)}")
    reports: list[dict[str, object]] = []
    differences: list[RowDifference] = []
    for cell in sorted(expected_cells):
        # Keep only one lottery/window's evidence in memory at a time. Full
        # historical cells contain hundreds of thousands of target rows.
        db_evidence = load_database_evidence(
            cells[cell], database=database, draw_database=draw_database
        )
        report, row_differences = compare_cell(cells[cell], db_evidence.get(cell, []))
        expected_ids = Counter(draw_id for row in cells[cell] for draw_id in row.all_target_ids)
        actual_ids = target_audits[cell]
        missing_ids = expected_ids - actual_ids
        extra_ids = actual_ids - expected_ids
        mismatching_ids = sorted(
            draw_id
            for draw_id in expected_ids.keys() | actual_ids.keys()
            if expected_ids[draw_id] != actual_ids[draw_id]
        )
        report["experiment_target_id_rows"] = sum(expected_ids.values())
        report["bounded_target_audit_rows"] = sum(actual_ids.values())
        report["bounded_target_audit_missing_rows"] = sum(missing_ids.values())
        report["bounded_target_audit_extra_rows"] = sum(extra_ids.values())
        report["bounded_target_audit_mismatching_ids"] = len(mismatching_ids)
        report["bounded_target_audit_first_mismatch_id"] = (
            mismatching_ids[0] if mismatching_ids else None
        )
        if report["assigned_rows"] != report["comparable_rows"]:
            report["row_assignment_errors"] = abs(
                cast(int, report["assigned_rows"]) - cast(int, report["comparable_rows"])
            )
        reports.append(report)
        differences.extend(row_differences)
    write_outputs(output_dir, reports, differences)
    return reports


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--experiment", action="append", type=Path, required=True)
    parser.add_argument("--target-audit", action="append", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--draw-database", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        reports = run_audit(
            args.experiment,
            args.target_audit,
            args.database,
            args.draw_database,
            args.output_dir,
        )
    except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError) as exc:
        print(f"audit failed: {exc}", file=sys.stderr)
        return 2
    for report in reports:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
