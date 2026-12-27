# pyright: reportPrivateUsage=false
"""Build source-backed lineage chains for multi-version replay cohorts.

A cohort (lottery, strategy, strategy version) that was replayed under more
than one ``execution_version`` stays ``AMBIGUOUS`` until its lineage names one
ACTIVATE root and a SUPERSEDE chain covering every observed version. This
module writes that chain by one fixed rule: **each strategy counts only its
latest complete execution**, and every other version is marked as superseded.

* A run must fit the experiment selection, including embedded history. It
  is *complete* when every cell of that cohort version is ``COMPLETE``.
* Versions are ordered by their newest complete run (``created_at``, then
  ``run_id``); a version with no complete run sorts before every version that
  has one, by its newest run. The last version in the order is the effective
  one, and it must have a complete run.
* Every decision is backed by the exact stored manifest of the run that
  justifies it (the ACTIVATE root's own run; for each SUPERSEDE edge, the
  replacement's run), materialised under the evidence directory and hashed.

Cohorts that already have any lineage decision are left alone. Nothing here
touches the formal database by itself: ``tools/msa_merge.py
--chain-multi-version-cohorts`` previews the plan and writes it only after the
Owner types ``y``.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionCohortKey,
    ExecutionLineageDecision,
    record_execution_lineage_decision,
    resolve_execution_lineage_groups,
    verify_execution_lineage_schema,
)
from tools.msa_merge_lineage_decisions import (
    SkippedCohort,
)
from tools.msa_merge_lineage_decisions import (
    _manifest_covers_cohort as manifest_covers_cohort,
)
from tools.msa_merge_lineage_decisions import (
    _prepare_evidence_directory as prepare_evidence_directory,
)
from tools.msa_merge_lineage_decisions import (
    _selection_manifest_filter as selection_manifest_filter,
)

DECISION_BASIS_ROOT = (
    "Rule: each strategy counts only its latest complete execution. This is the oldest "
    "observed execution_version of the cohort; source is the exact stored run manifest."
)
DECISION_BASIS_SUPERSEDE = (
    "Rule: each strategy counts only its latest complete execution. The replacement "
    "execution_version has a newer run than this one; source is the exact stored manifest "
    "of the replacement's run."
)


@dataclass(frozen=True)
class ChainLink:
    execution_version: str
    run_id: str
    run_created_at: str
    complete: bool
    manifest_bytes: bytes
    source_path: Path
    source_sha256: str


@dataclass(frozen=True)
class ChainCandidate:
    cohort_key: ExecutionCohortKey
    links: tuple[ChainLink, ...]  # oldest first; the last one is the effective version

    @property
    def effective_execution_version(self) -> str:
        return self.links[-1].execution_version


@dataclass(frozen=True)
class ChainPlan:
    candidates: tuple[ChainCandidate, ...]
    skipped: tuple[SkippedCohort, ...]


@dataclass(frozen=True)
class _RunEvidence:
    run_id: str
    created_at: str
    complete: bool
    manifest_text: str


_RUN_CELL_STREAM_SQL = (
    "SELECT r.run_id,c.lottery_type,c.strategy_id,c.strategy_version,"
    "c.execution_version,c.execution_status, "
    "CASE WHEN typeof(c.target_draw_id)='text' AND length(c.target_draw_id) IN (8,9) "
    "AND instr(c.target_draw_id,char(0))=0 AND c.target_draw_id NOT GLOB '*[^0-9]*' "
    "AND CAST(c.target_draw_id AS INTEGER) BETWEEN 1 AND json_extract(?, '$.' || c.lottery_type) "
    "THEN 1 ELSE 0 END "
    "FROM replay_backfill_runs AS r "
    "CROSS JOIN replay_backfill_run_cells AS rc "
    "JOIN replay_backfill_cells AS c ON c.cell_identity=rc.cell_identity "
    "WHERE rc.run_id=r.run_id ORDER BY r.run_id"
)


def _latest_run_by_cohort(
    connection: sqlite3.Connection,
    eligible_cohorts: set[ExecutionCohortKey],
    newest_runs: dict[tuple[ExecutionCohortKey, str], tuple[bool, str, str]] | None = None,
) -> dict[tuple[ExecutionCohortKey, str], _RunEvidence]:
    """Select each cohort/version's best run from one ordered cell pass.

    The two cursors are ordered by the run primary key, so metadata is read once
    per run and cell rows are consumed as a stream. CROSS JOIN keeps SQLite on
    the ``runs -> run_cells -> cells`` index path and avoids a temporary sort.
    Only the best evidence row per cohort/version is retained in memory.

    When ``newest_runs`` is given it also receives, per cohort/version, the best
    ``(complete, created_at, run_id)`` of any run, inside the selection or not.
    That is identity metadata only: no manifest, target, or result is read for it.
    """
    if not eligible_cohorts:
        return {}

    latest_by_version: dict[tuple[ExecutionCohortKey, str], _RunEvidence] = {}
    bounds = {
        game: draw_upper_bound(game, DrawReadMode.EXPERIMENT)
        for game in {key[0] for key in eligible_cohorts}
    }
    run_rows = connection.execute(
        "SELECT run_id,created_at FROM replay_backfill_runs ORDER BY run_id"
    )
    cell_rows = iter(connection.execute(_RUN_CELL_STREAM_SQL, (json.dumps(bounds),)))
    cell_row = next(cell_rows, None)

    for run_id, created_at in run_rows:
        in_window = True
        complete_by_version: dict[tuple[ExecutionCohortKey, str], bool] = {}
        while cell_row is not None and cell_row[0] == run_id:
            key = cast(
                ExecutionCohortKey,
                tuple(cast(str, value) for value in cell_row[1:4]),
            )
            in_window = in_window and bool(cell_row[6])
            if key in eligible_cohorts:
                execution_version = cast(str, cell_row[4])
                version_key = (key, execution_version)
                complete_by_version[version_key] = (
                    complete_by_version.get(version_key, True)
                    and cell_row[5] == "COMPLETE"
                )
            cell_row = next(cell_rows, None)

        if newest_runs is not None and isinstance(run_id, str):
            for version_key, complete in complete_by_version.items():
                run_key = (complete, str(created_at), run_id)
                newest = newest_runs.get(version_key)
                if newest is None or run_key > newest:
                    newest_runs[version_key] = run_key

        # Dropping individual cells could turn an incomplete run into a complete one.
        # Reject the run as a whole and check embedded history before returning JSON.
        if not in_window or not complete_by_version or not isinstance(run_id, str):
            continue
        lottery = next(iter(complete_by_version))[0][0]
        end = bounds[lottery]
        row = connection.execute(
            "SELECT r.manifest_json FROM replay_backfill_runs r WHERE r.run_id=? AND "
            "CASE WHEN json_valid(r.manifest_json) THEN "
            "json_extract(r.manifest_json,'$.lottery_type')=? ELSE 0 END"
            + selection_manifest_filter(),
            (run_id, lottery, end, end, end),
        ).fetchone()
        if row is None or not isinstance(row[0], str):
            continue
        manifest = row[0]
        for (key, execution_version), complete in complete_by_version.items():
            if not manifest_covers_cohort(manifest, run_id, key, execution_version):
                continue
            evidence = _RunEvidence(
                run_id=run_id,
                created_at=str(created_at),
                complete=complete,
                manifest_text=manifest,
            )
            version_key = (key, execution_version)
            previous = latest_by_version.get(version_key)
            if previous is None or (
                evidence.complete,
                evidence.created_at,
                evidence.run_id,
            ) > (previous.complete, previous.created_at, previous.run_id):
                latest_by_version[version_key] = evidence
    return latest_by_version


def plan_latest_complete_chains(
    connection: sqlite3.Connection, evidence_directory: Path
) -> ChainPlan:
    """Plan an ACTIVATE root and SUPERSEDE chain for each undecided multi-version cohort."""
    owns_snapshot = not connection.in_transaction
    if owns_snapshot:
        connection.execute("BEGIN")
    try:
        plan = _plan_latest_complete_chains_in_snapshot(connection, evidence_directory)
    except BaseException:
        if owns_snapshot and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    if owns_snapshot:
        connection.execute("COMMIT")
    return plan


def _plan_latest_complete_chains_in_snapshot(
    connection: sqlite3.Connection, evidence_directory: Path
) -> ChainPlan:
    verify_execution_lineage_schema(connection)
    versions_by_cohort: dict[ExecutionCohortKey, set[str]] = {}
    for lottery_type, strategy_id, strategy_version, execution_version in connection.execute(
        "SELECT DISTINCT lottery_type,strategy_id,strategy_version,execution_version "
        "FROM replay_backfill_cells"
    ):
        key = cast(ExecutionCohortKey, (lottery_type, strategy_id, strategy_version))
        versions_by_cohort.setdefault(key, set()).add(cast(str, execution_version))
    existing = {
        cast(ExecutionCohortKey, tuple(row))
        for row in connection.execute(
            "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
            "FROM replay_backfill_execution_lineage"
        )
    }
    candidates: list[ChainCandidate] = []
    skipped: list[SkippedCohort] = []
    eligible_cohorts = {
        key
        for key, versions in versions_by_cohort.items()
        if len(versions) >= 2 and key not in existing
    }
    latest_by_version = _latest_run_by_cohort(connection, eligible_cohorts)
    for key, versions in sorted(versions_by_cohort.items()):
        if len(versions) < 2:
            continue
        if key in existing:
            skipped.append(SkippedCohort(key, "EXISTING_LINEAGE_DECISION"))
            continue
        chosen: dict[str, _RunEvidence] = {}
        for version in sorted(versions):
            latest_run = latest_by_version.get((key, version))
            if latest_run is None:
                break
            chosen[version] = latest_run
        if len(chosen) != len(versions):
            skipped.append(SkippedCohort(key, "NO_MATCHING_RUN_MANIFEST"))
            continue
        order = sorted(
            versions,
            key=lambda v: (chosen[v].complete, chosen[v].created_at, chosen[v].run_id, v),
        )
        if not chosen[order[-1]].complete:
            skipped.append(SkippedCohort(key, "NO_COMPLETE_EXECUTION"))
            continue
        last, before = chosen[order[-1]], chosen[order[-2]]
        if before.complete and (before.created_at, before.run_id) == (
            last.created_at,
            last.run_id,
        ):
            skipped.append(SkippedCohort(key, "LATEST_COMPLETE_RUN_TIED"))
            continue
        links: list[ChainLink] = []
        for version in order:
            run = chosen[version]
            manifest_bytes = run.manifest_text.encode("utf-8")
            run_digest = hashlib.sha256(run.run_id.encode("utf-8")).hexdigest()
            links.append(
                ChainLink(
                    execution_version=version,
                    run_id=run.run_id,
                    run_created_at=run.created_at,
                    complete=run.complete,
                    manifest_bytes=manifest_bytes,
                    source_path=evidence_directory / f"run-manifest-{run_digest}.json",
                    source_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                )
            )
        candidates.append(ChainCandidate(key, tuple(links)))
    return ChainPlan(tuple(candidates), tuple(skipped))


def chain_decisions(
    candidate: ChainCandidate, *, decision_actor: str, timestamp: str
) -> tuple[ExecutionLineageDecision, ...]:
    """The ACTIVATE root and SUPERSEDE edges that make the last link effective."""
    lottery_type, strategy_id, strategy_version = candidate.cohort_key
    root = candidate.links[0]
    decisions = [
        ExecutionLineageDecision(
            decision_id=str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    "\0".join((*candidate.cohort_key, root.execution_version, "ACTIVATE")),
                )
            ),
            decision_type="ACTIVATE",
            lottery_type=lottery_type,
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            execution_version=root.execution_version,
            replacement_execution_version=None,
            decision_actor=decision_actor,
            decision_basis=DECISION_BASIS_ROOT,
            source_locator=str(root.source_path),
            source_sha256=root.source_sha256,
            source_timestamp=timestamp,
        )
    ]
    for prior, replacement in zip(candidate.links, candidate.links[1:], strict=False):
        decisions.append(
            ExecutionLineageDecision(
                decision_id=str(
                    uuid.uuid5(
                        uuid.NAMESPACE_URL,
                        "\0".join(
                            (
                                *candidate.cohort_key,
                                prior.execution_version,
                                replacement.execution_version,
                                "SUPERSEDE",
                            )
                        ),
                    )
                ),
                decision_type="SUPERSEDE",
                lottery_type=lottery_type,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                execution_version=prior.execution_version,
                replacement_execution_version=replacement.execution_version,
                decision_actor=decision_actor,
                decision_basis=DECISION_BASIS_SUPERSEDE,
                source_locator=str(replacement.source_path),
                source_sha256=replacement.source_sha256,
                source_timestamp=timestamp,
            )
        )
    return tuple(decisions)


def record_latest_complete_chains(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    decision_actor: str = "msa_merge",
    select: Callable[[ChainPlan], ChainPlan] | None = None,
) -> ChainPlan:
    """Materialise the manifests and record each planned chain, then read it back."""
    if not connection.in_transaction:
        raise ValueError("cohort decisions require an active write transaction")
    if not decision_actor.strip():
        raise ValueError("decision actor must not be empty")
    plan = plan_latest_complete_chains(connection, evidence_directory)
    if select is not None:
        plan = select(plan)
    if plan.candidates:
        prepare_evidence_directory(evidence_directory)
    timestamp = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    for candidate in plan.candidates:
        for link in candidate.links:
            _materialize(link)
        for decision in chain_decisions(
            candidate, decision_actor=decision_actor, timestamp=timestamp
        ):
            record_execution_lineage_decision(connection, decision)
    if plan.candidates:
        resolved = {item.cohort_key: item for item in resolve_execution_lineage_groups(connection)}
        for candidate in plan.candidates:
            resolution = resolved.get(candidate.cohort_key)
            if (
                resolution is None
                or resolution.lineage_status != "RESOLVED"
                or resolution.effective_execution_version != candidate.effective_execution_version
            ):
                raise ValueError(f"lineage chain readback did not resolve {candidate.cohort_key}")
    return plan


def _materialize(link: ChainLink) -> None:
    path = link.source_path
    if path.is_symlink():
        raise ValueError(f"run manifest evidence must not be a symlink: {path}")
    if path.exists():
        if not path.is_file() or path.read_bytes() != link.manifest_bytes:
            raise ValueError(f"existing run manifest evidence differs: {path}")
    else:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(link.manifest_bytes)
            stream.flush()
            os.fsync(stream.fileno())
    if hashlib.sha256(path.read_bytes()).hexdigest() != link.source_sha256:
        raise ValueError(f"run manifest evidence hash changed: {path}")
