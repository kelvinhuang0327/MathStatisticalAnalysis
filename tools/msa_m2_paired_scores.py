#!/usr/bin/env python3
"""Read-only paired Big Lotto scoring with explicit coverage and era rules.

The input spec fixes the target cohort and both six-key strategy identities.
The database is opened read-only; incomplete evidence is reported and never
silently counted as a loss or omitted from the coverage denominator.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, cast

from lottolab.application.holdout.promotion import draw_upper_bound
from lottolab.application.replay_official_ranking import score_period
from lottolab.domain.era_scorer import BOUNDARY, score_ticket

LOTTERY = "BIG_LOTTO"
STATUSES = {
    "COMPLETE",
    "FAILED",
    "NOT_ELIGIBLE",
    "TYPED_CLOSURE",
    "MISSING",
    "PARTIAL",
    "ARTIFACT_ONLY",
}
REQUIRED_COLUMNS = {
    "replay_backfill_cells": {
        "cell_identity",
        "lottery_type",
        "strategy_id",
        "strategy_version",
        "execution_version",
        "dataset_identity",
        "target_draw_id",
        "target_draw_date",
        "execution_status",
        "payload_json",
    },
    "replay_backfill_run_cells": {"run_id", "cell_identity"},
    "replay_backfill_targets": {
        "run_id",
        "lottery_type",
        "target_draw_id",
        "target_draw_date",
        "actual_main_numbers_json",
        "actual_special_numbers_json",
    },
    "replay_backfill_tickets": {
        "cell_identity",
        "ticket_position",
        "main_numbers_json",
        "special_numbers_json",
    },
    "replay_backfill_runs": {"run_id"},
}


@dataclass(frozen=True)
class Cohort:
    lottery_type: str
    execution_version: str
    dataset_identity: str
    cost_currency: str
    ticket_cost_minor_units: int
    selection_end_draw_id: str
    selection_end_date: str
    periods: tuple[tuple[str, str], ...]
    pairs: tuple[dict[str, Any], ...]


def _text(value: object, label: str) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    return value


def _draw_id(value: object, label: str) -> str:
    result = _text(value, label)
    if not result.isascii() or not result.isdecimal() or int(result) <= 0:
        raise ValueError(f"{label} must be a positive decimal draw ID")
    return result


def _iso_date(value: object, label: str) -> str:
    result = _text(value, label)
    if date.fromisoformat(result).isoformat() != result:
        raise ValueError(f"{label} must use canonical YYYY-MM-DD")
    return result


def load_spec(path: Path) -> Cohort:
    raw_value: object = json.loads(path.read_text(encoding="utf-8"))
    if type(raw_value) is not dict:
        raise ValueError("spec root must be an object")
    raw = cast(dict[str, object], raw_value)
    lottery = _text(raw.get("lottery_type"), "lottery_type")
    if lottery != LOTTERY:
        raise ValueError("this scorer accepts BIG_LOTTO only")
    execution = _text(raw.get("execution_version"), "execution_version")
    dataset = _text(raw.get("dataset_identity"), "dataset_identity")
    currency = _text(raw.get("cost_currency"), "cost_currency")
    ticket_cost = raw.get("ticket_cost_minor_units")
    if type(ticket_cost) is not int or ticket_cost <= 0:
        raise ValueError("ticket_cost_minor_units must be a positive integer")
    end_id = _draw_id(raw.get("selection_end_draw_id"), "selection_end_draw_id")
    end_date = _iso_date(raw.get("selection_end_date"), "selection_end_date")
    # draw_upper_bound defaults to EXPERIMENT mode; keep that policy cap explicit in SQL.
    experiment_upper_bound = draw_upper_bound(LOTTERY)
    if experiment_upper_bound is None or int(end_id) > experiment_upper_bound:
        raise ValueError("selection_end_draw_id exceeds the configured experiment draw boundary")
    raw_periods_value = raw.get("expected_periods")
    if type(raw_periods_value) is not list or not raw_periods_value:
        raise ValueError("expected_periods must be a non-empty list")
    raw_periods = cast(list[object], raw_periods_value)
    periods: list[tuple[str, str]] = []
    for index, item_value in enumerate(raw_periods):
        if type(item_value) is not dict:
            raise ValueError(f"expected_periods[{index}] must be an object")
        item = cast(dict[str, object], item_value)
        draw_id = _draw_id(item.get("target_draw_id"), f"expected_periods[{index}].target_draw_id")
        draw_date = _iso_date(
            item.get("target_draw_date"), f"expected_periods[{index}].target_draw_date"
        )
        if int(draw_id) > int(end_id) or draw_date > end_date:
            raise ValueError(
                "every evaluated period must be at or before the inclusive selection end"
            )
        periods.append((draw_id, draw_date))
    if len({item[0] for item in periods}) != len(periods):
        raise ValueError("duplicate expected target draw ID")
    if periods != sorted(periods, key=lambda item: (item[1], int(item[0]))):
        raise ValueError("expected_periods must be in date/draw order")
    raw_pairs_value = raw.get("pairs")
    if type(raw_pairs_value) is not list or not raw_pairs_value:
        raise ValueError("pairs must be a non-empty list")
    raw_pairs = cast(list[object], raw_pairs_value)
    pairs: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, item_value in enumerate(raw_pairs):
        if type(item_value) is not dict:
            raise ValueError(f"pairs[{index}] must be an object")
        item = cast(dict[str, object], item_value)
        pair_id = _text(item.get("pair_id"), f"pairs[{index}].pair_id")
        if pair_id in names:
            raise ValueError("duplicate pair_id")
        names.add(pair_id)
        raw_counts = item.get("expected_ticket_counts_by_target")
        if type(raw_counts) is not dict:
            raise ValueError(
                f"pairs[{index}].expected_ticket_counts_by_target must map every target to K"
            )
        counts = cast(dict[str, object], raw_counts)
        if set(counts) != {draw_id for draw_id, _ in periods}:
            raise ValueError(
                f"pairs[{index}].expected_ticket_counts_by_target must match the exact cohort"
            )
        ticket_counts: dict[str, int] = {}
        for draw_id, _ in periods:
            count = counts[draw_id]
            if type(count) is not int or count < 1:
                raise ValueError(f"pairs[{index}] has invalid K for draw {draw_id}")
            ticket_counts[draw_id] = count
        sides: dict[str, dict[str, str]] = {}
        for side in ("left", "right"):
            value_object = item.get(side)
            if type(value_object) is not dict:
                raise ValueError(f"pairs[{index}].{side} must be an object")
            value = cast(dict[str, object], value_object)
            sides[side] = {
                "strategy_id": _text(
                    value.get("strategy_id"), f"pairs[{index}].{side}.strategy_id"
                ),
                "strategy_version": _text(
                    value.get("strategy_version"), f"pairs[{index}].{side}.strategy_version"
                ),
                "run_id": _text(value.get("run_id"), f"pairs[{index}].{side}.run_id"),
            }
        if sides["left"] == sides["right"]:
            raise ValueError("paired sides must have distinct identities")
        pairs.append(
            {
                "pair_id": pair_id,
                "expected_ticket_counts_by_target": ticket_counts,
                **sides,
            }
        )
    return Cohort(
        lottery,
        execution,
        dataset,
        currency,
        ticket_cost,
        end_id,
        end_date,
        tuple(periods),
        tuple(pairs),
    )


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def validate_schema(connection: sqlite3.Connection) -> None:
    for table, expected in REQUIRED_COLUMNS.items():
        actual = _table_columns(connection, table)
        if not expected <= actual:
            raise ValueError(f"incompatible schema: {table} missing {sorted(expected - actual)}")


def _numbers_json(value: object, label: str, count: int) -> tuple[int, ...]:
    if type(value) is not str:
        raise ValueError(f"{label} must be JSON text")
    parsed: object = json.loads(value)
    if type(parsed) is not list:
        raise ValueError(f"{label} has invalid number shape")
    raw_numbers = cast(list[object], parsed)
    if len(raw_numbers) != count or any(type(number) is not int for number in raw_numbers):
        raise ValueError(f"{label} has invalid number shape")
    numbers = tuple(cast(int, number) for number in raw_numbers)
    if len(set(numbers)) != count or any(not 1 <= n <= 49 for n in numbers):
        raise ValueError(f"{label} has invalid or repeated numbers")
    return numbers


def _special_json(value: object) -> int:
    if type(value) is not str:
        raise ValueError("special number must be JSON text")
    parsed: object = json.loads(value)
    if type(parsed) is int:
        result = parsed
    elif type(parsed) is list:
        special_numbers = cast(list[object], parsed)
        if len(special_numbers) != 1 or type(special_numbers[0]) is not int:
            raise ValueError("special number has invalid shape")
        result = special_numbers[0]
    else:
        raise ValueError("special number has invalid shape")
    if not 1 <= result <= 49:
        raise ValueError("special number outside BIG_LOTTO range")
    return result


def _predicted_ticket_status(
    payload: dict[str, Any], sql_tickets: dict[int, tuple[int, ...]], expected_k: int
) -> str | None:
    """Require the scoreable ticket rows to match the original replay payload."""
    if "predicted_tickets" not in payload:
        return "PREDICTED_TICKETS_MISSING_NOT_CROSSCHECKED"
    raw_tickets = payload["predicted_tickets"]
    if type(raw_tickets) is not list:
        return "PREDICTED_TICKETS_INVALID"
    tickets = cast(list[object], raw_tickets)
    if len(tickets) != expected_k:
        return "PREDICTED_TICKET_COUNT_OR_POSITION_MISMATCH"

    payload_tickets: dict[int, tuple[int, ...]] = {}
    for raw_ticket in tickets:
        if type(raw_ticket) is not dict:
            return "PREDICTED_TICKETS_INVALID"
        ticket = cast(dict[str, object], raw_ticket)
        if not {"ticket_position", "main_numbers", "special_number"} <= ticket.keys():
            return "PREDICTED_TICKETS_INVALID"
        position = ticket["ticket_position"]
        if type(position) is not int or position < 1:
            return "PREDICTED_TICKETS_INVALID"
        if position in payload_tickets:
            return "PREDICTED_TICKET_COUNT_OR_POSITION_MISMATCH"
        raw_main = ticket["main_numbers"]
        if type(raw_main) is not list:
            return "PREDICTED_TICKETS_INVALID"
        main = cast(list[object], raw_main)
        if (
            len(main) != 6
            or any(type(number) is not int or not 1 <= number <= 49 for number in main)
        ):
            return "PREDICTED_TICKETS_INVALID"
        main_numbers = tuple(cast(int, number) for number in main)
        if len(set(main_numbers)) != 6 or main_numbers != tuple(sorted(main_numbers)):
            return "PREDICTED_TICKETS_INVALID"
        # BIG_LOTTO's special number is drawn, not selected on an individual ticket.
        if ticket["special_number"] is not None:
            return "PREDICTED_TICKETS_INVALID"
        payload_tickets[position] = main_numbers

    expected_positions = set(range(1, expected_k + 1))
    if set(payload_tickets) != expected_positions or set(sql_tickets) != expected_positions:
        return "PREDICTED_TICKET_COUNT_OR_POSITION_MISMATCH"
    if payload_tickets != sql_tickets:
        return "TICKET_PAYLOAD_MISMATCH"
    return None


def _metric(wins: int, evaluated: int, expected: int) -> dict[str, Any]:
    return {
        "successes": wins,
        "evaluated_periods": evaluated,
        "expected_periods": expected,
        "success_rate": wins / evaluated if evaluated else None,
        "coverage_rate": evaluated / expected if expected else None,
        "confirmed_successes_per_expected_period": wins / expected if expected else None,
    }


def _paired(left: list[bool], right: list[bool]) -> dict[str, int | float | None]:
    left_only = sum(a and not b for a, b in zip(left, right, strict=True))
    right_only = sum(b and not a for a, b in zip(left, right, strict=True))
    both = sum(a and b for a, b in zip(left, right, strict=True))
    neither = sum(not a and not b for a, b in zip(left, right, strict=True))
    n = len(left)
    return {
        "left_only": left_only,
        "right_only": right_only,
        "both": both,
        "neither": neither,
        "paired_success_difference": (left_only - right_only) / n if n else None,
    }


def _new_k_aggregate() -> dict[str, Any]:
    return {
        "expected_pair_periods": 0,
        "sides": {
            side: {
                method: {"successes": 0, "evaluated_periods": 0, "expected_periods": 0}
                for method in ("current_any_prize", "historical_era_award")
            }
            for side in ("left", "right")
        },
        "paired": {
            method: {
                "left_only": 0,
                "right_only": 0,
                "both": 0,
                "neither": 0,
                "evaluable_periods": 0,
            }
            for method in ("current_any_prize", "historical_era_award")
        },
    }


def _finish_k_aggregate(raw: dict[str, Any]) -> dict[str, Any]:
    paired: dict[str, Any] = {}
    for method, counts in raw["paired"].items():
        n = counts["evaluable_periods"]
        paired[method] = {
            **counts,
            "paired_success_difference": (
                (counts["left_only"] - counts["right_only"]) / n if n else None
            ),
        }
    return {
        "expected_pair_periods": raw["expected_pair_periods"],
        "sides": {
            side: {
                method: _metric(
                    counts["successes"],
                    counts["evaluated_periods"],
                    counts["expected_periods"],
                )
                for method, counts in methods.items()
            }
            for side, methods in raw["sides"].items()
        },
        "paired": paired,
    }


def _sum_k_aggregates(values: list[dict[str, Any]]) -> dict[str, Any]:
    total = _new_k_aggregate()
    for value in values:
        total["expected_pair_periods"] += value["expected_pair_periods"]
        for side in ("left", "right"):
            for method in ("current_any_prize", "historical_era_award"):
                for metric in ("successes", "evaluated_periods", "expected_periods"):
                    total["sides"][side][method][metric] += value["sides"][side][method][metric]
        for method in ("current_any_prize", "historical_era_award"):
            for metric in ("left_only", "right_only", "both", "neither", "evaluable_periods"):
                total["paired"][method][metric] += value["paired"][method][metric]
    return total


def _eligible_cutoff(
    payload: dict[str, Any], target_id: str, target_date: str, cohort: Cohort
) -> str | None:
    cutoff_id = payload.get("cutoff_draw_id")
    cutoff_date = payload.get("cutoff_draw_date")
    if cutoff_id is None or cutoff_date is None:
        return "missing_cutoff"
    try:
        cutoff_id = _draw_id(str(cutoff_id), "cutoff_draw_id")
        cutoff_date = _iso_date(cutoff_date, "cutoff_draw_date")
    except (TypeError, ValueError):
        return "invalid_cutoff"
    if (
        int(cutoff_id) > int(cohort.selection_end_draw_id)
        or cutoff_date > cohort.selection_end_date
    ):
        return "cutoff_after_selection_end"
    if int(cutoff_id) >= int(target_id) or cutoff_date >= target_date:
        return "cutoff_not_strictly_before_target"
    fingerprint = payload.get("history_fingerprint")
    history_count = payload.get("history_count")
    if type(fingerprint) is not str or not fingerprint:
        return "missing_history_fingerprint"
    if type(history_count) is not int or history_count < 1:
        return "invalid_history_count"
    return None


def _read_side(
    connection: sqlite3.Connection, cohort: Cohort, pair: dict[str, Any], side: str
) -> dict[str, Any]:
    identity = pair[side]
    experiment_upper_bound = draw_upper_bound(LOTTERY)
    if experiment_upper_bound is None:
        raise ValueError("experiment draw boundary is unavailable")
    periods: dict[str, dict[str, Any]] = {}
    missing: Counter[str] = Counter()
    missing_ids: dict[str, list[str]] = {}
    identity_variants: dict[str, list[dict[str, str]]] = {}
    for draw_id, draw_date in cohort.periods:
        rows = connection.execute(
            "SELECT c.cell_identity,c.strategy_id,c.strategy_version,c.execution_version,"
            "c.dataset_identity,c.target_draw_id,c.target_draw_date,"
            "c.execution_status,c.payload_json "
            "FROM replay_backfill_cells c WHERE c.lottery_type=? "
            "AND c.strategy_id=? AND c.strategy_version=? AND c.execution_version=? "
            "AND c.dataset_identity=? AND c.target_draw_id=? "
            "AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
            "AND CAST(c.target_draw_id AS INTEGER)<=? "
            "AND CAST(c.target_draw_id AS INTEGER)<=?",
            (
                cohort.lottery_type,
                identity["strategy_id"],
                identity["strategy_version"],
                cohort.execution_version,
                cohort.dataset_identity,
                draw_id,
                cohort.selection_end_draw_id,
                experiment_upper_bound,
            ),
        ).fetchall()
        if len(rows) != 1:
            variants: list[dict[str, str]] = []
            if not rows:
                variants = [
                    {
                        "strategy_version": str(row[0]),
                        "execution_version": str(row[1]),
                        "dataset_identity": str(row[2]),
                    }
                    for row in connection.execute(
                        "SELECT c.strategy_version,c.execution_version,c.dataset_identity "
                        "FROM replay_backfill_cells c JOIN replay_backfill_run_cells rc "
                        "ON rc.cell_identity=c.cell_identity WHERE rc.run_id=? "
                        "AND c.lottery_type=? AND c.strategy_id=? AND c.target_draw_id=? "
                        "AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
                        "AND CAST(c.target_draw_id AS INTEGER)<=? "
                        "AND CAST(c.target_draw_id AS INTEGER)<=?",
                        (
                            identity["run_id"],
                            cohort.lottery_type,
                            identity["strategy_id"],
                            draw_id,
                            cohort.selection_end_draw_id,
                            experiment_upper_bound,
                        ),
                    ).fetchall()
                ]
                status = "IDENTITY_MISMATCH" if variants else "MISSING"
                if variants:
                    identity_variants[draw_id] = variants
            else:
                status = "DUPLICATE_SIX_KEY"
            missing[status] += 1
            missing_ids.setdefault(status, []).append(draw_id)
            periods[draw_id] = {
                "status": status,
                "success_current": None,
                "success_historical": None,
                "ticket_count": 0,
            }
            continue
        (
            cell_id,
            strategy_id,
            version,
            execution_version,
            dataset,
            target_id,
            cell_date,
            status,
            payload_text,
        ) = rows[0]
        linked_run = connection.execute(
            "SELECT 1 FROM replay_backfill_run_cells WHERE run_id=? AND cell_identity=?",
            (identity["run_id"], cell_id),
        ).fetchone()
        if linked_run is None:
            missing["RUN_LINK_MISSING"] += 1
            missing_ids.setdefault("RUN_LINK_MISSING", []).append(draw_id)
            periods[draw_id] = {
                "status": "RUN_LINK_MISSING",
                "success_current": None,
                "success_historical": None,
                "ticket_count": 0,
            }
            continue
        if (strategy_id, version, execution_version, dataset, target_id, cell_date) != (
            identity["strategy_id"],
            identity["strategy_version"],
            cohort.execution_version,
            cohort.dataset_identity,
            draw_id,
            draw_date,
        ):
            raise ValueError(
                f"six-key or period identity mismatch for {pair['pair_id']} {side} {draw_id}"
            )
        if status != "COMPLETE":
            label = status if status in STATUSES else "UNKNOWN_STATUS"
            missing[label] += 1
            missing_ids.setdefault(label, []).append(draw_id)
            periods[draw_id] = {
                "status": label,
                "success_current": None,
                "success_historical": None,
                "ticket_count": 0,
            }
            continue
        payload_object: object = json.loads(payload_text)
        if type(payload_object) is not dict:
            raise ValueError(f"payload must be an object for {pair['pair_id']} {side} {draw_id}")
        payload = cast(dict[str, Any], payload_object)
        for key, expected in (
            ("cell_identity", cell_id),
            ("strategy_id", strategy_id),
            ("strategy_version", version),
            ("execution_version", execution_version),
            ("dataset_identity", dataset),
            ("target_draw_id", draw_id),
            ("target_draw_date", draw_date),
        ):
            if payload.get(key) != expected:
                raise ValueError(f"payload {key} mismatch for {pair['pair_id']} {side} {draw_id}")
        cutoff_error = _eligible_cutoff(payload, draw_id, draw_date, cohort)
        if cutoff_error:
            missing[cutoff_error] += 1
            missing_ids.setdefault(cutoff_error, []).append(draw_id)
            periods[draw_id] = {
                "status": cutoff_error,
                "success_current": None,
                "success_historical": None,
                "ticket_count": 0,
            }
            continue
        target = connection.execute(
            "SELECT target_draw_date,actual_main_numbers_json,actual_special_numbers_json "
            "FROM replay_backfill_targets WHERE run_id=? AND lottery_type=? AND target_draw_id=? "
            "AND target_draw_id<>'' AND target_draw_id NOT GLOB '*[^0-9]*' "
            "AND CAST(target_draw_id AS INTEGER)<=? "
            "AND CAST(target_draw_id AS INTEGER)<=?",
            (
                identity["run_id"],
                cohort.lottery_type,
                draw_id,
                cohort.selection_end_draw_id,
                experiment_upper_bound,
            ),
        ).fetchall()
        if len(target) != 1 or target[0][0] != draw_date:
            missing["TARGET_MISSING_OR_AMBIGUOUS"] += 1
            missing_ids.setdefault("TARGET_MISSING_OR_AMBIGUOUS", []).append(draw_id)
            periods[draw_id] = {
                "status": "TARGET_MISSING_OR_AMBIGUOUS",
                "success_current": None,
                "success_historical": None,
                "ticket_count": 0,
            }
            continue
        winning_main = _numbers_json(target[0][1], "actual main numbers", 6)
        winning_special = _special_json(target[0][2])
        payload_draw_object = payload.get("winning_numbers")
        if type(payload_draw_object) is not dict:
            raise ValueError(
                "payload winning numbers disagree with run target for "
                f"{pair['pair_id']} {side} {draw_id}"
            )
        payload_draw = cast(dict[str, object], payload_draw_object)
        payload_main = payload_draw.get("main_numbers")
        if type(payload_main) is not list:
            raise ValueError(
                "payload winning numbers disagree with run target for "
                f"{pair['pair_id']} {side} {draw_id}"
            )
        payload_numbers = cast(list[object], payload_main)
        if (
            any(type(number) is not int for number in payload_numbers)
            or tuple(cast(int, number) for number in payload_numbers) != winning_main
            or payload_draw.get("special_number") != winning_special
        ):
            raise ValueError(
                "payload winning numbers disagree with run target for "
                f"{pair['pair_id']} {side} {draw_id}"
            )
        ticket_rows = connection.execute(
            "SELECT ticket_position,main_numbers_json,special_numbers_json "
            "FROM replay_backfill_tickets "
            "WHERE cell_identity=? ORDER BY ticket_position",
            (cell_id,),
        ).fetchall()
        expected_k = pair["expected_ticket_counts_by_target"][draw_id]
        if (
            len(ticket_rows) != expected_k
            or any(type(row[0]) is not int for row in ticket_rows)
            or [row[0] for row in ticket_rows] != list(range(1, expected_k + 1))
        ):
            missing["TICKET_COUNT_OR_POSITION_MISMATCH"] += 1
            missing_ids.setdefault("TICKET_COUNT_OR_POSITION_MISMATCH", []).append(draw_id)
            periods[draw_id] = {
                "status": "TICKET_COUNT_OR_POSITION_MISMATCH",
                "success_current": None,
                "success_historical": None,
                "ticket_count": len(ticket_rows),
            }
            continue
        tickets: list[tuple[int, ...]] = []
        tickets_by_position: dict[int, tuple[int, ...]] = {}
        historical_wins = False
        for position, main_text, special_text in ticket_rows:
            ticket = _numbers_json(main_text, "ticket main numbers", 6)
            if type(special_text) is not str or json.loads(special_text) != []:
                raise ValueError(
                    "BIG_LOTTO predicted ticket must not contain a special-number pick"
                )
            tickets.append(ticket)
            tickets_by_position[cast(int, position)] = ticket
            historical_wins = historical_wins or bool(
                score_ticket(draw_id, ticket, winning_main, winning_special)["is_winner"]
            )
        payload_ticket_status = _predicted_ticket_status(payload, tickets_by_position, expected_k)
        if payload_ticket_status is not None:
            missing[payload_ticket_status] += 1
            missing_ids.setdefault(payload_ticket_status, []).append(draw_id)
            periods[draw_id] = {
                "status": payload_ticket_status,
                "success_current": None,
                "success_historical": None,
                "ticket_count": len(tickets),
            }
            continue
        declared_k = payload.get("expected_native_ticket_count")
        if type(declared_k) is not int or declared_k != expected_k:
            missing["PAYLOAD_TICKET_COUNT_MISMATCH"] += 1
            missing_ids.setdefault("PAYLOAD_TICKET_COUNT_MISMATCH", []).append(draw_id)
            periods[draw_id] = {
                "status": "PAYLOAD_TICKET_COUNT_MISMATCH",
                "success_current": None,
                "success_historical": None,
                "ticket_count": len(tickets),
            }
            continue
        current = score_period("BIG_LOTTO", tuple(tickets), winning_main, winning_special)
        if type(current) is not bool:
            missing["CURRENT_SCORER_UNKNOWN"] += 1
            missing_ids.setdefault("CURRENT_SCORER_UNKNOWN", []).append(draw_id)
            periods[draw_id] = {
                "status": "CURRENT_SCORER_UNKNOWN",
                "success_current": None,
                "success_historical": None,
                "ticket_count": len(tickets),
            }
            continue
        periods[draw_id] = {
            "status": "EVALUATED",
            "success_current": current,
            "success_historical": historical_wins,
            "ticket_count": len(tickets),
            "target_identity": json.dumps(
                [draw_date, list(winning_main), winning_special], separators=(",", ":")
            ),
            "history_identity": json.dumps(
                [
                    payload.get("cutoff_draw_id"),
                    payload.get("cutoff_draw_date"),
                    payload.get("history_fingerprint"),
                    payload.get("history_count"),
                ],
                separators=(",", ":"),
            ),
        }
    linked = connection.execute(
        "SELECT c.target_draw_id FROM replay_backfill_cells c JOIN replay_backfill_run_cells rc "
        "ON rc.cell_identity=c.cell_identity WHERE rc.run_id=? AND c.lottery_type=? "
        "AND c.strategy_id=? AND c.strategy_version=? AND c.execution_version=? "
        "AND c.dataset_identity=? AND c.target_draw_id<>'' "
        "AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER)<=? "
        "AND CAST(c.target_draw_id AS INTEGER)<=?",
        (
            identity["run_id"],
            cohort.lottery_type,
            identity["strategy_id"],
            identity["strategy_version"],
            cohort.execution_version,
            cohort.dataset_identity,
            cohort.selection_end_draw_id,
            experiment_upper_bound,
        ),
    ).fetchall()
    for draw_id, expected_k in pair["expected_ticket_counts_by_target"].items():
        periods[draw_id]["expected_ticket_count"] = expected_k
    expected_ids = {draw_id for draw_id, _ in cohort.periods}
    outside_ids = sorted({str(row[0]) for row in linked if str(row[0]) not in expected_ids})
    return {
        "periods": periods,
        "non_evaluable_statuses": dict(sorted(missing.items())),
        "non_evaluable_draw_ids": {key: value for key, value in sorted(missing_ids.items())},
        "out_of_cohort_draw_ids": outside_ids,
        "identity_mismatch_variants": identity_variants,
    }


def analyze(connection: sqlite3.Connection, cohort: Cohort) -> dict[str, Any]:
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    pair_rows: list[dict[str, Any]] = []
    aggregate_by_k: dict[int, dict[str, Any]] = {}
    try:
        validate_schema(connection)
        expected_runs = {
            side["run_id"] for pair in cohort.pairs for side in (pair["left"], pair["right"])
        }
        placeholders = ",".join("?" for _ in expected_runs)
        found_runs = {
            str(row[0])
            for row in connection.execute(
                f"SELECT run_id FROM replay_backfill_runs WHERE run_id IN ({placeholders})",
                tuple(sorted(expected_runs)),
            )
        }
        absent_runs = sorted(expected_runs - found_runs)
        if absent_runs:
            raise ValueError(f"expected run not found: {absent_runs}")
        for pair in cohort.pairs:
            sides = {side: _read_side(connection, cohort, pair, side) for side in ("left", "right")}
            evaluated: list[str] = []
            pair_exclusions: Counter[str] = Counter()
            pair_exclusion_ids: dict[str, list[str]] = {}
            for draw_id, _ in cohort.periods:
                ticket_count = pair["expected_ticket_counts_by_target"][draw_id]
                bucket = aggregate_by_k.setdefault(ticket_count, _new_k_aggregate())
                bucket["expected_pair_periods"] += 1
                left_period = sides["left"]["periods"][draw_id]
                right_period = sides["right"]["periods"][draw_id]
                for side, period in (("left", left_period), ("right", right_period)):
                    for method, success_key in (
                        ("current_any_prize", "success_current"),
                        ("historical_era_award", "success_historical"),
                    ):
                        counts = bucket["sides"][side][method]
                        counts["expected_periods"] += 1
                        if period["status"] == "EVALUATED":
                            counts["evaluated_periods"] += 1
                            counts["successes"] += int(period[success_key])
                if left_period["status"] != "EVALUATED" or right_period["status"] != "EVALUATED":
                    continue
                if left_period["target_identity"] != right_period["target_identity"]:
                    reason = "PAIRED_TARGET_OUTCOME_MISMATCH"
                elif left_period["history_identity"] != right_period["history_identity"]:
                    reason = "PAIRED_HISTORY_CUTOFF_OR_FINGERPRINT_MISMATCH"
                else:
                    evaluated.append(draw_id)
                    for method, success_key in (
                        ("current_any_prize", "success_current"),
                        ("historical_era_award", "success_historical"),
                    ):
                        pair_counts = bucket["paired"][method]
                        pair_counts["evaluable_periods"] += 1
                        left_success = left_period[success_key]
                        right_success = right_period[success_key]
                        if left_success and right_success:
                            pair_counts["both"] += 1
                        elif left_success:
                            pair_counts["left_only"] += 1
                        elif right_success:
                            pair_counts["right_only"] += 1
                        else:
                            pair_counts["neither"] += 1
                    continue
                pair_exclusions[reason] += 1
                pair_exclusion_ids.setdefault(reason, []).append(draw_id)
            paired: dict[str, Any] = {}
            side_metrics: dict[str, Any] = {}
            for side in ("left", "right"):
                usable = [
                    draw_id
                    for draw_id, _ in cohort.periods
                    if sides[side]["periods"][draw_id]["status"] == "EVALUATED"
                ]
                side_metrics[side] = {
                    "current_any_prize": _metric(
                        sum(sides[side]["periods"][d]["success_current"] for d in usable),
                        len(usable),
                        len(cohort.periods),
                    ),
                    "historical_era_award": _metric(
                        sum(sides[side]["periods"][d]["success_historical"] for d in usable),
                        len(usable),
                        len(cohort.periods),
                    ),
                    "non_evaluable_statuses": sides[side]["non_evaluable_statuses"],
                    "non_evaluable_draw_ids": sides[side]["non_evaluable_draw_ids"],
                    "identity_mismatch_variants": sides[side]["identity_mismatch_variants"],
                    "out_of_cohort_draw_ids": sides[side]["out_of_cohort_draw_ids"],
                    "expected_ticket_counts_by_target": pair["expected_ticket_counts_by_target"],
                    "expected_ticket_count_total": sum(
                        pair["expected_ticket_counts_by_target"].values()
                    ),
                    "expected_cost_total_minor_units": (
                        sum(pair["expected_ticket_counts_by_target"].values())
                        * cohort.ticket_cost_minor_units
                    ),
                    "observed_evaluable_ticket_count": sum(
                        sides[side]["periods"][draw_id]["ticket_count"] for draw_id in usable
                    ),
                    "observed_evaluable_cost_minor_units": (
                        sum(sides[side]["periods"][draw_id]["ticket_count"] for draw_id in usable)
                        * cohort.ticket_cost_minor_units
                    ),
                    "period_results": [
                        {
                            "target_draw_id": draw_id,
                            **sides[side]["periods"][draw_id],
                        }
                        for draw_id, _ in cohort.periods
                    ],
                }
            for method, key in (
                ("current_any_prize", "success_current"),
                ("historical_era_award", "success_historical"),
            ):
                left_values = [sides["left"]["periods"][d][key] for d in evaluated]
                right_values = [sides["right"]["periods"][d][key] for d in evaluated]
                paired[method] = _paired(left_values, right_values)
            paired_rows: list[dict[str, Any]] = []
            for draw_id in evaluated:
                paired_rows.append(
                    {
                        "target_draw_id": draw_id,
                        "expected_ticket_count": pair["expected_ticket_counts_by_target"][draw_id],
                        "strategy_cost_minor_units": (
                            pair["expected_ticket_counts_by_target"][draw_id]
                            * cohort.ticket_cost_minor_units
                        ),
                        "paired_cost_minor_units": (
                            2
                            * pair["expected_ticket_counts_by_target"][draw_id]
                            * cohort.ticket_cost_minor_units
                        ),
                        "left_current": sides["left"]["periods"][draw_id]["success_current"],
                        "right_current": sides["right"]["periods"][draw_id]["success_current"],
                        "left_historical": sides["left"]["periods"][draw_id]["success_historical"],
                        "right_historical": sides["right"]["periods"][draw_id][
                            "success_historical"
                        ],
                    }
                )
            pair_rows.append(
                {
                    "pair_id": pair["pair_id"],
                    "expected_ticket_counts_by_target": pair["expected_ticket_counts_by_target"],
                    "cost_basis": {
                        "currency": cohort.cost_currency,
                        "ticket_cost_minor_units": cohort.ticket_cost_minor_units,
                        "per_period": [
                            {
                                "target_draw_id": draw_id,
                                "ticket_count_per_strategy": ticket_count,
                                "strategy_cost_minor_units": ticket_count
                                * cohort.ticket_cost_minor_units,
                                "pair_cost_minor_units": 2
                                * ticket_count
                                * cohort.ticket_cost_minor_units,
                            }
                            for draw_id, ticket_count in pair[
                                "expected_ticket_counts_by_target"
                            ].items()
                        ],
                        "expected_ticket_count_per_strategy_total": sum(
                            pair["expected_ticket_counts_by_target"].values()
                        ),
                        "strategy_cost_total_minor_units": sum(
                            pair["expected_ticket_counts_by_target"].values()
                        )
                        * cohort.ticket_cost_minor_units,
                        "pair_cost_total_minor_units": 2
                        * sum(pair["expected_ticket_counts_by_target"].values())
                        * cohort.ticket_cost_minor_units,
                        "expected_periods": len(cohort.periods),
                    },
                    "expected_periods": len(cohort.periods),
                    "paired_evaluable_periods": len(evaluated),
                    "coverage_rate": len(evaluated) / len(cohort.periods),
                    "paired_exclusion_statuses": dict(sorted(pair_exclusions.items())),
                    "paired_exclusion_draw_ids": {
                        key: values for key, values in sorted(pair_exclusion_ids.items())
                    },
                    "sides": side_metrics,
                    "paired_comparison": paired,
                    "paired_period_results": paired_rows,
                }
            )
    finally:
        connection.rollback()
    finished_by_k = {
        str(ticket_count): _finish_k_aggregate(bucket)
        for ticket_count, bucket in sorted(aggregate_by_k.items())
    }
    weighted_overall = _finish_k_aggregate(_sum_k_aggregates(list(aggregate_by_k.values())))
    return {
        "status": "READ_ONLY_ANALYSIS_COMPLETE_WITH_GAPS"
        if any(row["paired_evaluable_periods"] != row["expected_periods"] for row in pair_rows)
        else "READ_ONLY_ANALYSIS_COMPLETE",
        "database_access": "mode=ro; PRAGMA query_only=ON; single read transaction; rollback",
        "lottery_type": cohort.lottery_type,
        "selection_end_inclusive": {
            "draw_id": cohort.selection_end_draw_id,
            "draw_date": cohort.selection_end_date,
        },
        "expected_periods": [
            {"target_draw_id": draw_id, "target_draw_date": draw_date}
            for draw_id, draw_date in cohort.periods
        ],
        "current_method": "project current official any-prize scorer",
        "historical_method": {
            "module": "lottolab.domain.era_scorer",
            "award_boundary_inclusive_draw_id": BOUNDARY,
        },
        "pairs": pair_rows,
        "weighted_aggregate_by_ticket_count": finished_by_k,
        "weighted_aggregate_overall": weighted_overall,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--spec", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        spec = load_spec(args.spec)
        database = args.db.resolve(strict=True)
        connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        try:
            result = analyze(connection, spec)
        finally:
            connection.close()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return 0
    except (OSError, sqlite3.Error, TypeError, ValueError, json.JSONDecodeError) as exc:
        print(f"M2 paired scoring failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
