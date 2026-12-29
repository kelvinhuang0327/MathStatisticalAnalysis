"""Read-only checks for a staged replay database before a G1 merge."""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import sqlite3
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from tools.msa_merge_safety import (
    clone_space_requirement,
    full_copy_space_requirement,
)
from tools.msa_merge_space import estimate_stage, lease_root, require_space
from tools.msa_stage_full_rank import (
    StageRank,
    apply_activated_holds,
    format_rank_report,
    require_named_zero_rank_exceptions,
)

ActivatedHold = tuple[str, str, str, str]
ACCEPT_ACTIVATED_HOLDS_FLAG = "--accept-activated-holds"
TAKE_OVER_LINEAGE_FLAG = "--take-over-lineage"


def _archived_source_restore_command(source: Path) -> str | None:
    """Return a pinned restore command when a missing stage has a safe local archive."""
    if source.exists() or source.is_symlink():
        return None
    archive = Path(f"{source}.zst")
    metadata_path = Path(f"{source}.archived.json")
    if (
        archive.is_symlink()
        or metadata_path.is_symlink()
        or not archive.is_file()
        or not metadata_path.is_file()
    ):
        return None
    if any(parent.is_symlink() for parent in (archive.parent, *archive.parent.parents)):
        return None
    manifest_path = source.parent / "MERGE_PENDING.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return None
    try:
        parsed: object = json.loads(metadata_path.read_text(encoding="utf-8"))
        parsed_manifest: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed_manifest, dict):
        return None
    metadata = cast(dict[str, object], parsed)
    manifest = cast(dict[str, object], parsed_manifest)
    archive_sha = metadata.get("archive_sha256")
    original_sha = metadata.get("original_sha256")
    if (
        metadata.get("original_path") != str(source)
        or metadata.get("archive_path") != str(archive)
        or manifest.get("db_sha256") != original_sha
        or not isinstance(original_sha, str)
        or len(original_sha) != 64
        or not isinstance(archive_sha, str)
        or len(archive_sha) != 64
        or metadata.get("archive_size") != archive.stat().st_size
        or archive.stat().st_nlink != 1
    ):
        return None
    digest = hashlib.sha256()
    try:
        with archive.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    if digest.hexdigest() != archive_sha:
        return None
    command = metadata.get("restore_command")
    expected_command = shlex.join(
        [
            "python",
            "-B",
            "tools/msa_stage_archive.py",
            "restore",
            "--from-list",
            str(archive),
        ]
    )
    return command if isinstance(command, str) and command == expected_command else None


class RegistryResult(Protocol):
    @property
    def status(self) -> str: ...


def held_cohort_count(holds: Sequence[ActivatedHold]) -> int:
    return len({hold[:3] for hold in holds})


def format_activated_holds(holds: Sequence[ActivatedHold]) -> list[str]:
    """Return one WOULD_HOLD line per execution version outside a chain, then the totals."""
    lines = [f"WOULD_HOLD {'|'.join(hold)}" for hold in holds]
    lines.append(
        f"WOULD_HOLD total: {held_cohort_count(holds)} cohorts, {len(holds)} execution versions"
    )
    return lines


@dataclass(frozen=True)
class HeldVersionDiagnostic:
    hold: ActivatedHold
    total_cells: int
    complete_cells: int
    leading_not_eligible: int
    nonleading_not_eligible: int
    failed_cells: int
    other_status_cells: int
    classification: str


@dataclass(frozen=True)
class HeldVersionEvidenceDiagnostic:
    """Aggregated source evidence for a held identity; never includes target rows."""

    hold: ActivatedHold
    cell_count: int | None
    dataset_count: int | None
    dataset_fingerprint: str | None
    run_ids: tuple[str, ...] | None
    missing_run_link_cells: int | None
    multiple_run_link_cells: int | None
    missing_run_rows: int | None
    invalid_target_ids: int | None
    duplicate_numeric_target_ids: int | None
    manifest_binding: str
    roster_target_count: int | None
    same_run_coverage: str
    status_reason: str
    reason_cells: int | None
    unknown_reason_cells: int | None
    evidence_state: str


def _parse_positive_ascii_draw_id(value: object) -> int | None:
    if not isinstance(value, str) or not value or not value.isascii() or not value.isdigit():
        return None
    parsed = int(value)
    return parsed if parsed > 0 else None


def inspect_held_version_completeness(
    connection: sqlite3.Connection, hold: ActivatedHold
) -> HeldVersionDiagnostic:
    """Classify a held execution version's cell statuses in numeric draw order."""
    raw_rows: list[tuple[Any, Any]] = connection.execute(
        """
        SELECT target_draw_id, execution_status
        FROM replay_backfill_cells
        WHERE lottery_type = ?
          AND strategy_id = ?
          AND strategy_version = ?
          AND execution_version = ?
        """,
        hold,
    ).fetchall()

    parsed_rows: list[tuple[int, str, str]] = []
    non_numeric = False
    for raw_draw_id, raw_status in raw_rows:
        status = str(raw_status)
        numeric_id = _parse_positive_ascii_draw_id(raw_draw_id)
        if numeric_id is None:
            non_numeric = True
            break
        parsed_rows.append((numeric_id, str(raw_draw_id), status))

    if non_numeric:
        total_cells = len(raw_rows)
        statuses = [str(raw_status) for _, raw_status in raw_rows]
        complete_cells = sum(1 for status in statuses if status == "COMPLETE")
        nonleading_not_eligible = sum(1 for status in statuses if status == "NOT_ELIGIBLE")
        failed_cells = sum(1 for status in statuses if status == "FAILED")
        other_status_cells = total_cells - complete_cells - nonleading_not_eligible - failed_cells
        return HeldVersionDiagnostic(
            hold=hold,
            total_cells=total_cells,
            complete_cells=complete_cells,
            leading_not_eligible=0,
            nonleading_not_eligible=nonleading_not_eligible,
            failed_cells=failed_cells,
            other_status_cells=other_status_cells,
            classification="NON_NUMERIC_TARGET_ID",
        )

    parsed_rows.sort()
    total_cells = len(parsed_rows)
    complete_cells = 0
    leading_not_eligible = 0
    nonleading_not_eligible = 0
    failed_cells = 0
    other_status_cells = 0
    seen_non_not_eligible = False

    for _, _, status in parsed_rows:
        if status == "NOT_ELIGIBLE":
            if not seen_non_not_eligible:
                leading_not_eligible += 1
            else:
                nonleading_not_eligible += 1
        else:
            seen_non_not_eligible = True
            if status == "COMPLETE":
                complete_cells += 1
            elif status == "FAILED":
                failed_cells += 1
            else:
                other_status_cells += 1

    if failed_cells > 0:
        classification = "HAS_FAILED_CELLS"
    elif nonleading_not_eligible > 0:
        classification = "HAS_NONLEADING_NOT_ELIGIBLE"
    elif total_cells == 0 or complete_cells == 0:
        classification = "NO_COMPLETE_CELLS"
    elif complete_cells == total_cells:
        classification = "ALL_COMPLETE"
    elif leading_not_eligible > 0 and other_status_cells == 0:
        classification = "LEADING_WARMUP_ONLY"
    else:
        classification = "OTHER_INCOMPLETE"

    return HeldVersionDiagnostic(
        hold=hold,
        total_cells=total_cells,
        complete_cells=complete_cells,
        leading_not_eligible=leading_not_eligible,
        nonleading_not_eligible=nonleading_not_eligible,
        failed_cells=failed_cells,
        other_status_cells=other_status_cells,
        classification=classification,
    )


def _manifest_draw_number(value: object) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    return _parse_positive_ascii_draw_id(value)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key, value in pairs:
        if key in payload:
            raise ValueError("duplicate JSON object key")
        payload[key] = value
    return payload


def _trusted_insufficient_history_reason(payload_json: object) -> bool:
    """Recognize only the controller's persisted insufficient-history reason forms."""
    if not isinstance(payload_json, str):
        return False
    try:
        payload: object = json.loads(
            payload_json,
            object_pairs_hook=_unique_json_object,
        )
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    payload_object = cast(dict[str, Any], payload)
    if payload_object.get("source_history_provenance_status") != "VERIFIED":
        return False
    reason = payload_object.get("error_reason")
    if not isinstance(reason, str):
        return False
    if reason.startswith("InsufficientHistory: "):
        return bool(reason.removeprefix("InsufficientHistory: ").strip())
    prefix = "INSUFFICIENT_CAUSAL_HISTORY_REQUIRED_"
    if not reason.startswith(prefix):
        return False
    required, separator, observed = reason.removeprefix(prefix).partition("_GOT_")
    return (
        separator == "_GOT_"
        and required.isascii()
        and required.isdigit()
        and int(required) > 0
        and observed.isascii()
        and observed.isdigit()
        and int(observed) < int(required)
    )


def _unverified_held_version_evidence(
    hold: ActivatedHold, cell_count: int | None, evidence_state: str
) -> HeldVersionEvidenceDiagnostic:
    return HeldVersionEvidenceDiagnostic(
        hold=hold,
        cell_count=cell_count,
        dataset_count=None,
        dataset_fingerprint=None,
        run_ids=None,
        missing_run_link_cells=None,
        multiple_run_link_cells=None,
        missing_run_rows=None,
        invalid_target_ids=None,
        duplicate_numeric_target_ids=None,
        manifest_binding="UNVERIFIED",
        roster_target_count=None,
        same_run_coverage="UNVERIFIED",
        status_reason="UNKNOWN",
        reason_cells=None,
        unknown_reason_cells=None,
        evidence_state=evidence_state,
    )


def _manifest_evidence(
    manifest_json: str | None,
    run_id: str,
    hold: ActivatedHold,
    dataset_identities: set[str],
) -> tuple[str, set[int] | None, int | None]:
    if manifest_json is None:
        return "UNVERIFIED", None, None
    try:
        manifest: object = json.loads(manifest_json)
    except (json.JSONDecodeError, TypeError):
        return "UNVERIFIED", None, None
    if not isinstance(manifest, dict):
        return "UNVERIFIED", None, None
    manifest_object = cast(dict[str, Any], manifest)
    if manifest_object.get("run_id") != run_id or manifest_object.get("lottery_type") != hold[0]:
        return "MISMATCH", None, None

    raw_strategies = manifest_object.get("strategies")
    if not isinstance(raw_strategies, list):
        return "UNVERIFIED", None, None
    strategy_rows: list[dict[str, Any]] = []
    for raw_strategy in cast(list[Any], raw_strategies):
        if not isinstance(raw_strategy, dict):
            continue
        strategy_object = cast(dict[str, Any], raw_strategy)
        if (
            strategy_object.get("strategy_id") == hold[1]
            and strategy_object.get("strategy_version") == hold[2]
        ):
            strategy_rows.append(strategy_object)
    if len(strategy_rows) != 1:
        return "MISMATCH" if strategy_rows else "UNVERIFIED", None, None
    strategy = strategy_rows[0]
    manifest_execution_version = strategy.get(
        "execution_version", manifest_object.get("execution_version")
    )
    if manifest_execution_version != hold[3]:
        return "MISMATCH" if manifest_execution_version is not None else "UNVERIFIED", None, None
    manifest_dataset_identity = strategy.get(
        "dataset_identity", manifest_object.get("dataset_identity")
    )
    if not isinstance(manifest_dataset_identity, str) or not manifest_dataset_identity:
        return "UNVERIFIED", None, None
    if dataset_identities != {manifest_dataset_identity}:
        return "MISMATCH", None, None

    raw_target_roster = manifest_object.get("source_targets", manifest_object.get("targets"))
    if not isinstance(raw_target_roster, list):
        return "UNVERIFIED", None, None
    target_roster = cast(list[Any], raw_target_roster)
    target_numbers: list[int] = []
    for target in target_roster:
        if not isinstance(target, dict):
            return "UNVERIFIED", None, len(target_roster)
        target_object = cast(dict[str, Any], target)
        draw_number = _manifest_draw_number(target_object.get("draw_number"))
        if draw_number is None:
            return "UNVERIFIED", None, len(target_roster)
        target_numbers.append(draw_number)
    if len(target_numbers) != len(set(target_numbers)):
        return "MISMATCH", set(target_numbers), len(target_roster)
    return "VERIFIED", set(target_numbers), len(target_roster)


def inspect_held_version_evidence(
    connection: sqlite3.Connection,
    hold: ActivatedHold,
    status_diagnostic: HeldVersionDiagnostic,
) -> HeldVersionEvidenceDiagnostic:
    """Summarize Run links, data identity, manifest coverage, and explicit reasons."""
    try:
        rows = connection.execute(
            """
            SELECT c.cell_identity, c.dataset_identity, c.target_draw_id,
                   c.execution_status, c.payload_json, rc.run_id
            FROM replay_backfill_cells AS c
            -- The run_id list lets SQLite search the (run_id, cell_identity) key
            -- instead of scanning every run link once per held cell.
            LEFT JOIN replay_backfill_run_cells AS rc
              ON rc.run_id IN (SELECT run_id FROM replay_backfill_run_cells)
             AND rc.cell_identity = c.cell_identity
            LEFT JOIN replay_backfill_runs AS r
              ON r.run_id = rc.run_id
             AND (r.manifest_json IS NULL OR r.manifest_json IS NOT NULL)
            WHERE c.lottery_type = ?
              AND c.strategy_id = ?
              AND c.strategy_version = ?
              AND c.execution_version = ?
            ORDER BY c.cell_identity, rc.run_id
            """,
            hold,
        )
    except sqlite3.Error:
        return _unverified_held_version_evidence(
            hold, status_diagnostic.total_cells, "UNSUPPORTED_RUN_LINK_SCHEMA"
        )

    cell_count = 0
    missing_run_link_cells = 0
    multiple_run_link_cells = 0
    run_ids_set: set[str] = set()
    manifests_by_run: dict[str, set[str | None]] = {}
    dataset_identities: set[str] = set()
    invalid_dataset_identity = False
    invalid_target_ids = 0
    valid_target_ids: set[int] = set()
    duplicate_numeric_target_ids = 0
    reason_cells = 0
    unknown_reason_cells = 0
    not_eligible_cells = 0
    failed_cells = 0

    current_identity = ""
    current_cell: tuple[str, str, str, object] | None = None
    current_run_links: set[str] = set()
    current_dataset_identity_valid = False
    has_current_cell = False

    def finish_current_cell() -> None:
        nonlocal cell_count
        nonlocal missing_run_link_cells
        nonlocal multiple_run_link_cells
        nonlocal invalid_dataset_identity
        nonlocal invalid_target_ids
        nonlocal duplicate_numeric_target_ids
        nonlocal reason_cells
        nonlocal unknown_reason_cells
        nonlocal not_eligible_cells
        nonlocal failed_cells

        if current_cell is None:
            return
        cell_count += 1
        target_draw_id, status, dataset_identity, payload = current_cell
        if current_run_links:
            run_ids_set.update(current_run_links)
        else:
            missing_run_link_cells += 1
        if len(current_run_links) > 1:
            multiple_run_link_cells += 1
        numeric_target_id = _parse_positive_ascii_draw_id(target_draw_id)
        if numeric_target_id is None:
            invalid_target_ids += 1
        elif numeric_target_id in valid_target_ids:
            duplicate_numeric_target_ids += 1
        else:
            valid_target_ids.add(numeric_target_id)
        if current_dataset_identity_valid:
            dataset_identities.add(dataset_identity)
        else:
            invalid_dataset_identity = True
        if status == "FAILED":
            failed_cells += 1
        elif status == "NOT_ELIGIBLE":
            not_eligible_cells += 1
            if _trusted_insufficient_history_reason(payload):
                reason_cells += 1
            else:
                unknown_reason_cells += 1

    try:
        for cell_id, dataset_identity, target_draw_id, status, payload, run_id in rows:
            identity = str(cell_id)
            cell = (str(target_draw_id), str(status), str(dataset_identity), payload)
            if not has_current_cell or identity != current_identity:
                finish_current_cell()
                current_identity = identity
                current_cell = cell
                current_run_links = set()
                current_dataset_identity_valid = isinstance(dataset_identity, str) and bool(
                    dataset_identity
                )
                has_current_cell = True
            elif current_cell != cell:
                return _unverified_held_version_evidence(
                    hold, status_diagnostic.total_cells, "INCONSISTENT_CELL_ROWS"
                )
            else:
                current_dataset_identity_valid = (
                    current_dataset_identity_valid
                    and isinstance(dataset_identity, str)
                    and bool(dataset_identity)
                )
            if isinstance(run_id, str) and run_id:
                current_run_links.add(run_id)
        finish_current_cell()
    except sqlite3.Error:
        return _unverified_held_version_evidence(
            hold, status_diagnostic.total_cells, "UNSUPPORTED_RUN_LINK_SCHEMA"
        )

    if cell_count == 0:
        return HeldVersionEvidenceDiagnostic(
            hold=hold,
            cell_count=0,
            dataset_count=0,
            dataset_fingerprint=None,
            run_ids=(),
            missing_run_link_cells=0,
            multiple_run_link_cells=0,
            missing_run_rows=0,
            invalid_target_ids=0,
            duplicate_numeric_target_ids=0,
            manifest_binding="UNVERIFIED",
            roster_target_count=0,
            same_run_coverage="NO_DATA",
            status_reason="UNKNOWN",
            reason_cells=0,
            unknown_reason_cells=0,
            evidence_state="UNVERIFIED_NO_DATA",
        )

    run_ids = tuple(sorted(run_ids_set))
    try:
        for offset in range(0, len(run_ids), 500):
            run_batch = run_ids[offset : offset + 500]
            placeholders = ",".join("?" for _ in run_batch)
            manifest_rows = connection.execute(
                "SELECT run_id, manifest_json FROM replay_backfill_runs "
                f"WHERE run_id IN ({placeholders})",
                run_batch,
            )
            for run_id, manifest_json in manifest_rows:
                values = manifests_by_run.setdefault(str(run_id), set())
                values.add(manifest_json if isinstance(manifest_json, str) else None)
    except sqlite3.Error:
        return _unverified_held_version_evidence(
            hold, status_diagnostic.total_cells, "UNSUPPORTED_RUN_LINK_SCHEMA"
        )

    for run_id in run_ids:
        manifests_by_run.setdefault(run_id, {None})
    missing_run_rows = sum(
        1 for manifest_values in manifests_by_run.values() if manifest_values == {None}
    )
    manifest_conflict = any(len(values) != 1 for values in manifests_by_run.values())

    if failed_cells:
        status_reason = "FAILED_STATUS"
    elif not_eligible_cells and reason_cells == not_eligible_cells:
        status_reason = "INSUFFICIENT_HISTORY"
    elif not_eligible_cells:
        status_reason = "UNKNOWN"
    elif cell_count:
        status_reason = "NOT_APPLICABLE"
    else:
        status_reason = "UNKNOWN"

    manifest_binding = "VERIFIED" if run_ids else "UNVERIFIED"
    roster_target_count: int | None = None
    manifest_targets: set[int] | None = None
    for run_id in run_ids:
        manifest_values = manifests_by_run.get(run_id, {None})
        if len(manifest_values) != 1 or missing_run_rows:
            manifest_binding = "UNVERIFIED"
            continue
        manifest_status, targets, roster_count = _manifest_evidence(
            next(iter(manifest_values)), run_id, hold, dataset_identities
        )
        if manifest_status != "VERIFIED":
            manifest_binding = manifest_status
        if len(run_ids) == 1:
            manifest_targets = targets
            roster_target_count = roster_count

    dataset_values = sorted(dataset_identities)
    dataset_fingerprint = (
        hashlib.sha256("\0".join(dataset_values).encode("utf-8")).hexdigest()[:16]
        if dataset_values and not invalid_dataset_identity
        else None
    )
    if not run_ids or missing_run_link_cells:
        same_run_coverage = "MISSING_RUN_LINK"
    elif multiple_run_link_cells:
        same_run_coverage = "MULTIPLE_RUN_LINKS"
    elif len(run_ids) != 1:
        same_run_coverage = "CROSS_RUN"
    elif missing_run_rows or manifest_binding == "UNVERIFIED":
        same_run_coverage = "UNVERIFIED_RUN_MANIFEST"
    elif manifest_binding == "MISMATCH":
        same_run_coverage = "RUN_MANIFEST_MISMATCH"
    elif invalid_dataset_identity or len(dataset_identities) != 1:
        same_run_coverage = "DATASET_IDENTITY_UNVERIFIED"
    elif invalid_target_ids:
        same_run_coverage = "INVALID_TARGET_ID"
    elif duplicate_numeric_target_ids:
        same_run_coverage = "DUPLICATE_NUMERIC_TARGET_ID"
    elif manifest_targets is None:
        same_run_coverage = "UNVERIFIED_TARGET_ROSTER"
    elif valid_target_ids != manifest_targets:
        same_run_coverage = "TARGET_ROSTER_MISMATCH"
    elif manifest_binding == "VERIFIED":
        same_run_coverage = "SINGLE_RUN_COMPLETE"
    else:
        same_run_coverage = "UNVERIFIED"

    return HeldVersionEvidenceDiagnostic(
        hold=hold,
        cell_count=cell_count,
        dataset_count=len(dataset_identities) if not invalid_dataset_identity else None,
        dataset_fingerprint=dataset_fingerprint,
        run_ids=run_ids,
        missing_run_link_cells=missing_run_link_cells,
        multiple_run_link_cells=multiple_run_link_cells,
        missing_run_rows=missing_run_rows,
        invalid_target_ids=invalid_target_ids,
        duplicate_numeric_target_ids=duplicate_numeric_target_ids,
        manifest_binding="UNVERIFIED" if manifest_conflict else manifest_binding,
        roster_target_count=roster_target_count,
        same_run_coverage=("UNVERIFIED_RUN_MANIFEST" if manifest_conflict else same_run_coverage),
        status_reason=status_reason,
        reason_cells=reason_cells,
        unknown_reason_cells=unknown_reason_cells,
        evidence_state=(
            "RUN_COVERAGE_VERIFIED" if same_run_coverage == "SINGLE_RUN_COMPLETE" else "UNVERIFIED"
        ),
    )


def format_held_version_diagnostics(
    diagnostics: Sequence[HeldVersionDiagnostic],
) -> list[str]:
    """Return deterministic read-only HOLD_DETAIL lines for held execution versions."""
    return [
        f"HOLD_DETAIL {'|'.join(item.hold)} "
        f"classification={item.classification} "
        f"total={item.total_cells} "
        f"complete={item.complete_cells} "
        f"leading_warmup={item.leading_not_eligible} "
        f"nonleading_not_eligible={item.nonleading_not_eligible} "
        f"failed={item.failed_cells} "
        f"other={item.other_status_cells}"
        for item in diagnostics
    ]


def _safe_run_id(run_id: str) -> str:
    if (
        run_id
        and len(run_id) <= 96
        and run_id.isascii()
        and all(character.isalnum() or character in "._:-" for character in run_id)
    ):
        return run_id
    return "opaque-" + hashlib.sha256(run_id.encode("utf-8", errors="replace")).hexdigest()[:12]


def format_held_version_evidence_diagnostics(
    diagnostics: Sequence[HeldVersionEvidenceDiagnostic],
) -> list[str]:
    """Return aggregate Run evidence without cell, score, or target-level detail."""

    def value_or_unknown(value: int | None) -> str:
        return "UNKNOWN" if value is None else str(value)

    lines: list[str] = []
    for item in diagnostics:
        run_ids = (
            "UNKNOWN"
            if item.run_ids is None
            else ",".join(_safe_run_id(run_id) for run_id in item.run_ids) or "NONE"
        )
        dataset_fingerprint = item.dataset_fingerprint or "UNKNOWN"
        lines.append(
            f"HOLD_EVIDENCE {'|'.join(item.hold)} "
            f"cells={value_or_unknown(item.cell_count)} "
            f"datasets={value_or_unknown(item.dataset_count)} "
            f"dataset_fingerprint={dataset_fingerprint} "
            f"runs={run_ids} "
            f"missing_run_links={value_or_unknown(item.missing_run_link_cells)} "
            f"multiple_run_link_cells={value_or_unknown(item.multiple_run_link_cells)} "
            f"missing_run_rows={value_or_unknown(item.missing_run_rows)} "
            f"invalid_target_ids={value_or_unknown(item.invalid_target_ids)} "
            f"duplicate_numeric_targets={value_or_unknown(item.duplicate_numeric_target_ids)} "
            f"manifest={item.manifest_binding} "
            f"roster_targets={value_or_unknown(item.roster_target_count)} "
            f"single_run_coverage={item.same_run_coverage} "
            f"status_reason={item.status_reason} "
            f"reason_cells={value_or_unknown(item.reason_cells)} "
            f"unknown_reason_cells={value_or_unknown(item.unknown_reason_cells)} "
            f"evidence={item.evidence_state}"
        )
    return lines


@dataclass(frozen=True)
class SourcePreflightHooks:
    canonical_root: Callable[[], Path]
    verify_registry: Callable[[Path], RegistryResult]
    registered_target: Callable[[], Path]
    require_write_ready: Callable[[Path], None]
    resolve_source: Callable[[Path], Path]
    validate_database_path: Callable[[Path], Path]
    source_database_hash: Callable[[Path], str]
    sha256_file: Callable[[Path], str]
    readonly: Callable[[Path], sqlite3.Connection]
    verify_stage_schema: Callable[[sqlite3.Connection], None]
    validate_manifest: Callable[..., None]
    verify_store_commit: Callable[[str], None]
    check_target: Callable[[Path, Path], str]
    manifest_version: int
    # Target cohorts with lineage decisions that the stage would give a version
    # outside their explicit chain; the merge refuses them unless accepted.
    activated_holds: Callable[[Path, Path], tuple[ActivatedHold, ...]] | None = None
    accept_activated_holds: bool = False
    # Set only when the merge was asked to take over the held chains: returns the
    # lines that describe the take-over, or raises when it must be refused.
    takeover: Callable[[Path, Path], list[str]] | None = None
    # Must pass before full run-manifest validation can read any manifest fields.
    selection_boundary: Callable[[Path], None] | None = None
    full_rank: Callable[[Path], tuple[StageRank, ...]] | None = None
    allow_zero_rank_strategies: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Check:
    name: str
    passed: bool
    detail: str


def run_source_preflight(source_arg: Path, hooks: SourcePreflightHooks) -> int:
    """Run every source merge check without taking a lease or writing files."""
    checks: list[_Check] = []
    root: Path | None = None
    target: Path | None = None
    source: Path | None = None
    manifest_path: Path | None = None
    manifest: dict[str, Any] | None = None
    manifest_sha256: str | None = None
    stage_sha256: str | None = None
    verified_cell_count: int | None = None
    step_seconds: dict[str, float] = {}

    def start_step() -> float:
        return time.perf_counter()

    def finish_step(name: str, started: float) -> None:
        step_seconds[name] = time.perf_counter() - started

    step_started = start_step()
    try:
        root = hooks.canonical_root()
        registry = hooks.verify_registry(root)
        if registry.status != "OK":
            raise ValueError(f"registry verification is {registry.status}")
        target = hooks.registered_target()
        hooks.require_write_ready(target)
        checks.append(_Check("registry", True, f"registry OK; target {target}"))
    except Exception as exc:
        checks.append(_Check("registry", False, str(exc)))
    finally:
        finish_step("registry", step_started)

    step_started = start_step()
    try:
        source = hooks.resolve_source(source_arg)
        if any(ord(character) < 32 or ord(character) == 127 for character in str(source)):
            raise ValueError("stage path contains control characters")
        hooks.validate_database_path(source)
        if target is not None and source == target:
            raise ValueError("stage and target must differ")
        if any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise ValueError("stage has SQLite sidecars; checkpoint it before merging")
        manifest_path = source.parent / "MERGE_PENDING.json"
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ValueError("MERGE_PENDING.json is missing or a symlink")
        manifest_sha256 = hooks.sha256_file(manifest_path)
        parsed: object = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("manifest must be an object")
        manifest = cast(dict[str, Any], parsed)
        if manifest.get("manifest_version") != hooks.manifest_version:
            raise ValueError("a versioned per-run stage manifest is required")
        if manifest.get("db_path") != str(source):
            raise ValueError("manifest stage path does not match the source")
        stage_sha256 = hooks.source_database_hash(source)
        checks.append(
            _Check(
                "manifest",
                True,
                f"version {hooks.manifest_version}; stage SHA-256 {stage_sha256}",
            )
        )
    except Exception as exc:
        detail = str(exc)
        if source is not None:
            restore_command = _archived_source_restore_command(source)
            if restore_command is not None:
                detail += f"; archived stage restore command: {restore_command}"
        checks.append(_Check("manifest", False, detail))
    finally:
        finish_step("manifest", step_started)

    schema_ok = False
    if source is None:
        checks.append(_Check("schema", False, "source could not be resolved"))
    else:
        step_started = start_step()
        try:
            with closing(hooks.readonly(source)) as connection:
                connection.execute("BEGIN")
                hooks.verify_stage_schema(connection)
                schema_version = connection.execute(
                    "SELECT version FROM replay_backfill_schema"
                ).fetchone()
            schema_ok = True
            checks.append(_Check("schema", True, f"stage schema version {schema_version[0]}"))
        except Exception as exc:
            checks.append(_Check("schema", False, str(exc)))
        finally:
            finish_step("schema", step_started)

    selection_boundary_ok = hooks.selection_boundary is None
    if hooks.selection_boundary is not None:
        if source is None or not schema_ok:
            checks.append(
                _Check("selection draw boundary", False, "blocked by source schema validation")
            )
        else:
            step_started = start_step()
            try:
                hooks.selection_boundary(source)
                selection_boundary_ok = True
                checks.append(
                    _Check(
                        "selection draw boundary",
                        True,
                        "every run manifest is within its experiment selection end",
                    )
                )
            except Exception as exc:
                checks.append(_Check("selection draw boundary", False, str(exc)))
            finally:
                finish_step("selection draw boundary", step_started)

    if manifest is None or source is None or stage_sha256 is None:
        checks.append(_Check("manifest contents", False, "blocked by manifest validation"))
    elif not schema_ok:
        checks.append(_Check("manifest contents", False, "blocked by schema validation"))
    elif not selection_boundary_ok:
        checks.append(
            _Check("manifest contents", False, "blocked by selection draw boundary validation")
        )
    else:
        step_started = start_step()
        try:
            with closing(hooks.readonly(source)) as connection:
                connection.execute("BEGIN")
                hooks.validate_manifest(connection, manifest, db_sha256=stage_sha256)
            checks.append(_Check("manifest contents", True, "matches stage database rows"))
        except Exception as exc:
            checks.append(_Check("manifest contents", False, str(exc)))
        finally:
            finish_step("manifest contents", step_started)

    if manifest is None:
        checks.append(_Check("store commit", False, "blocked by manifest validation"))
    else:
        step_started = start_step()
        try:
            commit = manifest.get("store_commit")
            if not isinstance(commit, str):
                raise ValueError("manifest store_commit is missing or invalid")
            hooks.verify_store_commit(commit)
            checks.append(_Check("store commit", True, f"{commit} is available in origin/main"))
        except Exception as exc:
            checks.append(_Check("store commit", False, str(exc)))
        finally:
            finish_step("store commit", step_started)

    if source is None:
        checks.append(_Check("cell provenance", False, "source could not be resolved"))
    elif not selection_boundary_ok:
        checks.append(
            _Check("cell provenance", False, "blocked by selection draw boundary validation")
        )
    else:
        step_started = start_step()
        try:
            count = 0
            with closing(hooks.readonly(source)) as connection:
                connection.execute("BEGIN")
                for (payload,) in connection.execute(
                    "SELECT payload_json FROM replay_backfill_cells"
                ):
                    status = json.loads(payload).get("source_history_provenance_status")
                    if not isinstance(status, str) or not status:
                        raise ValueError("a stage cell is missing source history provenance")
                    count += 1
            verified_cell_count = count
            checks.append(_Check("cell provenance", True, f"verified {count} stage cells"))
        except Exception as exc:
            checks.append(_Check("cell provenance", False, str(exc)))
        finally:
            finish_step("cell provenance", step_started)

    if target is None or source is None:
        checks.append(_Check("six-column key overlap", False, "target or source unavailable"))
    elif not selection_boundary_ok:
        checks.append(
            _Check(
                "six-column key overlap",
                False,
                "blocked by selection draw boundary validation",
            )
        )
    else:
        step_started = start_step()
        try:
            overlap_summary = hooks.check_target(target, source)
            checks.append(_Check("six-column key overlap", True, overlap_summary))
        except Exception as exc:
            checks.append(_Check("six-column key overlap", False, str(exc)))
        finally:
            finish_step("six-column key overlap", step_started)

    takeover_lines: list[str] = []
    takeover_ready = False
    if hooks.takeover is not None and target is not None and source is not None:
        step_started = start_step()
        try:
            takeover_lines = hooks.takeover(target, source)
            takeover_ready = True
            checks.append(
                _Check(
                    "lineage takeover",
                    True,
                    "every held cohort moves to the stage's execution",
                )
            )
        except Exception as exc:
            checks.append(_Check("lineage takeover", False, str(exc)))
        finally:
            finish_step("lineage takeover", step_started)

    # Silent when nothing would be held, so ordinary stages print exactly as before.
    hold_lines: list[str] = []
    rank_holds: tuple[ActivatedHold, ...] = ()
    if hooks.selection_boundary is not None and not selection_boundary_ok:
        checks.append(
            _Check(
                "activated cohort holds",
                False,
                "blocked by selection draw boundary validation",
            )
        )
    elif hooks.activated_holds is not None and target is not None and source is not None:
        step_started = start_step()
        try:
            holds = hooks.activated_holds(target, source)
            if holds:
                if not takeover_ready:
                    rank_holds = holds
                hold_lines = format_activated_holds(holds)
                if schema_ok:
                    try:
                        with closing(hooks.readonly(source)) as connection:
                            connection.execute("BEGIN")
                            diagnostics: list[HeldVersionDiagnostic] = []
                            evidence_diagnostics: list[HeldVersionEvidenceDiagnostic] = []
                            for hold in holds:
                                diagnostic = inspect_held_version_completeness(connection, hold)
                                diagnostics.append(diagnostic)
                                try:
                                    evidence_diagnostics.append(
                                        inspect_held_version_evidence(connection, hold, diagnostic)
                                    )
                                except Exception:
                                    evidence_diagnostics.append(
                                        _unverified_held_version_evidence(
                                            hold,
                                            diagnostic.total_cells,
                                            "UNVERIFIED_EVIDENCE_READ",
                                        )
                                    )
                            hold_lines.extend(format_held_version_diagnostics(diagnostics))
                            hold_lines.extend(
                                format_held_version_evidence_diagnostics(evidence_diagnostics)
                            )
                    except Exception as diag_exc:
                        detail = " ".join(str(diag_exc).splitlines()) or type(diag_exc).__name__
                        hold_lines.append(f"HOLD_DETAIL unavailable: {detail}")
                        hold_lines.extend(
                            format_held_version_evidence_diagnostics(
                                [
                                    _unverified_held_version_evidence(
                                        hold, None, "UNVERIFIED_EVIDENCE_READ"
                                    )
                                    for hold in holds
                                ]
                            )
                        )
                else:
                    try:
                        with closing(hooks.readonly(source)) as connection:
                            connection.execute("BEGIN")
                            unsupported_schema_evidence = [
                                _unverified_held_version_evidence(
                                    hold,
                                    inspect_held_version_completeness(connection, hold).total_cells,
                                    "UNVERIFIED_STAGE_SCHEMA",
                                )
                                for hold in holds
                            ]
                    except Exception:
                        unsupported_schema_evidence = [
                            _unverified_held_version_evidence(hold, None, "UNVERIFIED_STAGE_SCHEMA")
                            for hold in holds
                        ]
                    hold_lines.extend(
                        format_held_version_evidence_diagnostics(unsupported_schema_evidence)
                    )
                if takeover_ready:
                    outcome = f"moved instead with {TAKE_OVER_LINEAGE_FLAG}"
                elif hooks.accept_activated_holds:
                    outcome = f"accepted with {ACCEPT_ACTIVATED_HOLDS_FLAG}"
                else:
                    outcome = f"the merge refuses without {ACCEPT_ACTIVATED_HOLDS_FLAG}"
                checks.append(
                    _Check(
                        "activated cohort holds",
                        takeover_ready or hooks.accept_activated_holds,
                        f"{held_cohort_count(holds)} cohorts with lineage decisions "
                        "would be held from the "
                        "official ranking; " + outcome,
                    )
                )
        except Exception as exc:
            checks.append(_Check("activated cohort holds", False, str(exc)))
        finally:
            finish_step("activated cohort holds", step_started)

    if root is None or target is None or source is None:
        checks.append(_Check("space", False, "target or source unavailable"))
    else:
        step_started = start_step()
        try:
            stage_bytes = source.stat().st_size
            required = clone_space_requirement(stage_bytes)
            fallback_required = full_copy_space_requirement(target.stat().st_size)
            available = shutil.disk_usage(target.parent).free
            equation = f"{stage_bytes} * 2 + 2 GiB = {required} bytes"
            estimate = estimate_stage(source, target, floor_bytes=required)
            report = require_space(estimate, available, lease_root(root), label="the import")
            fallback_equation = f"{target.stat().st_size} bytes * 2 = {fallback_required} bytes"
            fallback_capacity = "available" if available >= fallback_required else "insufficient"
            checks.append(
                _Check(
                    "space",
                    True,
                    f"available {available} bytes; previous formula {equation}"
                    f"; full-copy fallback {fallback_equation} ({fallback_capacity})"
                    f"; {report}",
                )
            )
        except Exception as exc:
            checks.append(_Check("space", False, str(exc)))
        finally:
            finish_step("space", step_started)

    rank_lines: list[str] = []
    if hooks.full_rank is not None and source is not None and schema_ok and selection_boundary_ok:
        step_started = start_step()
        try:
            ranks = hooks.full_rank(source)
            ranks = apply_activated_holds(ranks, rank_holds)
            rank_lines = format_rank_report(ranks)
            require_named_zero_rank_exceptions(ranks, hooks.allow_zero_rank_strategies)
            checks.append(_Check("full rank", True, rank_lines[0]))
        except Exception as exc:
            checks.append(_Check("full rank", False, str(exc)))
        finally:
            finish_step("full rank", step_started)

    if source is not None and manifest_path is not None and stage_sha256 and manifest_sha256:
        step_started = start_step()
        try:
            if hooks.source_database_hash(source) != stage_sha256:
                raise ValueError("stage database changed during preflight")
            if hooks.sha256_file(manifest_path) != manifest_sha256:
                raise ValueError("manifest changed during preflight")
        except Exception as exc:
            for index, check in enumerate(checks):
                if check.name == "manifest":
                    checks[index] = _Check("manifest", False, str(exc))
                    break
        finally:
            finish_step("final identity recheck", step_started)

    for check in checks:
        print(f"{'PASS' if check.passed else 'FAIL'} {check.name}: {check.detail}")
        if check.name == "lineage takeover":
            for line in takeover_lines:
                print(line)
        if check.name == "activated cohort holds":
            for line in hold_lines:
                print(line)
        if check.name == "full rank":
            if not check.passed and rank_lines:
                print(rank_lines[0])
            for line in rank_lines[1:]:
                print(line)
    for name, seconds in step_seconds.items():
        print(f"STEP_TIME {name}: {seconds:.3f}s", file=sys.stderr)
    passed = all(check.passed for check in checks)
    print(f"Preflight: {'ready' if passed else 'blocked'}")
    if not passed:
        return 1

    # Successful gates establish these values; keep the guard explicit so a
    # future gate refactor cannot accidentally print an unverified command.
    if root is None or source is None or stage_sha256 is None or verified_cell_count is None:
        print("Owner command: unavailable; verified stage identity is incomplete")
        return 1

    # The merge command mirrors the exact overlap policy that passed preflight.
    # The flag is necessary only when an identical overlap was explicitly allowed;
    # conflicting overlaps already make preflight fail and never reach this point.
    overlap_detail = next(
        check.detail for check in checks if check.name == "six-column key overlap"
    )
    owner_argv = [
        str(root / ".venv" / "bin" / "python"),
        str(root / "tools" / "msa_merge.py"),
        "--source",
        str(source),
    ]
    if overlap_detail.endswith("identical overlapping cell keys allowed"):
        owner_argv.append("--allow-identical-overlap")
    if hooks.takeover is not None:
        owner_argv.append(TAKE_OVER_LINEAGE_FLAG)
    elif hold_lines:
        owner_argv.append(ACCEPT_ACTIVATED_HOLDS_FLAG)
    for name in hooks.allow_zero_rank_strategies:
        owner_argv.extend(["--allow-zero-rank-strategy", name])

    print(f"Verified stage path: {source}")
    print(f"Verified stage SHA-256: {stage_sha256}")
    print(f"Verified stage cells: {verified_cell_count}")
    print("Acceptance: SOURCE_PREFLIGHT_PASS_ONLY; not merged, backtested, or UI-accepted")
    print(
        "Owner command (interactive; review it and type y yourself to confirm): "
        f"{shlex.join(owner_argv)}"
    )
    return 0
