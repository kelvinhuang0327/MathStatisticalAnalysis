# pyright: reportPrivateUsage=false
"""Extend already-resolved execution lineage chains over newly observed versions."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionCohortKey,
    ExecutionLineageDecision,
    RawExecutionDecisionRow,
    _resolve_execution_group,
    record_execution_lineage_decision,
    resolve_execution_lineage_groups,
    retired_execution_marker,
    verify_execution_lineage_schema,
)
from tools.msa_merge_lineage_chain import _latest_run_by_cohort, _RunEvidence
from tools.msa_merge_lineage_decisions import SkippedCohort, _prepare_evidence_directory

DecisionAction = Literal["SUPERSEDE", "RETIRE"]
IDENTITY_SCHEMA = "msa-existing-chain-extension-retirement/1"


@dataclass(frozen=True)
class ExtensionDecision:
    cohort_key: ExecutionCohortKey
    chain_tip: str
    execution_version: str
    action: DecisionAction
    replacement_execution_version: str
    reason: str
    source_bytes: bytes
    source_path: Path
    source_sha256: str
    manifest_run_id: str | None
    latest_complete_run: tuple[str, str] | None


@dataclass(frozen=True)
class ExtensionCandidate:
    cohort_key: ExecutionCohortKey
    chain_tip: str
    decisions: tuple[ExtensionDecision, ...]


@dataclass(frozen=True)
class ExtensionPlan:
    candidates: tuple[ExtensionCandidate, ...]
    skipped: tuple[SkippedCohort, ...]


def plan_existing_chain_extensions(
    connection: sqlite3.Connection, evidence_directory: Path
) -> ExtensionPlan:
    """Plan one chain advance at most, retiring all other unaccounted versions."""
    owns_snapshot = not connection.in_transaction
    if owns_snapshot:
        connection.execute("BEGIN")
    try:
        plan = _plan_in_snapshot(connection, evidence_directory)
    except BaseException:
        if owns_snapshot and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    if owns_snapshot:
        connection.execute("COMMIT")
    return plan


def _plan_in_snapshot(connection: sqlite3.Connection, evidence_directory: Path) -> ExtensionPlan:
    verify_execution_lineage_schema(connection)
    versions_by_cohort: dict[ExecutionCohortKey, set[str]] = {}
    for lottery, strategy, version, execution in connection.execute(
        "SELECT DISTINCT lottery_type,strategy_id,strategy_version,execution_version "
        "FROM replay_backfill_cells"
    ):
        key = cast(ExecutionCohortKey, (lottery, strategy, version))
        versions_by_cohort.setdefault(key, set()).add(cast(str, execution))

    decisions_by_cohort: dict[ExecutionCohortKey, list[RawExecutionDecisionRow]] = {}
    for row in connection.execute(
        "SELECT decision_type,execution_version,replacement_execution_version,decision_actor,"
        "decision_basis,source_locator,source_sha256,lottery_type,strategy_id,strategy_version "
        "FROM replay_backfill_execution_lineage"
    ):
        key = cast(ExecutionCohortKey, tuple(row[7:10]))
        decisions_by_cohort.setdefault(key, []).append(
            cast(RawExecutionDecisionRow, tuple(row[:7]))
        )

    scopes: dict[ExecutionCohortKey, tuple[str, set[str]]] = {}
    skipped: list[SkippedCohort] = []
    for key, decisions in sorted(decisions_by_cohort.items()):
        versions = versions_by_cohort.get(key, set())
        if not versions:
            continue
        # First validate the stored graph on its own. A malformed or disconnected graph
        # must be left untouched, with the resolver's original reason preserved.
        existing = _resolve_execution_group(key, set(), decisions)
        if existing.lineage_status != "RESOLVED" or existing.effective_execution_version is None:
            skipped.append(SkippedCohort(key, existing.reason))
            continue
        retired = {
            str(row[1])
            for row in decisions
            if row[0] == "SUPERSEDE" and row[2] == retired_execution_marker(str(row[1]))
        }
        outside = versions - set(existing.lineage_execution_versions) - retired
        if outside:
            scopes[key] = (existing.effective_execution_version, outside)

    newest_runs: dict[tuple[ExecutionCohortKey, str], tuple[bool, str, str]] = {}
    selection_evidence = _latest_run_by_cohort(connection, set(scopes), newest_runs)
    bounds = {
        lottery: draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
        for lottery in {key[0] for key in scopes}
    }
    candidates: list[ExtensionCandidate] = []
    for key, (chain_tip, outside) in sorted(scopes.items()):
        tip_latest = newest_runs.get((key, chain_tip))
        tip_latest_complete = tip_latest if tip_latest is not None and tip_latest[0] else None
        selection_end = bounds[key[0]]
        statistics = _version_statistics(connection, key, selection_end)
        qualified: list[tuple[tuple[str, str], str, _RunEvidence]] = []
        for version in sorted(outside):
            evidence = selection_evidence.get((key, version))
            latest = newest_runs.get((key, version))
            cells, _within, complete_cells = statistics.get(version, (0, 0, 0))
            if (
                cells == 0
                or complete_cells != cells
                or evidence is None
                or not evidence.complete
                or latest is None
                or not latest[0]
            ):
                continue
            latest_key = (latest[1], latest[2])
            if tip_latest_complete is None or latest_key > (
                tip_latest_complete[1],
                tip_latest_complete[2],
            ):
                qualified.append((latest_key, version, evidence))

        selected_version: str | None = None
        selected_evidence: _RunEvidence | None = None
        selected_latest: tuple[str, str] | None = None
        if qualified:
            selected_latest, selected_version, selected_evidence = max(qualified)

        cohort_decisions: list[ExtensionDecision] = []
        for version in sorted(outside):
            evidence = selection_evidence.get((key, version))
            latest = newest_runs.get((key, version))
            is_selected = version == selected_version
            if is_selected and selected_evidence is not None and selected_latest is not None:
                source_bytes = selected_evidence.manifest_text.encode("utf-8")
                run_digest = hashlib.sha256(selected_evidence.run_id.encode("utf-8")).hexdigest()
                action: DecisionAction = "SUPERSEDE"
                replacement = selected_version or ""
                reason = (
                    f"COMPLETE_SELECTION_RUN_NEWER_THAN_CHAIN_TIP:"
                    f"{selected_latest[0]}|{selected_latest[1]}"
                )
                source_path = evidence_directory / f"run-manifest-{run_digest}.json"
                manifest_run_id: str | None = selected_evidence.run_id
                latest_identity = selected_latest
            else:
                action = "RETIRE"
                replacement = retired_execution_marker(version)
                cells, _within, complete_cells = statistics.get(version, (0, 0, 0))
                reason = _retirement_reason(
                    evidence,
                    latest,
                    tip_latest_complete,
                    all_cells_complete=cells > 0 and cells == complete_cells,
                )
                payload = _identity_evidence(
                    key,
                    version,
                    chain_tip=chain_tip,
                    selection_end=selection_end,
                    statistics=statistics.get(version, (0, 0, 0)),
                    has_selection_evidence=evidence is not None,
                    latest=latest,
                    reason=reason,
                )
                source_bytes = payload
                identity = hashlib.sha256("\0".join((*key, version)).encode("utf-8")).hexdigest()
                source_path = evidence_directory / f"retired-identity-{identity}.json"
                manifest_run_id = None
                latest_identity = (
                    (latest[1], latest[2]) if latest is not None and latest[0] else None
                )
            cohort_decisions.append(
                ExtensionDecision(
                    cohort_key=key,
                    chain_tip=chain_tip,
                    execution_version=version,
                    action=action,
                    replacement_execution_version=replacement,
                    reason=reason,
                    source_bytes=source_bytes,
                    source_path=source_path,
                    source_sha256=hashlib.sha256(source_bytes).hexdigest(),
                    manifest_run_id=manifest_run_id,
                    latest_complete_run=latest_identity,
                )
            )
        candidates.append(ExtensionCandidate(key, chain_tip, tuple(cohort_decisions)))
    skipped.sort(key=lambda item: (item.cohort_key, item.reason))
    return ExtensionPlan(tuple(candidates), tuple(skipped))


def _retirement_reason(
    evidence: _RunEvidence | None,
    latest: tuple[bool, str, str] | None,
    tip_latest_complete: tuple[bool, str, str] | None,
    *,
    all_cells_complete: bool,
) -> str:
    if not all_cells_complete:
        return "VERSION_HAS_NON_COMPLETE_CELLS"
    if evidence is None:
        return "NO_SELECTION_WINDOW_MANIFEST"
    if not evidence.complete:
        return "INCOMPLETE_SELECTION_RUN"
    if latest is None or not latest[0]:
        return "NO_COMPLETE_RUN_IDENTITY"
    if tip_latest_complete is not None and (latest[1], latest[2]) <= (
        tip_latest_complete[1],
        tip_latest_complete[2],
    ):
        return "NOT_NEWER_THAN_CHAIN_TIP"
    return "NOT_SELECTED_AS_NEWEST_OUTSIDE_VERSION"


def _version_statistics(
    connection: sqlite3.Connection,
    key: ExecutionCohortKey,
    selection_end: int | None,
) -> dict[str, tuple[int, int, int]]:
    within_expression = (
        "0"
        if selection_end is None
        else "CASE WHEN typeof(target_draw_id)='text' AND length(target_draw_id) IN (8,9) "
        "AND instr(target_draw_id,char(0))=0 AND target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(target_draw_id AS INTEGER) BETWEEN 1 AND ? THEN 1 ELSE 0 END"
    )
    parameters: tuple[object, ...] = (*key,) if selection_end is None else (selection_end, *key)
    rows = connection.execute(
        "SELECT execution_version,COUNT(*),SUM(" + within_expression + "),"
        "SUM(CASE WHEN execution_status='COMPLETE' THEN 1 ELSE 0 END) "
        "FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? "
        "AND strategy_version=? GROUP BY execution_version",
        parameters,
    )
    return {
        cast(str, version): (int(cells), int(within or 0), int(complete))
        for version, cells, within, complete in rows
    }


def _identity_evidence(
    key: ExecutionCohortKey,
    version: str,
    *,
    chain_tip: str,
    selection_end: int | None,
    statistics: tuple[int, int, int],
    has_selection_evidence: bool,
    latest: tuple[bool, str, str] | None,
    reason: str,
) -> bytes:
    cells, within, complete_cells = statistics
    ordering: dict[str, object] | None = None
    if latest is not None:
        ordering = {
            "complete": latest[0],
            "created_at": latest[1],
            "run_id_sha256": hashlib.sha256(latest[2].encode("utf-8")).hexdigest(),
        }
    payload: object = json.loads(
        json.dumps(
            {
                "schema": IDENTITY_SCHEMA,
                "lottery_type": key[0],
                "strategy_id": key[1],
                "strategy_version": key[2],
                "execution_version": version,
                "selection_end": selection_end,
                "cells": cells,
                "cells_within_selection": within,
                "complete_cells": complete_cells,
                "earliest_target_within_selection": within > 0,
                "latest_target_within_selection": cells > 0 and within == cells,
                "has_selection_window_run_evidence": has_selection_evidence,
                "ordering_run": ordering,
                "existing_chain_tip": chain_tip,
                "retirement_reason": reason,
            }
        )
    )
    return (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def _decision_id(candidate: ExtensionDecision) -> str:
    identity = "\0".join(
        (
            *candidate.cohort_key,
            candidate.chain_tip,
            candidate.execution_version,
            candidate.action,
            candidate.replacement_execution_version,
            "extend-existing-chain",
        )
    )
    return str(uuid.uuid5(uuid.NAMESPACE_URL, identity))


def extension_decisions(
    candidate: ExtensionDecision, *, decision_actor: str, timestamp: str
) -> ExecutionLineageDecision:
    """Create the immutable edge represented by one extension plan row."""
    lottery, strategy, version = candidate.cohort_key
    return ExecutionLineageDecision(
        decision_id=_decision_id(candidate),
        decision_type="SUPERSEDE",
        lottery_type=lottery,
        strategy_id=strategy,
        strategy_version=version,
        execution_version=(
            candidate.chain_tip if candidate.action == "SUPERSEDE" else candidate.execution_version
        ),
        replacement_execution_version=candidate.replacement_execution_version,
        decision_actor=decision_actor,
        decision_basis=(
            "Rule: extend an already-valid explicit chain only to the newest outside version "
            "with complete execution and a selection-window run manifest; otherwise retire "
            "the outside version with identity evidence. " + candidate.reason
        ),
        source_locator=str(candidate.source_path),
        source_sha256=candidate.source_sha256,
        source_timestamp=timestamp,
    )


def _materialize(decision: ExtensionDecision) -> None:
    path = decision.source_path
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"lineage evidence path is a symlink: {path}")
    if path.exists():
        existing = hashlib.sha256(path.read_bytes()).hexdigest()
        if existing != decision.source_sha256:
            raise ValueError(f"lineage evidence already differs: {path}")
        return
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(decision.source_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def record_existing_chain_extensions(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    decision_actor: str = "msa_merge",
) -> ExtensionPlan:
    """Materialise source evidence and append extension/retirement edges in caller's tx."""
    if not connection.in_transaction:
        raise ValueError("cohort decisions require an active write transaction")
    if not decision_actor.strip():
        raise ValueError("decision actor must not be empty")
    plan = plan_existing_chain_extensions(connection, evidence_directory)
    decisions = tuple(row for cohort in plan.candidates for row in cohort.decisions)
    if decisions:
        _prepare_evidence_directory(evidence_directory)
    timestamp = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    for item in decisions:
        _materialize(item)
        record_execution_lineage_decision(
            connection,
            extension_decisions(item, decision_actor=decision_actor, timestamp=timestamp),
        )
    if plan.candidates:
        resolutions = {
            item.cohort_key: item for item in resolve_execution_lineage_groups(connection)
        }
        for candidate in plan.candidates:
            resolution = resolutions.get(candidate.cohort_key)
            expected = next(
                (
                    item.replacement_execution_version
                    for item in candidate.decisions
                    if item.action == "SUPERSEDE"
                ),
                candidate.chain_tip,
            )
            if (
                resolution is None
                or resolution.lineage_status != "RESOLVED"
                or resolution.effective_execution_version != expected
            ):
                raise ValueError(
                    f"extended lineage readback did not resolve {candidate.cohort_key}"
                )
    return plan
