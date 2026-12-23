"""Build source-backed ACTIVATE decisions for single-version replay cohorts."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionCohortKey,
    ExecutionLineageDecision,
    record_execution_lineage_decision,
    resolve_execution_lineage_groups,
    verify_execution_lineage_schema,
)


@dataclass(frozen=True)
class ActivationCandidate:
    cohort_key: ExecutionCohortKey
    execution_version: str
    run_id: str
    manifest_bytes: bytes
    source_path: Path
    source_sha256: str


@dataclass(frozen=True)
class MultiVersionCohort:
    cohort_key: ExecutionCohortKey
    execution_versions: tuple[str, ...]


@dataclass(frozen=True)
class SkippedCohort:
    cohort_key: ExecutionCohortKey
    reason: str


@dataclass(frozen=True)
class ActivationPlan:
    candidates: tuple[ActivationCandidate, ...]
    multi_version_cohorts: tuple[MultiVersionCohort, ...]
    skipped: tuple[SkippedCohort, ...]


def _selection_manifest_filter() -> str:
    """Filter embedded draw identities before returning manifest outcome fields."""
    return (
        " AND CASE WHEN json_valid(r.manifest_json) THEN "
        "json_type(r.manifest_json,'$.target_draw_ids')='array' "
        "AND NOT EXISTS (SELECT 1 FROM json_each(r.manifest_json,'$.target_draw_ids') "
        "WHERE typeof(value)!='text' OR value='' OR value GLOB '*[^0-9]*' "
        "OR CAST(value AS INTEGER)>?) "
        "AND (json_type(r.manifest_json,'$.targets') IS NULL OR "
        "json_type(r.manifest_json,'$.targets')='array') "
        "AND NOT EXISTS (SELECT 1 FROM json_each(r.manifest_json,'$.targets') "
        "WHERE json_type(value,'$.draw_number') IS NOT 'text' OR "
        "json_extract(value,'$.draw_number')='' OR "
        "json_extract(value,'$.draw_number') GLOB '*[^0-9]*' OR "
        "CAST(json_extract(value,'$.draw_number') AS INTEGER)>?) "
        "AND (json_type(r.manifest_json,'$.source_targets') IS NULL OR "
        "json_type(r.manifest_json,'$.source_targets')='array') "
        "AND NOT EXISTS (SELECT 1 FROM json_each(r.manifest_json,'$.source_targets') "
        "WHERE json_type(value,'$.draw_number') IS NOT 'text' OR "
        "json_extract(value,'$.draw_number')='' OR "
        "json_extract(value,'$.draw_number') GLOB '*[^0-9]*' OR "
        "CAST(json_extract(value,'$.draw_number') AS INTEGER)>?) ELSE 0 END"
    )


_COHORT_COLUMNS = "lottery_type,strategy_id,strategy_version,execution_version"
# CROSS JOIN pins the cohort's cells as the outer loop, so the probe stops at the
# first cell that the run links to instead of walking every run of the cohort.
_RUN_LINKS_COHORT_SQL = (
    "SELECT 1 FROM replay_backfill_cells c "
    "CROSS JOIN replay_backfill_run_cells rc "
    "ON rc.cell_identity=c.cell_identity AND rc.run_id=? "
    "WHERE c.lottery_type=? AND c.strategy_id=? AND c.strategy_version=? "
    "AND c.execution_version=? LIMIT 1"
)
Declaration = tuple[str, str, str, str]


def _observed_execution_versions(
    connection: sqlite3.Connection,
) -> dict[ExecutionCohortKey, set[str]]:
    """List every cohort's versions with one index seek each, not a scan of all cells."""
    select = f"SELECT {_COHORT_COLUMNS} FROM replay_backfill_cells "
    order = f" ORDER BY {_COHORT_COLUMNS} LIMIT 1"
    versions_by_cohort: dict[ExecutionCohortKey, set[str]] = {}
    row = connection.execute(select + order).fetchone()
    while row is not None:
        lottery_type, strategy_id, strategy_version, execution_version = row
        key = cast(ExecutionCohortKey, (lottery_type, strategy_id, strategy_version))
        versions_by_cohort.setdefault(key, set()).add(cast(str, execution_version))
        row = connection.execute(
            select + f"WHERE ({_COHORT_COLUMNS})>(?,?,?,?)" + order, tuple(row)
        ).fetchone()
    return versions_by_cohort


def _declaring_runs(rows: Iterable[tuple[object, object]]) -> dict[Declaration, list[str]]:
    """Map each declared execution to its run IDs in SQLite's binary text order."""
    declaring: dict[Declaration, list[str]] = {}
    for run_id, manifest_text in rows:
        if not isinstance(run_id, str) or not isinstance(manifest_text, str):
            continue
        for declaration in _manifest_declarations(manifest_text, run_id):
            declaring.setdefault(declaration, []).append(run_id)
    for run_ids in declaring.values():
        run_ids.sort()
    return declaring


def plan_single_version_activations(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    selection_bounds: dict[str, int] | None = None,
    eligible_run_ids: set[str] | None = None,
) -> ActivationPlan:
    """Return decisions only for unambiguous one-version cohorts with a matching run manifest."""
    verify_execution_lineage_schema(connection)
    versions_by_cohort = _observed_execution_versions(connection)

    existing = {
        cast(ExecutionCohortKey, (lottery_type, strategy_id, strategy_version))
        for lottery_type, strategy_id, strategy_version in connection.execute(
            "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
            "FROM replay_backfill_execution_lineage"
        )
    }
    # Each manifest is read once per plan, then looked up by declared execution.
    declaring_by_lottery: dict[str, dict[Declaration, list[str]]] = {}
    every_declaring_run: dict[Declaration, list[str]] = {}
    if selection_bounds is None:
        every_declaring_run = _declaring_runs(
            connection.execute("SELECT run_id,manifest_json FROM replay_backfill_runs")
        )
    else:
        # The boundary filter runs inside SQLite, so unsafe manifests never
        # return their embedded outcomes to the caller.
        for lottery, bound in selection_bounds.items():
            eligible_filter = ""
            eligible_parameters: tuple[object, ...] = ()
            if eligible_run_ids is not None:
                ordered_run_ids = tuple(sorted(eligible_run_ids))
                if not ordered_run_ids:
                    continue
                eligible_filter = " AND r.run_id IN (" + ",".join(
                    "?" for _ in ordered_run_ids
                ) + ")"
                eligible_parameters = ordered_run_ids
            declaring_by_lottery[lottery] = _declaring_runs(
                connection.execute(
                    "SELECT r.run_id,r.manifest_json FROM replay_backfill_runs r WHERE "
                    "CASE WHEN json_valid(r.manifest_json) THEN "
                    "json_extract(r.manifest_json,'$.lottery_type')=? ELSE 0 END"
                    + eligible_filter
                    + _selection_manifest_filter(),
                    (lottery, *eligible_parameters, bound, bound, bound),
                )
            )
    manifests: dict[str, str] = {}
    candidates: list[ActivationCandidate] = []
    multi_version: list[MultiVersionCohort] = []
    skipped: list[SkippedCohort] = []
    for key, raw_versions in sorted(versions_by_cohort.items()):
        versions = tuple(sorted(raw_versions))
        if len(versions) > 1:
            multi_version.append(MultiVersionCohort(key, versions))
            continue
        if key in existing:
            skipped.append(SkippedCohort(key, "EXISTING_LINEAGE_DECISION"))
            continue
        if len(versions) != 1:
            skipped.append(SkippedCohort(key, "NO_EXECUTION_VERSION"))
            continue
        execution_version = versions[0]
        if selection_bounds is None:
            declaring = every_declaring_run
        elif selection_bounds.get(key[0]) is None:
            skipped.append(SkippedCohort(key, "NO_EXPERIMENT_BOUNDARY"))
            continue
        else:
            declaring = declaring_by_lottery.get(key[0], {})
        run_id = next(
            (
                candidate_run
                for candidate_run in declaring.get((*key, execution_version), [])
                if connection.execute(
                    _RUN_LINKS_COHORT_SQL, (candidate_run, *key, execution_version)
                ).fetchone()
                is not None
            ),
            None,
        )
        if run_id is None:
            skipped.append(SkippedCohort(key, "NO_MATCHING_RUN_MANIFEST"))
            continue

        if run_id not in manifests:
            row = connection.execute(
                "SELECT manifest_json FROM replay_backfill_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            manifests[run_id] = cast(str, row[0])
        manifest_bytes = manifests[run_id].encode("utf-8")
        source_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        run_digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
        source_path = evidence_directory / f"run-manifest-{run_digest}.json"
        candidates.append(
            ActivationCandidate(
                cohort_key=key,
                execution_version=execution_version,
                run_id=run_id,
                manifest_bytes=manifest_bytes,
                source_path=source_path,
                source_sha256=source_sha256,
            )
        )
    return ActivationPlan(tuple(candidates), tuple(multi_version), tuple(skipped))


def record_single_version_activations(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    decision_actor: str = "msa_merge",
    selection_bounds: dict[str, int] | None = None,
    eligible_run_ids: set[str] | None = None,
    select: Callable[[ActivationPlan], ActivationPlan] | None = None,
) -> ActivationPlan:
    """Materialize exact stored manifests and record source-hashed ACTIVATE rows.

    ``select`` narrows the freshly planned candidates to the Owner's approved choice.
    """
    if not connection.in_transaction:
        raise ValueError("cohort decisions require an active write transaction")
    if not decision_actor.strip():
        raise ValueError("decision actor must not be empty")
    plan = plan_single_version_activations(
        connection,
        evidence_directory,
        selection_bounds=selection_bounds,
        eligible_run_ids=eligible_run_ids,
    )
    if select is not None:
        plan = select(plan)
    if plan.candidates:
        _prepare_evidence_directory(evidence_directory)
    now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    inserted: list[ActivationCandidate] = []
    for candidate in plan.candidates:
        _materialize_manifest(candidate)
        decision_identity = "\0".join((*candidate.cohort_key, candidate.execution_version))
        decision = ExecutionLineageDecision(
            decision_id=str(uuid.uuid5(uuid.NAMESPACE_URL, decision_identity)),
            decision_type="ACTIVATE",
            lottery_type=candidate.cohort_key[0],
            strategy_id=candidate.cohort_key[1],
            strategy_version=candidate.cohort_key[2],
            execution_version=candidate.execution_version,
            replacement_execution_version=None,
            decision_actor=decision_actor,
            decision_basis=(
                "Only one execution_version is observed for this cohort; "
                "activation source is the exact stored run manifest."
            ),
            source_locator=str(candidate.source_path),
            source_sha256=candidate.source_sha256,
            source_timestamp=now,
        )
        record_execution_lineage_decision(connection, decision)
        inserted.append(candidate)

    if inserted:
        resolved = {
            item.cohort_key: item for item in resolve_execution_lineage_groups(connection)
        }
        for candidate in inserted:
            resolution = resolved.get(candidate.cohort_key)
            if (
                resolution is None
                or resolution.lineage_status != "RESOLVED"
                or resolution.effective_execution_version != candidate.execution_version
            ):
                raise ValueError(
                    f"ACTIVATE readback did not resolve cohort {candidate.cohort_key}"
                )
    return plan


def plan_explicit_run_activations(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    run_id: str,
    lottery_type: str,
    selection_end: int,
) -> tuple[ActivationCandidate, ...]:
    """Plan only the exact execution named by a bounded, source-backed run."""
    verify_execution_lineage_schema(connection)
    row = connection.execute(
        "SELECT r.manifest_json,r.expected_cells FROM replay_backfill_runs r WHERE r.run_id=? "
        "AND json_extract(r.manifest_json,'$.lottery_type')=?"
        + _selection_manifest_filter(),
        (run_id, lottery_type, selection_end, selection_end, selection_end),
    ).fetchone()
    if row is None or not isinstance(row[0], str):
        raise ValueError("run is missing or contains draws beyond the selection boundary")
    manifest_text = row[0]
    manifest: object = json.loads(manifest_text)
    if not isinstance(manifest, dict):
        raise ValueError("run manifest must be an object")
    value = cast(dict[str, object], manifest)
    execution = value.get("execution_version")
    strategies = value.get("strategies")
    targets = value.get("target_draw_ids")
    if not isinstance(execution, str) or not execution or not isinstance(strategies, list):
        raise ValueError("run has no execution version or strategies")
    if not strategies or not isinstance(targets, list) or not targets:
        raise ValueError("run has no strategies or targets")
    strategy_items = cast(list[object], strategies)
    target_items = cast(list[object], targets)
    if any(not isinstance(target, str) for target in target_items):
        raise ValueError("run target identity must be a string")
    target_ids = set(cast(list[str], targets))
    if len(target_ids) != len(target_items):
        raise ValueError("run has duplicate target identities")
    expected_cells = len(target_ids) * len(strategy_items)
    if row[1] != expected_cells or value.get("expected_cells") != expected_cells:
        raise ValueError("run expected cell count does not match its manifest")
    data = manifest_text.encode("utf-8")
    source_sha256 = hashlib.sha256(data).hexdigest()
    run_digest = hashlib.sha256(run_id.encode()).hexdigest()
    source_path = evidence_directory / f"run-manifest-{run_digest}.json"
    candidates: list[ActivationCandidate] = []
    seen: set[ExecutionCohortKey] = set()
    for raw_strategy in strategy_items:
        if not isinstance(raw_strategy, dict):
            raise ValueError("invalid strategy in run manifest")
        strategy = cast(dict[str, object], raw_strategy)
        strategy_id = strategy.get("strategy_id")
        version = strategy.get("strategy_version")
        if (
            not isinstance(strategy_id, str)
            or not strategy_id
            or not isinstance(version, str)
            or not version
        ):
            raise ValueError("invalid strategy identity in run manifest")
        key: ExecutionCohortKey = (lottery_type, strategy_id, version)
        if key in seen:
            raise ValueError("duplicate strategy identity in run manifest")
        seen.add(key)
        run_targets = connection.execute(
            "SELECT c.target_draw_id FROM replay_backfill_run_cells rc "
            "JOIN replay_backfill_cells c USING(cell_identity) "
            "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
            "AND c.strategy_version=? AND c.execution_version=?",
            (run_id, *key, execution),
        ).fetchall()
        if len(run_targets) != len(target_ids) or {row[0] for row in run_targets} != target_ids:
            raise ValueError(f"run has an incomplete execution matrix for {key}")
        observed_versions = {
            str(row[0])
            for row in connection.execute(
                "SELECT DISTINCT execution_version FROM replay_backfill_cells "
                "WHERE lottery_type=? AND strategy_id=? AND strategy_version=?",
                key,
            )
        }
        if len(observed_versions) > 1:
            raise ValueError(
                f"multi-version cohort {key} requires an explicit supersession chain; "
                "ACTIVATE of the selected version alone cannot resolve its lineage"
            )
        existing = connection.execute(
            "SELECT decision_type,execution_version FROM replay_backfill_execution_lineage "
            "WHERE lottery_type=? AND strategy_id=? AND strategy_version=?",
            key,
        ).fetchall()
        if existing:
            if existing == [("ACTIVATE", execution)]:
                continue
            raise ValueError(f"cohort already has a different lineage decision: {key}")
        candidates.append(
            ActivationCandidate(key, execution, run_id, data, source_path, source_sha256)
        )
    inventory = {
        (lottery_type, str(strategy_id), str(strategy_version))
        for strategy_id, strategy_version in connection.execute(
            "SELECT strategy_id,strategy_version FROM replay_backfill_strategy_inventory "
            "WHERE run_id=? AND lottery_type=?", (run_id, lottery_type)
        )
    }
    if inventory != seen:
        raise ValueError("run strategy inventory does not match its manifest")
    return tuple(candidates)


def record_explicit_run_activations(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    run_id: str,
    lottery_type: str,
    selection_end: int,
) -> tuple[ActivationCandidate, ...]:
    if not connection.in_transaction:
        raise ValueError("cohort decisions require an active write transaction")
    candidates = plan_explicit_run_activations(
        connection,
        evidence_directory,
        run_id=run_id,
        lottery_type=lottery_type,
        selection_end=selection_end,
    )
    if candidates:
        _prepare_evidence_directory(evidence_directory)
    now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    for candidate in candidates:
        _materialize_manifest(candidate)
        identity = "\0".join((*candidate.cohort_key, candidate.execution_version))
        record_execution_lineage_decision(
            connection,
            ExecutionLineageDecision(
                decision_id=str(uuid.uuid5(uuid.NAMESPACE_URL, identity)),
                decision_type="ACTIVATE",
                lottery_type=candidate.cohort_key[0],
                strategy_id=candidate.cohort_key[1],
                strategy_version=candidate.cohort_key[2],
                execution_version=candidate.execution_version,
                replacement_execution_version=None,
                decision_actor="msa_merge",
                decision_basis="Explicitly selected execution from the bounded run manifest.",
                source_locator=str(candidate.source_path),
                source_sha256=candidate.source_sha256,
                source_timestamp=now,
            ),
        )
    resolutions = {item.cohort_key: item for item in resolve_execution_lineage_groups(connection)}
    for candidate in candidates:
        resolution = resolutions.get(candidate.cohort_key)
        if (
            resolution is None
            or resolution.effective_execution_version != candidate.execution_version
        ):
            raise ValueError(f"explicit activation did not resolve cohort {candidate.cohort_key}")
    return candidates


def _manifest_declarations(manifest_text: str, run_id: str) -> set[Declaration]:
    """Every (lottery, strategy, version, execution) that a run manifest declares."""
    try:
        manifest_value = json.loads(manifest_text)
    except json.JSONDecodeError:
        return set()
    if type(manifest_value) is not dict:
        return set()
    manifest = cast(dict[str, object], manifest_value)
    if manifest.get("run_id") not in (None, run_id):
        return set()
    lottery_type = manifest.get("lottery_type")
    strategies_value = manifest.get("strategies")
    if not isinstance(lottery_type, str) or type(strategies_value) is not list:
        return set()
    declarations: set[Declaration] = set()
    for strategy_value in cast(list[object], strategies_value):
        if type(strategy_value) is not dict:
            continue
        strategy = cast(dict[str, object], strategy_value)
        strategy_id = strategy.get("strategy_id")
        strategy_version = strategy.get("strategy_version")
        execution = strategy.get("execution_version", manifest.get("execution_version"))
        if (
            isinstance(strategy_id, str)
            and isinstance(strategy_version, str)
            and isinstance(execution, str)
        ):
            declarations.add((lottery_type, strategy_id, strategy_version, execution))
    return declarations


def _manifest_covers_cohort(  # pyright: ignore[reportUnusedFunction]
    manifest_text: str,
    run_id: str,
    cohort_key: ExecutionCohortKey,
    execution_version: str,
) -> bool:
    declaration = (*cohort_key, execution_version)
    return declaration in _manifest_declarations(manifest_text, run_id)


def _prepare_evidence_directory(directory: Path) -> None:
    for parent in (directory, *directory.parents):
        if parent.exists() and parent.is_symlink():
            raise ValueError(f"lineage evidence directory contains a symlink: {parent}")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not directory.is_dir():
        raise ValueError("lineage evidence path is not a directory")


def _materialize_manifest(candidate: ActivationCandidate) -> None:
    path = candidate.source_path
    if path.is_symlink():
        raise ValueError(f"run manifest evidence must not be a symlink: {path}")
    if path.exists():
        if not path.is_file() or path.read_bytes() != candidate.manifest_bytes:
            raise ValueError(f"existing run manifest evidence differs: {path}")
    else:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(candidate.manifest_bytes)
            stream.flush()
            os.fsync(stream.fileno())
    actual_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual_sha256 != candidate.source_sha256:
        raise ValueError(f"run manifest evidence hash changed: {path}")
