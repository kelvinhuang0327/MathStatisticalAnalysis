# pyright: reportPrivateUsage=false
"""Terminal-evidence lineage for multi-version replay cohorts (opt-in mode).

``tools/msa_merge.py --chain-multi-version-cohorts --terminal-evidence-only``
previews these decisions and writes them only after the Owner types ``y``.
Without ``--terminal-evidence-only`` nothing here runs.

The rule is the same as the default chain mode: **each strategy counts only its
latest complete execution**. The ranking reads only that terminal execution, so
only the terminal has to pass the existing selection-window evidence check (the
exact stored run manifest covers the cohort, every target and embedded history
is within the experiment selection end, and every cell of the version in that
run is ``COMPLETE``). Earlier executions keep identity evidence only.

* Versions are ordered by ``(complete, created_at, run_id)`` of one run: the
  newest run that passes the selection-window evidence check when the version
  has one, otherwise the version's newest run of any kind (identity metadata
  only, no manifest, target, or result). The last version is the terminal; the
  order never looks at a score. When every version has selection-window
  evidence this is exactly the default chain mode's order.
* An undecided cohort receives ACTIVATE for the terminal and one retirement edge
  (``retired_execution_marker``) per earlier version.
* A cohort whose explicit chain fails only because observed versions lie
  outside it (``OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN``) keeps every
  existing decision row. When the chain's effective version is the terminal,
  each outside version receives a retirement edge; nothing else is written.
* When a later, complete, selection-qualified execution is the terminal, an
  existing explicit chain advances with one edge from its current terminal to
  the new terminal. Earlier chain rows stay immutable; other outside versions
  still receive retirement edges.
* The advance happens only when the new terminal evaluates every selection draw
  the current one evaluates; otherwise the cohort is skipped whole with
  ``SHORTER_EVALUATION_WINDOW`` and both counts, and nothing is written for it.
* Every other cohort with a lineage decision is left alone.

Evidence files never contain a draw number after the selection end, a winning
number, or a score: the terminal's file is its stored manifest, which already
passed the selection filter, and an earlier version's file holds only counts,
selection-window flags, and run ordering metadata (the run id is hashed).
"""

from __future__ import annotations

import hashlib
import json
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
    RawExecutionDecisionRow,
    _resolve_execution_group,
    record_execution_lineage_decision,
    resolve_execution_lineage_groups,
    retired_execution_marker,
    verify_execution_lineage_schema,
)
from tools.msa_merge_lineage_chain import (
    ChainLink,
    _latest_run_by_cohort,
    _materialize,
    _RunEvidence,
)
from tools.msa_merge_lineage_decisions import SkippedCohort
from tools.msa_merge_lineage_decisions import (
    _prepare_evidence_directory as prepare_evidence_directory,
)
from tools.msa_merge_lineage_extend import (
    _refresh_warmup_run_evidence,
    _shorter_window_reason,
    _warmup_eligibility_by_version,
    _WarmupVersionStatus,
)
from tools.msa_merge_preflight import _trusted_insufficient_history_reason

PRIOR_IDENTITY_SCHEMA = "msa-terminal-evidence-prior-identity/1"
DECISION_BASIS_TERMINAL = (
    "Rule (terminal-evidence mode): each strategy counts only its latest complete "
    "execution. This execution_version is the latest by completion and run creation time "
    "and has complete selection-window evidence; source is the exact stored run manifest."
)
DECISION_BASIS_RETIRED = (
    "Rule (terminal-evidence mode): each strategy counts only its latest complete "
    "execution. This earlier execution_version is retired and never ranked; source is its "
    "identity evidence (cell counts, selection-window flags, and run ordering metadata)."
)
EXISTING_REASON = "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"

_IN_SELECTION = (
    "CASE WHEN typeof(target_draw_id)='text' AND length(target_draw_id) IN (8,9) "
    "AND instr(target_draw_id,char(0))=0 AND target_draw_id NOT GLOB '*[^0-9]*' "
    "AND CAST(target_draw_id AS INTEGER) BETWEEN 1 AND ? THEN 1 ELSE 0 END"
)

type RunKey = tuple[bool, str, str]


@dataclass(frozen=True)
class PriorIdentity:
    execution_version: str
    evidence_bytes: bytes
    source_path: Path
    source_sha256: str
    cells: int
    cells_within_selection: int


@dataclass(frozen=True)
class TerminalEvidenceCandidate:
    cohort_key: ExecutionCohortKey
    terminal: ChainLink
    activate_terminal: bool  # False: an existing explicit chain already ends at the terminal
    priors: tuple[PriorIdentity, ...]  # oldest first
    superseded_terminal: str | None = None  # existing chain tip advanced to terminal

    @property
    def effective_execution_version(self) -> str:
        return self.terminal.execution_version


@dataclass(frozen=True)
class TerminalEvidencePlan:
    candidates: tuple[TerminalEvidenceCandidate, ...]
    skipped: tuple[SkippedCohort, ...]


@dataclass(frozen=True)
class _Scope:
    versions: frozenset[str]  # versions ordered to find the terminal
    existing_terminal: str | None  # effective version of an existing explicit chain


def plan_terminal_evidence_chains(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    allow_leading_warmup: bool = False,
    independent_rosters: dict[ExecutionCohortKey, dict[str, object]] | None = None,
    only_strategy: tuple[str, ...] = (),
    verify_undecided_activation_compatibility: bool = False,
) -> TerminalEvidencePlan:
    """Plan terminal-evidence decisions for multi-version cohorts in one read snapshot."""
    owns_snapshot = not connection.in_transaction
    if owns_snapshot:
        connection.execute("BEGIN")
    try:
        plan = _plan_in_snapshot(
            connection,
            evidence_directory,
            allow_leading_warmup=allow_leading_warmup,
            independent_rosters=independent_rosters,
            only_strategy=only_strategy,
            verify_undecided_activation_compatibility=(
                verify_undecided_activation_compatibility
            ),
        )
    except BaseException:
        if owns_snapshot and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    if owns_snapshot:
        connection.execute("COMMIT")
    return plan


def _plan_in_snapshot(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    allow_leading_warmup: bool = False,
    independent_rosters: dict[ExecutionCohortKey, dict[str, object]] | None = None,
    only_strategy: tuple[str, ...] = (),
    verify_undecided_activation_compatibility: bool = False,
) -> TerminalEvidencePlan:
    verify_execution_lineage_schema(connection)
    versions_by_cohort: dict[ExecutionCohortKey, set[str]] = {}
    for lottery_type, strategy_id, strategy_version, execution_version in connection.execute(
        "SELECT DISTINCT lottery_type,strategy_id,strategy_version,execution_version "
        "FROM replay_backfill_cells"
    ):
        key = cast(ExecutionCohortKey, (lottery_type, strategy_id, strategy_version))
        versions_by_cohort.setdefault(key, set()).add(cast(str, execution_version))
    selected_keys = _selected_cohort_keys(versions_by_cohort, only_strategy)
    decisions: dict[ExecutionCohortKey, list[RawExecutionDecisionRow]] = {}
    for row in connection.execute(
        "SELECT decision_type,execution_version,replacement_execution_version,"
        "decision_actor,decision_basis,source_locator,source_sha256,"
        "lottery_type,strategy_id,strategy_version "
        "FROM replay_backfill_execution_lineage"
    ):
        key = cast(ExecutionCohortKey, tuple(cast(str, value) for value in row[7:10]))
        decisions.setdefault(key, []).append(tuple(row[:7]))

    skipped: list[SkippedCohort] = []
    scopes: dict[ExecutionCohortKey, _Scope] = {}
    for key, versions in sorted(versions_by_cohort.items()):
        if selected_keys is not None and key not in selected_keys:
            continue
        if len(versions) < 2:
            if selected_keys is not None:
                skipped.append(SkippedCohort(key, "NOT_MULTI_VERSION_COHORT"))
            continue
        rows = decisions.get(key)
        if not rows:
            scopes[key] = _Scope(frozenset(versions), None)
            continue
        if _resolve_execution_group(key, versions, rows).reason != EXISTING_REASON:
            skipped.append(SkippedCohort(key, "EXISTING_LINEAGE_DECISION"))
            continue
        # The same rows with nothing observed: the explicit chain on its own.
        chain = _resolve_execution_group(key, set(), rows)
        if chain.lineage_status != "RESOLVED" or chain.effective_execution_version is None:
            skipped.append(SkippedCohort(key, "EXISTING_LINEAGE_DECISION"))
            continue
        retired = {
            str(row[1])
            for row in rows
            if row[0] == "SUPERSEDE" and row[2] == retired_execution_marker(str(row[1]))
        }
        outside = versions - set(chain.lineage_execution_versions) - retired
        scopes[key] = _Scope(
            frozenset({*outside, chain.effective_execution_version}),
            chain.effective_execution_version,
        )

    newest_runs: dict[tuple[ExecutionCohortKey, str], RunKey] = {}
    evidence = _latest_run_by_cohort(connection, set(scopes), newest_runs)
    bounds = {
        game: draw_upper_bound(game, DrawReadMode.EXPERIMENT) for game in {key[0] for key in scopes}
    }
    warmup_by_cohort: dict[ExecutionCohortKey, dict[str, _WarmupVersionStatus]] = {}
    untrusted_warmup_versions: set[tuple[ExecutionCohortKey, str]] = set()
    if allow_leading_warmup and scopes:
        warmup_targets: set[tuple[ExecutionCohortKey, str]] = set()
        for key, scope in scopes.items():
            cohort_warmup = _warmup_eligibility_by_version(connection, key)
            warmup_by_cohort[key] = cohort_warmup
            for version in scope.versions:
                status = cohort_warmup.get(version)
                if status is not None and status.eligible and status.has_not_eligible:
                    version_key = (key, version)
                    if _trusted_leading_warmup_reasons(connection, key, version):
                        warmup_targets.add(version_key)
                    else:
                        untrusted_warmup_versions.add(version_key)
        _refresh_warmup_run_evidence(
            connection,
            warmup_targets,
            bounds,
            newest_runs,
            evidence,
        )
    candidates: list[TerminalEvidenceCandidate] = []
    for key, scope in sorted(scopes.items()):
        cohort_warmup = warmup_by_cohort.get(key, {})
        if any(untrusted_key == key for untrusted_key, _ in untrusted_warmup_versions):
            skipped.append(SkippedCohort(key, "UNTRUSTED_LEADING_WARMUP_REASON"))
            continue
        order_keys: dict[str, RunKey] = {}
        for version in scope.versions:
            selected = evidence.get((key, version))
            run_key = (
                (selected.complete, selected.created_at, selected.run_id)
                if selected is not None
                else newest_runs.get((key, version))
            )
            if run_key is not None:
                if (
                    allow_leading_warmup
                    and not cohort_warmup.get(
                        version,
                        _WarmupVersionStatus(eligible=False, has_not_eligible=False),
                    ).eligible
                ):
                    run_key = (False, run_key[1], run_key[2])
                order_keys[version] = run_key
        if len(order_keys) != len(scope.versions):
            skipped.append(SkippedCohort(key, "EXECUTION_VERSION_WITHOUT_RUN"))
            continue
        order = sorted(scope.versions, key=lambda v: (*order_keys[v], v))
        terminal_version = order[-1]
        if (key, terminal_version) in untrusted_warmup_versions:
            skipped.append(SkippedCohort(key, "UNTRUSTED_LEADING_WARMUP_REASON"))
            continue
        bound = bounds[key[0]]
        if bound is None:
            skipped.append(SkippedCohort(key, "NO_EXPERIMENT_BOUNDARY"))
            continue
        terminal_run = evidence.get((key, terminal_version))
        if terminal_run is None:
            reason = "NO_MATCHING_RUN_MANIFEST"
            if allow_leading_warmup:
                reason = _typed_closure_reason(
                    connection, key, scope.versions, selection_end=bound
                ) or reason
            skipped.append(SkippedCohort(key, reason))
            continue
        terminal_complete = terminal_run.complete and (
            not allow_leading_warmup
            or cohort_warmup.get(
                terminal_version,
                _WarmupVersionStatus(eligible=False, has_not_eligible=False),
            ).eligible
        )
        if not terminal_complete:
            reason = "NO_COMPLETE_EXECUTION"
            if allow_leading_warmup:
                reason = _typed_closure_reason(
                    connection, key, scope.versions, selection_end=bound
                ) or reason
            skipped.append(SkippedCohort(key, reason))
            continue
        before = order_keys[order[-2]]
        if before[0] and before[1:] == (terminal_run.created_at, terminal_run.run_id):
            skipped.append(SkippedCohort(key, "LATEST_COMPLETE_RUN_TIED"))
            continue
        terminal = _terminal_link(terminal_version, terminal_run, evidence_directory)
        statistics = _version_statistics(connection, key, bound)
        superseded_terminal = (
            scope.existing_terminal
            if scope.existing_terminal is not None and terminal_version != scope.existing_terminal
            else None
        )
        priors = tuple(
            _prior_identity(
                key,
                version,
                statistics.get(version, (0, 0, 0)),
                bound=bound,
                order_key=order_keys[version],
                has_selection_evidence=(key, version) in evidence,
                terminal=terminal,
                evidence_directory=evidence_directory,
            )
            for version in order[:-1]
            if version != superseded_terminal
        )
        candidate = TerminalEvidenceCandidate(
            cohort_key=key,
            terminal=terminal,
            activate_terminal=scope.existing_terminal is None,
            priors=priors,
            superseded_terminal=superseded_terminal,
        )
        if independent_rosters is not None:
            contract = independent_rosters.get(key)
            if contract is None:
                skipped.append(SkippedCohort(key, "INDEPENDENT_ROSTER_UNKNOWN"))
                continue
            reason = _independent_roster_reason(
                connection,
                candidate,
                contract,
                allow_leading_warmup=allow_leading_warmup,
            )
            if reason is not None:
                skipped.append(SkippedCohort(key, reason))
                continue
        # Last gate, so every earlier refusal keeps its own reason.
        if superseded_terminal is not None:
            blocked = _shorter_window_reason(
                connection,
                key,
                current=superseded_terminal,
                replacement=terminal_version,
                selection_end=bound,
            )
            if blocked is not None:
                skipped.append(SkippedCohort(key, blocked))
                continue
        if verify_undecided_activation_compatibility and candidate.activate_terminal:
            blocked = _undecided_activation_compatibility_reason(
                connection,
                key,
                terminal_version,
                tuple(prior.execution_version for prior in priors),
                selection_end=bound,
            )
            if blocked is not None:
                skipped.append(SkippedCohort(key, blocked))
                continue
        candidates.append(candidate)
    skipped.sort(key=lambda item: item.cohort_key)
    return TerminalEvidencePlan(tuple(candidates), tuple(skipped))


def _selected_cohort_keys(
    versions_by_cohort: dict[ExecutionCohortKey, set[str]],
    names: tuple[str, ...],
) -> set[ExecutionCohortKey] | None:
    """Resolve a named selection to cohort keys and reject unknown or overlapping names."""
    if not names:
        return None
    if any(not name.strip() for name in names):
        raise ValueError("strategy selection refused: method names must not be empty")
    selected: set[ExecutionCohortKey] = set()
    for name in names:
        matches = {
            key for key in versions_by_cohort if name in (key[1], "|".join(key))
        }
        if not matches:
            raise ValueError(f"strategy selection refused: {name}: unknown strategy")
        repeated = selected & matches
        if repeated:
            repeated_name = "|".join(sorted(repeated)[0])
            raise ValueError(f"strategy selection refused: {name}: repeats {repeated_name}")
        selected.update(matches)
    return selected


def _selection_status_counts(
    connection: sqlite3.Connection,
    key: ExecutionCohortKey,
    execution_version: str,
    selection_end: int,
) -> dict[str, int]:
    """Count statuses only for valid target IDs at or before the selection end."""
    rows = connection.execute(
        "SELECT execution_status,COUNT(*) FROM replay_backfill_cells "
        "WHERE lottery_type=? AND strategy_id=? AND strategy_version=? "
        "AND execution_version=? AND typeof(target_draw_id)='text' "
        "AND length(target_draw_id) IN (8,9) AND instr(target_draw_id,char(0))=0 "
        "AND target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(target_draw_id AS INTEGER) BETWEEN 1 AND ? "
        "GROUP BY execution_status",
        (*key, execution_version, selection_end),
    )
    return {cast(str, status): int(count) for status, count in rows}


def _typed_closure_reason(
    connection: sqlite3.Connection,
    key: ExecutionCohortKey,
    versions: frozenset[str],
    *,
    selection_end: int,
) -> str | None:
    for version in sorted(versions):
        status_counts = _selection_status_counts(connection, key, version, selection_end)
        typed_closure = status_counts.get("TYPED_CLOSURE", 0)
        if typed_closure:
            return (
                "TYPED_CLOSURE"
                f"(version={version},complete={status_counts.get('COMPLETE', 0)},"
                f"not_eligible={status_counts.get('NOT_ELIGIBLE', 0)},"
                f"typed_closure={typed_closure},failed={status_counts.get('FAILED', 0)},"
                f"within_selection={sum(status_counts.values())})"
            )
    return None


def _complete_ticket_faces(
    connection: sqlite3.Connection,
    key: ExecutionCohortKey,
    execution_version: str,
    selection_end: int,
) -> tuple[dict[int, tuple[tuple[int, object, object], ...]], int, int]:
    """Return per-draw ticket positions and number JSON, bounded by the selection end."""
    rows = connection.execute(
        "SELECT c.target_draw_id,c.cell_identity,t.ticket_position,"
        "t.main_numbers_json,t.special_numbers_json "
        "FROM replay_backfill_cells c LEFT JOIN replay_backfill_tickets t "
        "ON t.cell_identity=c.cell_identity "
        "WHERE c.lottery_type=? AND c.strategy_id=? AND c.strategy_version=? "
        "AND c.execution_version=? AND c.execution_status='COMPLETE' "
        "AND typeof(c.target_draw_id)='text' AND length(c.target_draw_id) IN (8,9) "
        "AND instr(c.target_draw_id,char(0))=0 AND c.target_draw_id NOT GLOB '*[^0-9]*' "
        "AND CAST(c.target_draw_id AS INTEGER) BETWEEN 1 AND ? "
        "ORDER BY CAST(c.target_draw_id AS INTEGER),c.cell_identity,t.ticket_position",
        (*key, execution_version, selection_end),
    )
    faces: dict[int, list[tuple[int, object, object]]] = {}
    cell_by_draw: dict[int, str] = {}
    missing_ticket_rows = 0
    duplicate_periods = 0
    for raw_draw, raw_cell, raw_position, raw_main, raw_special in rows:
        draw = int(cast(str, raw_draw))
        cell_identity = cast(str, raw_cell)
        previous_cell = cell_by_draw.get(draw)
        if previous_cell is not None and previous_cell != cell_identity:
            duplicate_periods += 1
            continue
        cell_by_draw[draw] = cell_identity
        draw_faces = faces.setdefault(draw, [])
        if raw_position is None or raw_main is None or raw_special is None:
            continue
        try:
            main_numbers: object = json.loads(cast(str, raw_main))
            special_numbers: object = json.loads(cast(str, raw_special))
        except (TypeError, ValueError, json.JSONDecodeError):
            missing_ticket_rows += 1
            continue
        draw_faces.append((int(cast(int, raw_position)), main_numbers, special_numbers))
    for draw in cell_by_draw:
        if not faces.get(draw):
            missing_ticket_rows += 1
    return (
        {
            draw: tuple(sorted(draw_faces, key=lambda face: face[0]))
            for draw, draw_faces in faces.items()
        },
        missing_ticket_rows,
        duplicate_periods,
    )


def _undecided_activation_compatibility_reason(
    connection: sqlite3.Connection,
    key: ExecutionCohortKey,
    terminal_version: str,
    prior_versions: tuple[str, ...],
    *,
    selection_end: int,
) -> str | None:
    """Require the selected version to cover and exactly match every prior ticket face."""
    terminal, terminal_ticket_errors, terminal_duplicate_periods = _complete_ticket_faces(
        connection, key, terminal_version, selection_end
    )
    if terminal_duplicate_periods:
        return (
            "DUPLICATE_COMPLETE_PERIODS"
            f"(version={terminal_version},duplicate={terminal_duplicate_periods},"
            f"complete={len(terminal)})"
        )
    if not terminal:
        return f"NO_COMPLETE_SELECTION_PERIODS(version={terminal_version},complete=0)"
    if terminal_ticket_errors:
        return (
            "TICKET_ROWS_MISSING"
            f"(version={terminal_version},complete={len(terminal)},"
            f"missing={terminal_ticket_errors})"
        )
    for prior_version in prior_versions:
        prior, prior_ticket_errors, prior_duplicate_periods = _complete_ticket_faces(
            connection, key, prior_version, selection_end
        )
        if prior_duplicate_periods:
            return (
                "DUPLICATE_COMPLETE_PERIODS"
                f"(version={prior_version},duplicate={prior_duplicate_periods},"
                f"complete={len(prior)})"
            )
        if not prior:
            return f"NO_PRIOR_COMPLETE_SELECTION_PERIODS(version={prior_version},complete=0)"
        if prior_ticket_errors:
            return (
                "TICKET_ROWS_MISSING"
                f"(version={prior_version},complete={len(prior)},"
                f"missing={prior_ticket_errors})"
            )
        missing = prior.keys() - terminal.keys()
        if missing:
            return (
                "COMPLETED_PERIODS_NOT_COVERED"
                f"(prior={prior_version},old={len(prior)},new={len(terminal)},"
                f"missing={len(missing)})"
            )
        common = prior.keys() & terminal.keys()
        different = sum(prior[draw] != terminal[draw] for draw in common)
        if different:
            return (
                "TICKET_FACE_MISMATCH"
                f"(prior={prior_version},old={len(prior)},new={len(terminal)},"
                f"common={len(common)},different={different})"
            )
    return None


def _independent_roster_reason(
    connection: sqlite3.Connection,
    candidate: TerminalEvidenceCandidate,
    contract: dict[str, object],
    *,
    allow_leading_warmup: bool = False,
) -> str | None:
    """Require an independently hashed, precommitted roster to match this run."""
    required = (
        "contract_id",
        "lottery_type",
        "strategy_id",
        "strategy_version",
        "dataset_identity",
        "target_draw_ids",
        "precommitted_at",
        "selection_boundary",
        "precommitted",
        "source_summary_sha256",
    )
    if any(name not in contract for name in required) or contract.get("precommitted") is not True:
        return "INDEPENDENT_ROSTER_UNKNOWN"
    targets = contract.get("target_draw_ids")
    boundary = contract.get("selection_boundary")
    if (
        not isinstance(targets, list)
        or not targets
        or not isinstance(boundary, str)
        or not boundary.isascii()
        or not boundary.isdigit()
    ):
        return "INDEPENDENT_ROSTER_UNKNOWN"
    raw_target_ids = cast(list[object], targets)
    if any(type(item) is not str for item in raw_target_ids):
        return "INDEPENDENT_ROSTER_UNKNOWN"
    target_ids = cast(list[str], raw_target_ids)
    if len(set(target_ids)) != len(target_ids):
        return "INDEPENDENT_ROSTER_MISMATCH"
    if any(
        not item.isascii() or not item.isdigit() or int(item) > int(boundary) for item in target_ids
    ):
        return "INDEPENDENT_ROSTER_MISMATCH"
    lottery_type, strategy_id, strategy_version = candidate.cohort_key
    if (
        contract.get("lottery_type") != lottery_type
        or contract.get("strategy_id") != strategy_id
        or contract.get("strategy_version") != strategy_version
    ):
        return "INDEPENDENT_ROSTER_MISMATCH"
    summary = {
        name: contract[name]
        for name in required
        if name not in ("precommitted", "source_summary_sha256")
    }
    encoded = json.dumps(
        json.loads(json.dumps(summary)), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    if hashlib.sha256(encoded).hexdigest() != contract.get("source_summary_sha256"):
        return "INDEPENDENT_ROSTER_MISMATCH"
    try:
        committed_at = datetime.fromisoformat(
            str(contract["precommitted_at"]).replace("Z", "+00:00")
        )
        run_created_at = datetime.fromisoformat(
            candidate.terminal.run_created_at.replace("Z", "+00:00")
        )
        if committed_at.tzinfo is None or run_created_at.tzinfo is None:
            return "INDEPENDENT_ROSTER_UNKNOWN"
        if committed_at.astimezone(UTC) > run_created_at.astimezone(UTC):
            return "INDEPENDENT_ROSTER_MISMATCH"
    except (TypeError, ValueError):
        return "INDEPENDENT_ROSTER_UNKNOWN"

    try:
        row = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id=?",
            (candidate.terminal.run_id,),
        ).fetchone()
        if row is None or not isinstance(row[0], str):
            return "INDEPENDENT_ROSTER_UNKNOWN"
        parsed_manifest = json.loads(row[0])
        if not isinstance(parsed_manifest, dict):
            return "INDEPENDENT_ROSTER_UNKNOWN"
        manifest = cast(dict[str, object], parsed_manifest)
        manifest_fields = (
            "run_id",
            "lottery_type",
            "dataset_identity",
            "selection_contract_id",
            "target_draw_ids",
            "source_summary_sha256",
            "strategies",
        )
        if any(name not in manifest for name in manifest_fields):
            return "INDEPENDENT_ROSTER_UNKNOWN"
        if (
            manifest.get("run_id") != candidate.terminal.run_id
            or manifest.get("lottery_type") != lottery_type
            or manifest.get("dataset_identity") != contract.get("dataset_identity")
            or manifest.get("selection_contract_id") != contract.get("contract_id")
            or manifest.get("target_draw_ids") != targets
            or manifest.get("source_summary_sha256") != contract.get("source_summary_sha256")
        ):
            return "INDEPENDENT_ROSTER_MISMATCH"
        strategies = manifest.get("strategies")
        if not isinstance(strategies, list) or not any(
            isinstance(item, dict)
            and cast(dict[str, object], item).get("strategy_id") == strategy_id
            and cast(dict[str, object], item).get("strategy_version") == strategy_version
            and cast(dict[str, object], item).get("execution_version")
            == candidate.terminal.execution_version
            for item in cast(list[object], strategies)
        ):
            return "INDEPENDENT_ROSTER_MISMATCH"
        rows = connection.execute(
            "SELECT c.lottery_type,c.strategy_id,c.strategy_version,c.execution_version,"
            "c.dataset_identity,c.target_draw_id,c.execution_status,c.payload_json "
            "FROM replay_backfill_run_cells rc JOIN replay_backfill_cells c "
            "ON c.cell_identity=rc.cell_identity WHERE rc.run_id=? AND c.lottery_type=? "
            "AND c.strategy_id=? AND c.strategy_version=? AND c.execution_version=? "
            "ORDER BY c.target_draw_date,c.target_draw_id,c.cell_identity",
            (
                candidate.terminal.run_id,
                lottery_type,
                strategy_id,
                strategy_version,
                candidate.terminal.execution_version,
            ),
        ).fetchall()
        if tuple(item[5] for item in rows) != tuple(target_ids):
            return "INDEPENDENT_ROSTER_MISMATCH"
        if any(item[4] != contract.get("dataset_identity") for item in rows):
            return "INDEPENDENT_ROSTER_MISMATCH"
        statuses = [cast(str, item[6]) for item in rows]
        if not allow_leading_warmup:
            if any(status != "COMPLETE" for status in statuses):
                return "INDEPENDENT_ROSTER_MISMATCH"
        else:
            first_complete = next(
                (index for index, status in enumerate(statuses) if status == "COMPLETE"),
                None,
            )
            if first_complete is None or any(
                status != "NOT_ELIGIBLE" for status in statuses[:first_complete]
            ):
                return "INDEPENDENT_ROSTER_MISMATCH"
            if any(status != "COMPLETE" for status in statuses[first_complete:]):
                return "INDEPENDENT_ROSTER_MISMATCH"
            if not all(
                _trusted_insufficient_history_reason(rows[index][7])
                for index in range(first_complete)
            ):
                return "INDEPENDENT_ROSTER_MISMATCH"
    except (TypeError, ValueError, sqlite3.Error):
        return "INDEPENDENT_ROSTER_UNKNOWN"
    return None


def _trusted_leading_warmup_reasons(
    connection: sqlite3.Connection,
    key: ExecutionCohortKey,
    execution_version: str,
) -> bool:
    """Require every status-based warmup cell to carry the controller's trusted reason."""
    try:
        payloads = connection.execute(
            "SELECT payload_json FROM replay_backfill_cells WHERE lottery_type=? "
            "AND strategy_id=? AND strategy_version=? AND execution_version=? "
            "AND execution_status='NOT_ELIGIBLE'",
            (*key, execution_version),
        ).fetchall()
    except sqlite3.Error:
        return False
    return bool(payloads) and all(_trusted_insufficient_history_reason(row[0]) for row in payloads)


def _terminal_link(
    execution_version: str, run: _RunEvidence, evidence_directory: Path
) -> ChainLink:
    manifest_bytes = run.manifest_text.encode("utf-8")
    run_digest = hashlib.sha256(run.run_id.encode("utf-8")).hexdigest()
    return ChainLink(
        execution_version=execution_version,
        run_id=run.run_id,
        run_created_at=run.created_at,
        complete=run.complete,
        manifest_bytes=manifest_bytes,
        source_path=evidence_directory / f"run-manifest-{run_digest}.json",
        source_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
    )


def _version_statistics(
    connection: sqlite3.Connection, key: ExecutionCohortKey, bound: int
) -> dict[str, tuple[int, int, int]]:
    """Cells, cells within the selection, and COMPLETE cells per version; counts only."""
    rows = connection.execute(
        "SELECT execution_version,COUNT(*),SUM(" + _IN_SELECTION + "),"
        "SUM(CASE WHEN execution_status='COMPLETE' THEN 1 ELSE 0 END) "
        "FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? "
        "AND strategy_version=? GROUP BY execution_version",
        (bound, *key),
    )
    return {
        cast(str, version): (int(cells), int(within), int(complete))
        for version, cells, within, complete in rows
    }


def _prior_identity(
    key: ExecutionCohortKey,
    execution_version: str,
    statistics: tuple[int, int, int],
    *,
    bound: int,
    order_key: RunKey,
    has_selection_evidence: bool,
    terminal: ChainLink,
    evidence_directory: Path,
) -> PriorIdentity:
    cells, within, complete_cells = statistics
    complete, created_at, run_id = order_key
    payload: object = json.loads(
        json.dumps(
            {
                "schema": PRIOR_IDENTITY_SCHEMA,
                "lottery_type": key[0],
                "strategy_id": key[1],
                "strategy_version": key[2],
                "execution_version": execution_version,
                "selection_end": bound,
                "cells": cells,
                "cells_within_selection": within,
                "complete_cells": complete_cells,
                "earliest_target_within_selection": within > 0,
                "latest_target_within_selection": cells > 0 and within == cells,
                "has_selection_window_run_evidence": has_selection_evidence,
                "ordering_run": {
                    "complete": complete,
                    "created_at": created_at,
                    "run_id_sha256": hashlib.sha256(run_id.encode("utf-8")).hexdigest(),
                },
                "terminal_execution_version": terminal.execution_version,
                "terminal_run_manifest_sha256": terminal.source_sha256,
            }
        )
    )
    data = (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    name = hashlib.sha256("\0".join((*key, execution_version)).encode("utf-8")).hexdigest()
    return PriorIdentity(
        execution_version=execution_version,
        evidence_bytes=data,
        source_path=evidence_directory / f"prior-identity-{name}.json",
        source_sha256=hashlib.sha256(data).hexdigest(),
        cells=cells,
        cells_within_selection=within,
    )


def terminal_evidence_decisions(
    candidate: TerminalEvidenceCandidate, *, decision_actor: str, timestamp: str
) -> tuple[ExecutionLineageDecision, ...]:
    """ACTIVATE for an undecided terminal, then one retirement edge per earlier version."""
    lottery_type, strategy_id, strategy_version = candidate.cohort_key
    decisions: list[ExecutionLineageDecision] = []
    terminal = candidate.terminal
    if candidate.activate_terminal:
        decisions.append(
            ExecutionLineageDecision(
                decision_id=_decision_id(
                    candidate.cohort_key, terminal.execution_version, "ACTIVATE"
                ),
                decision_type="ACTIVATE",
                lottery_type=lottery_type,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                execution_version=terminal.execution_version,
                replacement_execution_version=None,
                decision_actor=decision_actor,
                decision_basis=DECISION_BASIS_TERMINAL,
                source_locator=str(terminal.source_path),
                source_sha256=terminal.source_sha256,
                source_timestamp=timestamp,
            )
        )
    if candidate.superseded_terminal is not None:
        decisions.append(
            ExecutionLineageDecision(
                decision_id=_decision_id(
                    candidate.cohort_key, candidate.superseded_terminal, "ADVANCE"
                ),
                decision_type="SUPERSEDE",
                lottery_type=lottery_type,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                execution_version=candidate.superseded_terminal,
                replacement_execution_version=terminal.execution_version,
                decision_actor=decision_actor,
                decision_basis=DECISION_BASIS_TERMINAL,
                source_locator=str(terminal.source_path),
                source_sha256=terminal.source_sha256,
                source_timestamp=timestamp,
            )
        )
    for prior in candidate.priors:
        decisions.append(
            ExecutionLineageDecision(
                decision_id=_decision_id(candidate.cohort_key, prior.execution_version, "RETIRE"),
                decision_type="SUPERSEDE",
                lottery_type=lottery_type,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                execution_version=prior.execution_version,
                replacement_execution_version=retired_execution_marker(prior.execution_version),
                decision_actor=decision_actor,
                decision_basis=DECISION_BASIS_RETIRED,
                source_locator=str(prior.source_path),
                source_sha256=prior.source_sha256,
                source_timestamp=timestamp,
            )
        )
    return tuple(decisions)


def _decision_id(key: ExecutionCohortKey, execution_version: str, kind: str) -> str:
    identity = "\0".join((*key, execution_version, kind, "terminal-evidence"))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, identity))


def record_terminal_evidence_chains(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    decision_actor: str = "msa_merge",
    allow_leading_warmup: bool = False,
    independent_rosters: dict[ExecutionCohortKey, dict[str, object]] | None = None,
    only_strategy: tuple[str, ...] = (),
    verify_undecided_activation_compatibility: bool = False,
    select: Callable[[TerminalEvidencePlan], TerminalEvidencePlan] | None = None,
) -> TerminalEvidencePlan:
    """Materialise the evidence, record each planned cohort, then read it back."""
    if not connection.in_transaction:
        raise ValueError("cohort decisions require an active write transaction")
    if not decision_actor.strip():
        raise ValueError("decision actor must not be empty")
    plan = plan_terminal_evidence_chains(
        connection,
        evidence_directory,
        allow_leading_warmup=allow_leading_warmup,
        independent_rosters=independent_rosters,
        only_strategy=only_strategy,
        verify_undecided_activation_compatibility=(
            verify_undecided_activation_compatibility
        ),
    )
    if select is not None:
        plan = select(plan)
    if plan.candidates:
        prepare_evidence_directory(evidence_directory)
    timestamp = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    for candidate in plan.candidates:
        _materialize(candidate.terminal)
        for prior in candidate.priors:
            _materialize(
                ChainLink(
                    execution_version=prior.execution_version,
                    run_id="",
                    run_created_at="",
                    complete=False,
                    manifest_bytes=prior.evidence_bytes,
                    source_path=prior.source_path,
                    source_sha256=prior.source_sha256,
                )
            )
        for decision in terminal_evidence_decisions(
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
                raise ValueError(
                    f"terminal-evidence readback did not resolve {candidate.cohort_key}"
                )
    return plan
