#!/usr/bin/env python3
"""Independently verify saved replay prize wins against official draws.

This verifier reads only managed read-only scratch clones. It recomputes prize
eligibility from ticket and draw number sets using a small frozen table, then
compares each ticket and period with the persisted product prize result and
each ranked row with the official ranking snapshot.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import resource
import sqlite3
import sys
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound

LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
WINDOWS = ("FULL", "RECENT_50")
BIG_LOTTO_RULE_O_END = 103000080
BIG_LOTTO_CURRENT_START = 103000081
PROJECT_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_MAIN_ROOT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")

# Frozen prize signatures, deliberately independent from product scoring.
BIG_LOTTO_OLD = {
    (6, False): "FIRST",
    (5, True): "SECOND",
    (5, False): "THIRD",
    (4, True): "FOURTH",
    (4, False): "FIFTH",
    (3, True): "SIXTH",
    (3, False): "GENERAL",
}
BIG_LOTTO_CURRENT = {**BIG_LOTTO_OLD, (2, True): "SEVENTH"}
DAILY_539 = {5: "FIRST", 4: "SECOND", 3: "THIRD", 2: "FOURTH"}
POWER_LOTTO = {
    (6, True): "FIRST",
    (6, False): "SECOND",
    (5, True): "THIRD",
    (5, False): "FOURTH",
    (4, True): "FIFTH",
    (4, False): "SIXTH",
    (3, True): "SEVENTH",
    (2, True): "EIGHTH",
    (3, False): "NINTH",
    (1, True): "GENERAL",
}
ALLOWED_TIERS = {
    "BIG_LOTTO": frozenset(BIG_LOTTO_CURRENT.values()),
    "DAILY_539": frozenset(DAILY_539.values()),
    "POWER_LOTTO": frozenset(POWER_LOTTO.values()),
}
PERIOD_FIELDS = (
    "lottery",
    "window",
    "strategy_id",
    "strategy_version",
    "draw_id",
    "cell_identity",
    "status",
    "ticket_count",
    "independent_success",
    "product_success",
    "replay_draw_date",
    "official_draw_date",
    "issues",
)


class RecountError(ValueError):
    """Input evidence is incomplete, inconsistent, or outside the allowed scope."""


@dataclass(frozen=True, slots=True)
class Ticket:
    position: int
    main: tuple[int, ...]
    special: tuple[int, ...]
    product_main_hits: int | None
    product_special_hit: bool | None
    product_tier: str | None


def _json_roundtrip(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))


def _int_array(value: object, label: str) -> tuple[int, ...]:
    try:
        parsed: object = json.loads(value) if isinstance(value, str) else value
    except json.JSONDecodeError as exc:
        raise RecountError(f"invalid JSON number array: {label}") from exc
    if type(parsed) is not list:
        raise RecountError(f"number array is missing: {label}")
    numbers = cast(list[object], parsed)
    if any(type(number) is not int for number in numbers):
        raise RecountError(f"number array must contain exact integers: {label}")
    result = tuple(cast(list[int], numbers))
    if len(set(result)) != len(result):
        raise RecountError(f"number array contains duplicates: {label}")
    return result


def _draw_id(value: object, upper_bound: int) -> tuple[str, int]:
    if type(value) not in (str, int):
        raise RecountError("target draw ID must be an integer or digit string")
    text = str(value)
    if not text.isascii() or not text.isdigit():
        raise RecountError("target draw ID must contain ASCII digits only")
    number = int(text)
    if number < 1 or number > upper_bound:
        raise RecountError("target draw ID is outside the configured selection bound")
    return text, number


def _number_rules(lottery: str) -> tuple[int, int, int, int, int]:
    if lottery == "BIG_LOTTO":
        return 6, 1, 49, 1, 49
    if lottery == "DAILY_539":
        return 5, 1, 39, 0, 0
    if lottery == "POWER_LOTTO":
        return 6, 1, 38, 1, 8
    raise RecountError(f"unsupported lottery type: {lottery}")


def _validate_draw(lottery: str, main: tuple[int, ...], special: tuple[int, ...]) -> None:
    count, low, high, special_count, special_high = _number_rules(lottery)
    if (
        len(main) != count
        or main != tuple(sorted(main))
        or any(number < low or number > high for number in main)
    ):
        raise RecountError(f"invalid official main numbers for {lottery}")
    if len(special) != special_count or any(
        number < 1 or number > special_high for number in special
    ):
        raise RecountError(f"invalid official special numbers for {lottery}")
    if lottery == "BIG_LOTTO" and set(main) & set(special):
        raise RecountError("Big Lotto main and special numbers overlap")


def _validate_ticket(lottery: str, ticket: Ticket) -> None:
    count, low, high, special_count, special_high = _number_rules(lottery)
    if (
        len(ticket.main) != count
        or ticket.main != tuple(sorted(ticket.main))
        or any(number < low or number > high for number in ticket.main)
    ):
        raise RecountError(f"invalid ticket main numbers for {lottery}")
    if lottery == "POWER_LOTTO":
        if len(ticket.special) != special_count or any(
            number < 1 or number > special_high for number in ticket.special
        ):
            raise RecountError("Power Lotto ticket must have one valid second-zone number")
    elif ticket.special:
        raise RecountError(f"{lottery} ticket must not contain a separate special number")


def independent_ticket_prize(
    lottery: str,
    draw_number: int,
    ticket_main: tuple[int, ...],
    ticket_special: tuple[int, ...],
    draw_main: tuple[int, ...],
    draw_special: tuple[int, ...],
) -> tuple[int, bool, str | None]:
    """Return (main hits, special hit, prize tier) from frozen rule signatures."""
    main_hits = len(set(ticket_main) & set(draw_main))
    if lottery == "BIG_LOTTO":
        special_hit = bool(draw_special and draw_special[0] in ticket_main)
        table = BIG_LOTTO_OLD if draw_number <= BIG_LOTTO_RULE_O_END else BIG_LOTTO_CURRENT
        return main_hits, special_hit, table.get((main_hits, special_hit))
    if lottery == "DAILY_539":
        return main_hits, False, DAILY_539.get(main_hits)
    if lottery == "POWER_LOTTO":
        special_hit = bool(ticket_special and draw_special and ticket_special[0] == draw_special[0])
        return main_hits, special_hit, POWER_LOTTO.get((main_hits, special_hit))
    raise RecountError(f"unsupported lottery type: {lottery}")


def validate_managed_clone(path: Path, expected_source: Path, holder: str) -> Path:
    try:
        resolved = path.expanduser().resolve(strict=True)
        source = expected_source.resolve(strict=True)
        if not resolved.is_file() or resolved.stat().st_mode & 0o222:
            raise RecountError("input must be a read-only regular file")
        scratch = (CANONICAL_MAIN_ROOT / ".task-data" / "_scratch").resolve()
        if not resolved.is_relative_to(scratch) or resolved == scratch:
            raise RecountError("database must be under project scratch")
        for suffix in ("-wal", "-shm", "-journal"):
            if Path(f"{resolved}{suffix}").exists():
                raise RecountError("managed clone has SQLite sidecars")
        holder_path = Path(f"{resolved}.holder.json")
        if holder_path.is_symlink() or not holder_path.is_file():
            raise RecountError("managed clone holder record is missing")
        raw_record: object = _json_roundtrip(json.loads(holder_path.read_text(encoding="utf-8")))
        if type(raw_record) is not dict:
            raise RecountError("managed clone holder record is invalid")
        record = cast(dict[str, Any], raw_record)
        if record.get("holder") != holder:
            raise RecountError("managed clone holder does not match this task")
        if not isinstance(record.get("source_path"), str) or not Path(
            record["source_path"]
        ).samefile(source):
            raise RecountError("managed clone source does not match the requested official DB")
        if record.get("source_size_bytes") != source.stat().st_size:
            raise RecountError("official database source changed since clone creation")
        return resolved
    except (OSError, TypeError, json.JSONDecodeError) as exc:
        raise RecountError(f"cannot verify managed database clone: {exc}") from exc


def _sqlite_readonly(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(str(path), safe='/')}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def _selection_bounds(path: Path) -> dict[str, int]:
    try:
        raw_payload: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RecountError("cannot read selection boundary configuration") from exc
    if type(raw_payload) is not dict:
        raise RecountError("selection boundary configuration is invalid")
    payload = cast(dict[str, object], raw_payload)
    result: dict[str, int] = {}
    for lottery in LOTTERIES:
        entry = payload.get(lottery)
        entry_map = cast(dict[str, object], entry) if type(entry) is dict else {}
        raw = entry_map.get("selection_end")
        _, value = _draw_id(raw, sys.maxsize)
        result[lottery] = value
    return result


def _reference_rows(snapshot_path: Path, bounds: dict[str, int]) -> list[dict[str, Any]]:
    try:
        raw_payload: object = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RecountError("cannot read official ranking snapshot") from exc
    if type(raw_payload) is not dict:
        raise RecountError("snapshot is missing rankings")
    payload = cast(dict[str, object], raw_payload)
    raw_rankings = payload.get("rankings")
    if type(raw_rankings) is not dict:
        raise RecountError("snapshot is missing rankings")
    raw_provenance = payload.get("provenance")
    if type(raw_provenance) is not dict:
        raise RecountError("snapshot is not an EXPERIMENT snapshot")
    provenance = cast(dict[str, object], raw_provenance)
    if provenance.get("mode") != "experiment":
        raise RecountError("snapshot is not an EXPERIMENT snapshot")
    if provenance.get("boundary_isolation") != "selection_end_only":
        raise RecountError("snapshot is missing selection-end isolation")
    raw_snapshot_bounds = provenance.get("bounds")
    if type(raw_snapshot_bounds) is not dict:
        raise RecountError("snapshot has no verified selection bounds")
    snapshot_bounds = cast(dict[str, object], raw_snapshot_bounds)
    for lottery, bound in bounds.items():
        if snapshot_bounds.get(lottery) != bound:
            raise RecountError(f"snapshot selection bound changed for {lottery}")
    rankings = cast(dict[str, object], raw_rankings)
    rows: list[dict[str, Any]] = []
    for lottery in LOTTERIES:
        for window in WINDOWS:
            name = f"{lottery}/{window}"
            items = rankings.get(name)
            if type(items) is not list:
                raise RecountError(f"required ranking is missing: {name}")
            for raw in cast(list[object], items):
                if type(raw) is not dict:
                    raise RecountError(f"invalid ranking item in {name}")
                item = cast(dict[str, Any], raw)
                if item.get("rank") is None:
                    continue
                required = (
                    "run_id",
                    "strategy_id",
                    "strategy_version",
                    "execution_version",
                    "dataset_identity",
                    "ticket_count",
                    "target_ids",
                    "successes",
                    "evaluated",
                    "warmup_excluded_count",
                )
                if any(key not in item for key in required):
                    raise RecountError(f"ranked row has incomplete identity in {name}")
                if any(type(item[key]) is not str or not item[key] for key in required[:5]):
                    raise RecountError(f"ranked row has invalid identity in {name}")
                if type(item["ticket_count"]) is not int or item["ticket_count"] < 1:
                    raise RecountError(f"ranked row has invalid ticket count in {name}")
                if any(
                    type(item[key]) is not int or item[key] < 0
                    for key in ("successes", "evaluated")
                ):
                    raise RecountError(f"ranked row has invalid aggregate counts in {name}")
                warmup_count = item["warmup_excluded_count"]
                if type(warmup_count) is not int or warmup_count < 0:
                    raise RecountError(f"ranked row has invalid warm-up count in {name}")
                raw_ids = item["target_ids"]
                if type(raw_ids) is not list or not raw_ids:
                    raise RecountError(f"ranked row has no target IDs in {name}")
                ids = [_draw_id(value, bounds[lottery]) for value in cast(list[object], raw_ids)]
                normalized = [draw_id for draw_id, _ in ids]
                if len(normalized) != len(set(normalized)):
                    raise RecountError(f"ranked row has repeated target IDs in {name}")
                if warmup_count > len(normalized):
                    raise RecountError(f"ranked row warm-up count exceeds its target IDs in {name}")
                row = dict(item)
                row.update(
                    {
                        "lottery": lottery,
                        "window": window,
                        "target_ids": normalized,
                        "warmup_ids": normalized[:warmup_count],
                        "evaluation_ids": normalized[warmup_count:],
                    }
                )
                rows.append(row)
    if not rows:
        raise RecountError("all six ranked populations are empty")
    return rows


def _chunks(values: list[str], size: int = 500) -> list[list[str]]:
    return [values[index : index + size] for index in range(0, len(values), size)]


def _read_evidence(
    replay: sqlite3.Connection,
    draws: sqlite3.Connection,
    row: dict[str, Any],
    upper_bound: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    lottery = row["lottery"]
    experiment_upper_bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
    if experiment_upper_bound is None or experiment_upper_bound != upper_bound:
        raise RecountError(
            "evidence query bound differs from the configured experiment selection end"
        )
    ids: list[str] = row["evaluation_ids"]
    cell_rows: dict[str, dict[str, Any]] = defaultdict(dict)
    for chunk in _chunks(ids):
        placeholders = ",".join("?" for _ in chunk)
        query = (
            "SELECT c.cell_identity,c.target_draw_id,c.target_draw_date,c.execution_status,"
            "c.payload_json FROM replay_backfill_run_cells rc "
            "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
            "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
            "AND c.strategy_version=? AND c.execution_version=? AND c.dataset_identity=? "
            "AND CAST(c.target_draw_id AS INTEGER) BETWEEN 1 AND ? "
            f"AND c.target_draw_id IN ({placeholders}) ORDER BY CAST(c.target_draw_id AS INTEGER)"
        )
        params = (
            row["run_id"],
            lottery,
            row["strategy_id"],
            row["strategy_version"],
            row["execution_version"],
            row["dataset_identity"],
            experiment_upper_bound,
            *chunk,
        )
        for record in replay.execute(query, params):
            draw_id = str(record["target_draw_id"])
            entry = dict(record)
            if draw_id in cell_rows:
                entry["duplicate_identity"] = True
            cell_rows[draw_id] = entry
    target_rows: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(ids):
        placeholders = ",".join("?" for _ in chunk)
        query = (
            "SELECT target_draw_id,target_draw_date,actual_main_numbers_json,"
            "actual_special_numbers_json,source_identity FROM replay_backfill_targets "
            "WHERE run_id=? AND lottery_type=? AND CAST(target_draw_id AS INTEGER) BETWEEN 1 AND ? "
            f"AND target_draw_id IN ({placeholders}) ORDER BY CAST(target_draw_id AS INTEGER)"
        )
        for record in replay.execute(
            query, (row["run_id"], lottery, experiment_upper_bound, *chunk)
        ):
            draw_id = str(record["target_draw_id"])
            if draw_id in target_rows:
                raise RecountError("duplicate replay target draw evidence")
            target_rows[draw_id] = dict(record)
    official_rows: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(ids):
        placeholders = ",".join("?" for _ in chunk)
        query = (
            "SELECT draw_number,draw_date,main_numbers_json,special_numbers_json FROM draws "
            "WHERE lottery_type=? AND CAST(draw_number AS INTEGER) BETWEEN 1 AND ? "
            f"AND draw_number IN ({placeholders}) ORDER BY CAST(draw_number AS INTEGER)"
        )
        for record in draws.execute(query, (lottery, experiment_upper_bound, *chunk)):
            draw_id = str(record["draw_number"])
            if draw_id in official_rows:
                raise RecountError("duplicate official draw evidence")
            official_rows[draw_id] = dict(record)
    return dict(cell_rows), {"targets": target_rows, "official": official_rows}


def _read_warmup_statuses(
    replay: sqlite3.Connection, row: dict[str, Any], upper_bound: int
) -> dict[str, list[str]]:
    statuses: dict[str, list[str]] = defaultdict(list)
    ids: list[str] = row["warmup_ids"]
    for chunk in _chunks(ids):
        placeholders = ",".join("?" for _ in chunk)
        query = (
            "SELECT c.target_draw_id,c.execution_status FROM replay_backfill_run_cells rc "
            "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
            "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
            "AND c.strategy_version=? AND c.execution_version=? AND c.dataset_identity=? "
            "AND CAST(c.target_draw_id AS INTEGER) BETWEEN 1 AND ? "
            f"AND c.target_draw_id IN ({placeholders})"
        )
        parameters = (
            row["run_id"],
            row["lottery"],
            row["strategy_id"],
            row["strategy_version"],
            row["execution_version"],
            row["dataset_identity"],
            upper_bound,
            *chunk,
        )
        for record in replay.execute(query, parameters):
            statuses[str(record["target_draw_id"])].append(str(record["execution_status"]))
    return dict(statuses)


def _read_tickets(connection: sqlite3.Connection, cell_id: str) -> list[Ticket]:
    rows = connection.execute(
        "SELECT ticket_position,main_numbers_json,special_numbers_json,main_hit_count,"
        "special_hit,prize_tier FROM replay_backfill_tickets "
        "WHERE cell_identity=? ORDER BY ticket_position",
        (cell_id,),
    )
    tickets: list[Ticket] = []
    for record in rows:
        position = record["ticket_position"]
        if type(position) is not int or position < 1:
            raise RecountError("ticket position must be a positive integer")
        main = _int_array(record["main_numbers_json"], "ticket main")
        special = _int_array(record["special_numbers_json"], "ticket special")
        raw_hits = record["main_hit_count"]
        if raw_hits is not None and (type(raw_hits) is not int or raw_hits < 0 or raw_hits > 6):
            raise RecountError("product main-hit count is invalid")
        main_hits = None if raw_hits is None else raw_hits
        raw_special_hit = record["special_hit"]
        if raw_special_hit is not None and (
            type(raw_special_hit) is not int or raw_special_hit not in (0, 1)
        ):
            raise RecountError("product second-zone result is invalid")
        special_hit = None if raw_special_hit is None else raw_special_hit == 1
        raw_tier = record["prize_tier"]
        if raw_tier is not None and (type(raw_tier) is not str or not raw_tier):
            raise RecountError("product prize tier must be a string or null")
        tickets.append(Ticket(position, main, special, main_hits, special_hit, raw_tier))
    if [ticket.position for ticket in tickets] != list(range(1, len(tickets) + 1)):
        raise RecountError("ticket positions are not unique contiguous one-based positions")
    return tickets


def _date(value: object, label: str) -> str:
    if type(value) is not str:
        raise RecountError(f"missing draw date: {label}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise RecountError(f"invalid ISO draw date: {label}") from exc
    if parsed.isoformat() != value:
        raise RecountError(f"noncanonical draw date: {label}")
    return value


def _period_scope_key(row: dict[str, Any], draw_id: str) -> tuple[str, ...]:
    return (
        str(row["lottery"]),
        str(row["run_id"]),
        str(row["strategy_id"]),
        str(row["strategy_version"]),
        str(row["execution_version"]),
        str(row["dataset_identity"]),
        str(row["ticket_count"]),
        draw_id,
    )


def _compare_row(
    replay: sqlite3.Connection,
    evidence: dict[str, dict[str, Any]],
    row: dict[str, Any],
    upper_bound: int,
    warmup_statuses: dict[str, list[str]],
    period_sink: Callable[[dict[str, Any]], None],
    cache: dict[tuple[str, ...], tuple[bool, bool, int]],
    reusable_periods: set[tuple[str, ...]],
) -> dict[str, Any]:
    lottery = row["lottery"]
    successes = evaluated = missing = duplicate = mismatches = computations = 0
    logical_checks = len(row["evaluation_ids"])
    warmup_mismatches = sum(
        statuses != ["NOT_ELIGIBLE"]
        for statuses in (warmup_statuses.get(draw_id, []) for draw_id in row["warmup_ids"])
    )
    for draw_id in row["warmup_ids"]:
        statuses = warmup_statuses.get(draw_id, [])
        warmup_issue = (
            ""
            if statuses == ["NOT_ELIGIBLE"]
            else "WARMUP_STATUS_MISSING"
            if not statuses
            else "WARMUP_STATUS_NOT_ELIGIBLE"
        )
        period_sink(
            {
                "lottery": lottery,
                "window": row["window"],
                "strategy_id": row["strategy_id"],
                "strategy_version": row["strategy_version"],
                "draw_id": draw_id,
                "cell_identity": "",
                "status": ";".join(statuses),
                "ticket_count": 0,
                "independent_success": "",
                "product_success": "",
                "replay_draw_date": "",
                "official_draw_date": "",
                "issues": warmup_issue,
            }
        )
    product_successes = product_evaluated = 0
    for draw_id in row["evaluation_ids"]:
        cell = evidence["cells"].get(draw_id)
        target = evidence["targets"].get(draw_id)
        official = evidence["official"].get(draw_id)
        issues: list[str] = []
        if cell is None:
            issues.append("CELL_MISSING")
        elif cell.get("duplicate_identity"):
            duplicate += 1
            issues.append("CELL_DUPLICATE")
        if target is None:
            issues.append("REPLAY_DRAW_MISSING")
        if official is None:
            issues.append("OFFICIAL_DRAW_MISSING")
        if cell is None or target is None or official is None:
            missing += 1
            mismatches += 1
            period_sink(
                {
                    "lottery": lottery,
                    "window": row["window"],
                    "strategy_id": row["strategy_id"],
                    "draw_id": draw_id,
                    "issues": ";".join(issues),
                    "independent_success": "",
                    "product_success": "",
                    "replay_draw_date": "",
                    "official_draw_date": "",
                }
            )
            continue
        _, draw_number = _draw_id(draw_id, upper_bound)
        cell_date = _date(cell["target_draw_date"], "replay cell")
        replay_date = _date(target["target_draw_date"], "replay target")
        official_date = _date(official["draw_date"], "official draw")
        if len({cell_date, replay_date, official_date}) != 1:
            issues.append("DRAW_DATE_MISMATCH")
        if not isinstance(target["source_identity"], str) or not target["source_identity"]:
            issues.append("REPLAY_DRAW_SOURCE_IDENTITY_MISSING")
        if cell["execution_status"] != "COMPLETE":
            issues.append(f"STATUS_{cell['execution_status']}")
        target_main = _int_array(target["actual_main_numbers_json"], "replay draw main")
        target_special = _int_array(target["actual_special_numbers_json"], "replay draw special")
        official_main = _int_array(official["main_numbers_json"], "official draw main")
        official_special = _int_array(official["special_numbers_json"], "official draw special")
        _validate_draw(lottery, official_main, official_special)
        if (target_main, target_special) != (official_main, official_special):
            issues.append("DRAW_NUMBERS_MISMATCH")
        tickets = _read_tickets(replay, str(cell["cell_identity"]))
        expected_count = row["ticket_count"]
        if len(tickets) != expected_count:
            issues.append("TICKET_COUNT_MISMATCH")
        independent_win = product_win = False
        valid = cell["execution_status"] == "COMPLETE" and len(tickets) == expected_count
        if valid:
            product_evaluated += 1
            period_cache_key = _period_scope_key(row, draw_id)
            cached = cache.get(period_cache_key)
            if cached is not None:
                independent_win, product_win, cached_mismatch_count = cached
                mismatches += cached_mismatch_count
                if cached_mismatch_count:
                    issues.append("CACHED_TICKET_RESULT_MISMATCH")
            else:
                ticket_mismatch_count = 0
                for ticket in tickets:
                    _validate_ticket(lottery, ticket)
                    hits, special_hit, tier = independent_ticket_prize(
                        lottery,
                        draw_number,
                        ticket.main,
                        ticket.special,
                        official_main,
                        official_special,
                    )
                    saved_tier = ticket.product_tier
                    if saved_tier is not None and saved_tier not in ALLOWED_TIERS[lottery]:
                        issues.append("INVALID_PRODUCT_PRIZE_TIER")
                        ticket_mismatch_count += 1
                    if ticket.product_main_hits is not None and ticket.product_main_hits != hits:
                        issues.append("PRODUCT_MAIN_HITS_MISMATCH")
                        ticket_mismatch_count += 1
                    if (
                        ticket.product_special_hit is not None
                        and ticket.product_special_hit != special_hit
                    ):
                        issues.append("PRODUCT_SECOND_ZONE_MISMATCH")
                        ticket_mismatch_count += 1
                    if saved_tier != tier:
                        issues.append("PRODUCT_PRIZE_TIER_MISMATCH")
                        ticket_mismatch_count += 1
                    independent_win = independent_win or tier is not None
                    product_win = product_win or saved_tier is not None
                computations += 1
                if period_cache_key in reusable_periods:
                    cache[period_cache_key] = (
                        independent_win,
                        product_win,
                        ticket_mismatch_count,
                    )
            evaluated += 1
            successes += int(independent_win)
            product_successes += int(product_win)
            if independent_win != product_win:
                issues.append("PERIOD_RESULT_MISMATCH")
        else:
            missing += 1
        if issues:
            mismatches += len(set(issues))
        period_sink(
            {
                "lottery": lottery,
                "window": row["window"],
                "strategy_id": row["strategy_id"],
                "strategy_version": row["strategy_version"],
                "draw_id": draw_id,
                "cell_identity": cell["cell_identity"],
                "status": cell["execution_status"],
                "ticket_count": len(tickets),
                "independent_success": int(independent_win) if valid else "",
                "product_success": int(product_win) if valid else "",
                "replay_draw_date": replay_date,
                "official_draw_date": official_date,
                "issues": ";".join(sorted(set(issues))),
            }
        )
    rate = successes / evaluated if evaluated else None
    product_rate = product_successes / product_evaluated if product_evaluated else None
    official_rate = cast(int | float | None, row.get("rate"))
    rate_diff = None
    if (
        isinstance(official_rate, (int, float))
        and not isinstance(official_rate, bool)
        and rate is not None
    ):
        rate_diff = abs(rate - cast(float, official_rate))
        if rate_diff > 1e-12:
            mismatches += 1
    else:
        mismatches += 1
    if successes != row["successes"] or evaluated != row["evaluated"]:
        mismatches += 1
    if product_successes != row["successes"] or product_evaluated != row["evaluated"]:
        mismatches += 1
    return {
        "lottery": lottery,
        "window": row["window"],
        "rank": row["rank"],
        "run_id": row["run_id"],
        "strategy_id": row["strategy_id"],
        "strategy_version": row["strategy_version"],
        "execution_version": row["execution_version"],
        "dataset_identity": row["dataset_identity"],
        "ticket_count": row["ticket_count"],
        "independent_successes": successes,
        "product_successes": product_successes,
        "official_successes": row["successes"],
        "independent_evaluated": evaluated,
        "product_evaluated": product_evaluated,
        "official_evaluated": row["evaluated"],
        "independent_rate": rate,
        "product_rate": product_rate,
        "official_rate": official_rate,
        "rate_abs_diff": rate_diff,
        "logical_period_checks": logical_checks,
        "actual_period_calculations": computations,
        "cache_reused_periods": logical_checks - computations,
        "warmup_excluded_periods": len(row["warmup_ids"]),
        "warmup_status_mismatches": warmup_mismatches,
        "missing_periods": missing,
        "duplicate_periods": duplicate,
        "mismatch_count": mismatches + warmup_mismatches,
    }


def recount(
    replay_db: Path,
    draw_db: Path,
    snapshot_path: Path,
    boundaries_path: Path,
    output_dir: Path,
    holder: str,
) -> int:
    started = time.perf_counter()
    bounds = _selection_bounds(boundaries_path)
    replay_clone = validate_managed_clone(
        replay_db, CANONICAL_MAIN_ROOT / "data/databases/replay-backfill.sqlite3", holder
    )
    draw_clone = validate_managed_clone(
        draw_db, CANONICAL_MAIN_ROOT / "data/databases/lottolab.db", holder
    )
    rows = _reference_rows(snapshot_path, bounds)
    output_dir.mkdir(parents=True, exist_ok=True)
    result_rows: list[dict[str, Any]] = []
    cache: dict[tuple[str, ...], tuple[bool, bool, int]] = {}
    reusable_periods = {
        _period_scope_key(row, draw_id)
        for row in rows
        if row["window"] == "RECENT_50"
        for draw_id in row["evaluation_ids"]
    }
    replay = _sqlite_readonly(replay_clone)
    draws = _sqlite_readonly(draw_clone)
    try:
        with (output_dir / "periods.csv").open(
            "w", encoding="utf-8-sig", newline=""
        ) as period_stream:
            period_fields: list[str] = [str(field) for field in PERIOD_FIELDS]
            period_writer: csv.DictWriter[str] = csv.DictWriter(
                period_stream, fieldnames=period_fields
            )
            period_writer.writeheader()

            def emit_period(period: dict[str, Any]) -> None:
                period_writer.writerow(period)

            for row in rows:
                evidence_cells, evidence_draws = _read_evidence(
                    replay, draws, row, bounds[row["lottery"]]
                )
                evidence = {"cells": evidence_cells, **evidence_draws}
                warmup_statuses = _read_warmup_statuses(replay, row, bounds[row["lottery"]])
                result_rows.append(
                    _compare_row(
                        replay,
                        evidence,
                        row,
                        bounds[row["lottery"]],
                        warmup_statuses,
                        emit_period,
                        cache,
                        reusable_periods,
                    )
                )
    finally:
        replay.close()
        draws.close()
    result_rows.sort(key=lambda item: (item["lottery"], item["window"], item["rank"]))
    mismatches = [
        item
        for item in result_rows
        if item["mismatch_count"] or item["missing_periods"] or item["duplicate_periods"]
    ]
    _write_csv(output_dir / "recount.csv", result_rows)
    (output_dir / "mismatches.json").write_text(
        json.dumps(_json_roundtrip(mismatches), ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_bytes = int(peak if sys.platform == "darwin" else peak * 1024)
    provenance = {
        "snapshot": str(snapshot_path.resolve()),
        "snapshot_sha256": _sha256_file(snapshot_path),
        "selection_bounds": bounds,
        "database_clones": {
            "replay": {
                "path": str(replay_clone),
                "size_bytes": replay_clone.stat().st_size,
                **_clone_source_identity(replay_clone),
            },
            "draws": {
                "path": str(draw_clone),
                "size_bytes": draw_clone.stat().st_size,
                **_clone_source_identity(draw_clone),
            },
        },
        "tool_sha256": _sha256_file(Path(__file__).resolve()),
        "ranked_rows": len(result_rows),
        "period_rows": sum(
            item["logical_period_checks"] + item["warmup_excluded_periods"] for item in result_rows
        ),
        "peak_rss_bytes": peak_bytes,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "logical_period_checks": sum(item["logical_period_checks"] for item in result_rows),
        "actual_period_calculations": sum(
            item["actual_period_calculations"] for item in result_rows
        ),
        "cache_reused_periods": sum(item["cache_reused_periods"] for item in result_rows),
        "missing_periods": sum(item["missing_periods"] for item in result_rows),
        "duplicate_periods": sum(item["duplicate_periods"] for item in result_rows),
        "mismatch_rows": len(mismatches),
    }
    (output_dir / "provenance.json").write_text(
        json.dumps(_json_roundtrip(provenance), ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps(provenance, ensure_ascii=False, sort_keys=True))
    return (
        0
        if len(result_rows) > 0
        and not mismatches
        and len({(r["lottery"], r["window"]) for r in result_rows}) == 6
        else 1
    )


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    fields: list[str] = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    if not fields:
        path.write_text("\n", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _clone_source_identity(path: Path) -> dict[str, object]:
    try:
        raw_record: object = json.loads(Path(f"{path}.holder.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RecountError("managed clone holder identity became unavailable") from exc
    if type(raw_record) is not dict:
        raise RecountError("managed clone holder identity became invalid")
    record = cast(dict[str, object], raw_record)
    return {
        "source_path": record.get("source_path"),
        "source_size_bytes": record.get("source_size_bytes"),
        "source_change_counter": record.get("source_change_counter"),
        "source_page_count": record.get("source_page_count"),
        "verification_mode": record.get("verification_mode"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "Independent prize recount").splitlines()[0]
    )
    parser.add_argument("--replay-db", type=Path, required=True)
    parser.add_argument("--draw-db", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument(
        "--boundaries", type=Path, default=PROJECT_ROOT / "config/holdout_boundaries.json"
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--holder", required=True)
    args = parser.parse_args(argv)
    try:
        return recount(
            args.replay_db,
            args.draw_db,
            args.snapshot,
            args.boundaries,
            args.output_dir,
            args.holder,
        )
    except (OSError, sqlite3.Error, RecountError, ValueError) as exc:
        print(f"RECOUNT REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
