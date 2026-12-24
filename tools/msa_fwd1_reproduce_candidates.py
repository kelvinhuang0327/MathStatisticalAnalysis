#!/usr/bin/env python3
"""Re-run the frozen FWD1 candidates and compare 50 ticket sets per candidate.

Run this tool with PYTHONPATH pointing at the manifest's ``program_commit``
worktree. It invokes that commit's read-only experiment replay loader, writes only
to an explicit scratch output directory, and reads the saved comparison runs
through a read-only SQLite connection.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import cast

from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.imports.csv_draws import normalized_draw_record_hash
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataPaths,
    initialize_schema,
    open_database,
)

SCHEMA_VERSION = 1
EXPECTED_CONTENT_SHA256 = "0309b4fd6b4917872f792a53544ab849bb74e8b6468f14f033c0e84f281fa6f9"
PER_CANDIDATE_PERIODS = 50
SELECTION_ENDS = {
    "BIG_LOTTO": "115000011",
    "DAILY_539": "115000102",
    "POWER_LOTTO": "114000065",
}
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")

JsonObject = dict[str, object]
TicketFace = tuple[int, tuple[int, ...], tuple[int, ...]]


class Fwd1EvidenceError(ValueError):
    """The frozen manifest or its replay evidence is invalid."""


def _object(value: object, label: str) -> JsonObject:
    if type(value) is not dict or any(
        not isinstance(key, str) for key in cast(dict[object, object], value)
    ):
        raise Fwd1EvidenceError(f"{label} must be a JSON object")
    return cast(JsonObject, value)


def _roundtrip(value: object) -> object:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise Fwd1EvidenceError("manifest is not JSON-safe") from exc


def _canonical_bytes(value: object) -> bytes:
    normalized = _roundtrip(value)
    return json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def content_sha256(document_value: object) -> str:
    """Hash every manifest field except its embedded digest."""
    document = _object(_roundtrip(document_value), "manifest")
    unsigned = {key: value for key, value in document.items() if key != "content_sha256"}
    return hashlib.sha256(_canonical_bytes(unsigned)).hexdigest()


def verify_manifest(document_value: object) -> JsonObject:
    """Validate the fixed nine-row manifest and its hard-coded content digest."""
    document = _object(_roundtrip(document_value), "manifest")
    if (
        type(document.get("schema_version")) is not int
        or document["schema_version"] != SCHEMA_VERSION
    ):
        raise Fwd1EvidenceError("manifest schema_version is unsupported")
    if document.get("manifest_id") != "FWD1_NEAR_SIGNIFICANT_CANDIDATES_V1":
        raise Fwd1EvidenceError("manifest_id is not the FWD1 frozen list")

    embedded_hash = document.get("content_sha256")
    if not isinstance(embedded_hash, str) or _SHA256_PATTERN.fullmatch(embedded_hash) is None:
        raise Fwd1EvidenceError("content_sha256 must be lowercase SHA-256")
    if embedded_hash != EXPECTED_CONTENT_SHA256 or content_sha256(document) != embedded_hash:
        raise Fwd1EvidenceError("manifest content_sha256 mismatch")

    raw_ends = _object(document.get("selection_end_draw_ids"), "selection_end_draw_ids")
    if raw_ends != SELECTION_ENDS:
        raise Fwd1EvidenceError("selection_end_draw_ids differ from the frozen boundaries")
    candidate_count = document.get("candidate_count")
    raw_candidates = document.get("candidates")
    if type(candidate_count) is not int or candidate_count != 9 or type(raw_candidates) is not list:
        raise Fwd1EvidenceError("manifest must contain exactly nine candidates")
    candidates = cast(list[object], raw_candidates)
    if len(candidates) != candidate_count:
        raise Fwd1EvidenceError("candidate_count does not match candidates")

    source_commit = document.get("reproduction_contract")
    source_contract = _object(source_commit, "reproduction_contract")
    program_commit = source_contract.get("program_commit")
    if not isinstance(program_commit, str) or _COMMIT_PATTERN.fullmatch(program_commit) is None:
        raise Fwd1EvidenceError("reproduction_contract.program_commit is invalid")
    if source_contract.get("draw_read_mode") != "EXPERIMENT":
        raise Fwd1EvidenceError("draw_read_mode must remain EXPERIMENT")
    if source_contract.get("per_candidate_periods") != PER_CANDIDATE_PERIODS:
        raise Fwd1EvidenceError("per_candidate_periods must remain 50")

    snapshot = _object(document.get("snapshot"), "snapshot")
    input_files_value = snapshot.get("input_files")
    if type(input_files_value) is not list:
        raise Fwd1EvidenceError("snapshot.input_files must be an array")
    selected_by_lottery: dict[str, int] = {}
    for raw_file in cast(list[object], input_files_value):
        source_file = _object(raw_file, "snapshot input file")
        lottery = source_file.get("lottery_type")
        count = source_file.get("selected_row_count")
        if not isinstance(lottery, str) or type(count) is not int:
            raise Fwd1EvidenceError("snapshot input file is missing lottery or selected count")
        selected_by_lottery[lottery] = count
    if selected_by_lottery != {"BIG_LOTTO": 0, "DAILY_539": 8, "POWER_LOTTO": 1}:
        raise Fwd1EvidenceError("snapshot selection counts differ from the frozen algorithm")
    if sum(selected_by_lottery.values()) != candidate_count:
        raise Fwd1EvidenceError("snapshot selected row count does not match candidate_count")

    candidate_ids: set[str] = set()
    for raw_candidate in candidates:
        candidate = _object(raw_candidate, "candidate")
        required = {
            "candidate_id",
            "lottery_type",
            "strategy_id",
            "strategy_name",
            "strategy_version",
            "ticket_count",
            "program_commit",
            "program_source_file",
            "program_source_file_sha256",
            "replay_execution_version",
            "strategy_fingerprint",
            "strategy_source_identity",
            "parameters",
            "seed",
            "seed_reason",
            "success_definition",
            "exact_random_baseline",
            "selection",
        }
        if not required.issubset(candidate):
            raise Fwd1EvidenceError("candidate is missing a required frozen field")
        candidate_id = candidate.get("candidate_id")
        if not isinstance(candidate_id, str) or candidate_id in candidate_ids:
            raise Fwd1EvidenceError("candidate_id is invalid or duplicated")
        candidate_ids.add(candidate_id)
        lottery = candidate.get("lottery_type")
        if not isinstance(lottery, str) or lottery not in SELECTION_ENDS:
            raise Fwd1EvidenceError("candidate lottery_type is unsupported")
        if candidate.get("program_commit") != program_commit:
            raise Fwd1EvidenceError("candidate program_commit differs from reproduction contract")
        ticket_count = candidate.get("ticket_count")
        if not isinstance(ticket_count, int) or isinstance(ticket_count, bool) or ticket_count < 1:
            raise Fwd1EvidenceError("candidate ticket_count must be positive")
        source_file_sha = candidate.get("program_source_file_sha256")
        if (
            not isinstance(source_file_sha, str)
            or _SHA256_PATTERN.fullmatch(source_file_sha) is None
        ):
            raise Fwd1EvidenceError("candidate program source hash is invalid")
        parameters = _object(candidate.get("parameters"), "candidate parameters")
        if parameters.get("native_ticket_count") != candidate["ticket_count"]:
            raise Fwd1EvidenceError("native ticket count differs from candidate ticket_count")
        baseline = _object(candidate.get("exact_random_baseline"), "exact_random_baseline")
        if type(baseline.get("per_draw_success_probability")) not in (int, float):
            raise Fwd1EvidenceError("exact random baseline must be numeric")
        selection = _object(candidate.get("selection"), "candidate selection")
        if selection.get("source_ranking_scope") != "FULL":
            raise Fwd1EvidenceError("candidate source scope must remain FULL")
        if selection.get("selection_end_draw_id") != SELECTION_ENDS[lottery]:
            raise Fwd1EvidenceError("candidate selection end differs from lottery boundary")
        if type(selection.get("within_group_adjusted_p")) not in (int, float) or not (
            cast(float, selection["within_group_adjusted_p"]) < 0.05
        ):
            raise Fwd1EvidenceError("candidate does not meet the frozen within-group filter")
        source_run_id = selection.get("source_run_id")
        if not isinstance(source_run_id, str) or _SHA256_PATTERN.fullmatch(source_run_id) is None:
            raise Fwd1EvidenceError("candidate source_run_id is invalid")
    return document


def load_manifest(path: Path) -> JsonObject:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Fwd1EvidenceError(f"cannot read manifest JSON: {path}") from exc
    return verify_manifest(raw)


def _connect_read_only(path: Path) -> sqlite3.Connection:
    resolved = path.expanduser().resolve(strict=True)
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    return connection


def _draw_number(value: object, label: str) -> tuple[str, int]:
    if not isinstance(value, str) or re.fullmatch(r"\d{8,9}", value) is None:
        raise Fwd1EvidenceError(f"{label} must be an eight- or nine-digit draw ID")
    return value, int(value)


def _create_scoped_source_database(
    *,
    output_directory: Path,
    lottery_type: str,
    source_run_id: str,
    source_records: list[JsonObject],
) -> tuple[Path, list[JsonObject]]:
    """Copy only the selection-bounded source rows saved with the formal run."""
    cutoff = int(SELECTION_ENDS[lottery_type])
    scoped_directory = output_directory / (
        f"scoped-source-{lottery_type.lower()}-{source_run_id[:12]}"
    )
    scoped_database = scoped_directory / "lottolab.db"
    scoped_paths = LocalDataPaths(scoped_directory, scoped_database)
    initialize_schema(scoped_paths)

    normalized_records: list[JsonObject] = []
    for row in source_records:
        draw_id, numeric_id = _draw_number(row.get("draw_number"), "source draw_number")
        if numeric_id > cutoff:
            raise Fwd1EvidenceError(f"scoped source returned a draw after the cutoff: {draw_id}")
        draw_date = row.get("draw_date")
        main_numbers = row.get("main_numbers")
        special_numbers = row.get("special_numbers")
        if not isinstance(draw_date, str) or not isinstance(main_numbers, list):
            raise Fwd1EvidenceError("formal source target is malformed")
        if not isinstance(special_numbers, list):
            raise Fwd1EvidenceError("formal source special numbers are malformed")
        main_values = cast(list[object], main_numbers)
        special_values = cast(list[object], special_numbers)
        if any(type(value) is not int for value in main_values + special_values):
            raise Fwd1EvidenceError("formal source number arrays must contain integers")
        main_tuple = tuple(cast(int, value) for value in main_values)
        special_tuple = tuple(cast(int, value) for value in special_values)
        try:
            draw_date_value = date.fromisoformat(draw_date)
        except ValueError as exc:
            raise Fwd1EvidenceError("formal source draw date is invalid") from exc
        normalized_records.append({
            "draw_number": draw_id,
            "draw_date": draw_date,
            "main_numbers": list(main_tuple),
            "special_numbers": list(special_tuple),
            "normalized_record_hash": normalized_draw_record_hash(
                lottery_type=LotteryType(lottery_type),
                draw_number=draw_id,
                draw_date_value=draw_date_value,
                main_numbers=main_tuple,
                special_numbers=special_tuple,
            ),
        })

    if not normalized_records:
        raise Fwd1EvidenceError(f"scoped source has no draw rows for {lottery_type}")

    with open_database(scoped_paths, read_only=False) as connection:
        connection.execute("BEGIN IMMEDIATE")
        ingestion_run_id = f"fwd1-scoped-{lottery_type.lower()}-{source_run_id[:12]}"
        connection.execute(
            "INSERT INTO ingestion_runs (id,operation_type,status,lottery_type,source_filename,"
            "source_sha256,parser_version,total_count,inserted_count,skipped_count,conflict_count,"
            "failed_count,first_draw_number,last_draw_number,started_at,completed_at,"
            "error_summary) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ingestion_run_id,
                "FWD1_SCOPED_REPRODUCTION",
                "COMPLETED",
                lottery_type,
                "formal-replay-source-targets",
                "0" * 64,
                "fwd1-scoped-copy-v1",
                len(normalized_records),
                len(normalized_records),
                0,
                0,
                0,
                normalized_records[0]["draw_number"],
                normalized_records[-1]["draw_number"],
                "2026-12-23T00:00:00+00:00",
                "2026-12-23T00:00:00+00:00",
                None,
            ),
        )
        connection.executemany(
            "INSERT INTO draws (lottery_type,draw_number,draw_date,main_numbers_json,"
            "special_numbers_json,normalized_record_hash,source_name,source_reference,"
            "ingestion_run_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    lottery_type,
                    row["draw_number"],
                    row["draw_date"],
                    json.dumps(row["main_numbers"], separators=(",", ":")),
                    json.dumps(row["special_numbers"], separators=(",", ":")),
                    row["normalized_record_hash"],
                    "FWD1_FORMAL_REPLAY_SOURCE",
                    source_run_id,
                    ingestion_run_id,
                    "2026-12-23T00:00:00+00:00",
                    "2026-12-23T00:00:00+00:00",
                )
                for row in normalized_records
            ],
        )
        connection.commit()

    return scoped_database, normalized_records


def _manifest_from_run(connection: sqlite3.Connection, run_id: str) -> JsonObject:
    row = connection.execute(
        "SELECT manifest_json FROM replay_backfill_runs WHERE run_id=?", (run_id,)
    ).fetchone()
    if row is None or not isinstance(row["manifest_json"], str):
        raise Fwd1EvidenceError(f"formal replay run is missing: {run_id}")
    try:
        raw: object = json.loads(row["manifest_json"])
    except json.JSONDecodeError as exc:
        raise Fwd1EvidenceError(f"formal replay run manifest is invalid: {run_id}") from exc
    return _object(_roundtrip(raw), f"formal replay run {run_id}")


def _source_draw_projection(value: object, label: str) -> list[JsonObject]:
    if type(value) is not list:
        raise Fwd1EvidenceError(f"{label} must be an array")
    result: list[JsonObject] = []
    for raw_row in cast(list[object], value):
        row = _object(raw_row, label)
        draw_id, _ = _draw_number(row.get("draw_number"), f"{label}.draw_number")
        draw_date = row.get("draw_date")
        main_numbers = row.get("main_numbers")
        special_numbers = row.get("special_numbers")
        if not isinstance(draw_date, str) or not isinstance(main_numbers, list):
            raise Fwd1EvidenceError(f"{label} contains a malformed draw")
        if not isinstance(special_numbers, list):
            raise Fwd1EvidenceError(f"{label} contains malformed special numbers")
        main_values = cast(list[object], main_numbers)
        special_values = cast(list[object], special_numbers)
        if any(type(number) is not int for number in main_values):
            raise Fwd1EvidenceError(f"{label} contains malformed main numbers")
        if any(type(number) is not int for number in special_values):
            raise Fwd1EvidenceError(f"{label} contains malformed special numbers")
        result.append({
            "draw_number": draw_id,
            "draw_date": draw_date,
            "main_numbers": [cast(int, number) for number in main_values],
            "special_numbers": [cast(int, number) for number in special_values],
        })
    return result


def _ticket_faces(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    lottery_type: str,
    strategy_id: str,
    strategy_version: str,
    target_draw_ids: list[str],
) -> dict[str, tuple[TicketFace, ...]]:
    cell_rows = connection.execute(
        """
        SELECT c.cell_identity, c.target_draw_id, c.execution_status
        FROM replay_backfill_run_cells AS rc
        JOIN replay_backfill_cells AS c ON c.cell_identity=rc.cell_identity
        WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? AND c.strategy_version=?
        """,
        (run_id, lottery_type, strategy_id, strategy_version),
    ).fetchall()
    wanted = set(target_draw_ids)
    cells: dict[str, str] = {}
    for row in cell_rows:
        target_id = str(row["target_draw_id"])
        if target_id in wanted:
            if row["execution_status"] != "COMPLETE":
                raise Fwd1EvidenceError(f"incomplete replay cell for {strategy_id} {target_id}")
            cells[target_id] = str(row["cell_identity"])
    if set(cells) != wanted:
        raise Fwd1EvidenceError(
            f"formal replay is missing one or more target draws for {strategy_id}"
        )

    identity_to_draw = {identity: draw_id for draw_id, identity in cells.items()}
    placeholders = ",".join("?" for _ in identity_to_draw)
    ticket_rows = connection.execute(
        """
        SELECT cell_identity, ticket_position, main_numbers_json, special_numbers_json
        FROM replay_backfill_tickets
        WHERE cell_identity IN (""" + placeholders + ") ORDER BY cell_identity,ticket_position",
        tuple(identity_to_draw),
    ).fetchall()
    grouped: dict[str, list[TicketFace]] = {draw_id: [] for draw_id in target_draw_ids}
    for row in ticket_rows:
        main_raw: object = json.loads(str(row["main_numbers_json"]))
        special_raw: object = json.loads(str(row["special_numbers_json"]))
        if type(main_raw) is not list or type(special_raw) is not list:
            raise Fwd1EvidenceError("stored ticket number fields must be arrays")
        main_values = cast(list[object], main_raw)
        special_values = cast(list[object], special_raw)
        if any(type(value) is not int for value in main_values + special_values):
            raise Fwd1EvidenceError("stored ticket numbers must be integers")
        main = tuple(cast(int, value) for value in main_values)
        special = tuple(cast(int, value) for value in special_values)
        grouped[identity_to_draw[str(row["cell_identity"])]].append(
            (int(row["ticket_position"]), main, special)
        )
    return {draw_id: tuple(grouped[draw_id]) for draw_id in target_draw_ids}


def _source_code_commit() -> tuple[Path, str]:
    spec = importlib.util.find_spec("lottolab")
    if spec is None or spec.origin is None:
        raise Fwd1EvidenceError("lottolab is not importable from the selected PYTHONPATH")
    package_path = Path(spec.origin).resolve()
    if package_path.name != "__init__.py" or package_path.parent.name != "lottolab":
        raise Fwd1EvidenceError("lottolab.__file__ does not resolve to a project source tree")
    source_root = package_path.parents[2]
    result = subprocess.run(
        ["git", "-C", str(source_root), "rev-parse", "HEAD"],
        capture_output=True,
        check=False,
        text=True,
    )
    if result.returncode != 0:
        raise Fwd1EvidenceError("cannot identify the source worktree commit")
    return source_root, result.stdout.strip()


def _validate_output_dir(path: Path, source_root: Path) -> Path:
    from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root

    resolved = path.expanduser().resolve()
    root = canonical_project_root()
    scratch_root = (root / ".task-data" / "_scratch").resolve()
    if not resolved.is_absolute() or not resolved.is_relative_to(scratch_root):
        raise Fwd1EvidenceError("output directory must be under the canonical project _scratch")
    if "b649" in str(resolved).casefold() or any(
        part.casefold() == "lotterynew" for part in resolved.parts
    ):
        raise Fwd1EvidenceError("output directory contains a protected path component")
    if resolved == scratch_root:
        raise Fwd1EvidenceError("output directory must be a task-specific child of _scratch")
    if source_root == root:
        raise Fwd1EvidenceError("source code must run from the separate frozen-commit worktree")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def reproduce(
    manifest: JsonObject,
    *,
    formal_replay_database: Path,
    output_directory: Path,
) -> JsonObject:
    """Run the pinned replay code and compare 50 ordered ticket faces per row."""
    source_root, actual_commit = _source_code_commit()
    contract = _object(manifest["reproduction_contract"], "reproduction_contract")
    expected_commit = str(contract["program_commit"])
    if actual_commit != expected_commit:
        raise Fwd1EvidenceError(
            f"source worktree commit mismatch: expected {expected_commit}, got {actual_commit}"
        )
    formal_path = formal_replay_database.expanduser().resolve(strict=True)
    output_dir = _validate_output_dir(output_directory, source_root)

    candidates = cast(list[JsonObject], manifest["candidates"])
    by_source_run: dict[str, list[JsonObject]] = {}
    for candidate in candidates:
        candidate_selection = _object(candidate["selection"], "candidate selection")
        source_run_id = str(candidate_selection["source_run_id"])
        by_source_run.setdefault(source_run_id, []).append(candidate)

    summary: JsonObject = {
        "manifest_content_sha256": manifest["content_sha256"],
        "program_commit": actual_commit,
        "draw_read_mode": "EXPERIMENT",
        "source_scope": (
            "copy source_targets from each pinned formal run after checking every draw ID "
            "is at or before its selection end"
        ),
        "per_candidate_periods": PER_CANDIDATE_PERIODS,
        "lotteries": [],
        "candidate_results": [],
        "status": "RUNNING",
    }
    report_path = output_dir / "fwd1-reproduction-report.json"
    progress_path = output_dir / "progress.json"

    def write_json(path: Path, value: object) -> None:
        path.write_text(
            json.dumps(
                _roundtrip(value),
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
                allow_nan=False,
            )
            + "\n",
            encoding="utf-8",
        )

    formal_connection = _connect_read_only(formal_path)
    try:
        for source_run_id, run_candidates in sorted(by_source_run.items()):
            lottery = str(run_candidates[0]["lottery_type"])
            if any(candidate["lottery_type"] != lottery for candidate in run_candidates):
                raise Fwd1EvidenceError("one formal source run is bound to multiple lotteries")
            formal_run = _manifest_from_run(formal_connection, source_run_id)
            formal_source_records = _source_draw_projection(
                formal_run.get("source_targets"),
                f"formal source targets for {source_run_id}",
            )
            cutoff = int(SELECTION_ENDS[lottery])
            maximum_formal_source_id = max(
                int(str(row["draw_number"])) for row in formal_source_records
            )
            if maximum_formal_source_id > cutoff:
                raise Fwd1EvidenceError(
                    f"formal source run exceeds selection end: {source_run_id}"
                )
            scoped_source_database, scoped_source_records = _create_scoped_source_database(
                output_directory=output_dir,
                lottery_type=lottery,
                source_run_id=source_run_id,
                source_records=formal_source_records,
            )
            output_database = output_dir / (
                f"replay-{lottery.lower()}-{source_run_id[:12]}.sqlite3"
            )
            if output_database.exists():
                raise Fwd1EvidenceError(
                    "scratch replay output already exists; choose a new task output directory: "
                    f"{output_database}"
                )
            command = [
                sys.executable,
                "-B",
                "-m",
                "lottolab.interfaces.cli.replay_backfill",
                "--lottery-type",
                lottery,
                "--source-database",
                str(scoped_source_database),
                "--database",
                str(output_database),
                "--read-mode",
                "experiment",
                "--latest",
                str(PER_CANDIDATE_PERIODS),
            ]
            strategy_ids = list(dict.fromkeys(
                str(candidate["strategy_id"]) for candidate in run_candidates
            ))
            for strategy_id in strategy_ids:
                command.extend(("--strategy-id", strategy_id))
            completed = subprocess.run(
                command,
                cwd=source_root,
                capture_output=True,
                check=False,
                env=os.environ.copy(),
                text=True,
            )
            if completed.returncode != 0:
                detail = completed.stderr.strip() or completed.stdout.strip()
                raise Fwd1EvidenceError(
                    f"frozen replay failed for {lottery}/{source_run_id} "
                    f"(exit {completed.returncode}): {detail[-3000:]}"
                )
            replay_connection = _connect_read_only(output_database)
            try:
                run_rows = replay_connection.execute(
                    "SELECT run_id,manifest_json FROM replay_backfill_runs ORDER BY created_at"
                ).fetchall()
                if len(run_rows) != 1 or not isinstance(run_rows[0]["manifest_json"], str):
                    raise Fwd1EvidenceError(
                        f"expected exactly one new replay run for {lottery}/{source_run_id}"
                    )
                replay_run_id = str(run_rows[0]["run_id"])
                replay_run = _object(
                    _roundtrip(json.loads(run_rows[0]["manifest_json"])),
                    f"new replay run {replay_run_id}",
                )
                if replay_run.get("lottery_type") != lottery:
                    raise Fwd1EvidenceError(f"new replay run lottery mismatch for {lottery}")
                reproduced_execution_version = replay_run.get("execution_version")
                if not isinstance(reproduced_execution_version, str):
                    raise Fwd1EvidenceError(
                        f"new replay has no execution version for {lottery}"
                    )
                selection = _object(replay_run.get("selection"), "new replay selection")
                if (
                    selection.get("latest") != PER_CANDIDATE_PERIODS
                    or selection.get("all_draws") is not False
                ):
                    raise Fwd1EvidenceError(
                        f"new replay did not select latest 50 draws for {lottery}"
                    )
                raw_target_ids = replay_run.get("target_draw_ids")
                if type(raw_target_ids) is not list:
                    raise Fwd1EvidenceError("new replay target_draw_ids must be an array")
                target_draw_ids = [str(value) for value in cast(list[object], raw_target_ids)]
                if len(target_draw_ids) != PER_CANDIDATE_PERIODS:
                    raise Fwd1EvidenceError(f"new replay has fewer than 50 targets for {lottery}")
                raw_source_targets = replay_run.get("source_targets")
                if type(raw_source_targets) is not list or not raw_source_targets:
                    raise Fwd1EvidenceError("new replay source_targets must be a nonempty array")
                source_target_ids = [
                    _draw_number(
                        _object(value, "source target").get("draw_number"),
                        "source target draw_number",
                    )[1]
                    for value in cast(list[object], raw_source_targets)
                ]
                maximum_loaded_draw_id = max(source_target_ids)
                maximum_target_draw_id = max(map(int, target_draw_ids))
                if (
                    maximum_loaded_draw_id > cutoff
                    or maximum_target_draw_id > cutoff
                    or max(int(str(row["draw_number"])) for row in scoped_source_records) > cutoff
                ):
                    raise Fwd1EvidenceError(f"replay read beyond selection end for {lottery}")

                result_rows: list[JsonObject] = []
                for candidate in run_candidates:
                    candidate_id = str(candidate["candidate_id"])
                    reproduced_source_records = _source_draw_projection(
                        cast(list[object], raw_source_targets),
                        f"reproduced source targets for {lottery}/{source_run_id}",
                    )
                    if formal_source_records != reproduced_source_records:
                        raise Fwd1EvidenceError(
                            f"selection-bounded source draws differ from formal run {source_run_id}"
                        )
                    raw_formal_ids = formal_run.get("target_draw_ids")
                    if type(raw_formal_ids) is not list:
                        raise Fwd1EvidenceError(f"formal run has no target IDs: {source_run_id}")
                    formal_target_ids = [str(value) for value in cast(list[object], raw_formal_ids)]
                    if max(map(int, formal_target_ids)) > cutoff:
                        raise Fwd1EvidenceError(
                            f"formal source run exceeds selection end: {source_run_id}"
                        )
                    if formal_target_ids[-PER_CANDIDATE_PERIODS:] != target_draw_ids:
                        raise Fwd1EvidenceError(
                            f"latest 50 target IDs differ from formal run {source_run_id}"
                        )
                    strategy_id = str(candidate["strategy_id"])
                    strategy_version = str(candidate["strategy_version"])
                    formal_faces = _ticket_faces(
                        formal_connection,
                        run_id=source_run_id,
                        lottery_type=lottery,
                        strategy_id=strategy_id,
                        strategy_version=strategy_version,
                        target_draw_ids=target_draw_ids,
                    )
                    replay_faces = _ticket_faces(
                        replay_connection,
                        run_id=replay_run_id,
                        lottery_type=lottery,
                        strategy_id=strategy_id,
                        strategy_version=strategy_version,
                        target_draw_ids=target_draw_ids,
                    )
                    mismatches = [
                        target_id
                        for target_id in target_draw_ids
                        if formal_faces[target_id] != replay_faces[target_id]
                    ]
                    result_rows.append({
                        "candidate_id": candidate_id,
                        "source_run_id": source_run_id,
                        "strategy_id": strategy_id,
                        "strategy_version": strategy_version,
                        "formal_execution_version": candidate["replay_execution_version"],
                        "reproduced_execution_version": reproduced_execution_version,
                        "periods_compared": len(target_draw_ids),
                        "ticket_face_mismatch_count": len(mismatches),
                        "mismatched_target_draw_ids": mismatches,
                        "status": "PASS" if not mismatches else "FAIL",
                    })
                lottery_result: JsonObject = {
                    "lottery_type": lottery,
                    "source_run_id": source_run_id,
                    "replay_run_id": replay_run_id,
                    "scoped_source_database": str(scoped_source_database),
                    "scoped_source_record_count": len(scoped_source_records),
                    "scoped_source_max_draw_id": str(
                        max(int(str(row["draw_number"])) for row in scoped_source_records)
                    ),
                    "source_record_mismatch_count": 0,
                    "scoped_source_hash": replay_run.get("source_hash"),
                    "loaded_target_count": len(source_target_ids),
                    "maximum_loaded_draw_id": str(maximum_loaded_draw_id),
                    "maximum_replayed_target_draw_id": str(maximum_target_draw_id),
                    "selection_end_draw_id": SELECTION_ENDS[lottery],
                    "candidates": result_rows,
                }
                cast(list[object], summary["lotteries"]).append(lottery_result)
                cast(list[object], summary["candidate_results"]).extend(result_rows)
                write_json(progress_path, summary)
            finally:
                replay_connection.close()
    finally:
        formal_connection.close()

    results = cast(list[object], summary["candidate_results"])
    if len(results) != 9:
        raise Fwd1EvidenceError(f"expected nine candidate checks, got {len(results)}")
    all_passed = all(
        _object(value, "candidate result").get("status") == "PASS" for value in results
    )
    summary["status"] = "PASS" if all_passed else "FAIL"
    write_json(report_path, summary)
    write_json(progress_path, summary)
    return summary


def _parser() -> argparse.ArgumentParser:
    project_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--manifest",
        type=Path,
        default=project_root / "docs/research/fwd1-near-significant-candidates-v1.json",
    )
    parser.add_argument("--formal-replay-db", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
        result = reproduce(
            manifest,
            formal_replay_database=args.formal_replay_db,
            output_directory=args.output_dir,
        )
    except (
        Fwd1EvidenceError,
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
        ValueError,
    ) as exc:
        print(f"FWD1 reproduction failed: {exc}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "status": result["status"],
                "candidate_count": len(cast(list[object], result["candidate_results"])),
                "maximum_loaded_draw_ids": [
                    {
                        "lottery_type": item["lottery_type"],
                        "maximum_loaded_draw_id": item["maximum_loaded_draw_id"],
                        "selection_end_draw_id": item["selection_end_draw_id"],
                    }
                    for item in cast(list[JsonObject], result["lotteries"])
                ],
                "report": str(args.output_dir / "fwd1-reproduction-report.json"),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )
    return 0 if result["status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
