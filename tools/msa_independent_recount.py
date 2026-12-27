#!/usr/bin/env python3
"""Independently recount staged replay rankings from raw tickets and draws.

The recount uses the Python standard library and reads its input database
through SQLite's immutable read-only URI. It imports only the shared official
tool version guard from project code, never project scoring or ranking code.
When requested, official reference rows are produced by a separate
``msa_independent_recount_reference.py`` process.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

if __package__:
    from . import msa_main_freshness
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools import msa_main_freshness

LOTTERIES = {"BIG_LOTTO", "DAILY_539", "POWER_LOTTO"}
PROJECT_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_MAIN_ROOT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")


class RecountError(ValueError):
    """Input is invalid or cannot be safely compared."""


@dataclass(frozen=True)
class Ticket:
    position: int
    main: tuple[int, ...]
    special: tuple[int, ...]


@dataclass(frozen=True)
class PeriodResult:
    draw_id: str
    status: str
    ticket_count: int
    expected_ticket_count: int | None
    success: bool | None
    main_numbers: tuple[int, ...] | None
    special_numbers: tuple[int, ...] | None
    ticket_faces: tuple[dict[str, Any], ...]
    evidence_fingerprint: str | None
    issues: tuple[str, ...]


@dataclass(frozen=True)
class StrategyResult:
    key: str
    row: dict[str, Any]
    periods: tuple[PeriodResult, ...]
    recounted_successes: int
    recounted_evaluated: int
    missing_periods: int
    missing_tickets: int
    extra_tickets: int
    evidence_conflicts: int


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _json_roundtrip(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))


def draw_upper_bound(selection_end: int) -> int:
    """Validate the cutoff supplied by the separate selection-boundary gate."""
    if selection_end <= 0:
        raise RecountError("invalid selection boundary")
    return selection_end


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _sqlite_read_only(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(str(path), safe='/')}?mode=ro&immutable=1"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.execute("PRAGMA query_only=ON")
    connection.row_factory = sqlite3.Row
    return connection


def validate_database_path(path: Path, project_root: Path | None = None) -> Path:
    try:
        resolved = path.expanduser().resolve(strict=True)
    except OSError as exc:
        raise RecountError("input database does not exist or cannot be resolved") from exc
    if not resolved.is_file():
        raise RecountError("input must be a database file")
    if any(Path(f"{resolved}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        raise RecountError("input database has SQLite sidecars; use a checkpointed read-only copy")
    roots = [project_root or PROJECT_ROOT]
    if project_root is None:
        roots.append(CANONICAL_MAIN_ROOT)
    for root in roots:
        protected_data = (root / "data").resolve()
        if resolved == protected_data or protected_data in resolved.parents:
            raise RecountError("direct reads from the project data directory are refused")
    return resolved


def _int_array(value: object, label: str) -> tuple[int, ...]:
    try:
        parsed: object = json.loads(value) if isinstance(value, str) else value
    except json.JSONDecodeError as exc:
        raise RecountError(f"invalid number array in {label}") from exc
    if not isinstance(parsed, list):
        raise RecountError(f"invalid number array in {label}")
    values = cast(list[object], parsed)
    if any(type(number) is not int or number <= 0 for number in values):
        raise RecountError(f"invalid number array in {label}")
    typed_values = [cast(int, number) for number in values]
    if len(set(typed_values)) != len(typed_values):
        raise RecountError(f"invalid number array in {label}")
    return tuple(typed_values)


def score_period(
    lottery: str,
    draw_id: int,
    tickets: list[Ticket],
    draw_main: tuple[int, ...],
    draw_special: tuple[int, ...],
) -> tuple[bool, list[dict[str, Any]]]:
    """Score from ticket and draw arrays only; persisted hit columns are ignored."""
    main_count = 5 if lottery == "DAILY_539" else 6
    if len(draw_main) != main_count or any(len(ticket.main) != main_count for ticket in tickets):
        raise RecountError("raw main-number count is invalid")
    if lottery in {"BIG_LOTTO", "POWER_LOTTO"} and len(draw_special) != 1:
        raise RecountError("raw special-number count is invalid")
    if lottery == "POWER_LOTTO" and any(len(ticket.special) != 1 for ticket in tickets):
        raise RecountError("raw Power Lotto ticket special-number count is invalid")
    faces: list[dict[str, Any]] = []
    draw_main_set = set(draw_main)
    for ticket in tickets:
        main_hits = len(set(ticket.main) & draw_main_set)
        special_hit = False
        if lottery == "BIG_LOTTO":
            special_hit = bool(draw_special and draw_special[0] in ticket.main)
            won = main_hits >= 3 or (draw_id >= 103000081 and main_hits >= 2 and special_hit)
        elif lottery == "DAILY_539":
            won = main_hits >= 2
        elif lottery == "POWER_LOTTO":
            special_hit = bool(
                ticket.special and draw_special and ticket.special[0] == draw_special[0]
            )
            won = main_hits >= 3 or (main_hits >= 1 and special_hit)
        else:
            raise RecountError(f"unsupported lottery type: {lottery}")
        faces.append(
            {
                "position": ticket.position,
                "main": list(ticket.main),
                "special": list(ticket.special),
                "main_hits_recounted": main_hits,
                "special_hit_recounted": special_hit,
                "success_recounted": won,
            }
        )
    return any(face["success_recounted"] for face in faces), faces


def snapshot_reference_rows(paths: list[Path], cutoffs: dict[str, int]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw_path in paths:
        path = raw_path.resolve(strict=True)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RecountError(f"cannot read reference snapshot {path.name}") from exc
        rankings: object = payload.get("rankings")
        if not isinstance(rankings, dict):
            raise RecountError(f"snapshot has no rankings map: {path.name}")
        ranking_map = cast(dict[object, object], rankings)
        found = False
        for window_key, candidates in ranking_map.items():
            parts = window_key.split("/", 1) if isinstance(window_key, str) else []
            if len(parts) != 2 or parts[1] != "FULL" or parts[0] not in LOTTERIES:
                continue
            found = True
            if not isinstance(candidates, list):
                raise RecountError(f"invalid FULL ranking rows in {path.name}")
            for raw_item in cast(list[object], candidates):
                if not isinstance(raw_item, dict):
                    continue
                item = cast(dict[str, Any], raw_item)
                if item.get("rank") is None:
                    continue
                rows.append(_normalize_reference_row(parts[0], item, cutoffs))
        if not found:
            raise RecountError(f"snapshot has no supported FULL ranking: {path.name}")
    return rows


def _normalize_reference_row(
    lottery: str, item: dict[str, Any], cutoffs: dict[str, int]
) -> dict[str, Any]:
    if lottery not in LOTTERIES:
        raise RecountError("reference contains an unsupported lottery")
    target_ids = item.get("target_ids")
    if (
        not isinstance(target_ids, list)
        or not target_ids
        or any(
            not isinstance(draw_id, (str, int)) or str(draw_id).strip() == ""
            for draw_id in cast(list[object], target_ids)
        )
    ):
        raise RecountError("reference row has no valid target draw IDs")
    normalized_ids = [str(draw_id) for draw_id in cast(list[object], target_ids)]
    try:
        has_late_draw = any(int(draw_id) > cutoffs[lottery] for draw_id in normalized_ids)
    except ValueError as exc:
        raise RecountError("reference contains a nonnumeric draw ID") from exc
    if has_late_draw:
        raise RecountError(
            "reference includes a draw after the selection boundary; draw evidence withheld"
        )
    if len(normalized_ids) != len(set(normalized_ids)):
        raise RecountError("reference contains duplicate target draw IDs")
    required = ("run_id", "strategy_id", "strategy_version", "successes", "evaluated")
    if any(not isinstance(item.get(key), str) or not item[key] for key in required[:3]):
        raise RecountError("reference row has incomplete strategy identity")
    if any(type(item.get(key)) is not int or item[key] < 0 for key in required[3:]):
        raise RecountError("reference row has invalid success or evaluation counts")
    ticket_count = item.get("ticket_count")
    if ticket_count is not None and (type(ticket_count) is not int or ticket_count < 1):
        raise RecountError("reference row has invalid ticket count")
    return {
        "lottery": lottery,
        "run_id": item["run_id"],
        "strategy_id": item["strategy_id"],
        "strategy_version": item["strategy_version"],
        "execution_version": item.get("execution_version"),
        "dataset_identity": item.get("dataset_identity"),
        "rank": item.get("rank"),
        "scope_status": item.get("scope_status"),
        "target_ids": normalized_ids,
        "ticket_count": ticket_count,
        "reference_successes": item["successes"],
        "reference_evaluated": item["evaluated"],
    }


def read_reference_payload(
    database: Path,
    output_path: Path,
    *,
    include_ranking: bool,
    cutoff_config: Path | None,
    python: Path = Path(sys.executable),
) -> dict[str, Any]:
    helper = Path(__file__).resolve().with_name("msa_independent_recount_reference.py")
    command = [
        str(python),
        "-B",
        str(helper),
        "--database",
        str(database),
        "--output-json",
        str(output_path),
    ]
    if include_ranking:
        command.append("--include-ranking")
    if cutoff_config is not None:
        command.extend(["--cutoff-config", str(cutoff_config)])
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        detail = completed.stderr.strip().splitlines()
        message = (
            detail[-1] if detail else f"official reference process exited {completed.returncode}"
        )
        raise RecountError(f"official ranking reference failed: {message}")
    try:
        payload = json.loads(output_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RecountError("reference process did not produce valid JSON") from exc
    if payload.get("schema_version") != 1 or not isinstance(payload.get("cutoffs"), dict):
        raise RecountError("reference process output has an unsupported shape")
    if include_ranking and not isinstance(payload.get("rows"), list):
        raise RecountError("official reference process omitted ranking rows")
    raw_cutoffs = payload["cutoffs"]
    cutoffs = {lottery: raw_cutoffs.get(lottery) for lottery in LOTTERIES}
    if any(type(value) is not int or value <= 0 for value in cutoffs.values()):
        raise RecountError("reference process returned invalid selection boundaries")
    payload["cutoffs"] = cutoffs
    return payload


def _strategy_key(row: dict[str, Any]) -> str:
    identity = [
        row["lottery"],
        row["run_id"],
        row["strategy_id"],
        row["strategy_version"],
        row.get("execution_version"),
        row.get("dataset_identity"),
        row.get("ticket_count"),
        row["target_ids"],
    ]
    return hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _cohort_base_key(row: dict[str, Any]) -> tuple[object, ...]:
    return (
        row["lottery"],
        row["run_id"],
        row["strategy_id"],
        row["strategy_version"],
        row.get("execution_version"),
        row.get("dataset_identity"),
    )


def _drop_redundant_untyped_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ticket_counts_by_base: dict[tuple[object, ...], set[int]] = {}
    for row in rows:
        ticket_count = row.get("ticket_count")
        if type(ticket_count) is int:
            ticket_counts_by_base.setdefault(_cohort_base_key(row), set()).add(ticket_count)
    return [
        row
        for row in rows
        if not (
            row.get("ticket_count") is None
            and ticket_counts_by_base.get(_cohort_base_key(row))
            and row["reference_successes"] == 0
            and row["reference_evaluated"] == 0
        )
    ]


def _load_ticket_rows(
    connection: sqlite3.Connection, cell_ids: list[str]
) -> dict[str, list[Ticket]]:
    found: dict[str, list[Ticket]] = {}
    chunk_size = 800
    for offset in range(0, len(cell_ids), chunk_size):
        chunk = cell_ids[offset : offset + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        sql = (
            "SELECT cell_identity,ticket_position,main_numbers_json,special_numbers_json "
            f"FROM replay_backfill_tickets WHERE cell_identity IN ({placeholders}) "
            "ORDER BY cell_identity,ticket_position"
        )
        for item in connection.execute(sql, chunk):
            cell_id = str(item["cell_identity"])
            main = _int_array(item["main_numbers_json"], "ticket main numbers")
            special = _int_array(item["special_numbers_json"], "ticket special numbers")
            found.setdefault(cell_id, []).append(
                Ticket(int(item["ticket_position"]), main, special)
            )
    return found


def _check_post_boundary_cells(
    connection: sqlite3.Connection, row: dict[str, Any], cutoff: int
) -> None:
    sql = (
        "SELECT 1 FROM replay_backfill_run_cells rc "
        "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
        "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
        "AND c.strategy_version=? AND CAST(c.target_draw_id AS INTEGER)>? "
    )
    parameters: list[Any] = [
        row["run_id"],
        row["lottery"],
        row["strategy_id"],
        row["strategy_version"],
        cutoff,
    ]
    if row.get("execution_version") is not None:
        sql += " AND c.execution_version=?"
        parameters.append(row["execution_version"])
    if row.get("dataset_identity") is not None:
        sql += " AND c.dataset_identity=?"
        parameters.append(row["dataset_identity"])
    sql += " LIMIT 1"
    if connection.execute(sql, parameters).fetchone() is not None:
        raise RecountError(
            "input strategy contains a draw after the selection boundary; draw evidence withheld"
        )


def recount_one(
    database: Path,
    row: dict[str, Any],
    cutoff: int,
    peer_ticket_counts: frozenset[int] = frozenset(),
) -> StrategyResult:
    lottery = row["lottery"]
    target_ids: list[str] = row["target_ids"]
    for draw_id in target_ids:
        try:
            is_late_draw = int(draw_id) > cutoff
        except ValueError as exc:
            raise RecountError("reference contains a nonnumeric draw ID") from exc
        if is_late_draw:
            raise RecountError(
                "reference includes a draw after the selection boundary; draw evidence withheld"
            )
    connection = _sqlite_read_only(database)
    try:
        _check_post_boundary_cells(connection, row, cutoff)
        cell_ids_by_draw: dict[str, list[tuple[str, str]]] = {draw_id: [] for draw_id in target_ids}
        for offset in range(0, len(target_ids), 800):
            chunk = target_ids[offset : offset + 800]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                "SELECT c.target_draw_id,c.cell_identity,c.execution_status "
                "FROM replay_backfill_run_cells rc "
                "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
                "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
                "AND c.strategy_version=? "
                "AND CAST(c.target_draw_id AS INTEGER)<=? "
                f"AND c.target_draw_id IN ({placeholders})"
            )
            parameters: list[Any] = [
                row["run_id"],
                lottery,
                row["strategy_id"],
                row["strategy_version"],
                cutoff,
                *chunk,
            ]
            if row.get("execution_version") is not None:
                sql += " AND c.execution_version=?"
                parameters.append(row["execution_version"])
            if row.get("dataset_identity") is not None:
                sql += " AND c.dataset_identity=?"
                parameters.append(row["dataset_identity"])
            for item in connection.execute(sql, parameters):
                cell_ids_by_draw[str(item["target_draw_id"])].append(
                    (str(item["cell_identity"]), str(item["execution_status"]))
                )
        cell_ids = sorted({cell_id for cells in cell_ids_by_draw.values() for cell_id, _ in cells})
        tickets = _load_ticket_rows(connection, cell_ids)
        targets_by_draw: dict[str, sqlite3.Row] = {}
        target_sql = (
            "SELECT target_draw_id,target_draw_date,actual_main_numbers_json,"
            "actual_special_numbers_json,source_identity FROM replay_backfill_targets "
            "WHERE run_id=? AND CAST(target_draw_id AS INTEGER)>=1 "
            "AND CAST(target_draw_id AS INTEGER)<=?"
        )
        wanted_draws = set(target_ids)
        for item in connection.execute(
            target_sql, (row["run_id"], draw_upper_bound(cutoff))
        ):
            draw_id = str(item["target_draw_id"])
            if draw_id in wanted_draws:
                targets_by_draw[draw_id] = item
        period_results: list[PeriodResult] = []
        recounted_successes = 0
        recounted_evaluated = 0
        missing_periods = 0
        missing_tickets = 0
        extra_tickets = 0
        for draw_id in target_ids:
            cells = cell_ids_by_draw[draw_id]
            issues: list[str] = []
            period_missing = len(cells) != 1
            if period_missing:
                issues.append("CELL_MISSING")
            elif len(cells) > 1:
                issues.append("DUPLICATE_CELL")
            selected = cells[0] if len(cells) == 1 else None
            target = targets_by_draw.get(draw_id)
            if target is None:
                period_missing = True
                issues.append("DRAW_EVIDENCE_MISSING")
                missing_periods += int(period_missing)
                period_results.append(
                    PeriodResult(
                        draw_id,
                        selected[1] if selected else "MISSING",
                        0,
                        row.get("ticket_count"),
                        None,
                        None,
                        None,
                        (),
                        None,
                        tuple(issues),
                    )
                )
                continue
            missing_periods += int(period_missing)
            draw_main = _int_array(target["actual_main_numbers_json"], "draw main numbers")
            draw_special = _int_array(target["actual_special_numbers_json"], "draw special numbers")
            target_status = selected[1] if selected else "MISSING"
            period_tickets = tickets.get(selected[0], []) if selected else []
            expected = row.get("ticket_count")
            matches_cohort = expected is None or len(period_tickets) == expected
            if target_status == "COMPLETE" and expected is not None and not matches_cohort:
                if len(period_tickets) in peer_ticket_counts:
                    issues.append("OTHER_TICKET_COUNT_COHORT")
                elif len(period_tickets) < expected:
                    missing_tickets += expected - len(period_tickets)
                    issues.append("TICKET_MISSING")
                else:
                    extra_tickets += len(period_tickets) - expected
                    issues.append("TICKET_EXTRA")
            is_evaluated = (
                target_status == "COMPLETE" and bool(period_tickets) and matches_cohort
            )
            success: bool | None = None
            faces: list[dict[str, Any]] = []
            if is_evaluated:
                success, faces = score_period(
                    lottery, int(draw_id), period_tickets, draw_main, draw_special
                )
                recounted_evaluated += 1
                recounted_successes += int(success)
            evidence_data = [
                str(target["target_draw_date"]),
                draw_main,
                draw_special,
                str(target["source_identity"]),
            ]
            evidence_fingerprint = hashlib.sha256(
                json.dumps(evidence_data, ensure_ascii=False, separators=(",", ":")).encode()
            ).hexdigest()
            period_results.append(
                PeriodResult(
                    draw_id,
                    target_status,
                    len(period_tickets),
                    expected,
                    success,
                    draw_main,
                    draw_special,
                    tuple(faces),
                    evidence_fingerprint,
                    tuple(sorted(set(issues))),
                )
            )
    finally:
        connection.close()
    conflict_keys: dict[tuple[str, str], set[str]] = {}
    dataset_identity = row.get("dataset_identity")
    if isinstance(dataset_identity, str):
        for period in period_results:
            if period.evidence_fingerprint is not None:
                conflict_keys.setdefault((dataset_identity, period.draw_id), set()).add(
                    period.evidence_fingerprint
                )
    evidence_conflicts = sum(len(fingerprints) > 1 for fingerprints in conflict_keys.values())
    return StrategyResult(
        _strategy_key(row),
        row,
        tuple(period_results),
        recounted_successes,
        recounted_evaluated,
        missing_periods,
        missing_tickets,
        extra_tickets,
        evidence_conflicts,
    )


def _result_schema(connection: sqlite3.Connection, identity: dict[str, Any]) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS strategy_results(
            row_key TEXT PRIMARY KEY, lottery TEXT NOT NULL, run_id TEXT NOT NULL,
            strategy_id TEXT NOT NULL,strategy_version TEXT NOT NULL,execution_version TEXT,
            dataset_identity TEXT,rank INTEGER,ticket_count INTEGER,
            reference_successes INTEGER NOT NULL,
            reference_evaluated INTEGER NOT NULL,recounted_successes INTEGER NOT NULL,
            recounted_evaluated INTEGER NOT NULL,missing_periods INTEGER NOT NULL,
            missing_tickets INTEGER NOT NULL,extra_tickets INTEGER NOT NULL,
            evidence_conflicts INTEGER NOT NULL,
            completed INTEGER NOT NULL,error TEXT
        );
        CREATE TABLE IF NOT EXISTS period_results(
            row_key TEXT NOT NULL,draw_id TEXT NOT NULL,status TEXT NOT NULL,
            ticket_count INTEGER NOT NULL,expected_ticket_count INTEGER,
            success INTEGER,draw_main_json TEXT,draw_special_json TEXT,
            ticket_faces_json TEXT NOT NULL,
            evidence_fingerprint TEXT,issues_json TEXT NOT NULL,
            PRIMARY KEY(row_key,draw_id)
        );
        """
    )
    existing = dict(connection.execute("SELECT key,value FROM meta"))
    serialized = _json_roundtrip(identity)
    for key, value in serialized.items():
        text_value = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if key in existing and existing[key] != text_value:
            raise RecountError(
                "output directory belongs to a different input or reference; "
                "use a new output directory"
            )
        connection.execute("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", (key, text_value))
    connection.commit()


def _store_result(connection: sqlite3.Connection, result: StrategyResult) -> None:
    row = result.row
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("DELETE FROM period_results WHERE row_key=?", (result.key,))
    connection.execute(
        """INSERT OR REPLACE INTO strategy_results VALUES
        (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)""",
        (
            result.key,
            row["lottery"],
            row["run_id"],
            row["strategy_id"],
            row["strategy_version"],
            row.get("execution_version"),
            row.get("dataset_identity"),
            row.get("rank"),
            row.get("ticket_count"),
            row["reference_successes"],
            row["reference_evaluated"],
            result.recounted_successes,
            result.recounted_evaluated,
            result.missing_periods,
            result.missing_tickets,
            result.extra_tickets,
            result.evidence_conflicts,
            1,
        ),
    )
    for period in result.periods:
        connection.execute(
            "INSERT OR REPLACE INTO period_results VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                result.key,
                period.draw_id,
                period.status,
                period.ticket_count,
                period.expected_ticket_count,
                None if period.success is None else int(period.success),
                json.dumps(period.main_numbers, separators=(",", ":"))
                if period.main_numbers is not None
                else None,
                json.dumps(period.special_numbers, separators=(",", ":"))
                if period.special_numbers is not None
                else None,
                json.dumps(period.ticket_faces, ensure_ascii=False, separators=(",", ":")),
                period.evidence_fingerprint,
                json.dumps(period.issues, ensure_ascii=False, separators=(",", ":")),
            ),
        )
    connection.commit()


def _write_csvs(connection: sqlite3.Connection, output_dir: Path) -> tuple[int, int]:
    results_path = output_dir / "results.csv"
    cursor = connection.execute(
        "SELECT lottery,run_id,strategy_id,strategy_version,execution_version,"
        "dataset_identity,rank,ticket_count,"
        "reference_successes,reference_evaluated,recounted_successes,recounted_evaluated,missing_periods,"
        "missing_tickets,extra_tickets,evidence_conflicts,completed,error "
        "FROM strategy_results ORDER BY lottery,rank,strategy_id,strategy_version,run_id"
    )
    with results_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([item[0] for item in cursor.description or []])
        writer.writerows(cursor.fetchall())
    differences_path = output_dir / "differences.csv"
    period_rows = connection.execute(
        "SELECT s.lottery,s.run_id,s.strategy_id,s.strategy_version,s.rank,s.reference_successes,"
        "s.reference_evaluated,s.recounted_successes,s.recounted_evaluated,s.missing_periods,"
        "s.missing_tickets,s.extra_tickets,s.evidence_conflicts,"
        "s.ticket_count,p.draw_id,p.status,p.success,"
        "p.draw_main_json,p.draw_special_json,p.ticket_faces_json,p.issues_json "
        "FROM strategy_results s JOIN period_results p USING(row_key) "
        "WHERE s.completed=0 OR s.reference_successes<>s.recounted_successes "
        "OR s.reference_evaluated<>s.recounted_evaluated OR s.missing_periods>0 "
        "OR s.missing_tickets>0 OR s.extra_tickets>0 OR s.evidence_conflicts>0 "
        "ORDER BY s.lottery,s.strategy_id,s.strategy_version,p.draw_id"
    )
    with differences_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([item[0] for item in period_rows.description or []])
        writer.writerows(period_rows.fetchall())
    total = int(connection.execute("SELECT count(*) FROM strategy_results").fetchone()[0])
    incomplete = int(
        connection.execute("SELECT count(*) FROM strategy_results WHERE completed=0").fetchone()[0]
    )
    return total, incomplete


def _apply_evidence_conflicts(connection: sqlite3.Connection) -> None:
    connection.execute("UPDATE strategy_results SET evidence_conflicts=0")
    conflicts = connection.execute(
        "SELECT s.dataset_identity,p.draw_id FROM strategy_results s "
        "JOIN period_results p USING(row_key) "
        "WHERE s.dataset_identity IS NOT NULL AND p.evidence_fingerprint IS NOT NULL "
        "GROUP BY s.dataset_identity,p.draw_id "
        "HAVING count(DISTINCT p.evidence_fingerprint)>1"
    ).fetchall()
    for dataset_identity, draw_id in conflicts:
        keys = connection.execute(
            "SELECT s.row_key FROM strategy_results s JOIN period_results p USING(row_key) "
            "WHERE s.dataset_identity=? AND p.draw_id=? AND p.evidence_fingerprint IS NOT NULL",
            (dataset_identity, draw_id),
        ).fetchall()
        for (row_key,) in keys:
            connection.execute(
                "UPDATE strategy_results SET evidence_conflicts=evidence_conflicts+1 "
                "WHERE row_key=?",
                (row_key,),
            )
    connection.commit()


def _write_summary(
    connection: sqlite3.Connection, output_dir: Path, elapsed: float, reference: str
) -> None:
    rows = connection.execute(
        "SELECT lottery,count(*),sum(reference_successes<>recounted_successes),"
        "sum(reference_evaluated<>recounted_evaluated),sum(missing_periods),sum(missing_tickets),"
        "sum(extra_tickets),sum(evidence_conflicts),sum(completed=0) "
        "FROM strategy_results GROUP BY lottery ORDER BY lottery"
    ).fetchall()
    total, incomplete = _write_csvs(connection, output_dir)
    different = int(
        connection.execute(
            "SELECT count(*) FROM strategy_results WHERE completed=0 "
            "OR reference_successes<>recounted_successes "
            "OR reference_evaluated<>recounted_evaluated "
            "OR missing_periods>0 OR missing_tickets>0 OR extra_tickets>0 OR evidence_conflicts>0"
        ).fetchone()[0]
    )
    state = "INCOMPLETE" if incomplete else ("DIFFERENCES" if different else "MATCH")
    lines = [
        "# Independent recount summary",
        "",
        f"State: **{state}**",
        f"Reference: {reference}",
        f"Completed strategy rows: {total - incomplete}/{total}",
        f"Elapsed: {elapsed:.1f} seconds",
        "",
        "| 彩種 | 策略列 | 成功數差異列 | 評估數差異列 | 缺期 | 缺票 | 多票 | "
        "開獎證據衝突 | 未完成 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(str(value or 0) for value in row) + " |")
    lines.extend(
        [
            "",
            "`results.csv` contains one row per reference strategy cohort. `differences.csv` "
            "contains period IDs, raw ticket faces, raw winning numbers, recount decisions, "
            "reference totals, and issue labels for rows that do not match.",
            "",
        ]
    )
    (output_dir / "summary.md").write_text("\n".join(lines), encoding="utf-8")


def _append_progress(path: Path, message: str) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"{_now()} {message}\n")
        stream.flush()


def _elapsed_since_first_start(connection: sqlite3.Connection) -> float:
    started_value = connection.execute(
        "SELECT value FROM meta WHERE key='first_started_at'"
    ).fetchone()
    if started_value is None:
        raise RecountError("resume metadata has no first start time")
    started_at = datetime.fromisoformat(json.loads(str(started_value[0])))
    return max(0.0, (datetime.now(UTC) - started_at).total_seconds())


def run(args: argparse.Namespace) -> int:
    database = validate_database_path(args.database)
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    if args.workers < 1 or args.workers > 3:
        raise RecountError("--workers must be between 1 and 3")
    if bool(args.official_reference) == bool(args.reference_snapshot):
        raise RecountError(
            "choose exactly one reference source: --official-reference or --reference-snapshot"
        )
    if args.official_reference:
        reference_file = output_dir / "official-reference.json"
        reference_payload = read_reference_payload(
            database,
            reference_file,
            include_ranking=True,
            cutoff_config=args.cutoff_config,
        )
        cutoffs = cast(dict[str, int], reference_payload["cutoffs"])
        raw_rows = cast(list[dict[str, Any]], reference_payload["rows"])
        rows = [
            _normalize_reference_row(str(row.get("lottery", "")), row, cutoffs) for row in raw_rows
        ]
        reference_label = f"official ranking subprocess: {reference_file.name}"
    else:
        reference_file = output_dir / "selection-boundaries.json"
        reference_payload = read_reference_payload(
            database,
            reference_file,
            include_ranking=False,
            cutoff_config=args.cutoff_config,
        )
        cutoffs = cast(dict[str, int], reference_payload["cutoffs"])
        rows = snapshot_reference_rows(args.reference_snapshot, cutoffs)
        reference_label = ", ".join(path.name for path in args.reference_snapshot)
    rows = _drop_redundant_untyped_rows(rows)
    reference_snapshots = cast(list[Path] | None, args.reference_snapshot)
    if args.strategy:
        wanted = set(args.strategy)
        rows = [row for row in rows if row["strategy_id"] in wanted]
        missing = wanted - {row["strategy_id"] for row in rows}
        if missing:
            raise RecountError("requested strategy was not found in the reference source")
    if not rows:
        raise RecountError("reference contains no strategy rows to recount")
    row_keys = [_strategy_key(row) for row in rows]
    if len(row_keys) != len(set(row_keys)):
        raise RecountError("reference contains duplicate strategy cohorts")
    peer_ticket_counts: dict[tuple[object, ...], frozenset[int]] = {}
    mutable_ticket_counts: dict[tuple[object, ...], set[int]] = {}
    for row in rows:
        ticket_count = row.get("ticket_count")
        if type(ticket_count) is int:
            mutable_ticket_counts.setdefault(_cohort_base_key(row), set()).add(ticket_count)
    peer_ticket_counts = {
        key: frozenset(counts) for key, counts in mutable_ticket_counts.items()
    }
    stat_before = database.stat()
    identity = {
        "database": str(database),
        "database_size": stat_before.st_size,
        "database_mtime_ns": stat_before.st_mtime_ns,
        "recount_tool_sha256": sha256_file(Path(__file__).resolve()),
        "cutoffs": cutoffs,
        "reference": reference_label,
        "reference_sha256": (
            [sha256_file(reference_file)]
            + [sha256_file(path.resolve(strict=True)) for path in reference_snapshots or []]
            if reference_snapshots
            else sha256_file(reference_file)
        ),
        "row_keys": sorted(row_keys),
    }
    result_db = output_dir / "recount.sqlite3"
    connection = sqlite3.connect(result_db)
    try:
        _result_schema(connection, identity)
        connection.execute(
            "INSERT OR IGNORE INTO meta(key,value) VALUES('first_started_at',?)",
            (json.dumps(_now()),),
        )
        connection.commit()
        done = {
            str(row[0])
            for row in connection.execute("SELECT row_key FROM strategy_results WHERE completed=1")
        }
        todo = [(key, row) for key, row in zip(row_keys, rows, strict=True) if key not in done]
        progress = output_dir / "progress.md"
        _append_progress(
            progress,
            f"Started/resumed {len(done)}/{len(rows)} strategy rows; "
            "source opened immutable read-only.",
        )
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futures = {
                pool.submit(
                    recount_one,
                    database,
                    row,
                    cutoffs[row["lottery"]],
                    peer_ticket_counts.get(_cohort_base_key(row), frozenset()),
                ): (key, row)
                for key, row in todo
            }
            for future in as_completed(futures):
                key, row = futures[future]
                try:
                    result = future.result()
                except Exception as exc:
                    connection.execute(
                        "INSERT OR REPLACE INTO strategy_results "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            key,
                            row["lottery"],
                            row["run_id"],
                            row["strategy_id"],
                            row["strategy_version"],
                            row.get("execution_version"),
                            row.get("dataset_identity"),
                            row.get("rank"),
                            row.get("ticket_count"),
                            row["reference_successes"],
                            row["reference_evaluated"],
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            0,
                            f"{type(exc).__name__}: {exc}",
                        ),
                    )
                    connection.commit()
                    _append_progress(
                        progress,
                        f"FAILED {row['strategy_id']} {row['strategy_version']}: "
                        f"{type(exc).__name__}.",
                    )
                    continue
                _store_result(connection, result)
                _append_progress(
                    progress,
                    f"Committed {row['lottery']} {row['strategy_id']} {row['strategy_version']}.",
                )
        _apply_evidence_conflicts(connection)
        stat_after = database.stat()
        if (stat_before.st_size, stat_before.st_mtime_ns) != (
            stat_after.st_size,
            stat_after.st_mtime_ns,
        ):
            raise RecountError("input database size or modification time changed while reading")
        elapsed = _elapsed_since_first_start(connection)
        _write_summary(connection, output_dir, elapsed, reference_label)
        total = int(connection.execute("SELECT count(*) FROM strategy_results").fetchone()[0])
        incomplete = int(
            connection.execute(
                "SELECT count(*) FROM strategy_results WHERE completed=0"
            ).fetchone()[0]
        )
        different = int(
            connection.execute(
                "SELECT count(*) FROM strategy_results WHERE completed=1 AND "
                "(reference_successes<>recounted_successes "
                "OR reference_evaluated<>recounted_evaluated "
                "OR missing_periods>0 OR missing_tickets>0 OR extra_tickets>0 "
                "OR evidence_conflicts>0)"
            ).fetchone()[0]
        )
        _append_progress(
            progress,
            f"Finished {total - incomplete}/{len(rows)} rows in {elapsed:.1f}s; "
            f"differing rows={different}.",
        )
        print(
            f"rows={total} complete={total - incomplete} different={different} "
            f"elapsed_seconds={elapsed:.1f}"
        )
        return 2 if incomplete or total != len(rows) else (1 if different else 0)
    finally:
        connection.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database", required=True, type=Path, help="staged DB or guarded read-only clone"
    )
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--cutoff-config", type=Path)
    reference = parser.add_mutually_exclusive_group(required=True)
    reference.add_argument(
        "--official-reference",
        action="store_true",
        help="run the official ranker in a separate process",
    )
    reference.add_argument(
        "--reference-snapshot",
        action="append",
        type=Path,
        help="FULL ranking JSON; repeat for more lotteries",
    )
    parser.add_argument(
        "--strategy", action="append", help="recount only this strategy ID; repeatable"
    )
    parser.add_argument(
        "--workers", type=int, default=3, help="read-only worker processes, maximum 3"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    version_status = msa_main_freshness.check_official_tool_version(
        "msa_independent_recount", argv, tool_path=Path(__file__)
    )
    if version_status:
        return version_status
    parser = build_parser()
    try:
        return run(parser.parse_args(argv))
    except (
        RecountError,
        OSError,
        sqlite3.Error,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
    ) as exc:
        print(f"INCOMPLETE: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
