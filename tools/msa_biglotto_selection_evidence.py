"""Build an outcome-free BIG_LOTTO selection index and six-key replay evidence.

This tool reads only the explicitly pinned SQLite files in its input manifest.
It never selects draw outcomes, replay payloads, or ticket rows. Completeness
claims are accepted only when explicitly present in the manifest and are
reported as caller-attested, not independently proven source discovery.

The output ``payload.json`` has exactly the input shape accepted by
``tools/msa_biglotto_selection_batches.py``. Diagnostics are written separately.

Manifest contract (all keys are required unless marked nullable)::

    selection_index = {database: {path, sha256}, start_date, end_date,
        expected_count, expected_draw_ids_sha256, index_complete,
        completeness_evidence_sha256}
    replay_sources = [{database: {path, sha256}, coverage_complete,
        coverage_evidence_sha256, runs: [{run_id, run_expected_cells,
        target_draw_ids, strategies: [{strategy_id, strategy_version,
        execution_version, dataset_identity}], run_state,
        run_state_evidence_sha256}], dataset_identity_proofs: [{run_id,
        dataset_identity, source_hash}]}]
    replay_sources_complete, replay_sources_completeness_evidence_sha256
    planning = {latest, datasets: {ordinary: null | {dataset_identity,
        proof_run_id, source_index}, cohort: null | {...}}, cohort_ids: null | [...]}

The source-set and completeness flags are attestations supplied by the caller.
The producer verifies each pinned DB hash, the declared selected run matrix,
source-hash bindings, and the observed six-key rows; it cannot discover omitted
external DBs. Missing or conflicting evidence remains UNKNOWN in B152P.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import re
import sqlite3
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any, cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.holdout.read_guard import guard_draw_read
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from tools import msa_biglotto_selection_batches as batches

SCHEMA_VERSION = 1
KEYS = batches.KEYS
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CELL_STATUSES = {
    "COMPLETE",
    "FAILED",
    "NOT_ELIGIBLE",
    "TYPED_CLOSURE",
    "MISSING",
    "PARTIAL",
    "ARTIFACT_ONLY",
}
_PAYLOAD_FIELDS = {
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


class EvidenceError(ValueError):
    """Input identity or read-only source validation failed."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise EvidenceError(f"{label} must be a nonempty canonical string")
    return value


def _sha(value: object, label: str) -> str:
    result = _text(value, label)
    if not _SHA256_RE.fullmatch(result):
        raise EvidenceError(f"{label} must be a lowercase SHA-256")
    return result


def _object(value: object, label: str) -> dict[str, Any]:
    if type(value) is not dict or any(not isinstance(k, str) for k in cast(dict[Any, Any], value)):
        raise EvidenceError(f"{label} must be a JSON object")
    return cast(dict[str, Any], value)


def _list(value: object, label: str) -> list[Any]:
    if type(value) is not list:
        raise EvidenceError(f"{label} must be a JSON array")
    return cast(list[Any], value)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise EvidenceError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_object)
    return _object(value, "manifest")


def _resolved_input(raw_path: object, base: Path, label: str) -> Path:
    value = Path(_text(raw_path, label))
    path = value if value.is_absolute() else base / value
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise EvidenceError(f"{label} is unavailable") from exc
    if not resolved.is_file():
        raise EvidenceError(f"{label} is not a regular file")
    return resolved


def _sidecar_state(path: Path) -> dict[str, tuple[int, str] | None]:
    state: dict[str, tuple[int, str] | None] = {}
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{path}{suffix}")
        if not sidecar.exists():
            state[suffix] = None
        elif sidecar.is_file():
            state[suffix] = (sidecar.stat().st_size, _sha256(sidecar))
        else:
            raise EvidenceError("SQLite sidecar is not a regular file")
    return state


def _open_read_only(path: Path) -> sqlite3.Connection:
    if any(value is not None for value in _sidecar_state(path).values()):
        raise EvidenceError(
            "SQLite source has journal/WAL sidecars; consistent snapshot is unknown"
        )
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        if connection.execute("PRAGMA query_only").fetchone() != (1,):
            raise EvidenceError("SQLite query_only could not be established")
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()
        if journal_mode is None or str(journal_mode[0]).lower() != "delete":
            raise EvidenceError("SQLite journal mode is not a stable DELETE snapshot")
        connection.execute("BEGIN")
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return connection
    except Exception:
        connection.close()
        raise


def _read_pinned_db(raw: object, base: Path, label: str) -> tuple[Path, str]:
    spec = _object(raw, label)
    if set(spec) != {"path", "sha256"}:
        raise EvidenceError(f"{label} must contain only path and sha256")
    path = _resolved_input(spec["path"], base, f"{label}.path")
    expected = _sha(spec["sha256"], f"{label}.sha256")
    before = _sha256(path)
    if before != expected:
        raise EvidenceError(f"{label} SHA-256 mismatch")
    return path, before


def _finish_db(path: Path, expected_hash: str, sidecars_before: dict[str, Any]) -> None:
    if _sha256(path) != expected_hash or _sidecar_state(path) != sidecars_before:
        raise EvidenceError("SQLite source changed during read")


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    if table not in {
        "draws",
        "replay_backfill_runs",
        "replay_backfill_run_cells",
        "replay_backfill_cells",
        "replay_backfill_sources",
    }:
        raise EvidenceError("unsupported table")
    return {str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')}


def _period(raw: object) -> int:
    value = _text(raw, "draw_number")
    if not value.isascii() or not value.isdigit() or len(value) not in (8, 9):
        raise EvidenceError("invalid numeric draw period")
    number = int(value)
    if number == 0 or number % 1_000_000 == 0:
        raise EvidenceError("invalid numeric draw period")
    return number


def _id_digest(draw_ids: list[str]) -> str:
    return hashlib.sha256("".join(f"{draw_id}\n" for draw_id in draw_ids).encode()).hexdigest()


def _key_record(key: tuple[str, ...]) -> dict[str, str]:
    return dict(zip(KEYS, key, strict=True))


def _load_selection(
    selection: dict[str, Any], base: Path, selection_end: int | None
) -> tuple[list[dict[str, str]], bool, dict[str, Any]]:
    required = {
        "database",
        "start_date",
        "end_date",
        "expected_count",
        "expected_draw_ids_sha256",
        "index_complete",
        "completeness_evidence_sha256",
    }
    if set(selection) != required:
        raise EvidenceError("selection_index fields do not match schema")
    path, source_hash = _read_pinned_db(selection["database"], base, "selection_index.database")
    sidecars = _sidecar_state(path)
    start_text = _text(selection["start_date"], "selection_index.start_date")
    end_text = _text(selection["end_date"], "selection_index.end_date")
    start = date.fromisoformat(start_text)
    end = date.fromisoformat(end_text)
    if start.isoformat() != start_text or end.isoformat() != end_text or start > end:
        raise EvidenceError("selection date range must be canonical ISO and ordered")
    expected_count = selection["expected_count"]
    if type(expected_count) is not int or expected_count < 1:
        raise EvidenceError("selection expected_count must be a positive integer")
    expected_ids_hash = _sha(
        selection["expected_draw_ids_sha256"], "selection_index.expected_draw_ids_sha256"
    )
    completeness_hash = _sha(
        selection["completeness_evidence_sha256"],
        "selection_index.completeness_evidence_sha256",
    )
    declared_complete = selection["index_complete"] is True
    if type(selection["index_complete"]) is not bool:
        raise EvidenceError("selection index_complete must be boolean")

    experiment_upper_bound = draw_upper_bound(
        LotteryType.BIG_LOTTO, DrawReadMode("experiment")
    )
    if experiment_upper_bound is None:
        raise EvidenceError("BIG_LOTTO experiment selection upper bound is not configured")

    connection = _open_read_only(path)
    issues: list[str] = []
    try:
        if not {"lottery_type", "draw_number", "draw_date"} <= _table_columns(connection, "draws"):
            raise EvidenceError("draws schema lacks selection-only columns")
        rows = connection.execute(
            "SELECT draw_number,draw_date FROM draws "
            "WHERE lottery_type=? AND draw_date>=? AND draw_date<=? "
            "AND CAST(draw_number AS INTEGER) <= ? "
            "ORDER BY draw_date,draw_number",
            ("BIG_LOTTO", start_text, end_text, experiment_upper_bound),
        ).fetchall()
        read_ids = [str(row[0]) for row in rows]
        guarded_ids = guard_draw_read(
            LotteryType.BIG_LOTTO.value,
            read_ids,
            entry_point="tools/msa_biglotto_selection_evidence.py",
            mode=DrawReadMode("experiment"),
        )
        if guarded_ids != read_ids:
            raise EvidenceError("holdout read guard changed selection draw identities")
    finally:
        connection.close()
    _finish_db(path, source_hash, sidecars)

    draws: list[tuple[date, int, str]] = []
    for raw_number, raw_day in rows:
        number_text = _text(raw_number, "draw_number")
        number = _period(number_text)
        day_text = _text(raw_day, "draw_date")
        day = date.fromisoformat(day_text)
        if day.isoformat() != day_text or number // 1_000_000 != day.year - 1911:
            issues.append("invalid_period_date_binding")
        if selection_end is not None and number > selection_end:
            issues.append("selection_upper_bound_exceeded")
        draws.append((day, number, number_text))
    draws.sort(key=lambda item: (item[0], item[1]))
    ids = [item[2] for item in draws]
    duplicate_ids = len(ids) != len(set(ids))
    dates = [item[0] for item in draws]
    duplicate_dates = len(dates) != len(set(dates))
    if any(previous[1] >= current[1] for previous, current in itertools.pairwise(draws)):
        issues.append("period_chronology_conflict")
    gaps = [
        1
        for previous, current in itertools.pairwise(draws)
        if previous[1] // 1_000_000 == current[1] // 1_000_000 and current[1] != previous[1] + 1
    ]
    if duplicate_ids:
        issues.append("duplicate_draw_id")
    if duplicate_dates:
        issues.append("duplicate_draw_date")
    if gaps:
        issues.append("missing_draw_period")
    if len(draws) != expected_count:
        issues.append("selection_count_mismatch")
    if _id_digest(ids) != expected_ids_hash:
        issues.append("selection_id_digest_mismatch")
    if not declared_complete:
        issues.append("index_completeness_not_attested")
    result = [{"draw_number": draw_id, "draw_date": day.isoformat()} for day, _, draw_id in draws]
    index_complete = declared_complete and not issues
    diagnostics = {
        "source_sha256": source_hash,
        "manifest_expected_count": expected_count,
        "observed_count": len(draws),
        "observed_draw_ids_sha256": _id_digest(ids),
        "duplicate_draw_id_count": int(duplicate_ids),
        "duplicate_draw_date_count": int(duplicate_dates),
        "missing_period_gap_count": len(gaps),
        "upper_bound_violation_count": issues.count("selection_upper_bound_exceeded"),
        "completeness_evidence_sha256": completeness_hash,
        "completeness_basis": "caller_attestation_plus_exact_count_and_id_digest",
        "issues": sorted(set(issues)),
    }
    return result, index_complete, diagnostics


def _load_replay_source(
    source: dict[str, Any], base: Path, selected_draw_ids: set[str]
) -> tuple[list[tuple[tuple[str, ...], str]], bool, dict[str, Any], dict[tuple[str, str], bool]]:
    required = {
        "database",
        "coverage_complete",
        "coverage_evidence_sha256",
        "runs",
        "dataset_identity_proofs",
    }
    if set(source) != required:
        raise EvidenceError("replay source fields do not match schema")
    path, source_hash = _read_pinned_db(source["database"], base, "replay_source.database")
    sidecars = _sidecar_state(path)
    coverage_hash = _sha(source["coverage_evidence_sha256"], "coverage_evidence_sha256")
    if type(source["coverage_complete"]) is not bool:
        raise EvidenceError("coverage_complete must be boolean")
    runs = _list(source["runs"], "replay_source.runs")
    proofs = _list(source["dataset_identity_proofs"], "dataset_identity_proofs")
    run_specs: dict[str, dict[str, Any]] = {}
    expected_by_run: dict[str, set[tuple[str, ...]]] = {}
    proof_expected: dict[tuple[str, str], str] = {}
    issues: list[str] = []
    for raw_run in runs:
        run = _object(raw_run, "run")
        if set(run) != {
            "run_id",
            "run_expected_cells",
            "target_draw_ids",
            "strategies",
            "run_state",
            "run_state_evidence_sha256",
        }:
            raise EvidenceError("run fields do not match schema")
        run_id = _text(run["run_id"], "run_id")
        if run_id in run_specs:
            raise EvidenceError("duplicate run_id in source manifest")
        run_expected_cells = run["run_expected_cells"]
        if type(run_expected_cells) is not int or run_expected_cells < 1:
            raise EvidenceError("run_expected_cells must be positive")
        targets = [
            _text(value, "target_draw_id")
            for value in _list(run["target_draw_ids"], "target_draw_ids")
        ]
        for target in targets:
            _period(target)
        if (
            not targets
            or len(targets) != len(set(targets))
            or not set(targets) <= selected_draw_ids
        ):
            raise EvidenceError(
                "run target IDs must be unique members of the selected period index"
            )
        strategies = _list(run["strategies"], "strategies")
        if not strategies:
            raise EvidenceError("run strategies must be nonempty")
        keys: set[tuple[str, ...]] = set()
        strategy_pairs: set[tuple[str, str]] = set()
        for raw_strategy in strategies:
            strategy = _object(raw_strategy, "strategy")
            if set(strategy) != {
                "strategy_id",
                "strategy_version",
                "execution_version",
                "dataset_identity",
            }:
                raise EvidenceError("strategy fields do not match schema")
            identity = tuple(
                _text(strategy[field], field)
                for field in (
                    "strategy_id",
                    "strategy_version",
                    "execution_version",
                    "dataset_identity",
                )
            )
            if (identity[0], identity[1]) in strategy_pairs:
                raise EvidenceError("duplicate strategy identity in run")
            strategy_pairs.add((identity[0], identity[1]))
            for target in targets:
                keys.add(("BIG_LOTTO", *identity, target))
        expected_scope_cells = len(targets) * len(strategy_pairs)
        if len(keys) != expected_scope_cells:
            issues.append("manifest_expected_cell_count_mismatch")
        run_state = _text(run["run_state"], "run_state")
        if run_state not in {"COMPLETE", "IN_PROGRESS", "FAILED", "UNKNOWN"}:
            raise EvidenceError("unsupported run_state")
        state_evidence = _sha(run["run_state_evidence_sha256"], "run_state_evidence_sha256")
        run_specs[run_id] = {
            "run_expected_cells": run_expected_cells,
            "expected_scope_cells": expected_scope_cells,
            "run_state": run_state,
            "state_evidence": state_evidence,
        }
        expected_by_run[run_id] = keys
    for raw_proof in proofs:
        proof = _object(raw_proof, "dataset_identity_proof")
        if set(proof) != {"run_id", "dataset_identity", "source_hash"}:
            raise EvidenceError("dataset identity proof fields do not match schema")
        identity = (
            _text(proof["run_id"], "run_id"),
            _text(proof["dataset_identity"], "dataset_identity"),
        )
        digest = _sha(proof["source_hash"], "dataset_identity source_hash")
        if identity in proof_expected:
            raise EvidenceError("duplicate dataset identity proof")
        proof_expected[identity] = digest

    connection = _open_read_only(path)
    actual_by_run: dict[str, set[tuple[str, ...]]] = {run_id: set() for run_id in run_specs}
    known_statuses: dict[tuple[str, ...], set[str]] = defaultdict(set)
    source_proof_ok: dict[tuple[str, str], bool] = {}
    try:
        required_columns = {
            "replay_backfill_runs": {"run_id", "expected_cells"},
            "replay_backfill_run_cells": {"run_id", "cell_identity"},
            "replay_backfill_cells": set(KEYS) | {"cell_identity", "execution_status"},
            "replay_backfill_sources": {
                "run_id",
                "source_identity",
                "source_hash",
                "artifact_only",
            },
        }
        for table, columns in required_columns.items():
            if not columns <= _table_columns(connection, table):
                raise EvidenceError(f"replay source schema lacks required columns: {table}")
        run_ids = sorted(run_specs)
        if not run_ids:
            issues.append("no_run_coverage")
        placeholders = ",".join("?" for _ in run_ids)
        if run_ids:
            stored_runs = connection.execute(
                "SELECT run_id,expected_cells FROM replay_backfill_runs "
                f"WHERE run_id IN ({placeholders})",
                run_ids,
            ).fetchall()
        else:
            stored_runs = []
        stored_map = {str(run_id): count for run_id, count in stored_runs}
        for run_id, spec in run_specs.items():
            if stored_map.get(run_id) != spec["run_expected_cells"]:
                issues.append("run_record_missing_or_expected_count_mismatch")

        for (run_id, dataset_identity), expected_hash in proof_expected.items():
            rows = connection.execute(
                "SELECT source_hash,artifact_only FROM replay_backfill_sources "
                "WHERE run_id=? AND source_identity=?",
                (run_id, dataset_identity),
            ).fetchall()
            source_proof_ok[(run_id, dataset_identity)] = (
                len(rows) == 1
                and rows[0][0] == expected_hash
                and _SHA256_RE.fullmatch(str(rows[0][0] or "")) is not None
                and rows[0][1] == 0
            )
            if not source_proof_ok[(run_id, dataset_identity)]:
                issues.append("dataset_identity_source_proof_mismatch")

        if run_ids:
            target_placeholders = ",".join("?" for _ in selected_draw_ids)
            query = (
                "SELECT rc.run_id,c.lottery_type,c.strategy_id,c.strategy_version,"
                "c.execution_version,c.dataset_identity,c.target_draw_id,c.execution_status "
                "FROM replay_backfill_run_cells rc "
                "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
                f"WHERE rc.run_id IN ({placeholders}) "
                f"AND c.target_draw_id IN ({target_placeholders}) "
                "ORDER BY rc.run_id,c.lottery_type,c.strategy_id,c.strategy_version,"
                "c.execution_version,c.dataset_identity,c.target_draw_id"
            )
            cell_rows = connection.execute(query, [*run_ids, *sorted(selected_draw_ids)]).fetchall()
        else:
            cell_rows = []
        for values in cell_rows:
            run_id, *identity_fields, raw_status = values
            rid = str(run_id)
            key = tuple(_text(value, "six-key value") for value in identity_fields[:6])
            status = _text(raw_status, "execution_status")
            if rid not in actual_by_run:
                issues.append("unlisted_run_link_observed")
                continue
            actual_by_run[rid].add(key)
            if status not in _CELL_STATUSES:
                issues.append("unknown_cell_status")
                continue
            dataset_key = (rid, key[4])
            if dataset_key not in source_proof_ok or not source_proof_ok[dataset_key]:
                issues.append("dataset_identity_unproven")
                continue
            known_statuses[key].add(status)
        for run_id, actual_keys in actual_by_run.items():
            expected_keys = expected_by_run[run_id]
            if actual_keys != expected_keys:
                issues.append("run_six_key_matrix_mismatch")
            if len(actual_keys) != run_specs[run_id]["expected_scope_cells"]:
                issues.append("run_actual_cell_count_mismatch")
    finally:
        connection.close()
    _finish_db(path, source_hash, sidecars)

    records: list[tuple[tuple[str, ...], str]] = []
    unknown_status_count = 0
    in_flight_attested = 0
    same_key_status_conflict_count = 0
    # Re-read only the already validated identity map from the source DB result.
    # A missing key is in-flight only when an exact run-state attestation says so.
    for run_id, expected_keys in expected_by_run.items():
        actual_keys = actual_by_run[run_id]
        state = run_specs[run_id]["run_state"]
        for key in expected_keys:
            statuses = known_statuses.get(key, set())
            if len(statuses) > 1:
                issues.append("same_six_key_cross_status_conflict")
                unknown_status_count += 1
                same_key_status_conflict_count += 1
                continue
            if len(statuses) == 1:
                status = next(iter(statuses))
                if status == "COMPLETE":
                    records.append((key, "completed"))
                elif status == "FAILED":
                    records.append((key, "failed"))
                elif status in {"PARTIAL", "MISSING"} and state == "IN_PROGRESS":
                    records.append((key, "in_flight"))
                    in_flight_attested += 1
                else:
                    # TYPED_CLOSURE, ARTIFACT_ONLY, NOT_ELIGIBLE and all other
                    # nonterminal statuses remain UNKNOWN and never become pending.
                    issues.append("non_executable_or_unknown_cell_status")
                    unknown_status_count += 1
            elif key not in actual_keys and state == "IN_PROGRESS":
                records.append((key, "in_flight"))
                in_flight_attested += 1
            else:
                issues.append("expected_six_key_evidence_missing")
                unknown_status_count += 1

    # Exact six-key rows duplicated across sources are collapsed only when their
    # status agrees. Cross-status collisions are removed from all status arrays.
    by_key: dict[tuple[str, ...], set[str]] = defaultdict(set)
    for key, status in records:
        by_key[key].add(status)
    conflict_keys = {key for key, statuses in by_key.items() if len(statuses) > 1}
    if conflict_keys:
        issues.append("same_six_key_cross_status_conflict")
    records = [(key, next(iter(by_key[key]))) for key in sorted(by_key) if key not in conflict_keys]
    duplicate_count = sum(max(0, len(values) - 1) for values in by_key.values())

    # The batch planner flags a logical strategy/target that has multiple
    # execution or dataset identities. Preserve those exact records for its
    # identity_conflict state instead of choosing one.
    logical_identities: dict[tuple[str, str, str, str], set[tuple[str, str]]] = defaultdict(set)
    for key, _ in records:
        logical_identities[(key[0], key[1], key[2], key[5])].add((key[3], key[4]))
    logical_conflict_count = sum(len(values) > 1 for values in logical_identities.values())
    complete = (
        source["coverage_complete"] is True
        and bool(runs)
        and not issues
        and not conflict_keys
        and unknown_status_count == 0
    )
    diagnostics = {
        "source_sha256": source_hash,
        "coverage_evidence_sha256": coverage_hash,
        "coverage_basis": "caller_attested_run_set_plus_exact_six_key_matrix",
        "run_count": len(run_specs),
        "observed_run_count": len(stored_map),
        "observed_six_key_rows": sum(len(values) for values in actual_by_run.values()),
        "deduplicated_within_source_rows": duplicate_count,
        "logical_identity_conflict_count": logical_conflict_count,
        "same_six_key_cross_status_conflict_count": (
            same_key_status_conflict_count + len(conflict_keys)
        ),
        "unknown_or_typed_closure_count": unknown_status_count,
        "attested_in_flight_count": in_flight_attested,
        "coverage_complete": complete,
        "issues": sorted(set(issues)),
    }
    return records, complete, diagnostics, source_proof_ok


def _planning_datasets(
    planning: dict[str, Any], proof_maps: list[dict[tuple[str, str], bool]], source_count: int
) -> tuple[dict[str, str | None], dict[str, Any], bool]:
    if set(planning) != {"latest", "datasets", "cohort_ids"}:
        raise EvidenceError("planning fields do not match schema")
    latest = planning["latest"]
    if type(latest) is not int or latest < 1:
        raise EvidenceError("planning.latest must be a positive integer")
    dataset_specs = _object(planning["datasets"], "planning.datasets")
    if set(dataset_specs) != {"ordinary", "cohort"}:
        raise EvidenceError("planning.datasets must contain ordinary and cohort")
    result: dict[str, str | None] = {}
    diagnostics: dict[str, Any] = {}
    all_proven = True
    for category, raw_spec in dataset_specs.items():
        if raw_spec is None:
            result[category] = None
            diagnostics[category] = {"status": "UNKNOWN_NOT_SUPPLIED"}
            continue
        spec = _object(raw_spec, f"planning.datasets.{category}")
        if set(spec) != {"dataset_identity", "proof_run_id", "source_index"}:
            raise EvidenceError(f"planning.datasets.{category} fields do not match schema")
        identity = _text(spec["dataset_identity"], "dataset_identity")
        run_id = _text(spec["proof_run_id"], "proof_run_id")
        source_index = spec["source_index"]
        if type(source_index) is not int or not 0 <= source_index < source_count:
            raise EvidenceError("dataset proof source_index is out of range")
        proven = proof_maps[source_index].get((run_id, identity), False)
        result[category] = identity if proven else None
        diagnostics[category] = {
            "status": "VERIFIED_SOURCE_HASH" if proven else "UNKNOWN_SOURCE_PROOF",
            "dataset_identity": identity,
            "proof_run_id": run_id,
            "source_index": source_index,
        }
        all_proven = all_proven and proven
    return result, diagnostics, all_proven


def _validated_cohort(raw: object, draw_ids: list[str]) -> tuple[list[str] | None, bool, str]:
    if raw is None:
        return None, False, "NOT_SUPPLIED"
    try:
        cohort_ids = [_text(value, "cohort_id") for value in _list(raw, "cohort_ids")]
        if len(cohort_ids) != batches.COHORT_COUNT or len(set(cohort_ids)) != len(cohort_ids):
            return None, False, "COUNT_OR_DUPLICATE_MISMATCH"
        if _id_digest(cohort_ids) != batches.COHORT_DRAW_IDS_SHA256:
            return None, False, "DIGEST_MISMATCH"
        positions = {draw_id: position for position, draw_id in enumerate(draw_ids)}
        if any(value not in positions for value in cohort_ids):
            return None, False, "ID_NOT_IN_SELECTION_INDEX"
        order = [positions[value] for value in cohort_ids]
        if order != sorted(order):
            return None, False, "ORDER_MISMATCH"
        return cohort_ids, True, "PASS"
    except EvidenceError:
        return None, False, "INVALID_COHORT"


def build_evidence(
    manifest: dict[str, Any], manifest_path: Path, *, selection_end: int | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build exact B152P input and separate diagnostics from pinned sources."""
    if set(manifest) != {
        "schema_version",
        "selection_index",
        "replay_sources",
        "replay_sources_complete",
        "replay_sources_completeness_evidence_sha256",
        "planning",
    }:
        raise EvidenceError("manifest fields do not match schema")
    if manifest["schema_version"] != SCHEMA_VERSION:
        raise EvidenceError("unsupported evidence manifest schema")
    if type(manifest["replay_sources_complete"]) is not bool:
        raise EvidenceError("replay_sources_complete must be boolean")
    sources = _list(manifest["replay_sources"], "replay_sources")
    replay_sources_completeness_hash = _sha(
        manifest["replay_sources_completeness_evidence_sha256"],
        "replay_sources_completeness_evidence_sha256",
    )
    base = manifest_path.resolve().parent
    draws, index_complete, index_diag = _load_selection(
        _object(manifest["selection_index"], "selection_index"), base, selection_end
    )
    proof_maps: list[dict[tuple[str, str], bool]] = []
    all_records: list[tuple[tuple[str, ...], str]] = []
    replay_diags: list[dict[str, Any]] = []
    selected_ids = {draw["draw_number"] for draw in draws}
    replay_complete = bool(sources) and manifest["replay_sources_complete"]
    for raw_source in sources:
        records, complete, diag, proofs = _load_replay_source(
            _object(raw_source, "replay_source"), base, selected_ids
        )
        all_records.extend(records)
        proof_maps.append(proofs)
        replay_diags.append(diag)
        replay_complete = replay_complete and complete
    datasets, dataset_diag, _datasets_proven = _planning_datasets(
        _object(manifest["planning"], "planning"), proof_maps, len(sources)
    )
    planning = _object(manifest["planning"], "planning")
    cohort, cohort_valid, cohort_status = _validated_cohort(
        planning["cohort_ids"], [draw["draw_number"] for draw in draws]
    )
    raw_cohort = planning["cohort_ids"]
    cohort_values: list[Any] = cast(list[Any], raw_cohort) if isinstance(raw_cohort, list) else []
    cohort_strings = [value for value in cohort_values if isinstance(value, str)]
    cohort_diag = {
        "status": cohort_status,
        "valid": cohort_valid,
        "observed_count": len(cohort_values),
        "observed_draw_ids_sha256": _id_digest(cohort_strings)
        if len(cohort_strings) == len(cohort_values)
        else None,
        "expected_count": batches.COHORT_COUNT,
        "expected_draw_ids_sha256": batches.COHORT_DRAW_IDS_SHA256,
        "chronological_order_verified": cohort_status == "PASS",
    }

    categories: dict[str, dict[tuple[str, ...], None]] = {
        "completed": {},
        "in_flight": {},
        "failed": {},
    }
    seen_statuses: dict[tuple[str, ...], set[str]] = defaultdict(set)
    for key, category in all_records:
        seen_statuses[key].add(category)
    cross_status = {key for key, statuses in seen_statuses.items() if len(statuses) > 1}
    for key, statuses in seen_statuses.items():
        if key in cross_status:
            continue
        categories[next(iter(statuses))][key] = None
    if cross_status:
        replay_complete = False
    evidence_records = {
        name: [_key_record(key) for key in sorted(records)] for name, records in categories.items()
    }
    record_occurrences: dict[tuple[tuple[str, ...], str], int] = defaultdict(int)
    for key, category in all_records:
        record_occurrences[(key, category)] += 1
    cross_source_duplicate_count = sum(
        count - 1 for count in record_occurrences.values() if count > 1
    )
    execution_version = batches.execution_source_identity()
    payload: dict[str, Any] = {
        "draws": draws,
        "latest": planning["latest"],
        "index_complete": index_complete,
        "execution_version": execution_version,
        "datasets": datasets,
        "completed": evidence_records["completed"],
        "in_flight": evidence_records["in_flight"],
        "failed": evidence_records["failed"],
        "evidence_complete": replay_complete and not cross_status,
    }
    if cohort is not None:
        payload["cohort_ids"] = cohort
    if set(payload) - _PAYLOAD_FIELDS:
        raise AssertionError("internal payload field drift")
    diagnostics = {
        "schema_version": SCHEMA_VERSION,
        "payload_fields": sorted(payload),
        "selection_index": index_diag,
        "replay_sources": replay_diags,
        "replay_sources_completeness_evidence_sha256": replay_sources_completeness_hash,
        "replay_sources_complete_claim": manifest["replay_sources_complete"],
        "replay_evidence_complete": payload["evidence_complete"],
        "dataset_identity": dataset_diag,
        "cohort": cohort_diag,
        "cross_source_same_six_key_duplicate_count": cross_source_duplicate_count,
        "cross_source_same_six_key_cross_status_conflict_count": len(cross_status),
        "outcome_or_ticket_fields_emitted": False,
        "selection_cutoff_enforced": selection_end is not None,
    }
    return payload, diagnostics


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--payload-out", required=True, type=Path)
    parser.add_argument("--diagnostics-out", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        manifest_path = args.manifest.resolve(strict=True)
        manifest_hash = _sha256(manifest_path)
        manifest = _read_json(manifest_path)
        payload_path = args.payload_out.resolve()
        diagnostics_path = args.diagnostics_out.resolve()
        if payload_path in (diagnostics_path, manifest_path) or diagnostics_path == manifest_path:
            raise EvidenceError(
                "output paths must be distinct from each other and the input manifest"
            )
        selection_spec = _object(manifest.get("selection_index"), "selection_index")
        source_specs: list[object] = [selection_spec.get("database")]
        replay_source_specs = _list(manifest.get("replay_sources"), "replay_sources")
        source_specs.extend(
            _object(source, "replay_source").get("database") for source in replay_source_specs
        )
        source_paths: set[Path] = set()
        for raw_spec in source_specs:
            if not isinstance(raw_spec, dict):
                continue
            spec = cast(dict[str, Any], raw_spec)
            source_paths.add(
                _resolved_input(spec.get("path"), manifest_path.parent, "database.path")
            )
        if payload_path in source_paths or diagnostics_path in source_paths:
            raise EvidenceError("output path aliases a read-only SQLite source")
        lottery_type = LotteryType("BIG_LOTTO")
        read_mode = DrawReadMode("experiment")
        selection_end = draw_upper_bound(lottery_type, read_mode)
        if selection_end is None:
            raise EvidenceError("BIG_LOTTO experiment selection upper bound is not configured")
        payload, diagnostics = build_evidence(manifest, manifest_path, selection_end=selection_end)
        bindings, accounts = native_strategy_inventory(lottery_type)
        try:
            batches.plan(payload, bindings, accounts, selection_end)
            diagnostics["batch_planner_acceptance"] = "PASS"
        except (ValueError, TypeError) as exc:
            diagnostics["batch_planner_acceptance"] = "FAIL"
            diagnostics["batch_planner_error"] = type(exc).__name__
        if _sha256(manifest_path) != manifest_hash:
            raise EvidenceError("input manifest changed during evidence generation")
        diagnostics["manifest_sha256"] = manifest_hash
        _write_json(payload_path, payload)
        _write_json(diagnostics_path, diagnostics)
        return 0 if diagnostics["batch_planner_acceptance"] == "PASS" else 2
    except (ValueError, OSError, sqlite3.Error, json.JSONDecodeError) as exc:
        parser.exit(2, f"error: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
