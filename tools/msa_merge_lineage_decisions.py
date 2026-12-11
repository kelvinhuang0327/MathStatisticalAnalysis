"""Build source-backed ACTIVATE decisions for single-version replay cohorts."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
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


def plan_single_version_activations(
    connection: sqlite3.Connection, evidence_directory: Path
) -> ActivationPlan:
    """Return decisions only for unambiguous one-version cohorts with a matching run manifest."""
    verify_execution_lineage_schema(connection)
    versions_by_cohort: dict[ExecutionCohortKey, set[str]] = {}
    for lottery_type, strategy_id, strategy_version, execution_version in connection.execute(
        "SELECT lottery_type,strategy_id,strategy_version,execution_version "
        "FROM replay_backfill_cells "
        "GROUP BY lottery_type,strategy_id,strategy_version,execution_version "
        "ORDER BY lottery_type,strategy_id,strategy_version,execution_version"
    ):
        key = cast(ExecutionCohortKey, (lottery_type, strategy_id, strategy_version))
        versions_by_cohort.setdefault(key, set()).add(cast(str, execution_version))

    existing = {
        cast(ExecutionCohortKey, (lottery_type, strategy_id, strategy_version))
        for lottery_type, strategy_id, strategy_version in connection.execute(
            "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
            "FROM replay_backfill_execution_lineage"
        )
    }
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
        rows = connection.execute(
            "SELECT DISTINCT r.run_id,r.manifest_json "
            "FROM replay_backfill_runs r "
            "JOIN replay_backfill_run_cells rc ON rc.run_id=r.run_id "
            "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
            "WHERE c.lottery_type=? AND c.strategy_id=? AND c.strategy_version=? "
            "AND c.execution_version=? ORDER BY r.run_id",
            (*key, execution_version),
        )
        selected: tuple[str, str] | None = None
        for run_id_value, manifest_value in rows:
            if not isinstance(run_id_value, str) or not isinstance(manifest_value, str):
                continue
            if _manifest_covers_cohort(manifest_value, run_id_value, key, execution_version):
                selected = (run_id_value, manifest_value)
                break
        if selected is None:
            skipped.append(SkippedCohort(key, "NO_MATCHING_RUN_MANIFEST"))
            continue

        run_id, manifest_text = selected
        manifest_bytes = manifest_text.encode("utf-8")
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
) -> ActivationPlan:
    """Materialize exact stored manifests and record source-hashed ACTIVATE rows."""
    if not connection.in_transaction:
        raise ValueError("cohort decisions require an active write transaction")
    if not decision_actor.strip():
        raise ValueError("decision actor must not be empty")
    plan = plan_single_version_activations(connection, evidence_directory)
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


def _manifest_covers_cohort(
    manifest_text: str,
    run_id: str,
    cohort_key: ExecutionCohortKey,
    execution_version: str,
) -> bool:
    try:
        manifest_value = json.loads(manifest_text)
    except json.JSONDecodeError:
        return False
    if type(manifest_value) is not dict:
        return False
    manifest = cast(dict[str, object], manifest_value)
    if manifest.get("run_id") not in (None, run_id):
        return False
    if manifest.get("lottery_type") != cohort_key[0]:
        return False
    strategies_value = manifest.get("strategies")
    if type(strategies_value) is not list:
        return False
    for strategy_value in cast(list[object], strategies_value):
        if type(strategy_value) is not dict:
            continue
        strategy = cast(dict[str, object], strategy_value)
        if (
            strategy.get("strategy_id") == cohort_key[1]
            and strategy.get("strategy_version") == cohort_key[2]
            and strategy.get("execution_version", manifest.get("execution_version"))
            == execution_version
        ):
            return True
    return False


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
