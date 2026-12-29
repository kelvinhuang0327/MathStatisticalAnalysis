#!/usr/bin/env python3
"""Run one approved lineage takeover item inside the import queue."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from tools import msa_merge as merge
from tools.msa_merge_space import estimate_stage, lease_root


def merge_takeover_item(
    source_arg: Path,
    target: Path,
    *,
    clone_target: Path | None,
    backup_path: Path | None,
    expected_approval: dict[str, Any] | None,
    batch_run_id: str,
    batch_record_observer: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """Import and take over lineage, preserving the queue's batch rollback contract."""
    root = merge.canonical_project_root()
    source = merge._resolve_stage_source(source_arg)
    if merge._is_repair_delta_source(source):
        raise ValueError("repair deltas cannot take over lineage")
    merge._verify_takeover_selection_bounds(source)
    registry = merge.verify_registry(root)
    if registry.status != "OK":
        raise ValueError(f"registry verification is {registry.status}")
    merge.require_project_database_write_ready(target)
    manifest_path = source.parent / "MERGE_PENDING.json"
    manifest, stage_hash, manifest_hash = merge._stage_info(source, manifest_path)
    merge._verify_store_commit(manifest["store_commit"])
    target_snapshot = merge._prepare_import_target(target)
    evidence_directory = merge._takeover_evidence_directory(root, target, clone_target)
    takeover = merge._plan_takeover(target, source, evidence_directory)
    parity_registry, parity_sha256 = merge._source_parity_registry_snapshot()
    parity_guard = merge._guard_takeover_source_parity_plan(
        takeover, parity_registry, allow_names=()
    )
    estimate = estimate_stage(
        source,
        target,
        floor_bytes=merge.clone_space_requirement(source.stat().st_size),
    )
    takeover_preview = merge._format_takeover(takeover)
    approved = json.loads(json.dumps(expected_approval))
    expected_keys = {
        "source": str(source),
        "stage_sha256": stage_hash,
        "manifest_sha256": manifest_hash,
        "cells": estimate.cells,
        "tickets": estimate.tickets,
        "backup_path": str(backup_path),
        "take_over_lineage": True,
        "takeover_preview": takeover_preview,
    }
    if any(approved.get(key) != value for key, value in expected_keys.items()):
        raise ValueError("approved takeover preview changed; repeat the queue preview")
    if backup_path is None or backup_path.exists() or backup_path.is_symlink():
        raise ValueError("approved takeover backup path is unavailable")

    before_evidence = {
        run.source_path
        for run in takeover.runs
        if run.source_path.exists() and not run.source_path.is_symlink()
    }
    evidence_directory_existed = evidence_directory.exists()
    space_paths = (backup_path, Path(f"{target}-journal"))
    with merge.import_space_lease(  # noqa: SIM117
        estimate,
        lease_root(root),
        paths=space_paths,
        wait_on_capacity=True,
    ) as space_code:
        with merge._interrupt_to_exception(), merge._acquire_writer_lock(target):
            merge._check_recovery_needed(target, allowed_batch_run_id=batch_run_id)
            verified = merge.verify_registry(root)
            if verified.status != "OK" or verified.registry_sha256 != registry.registry_sha256:
                raise ValueError("registry changed after queue confirmation")
            merge.require_project_database_write_ready(target)
            if (
                merge._sha256(target) != target_snapshot.sha256
                or merge.source_database_hash(source) != stage_hash
                or merge._sha256(manifest_path) != manifest_hash
            ):
                raise ValueError("target, stage or manifest changed after queue confirmation")
            locked_takeover = merge._plan_takeover(target, source, evidence_directory)
            if locked_takeover != takeover:
                raise ValueError("lineage takeover changed after queue confirmation")
            locked_guard = merge._guard_takeover_source_parity_plan(
                locked_takeover, parity_registry, allow_names=()
            )
            if locked_guard != parity_guard:
                raise ValueError("lineage source parity changed after queue confirmation")
            if merge._source_parity_registry_snapshot()[1] != parity_sha256:
                raise ValueError("source parity registry changed after queue confirmation")
            if merge._sha256(target) != target_snapshot.sha256:
                raise ValueError("target changed after queue confirmation")
            space_report = merge._require_import_space(
                estimate,
                target,
                lease_root(root),
                label="queue lineage takeover after acquiring the writer lock",
                own_code=space_code,
                preview_passed=True,
                paths=space_paths,
                wait_if_insufficient=False,
            )
            print(space_report)
            backup_artifact = merge._backup(
                target,
                backup_path,
                workload_bytes=source.stat().st_size,
                preserve_failed=clone_target is not None,
                require_clone=True,
                integrity_evidence=target_snapshot.integrity,
            )
            original_hash = backup_artifact.original_sha256
            if original_hash != target_snapshot.sha256:
                raise ValueError("target changed while creating the approved backup")
            try:
                result = merge._import_and_take_over(
                    SQLiteBackfillStore(target),
                    source,
                    target,
                    manifest,
                    stage_hash,
                    target_snapshot.rows,
                    takeover,
                )
                merge._readback(
                    source, target, manifest, result, clone_target is not None, False
                )
                merge._verify_inserted_rows_foreign_keys(source, target)
                if (
                    merge.source_database_hash(source) != stage_hash
                    or merge._sha256(manifest_path) != manifest_hash
                ):
                    raise ValueError("stage or manifest changed before queue completion")
                record: dict[str, Any] = {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "task_id": manifest["task_id"],
                    "target": str(target),
                    "before_sha256": original_hash,
                    "after_sha256": merge._sha256(target),
                    "backup": str(backup_path),
                    "backup_kind": backup_artifact.kind,
                    "stage": str(source),
                    "stage_sha256": stage_hash,
                    "stage_size": source.stat().st_size,
                    "manifest": str(manifest_path),
                    "manifest_sha256": manifest_hash,
                    "manifest_size": manifest_path.stat().st_size,
                    "run_ids": manifest["run_ids"],
                    "counts": result,
                    "lineage_takeover": {
                        "runs": [
                            {
                                "run_id": run.run_id,
                                "execution_version": run.execution_version,
                                "superseded": [
                                    "|".join((*cohort.cohort_key, cohort.chain_tip))
                                    for cohort in run.cohorts
                                ],
                                "evidence": str(run.source_path),
                                "evidence_sha256": run.source_sha256,
                            }
                            for run in takeover.runs
                        ]
                    },
                    "source_parity_skipped": parity_guard.skipped_keys,
                    "source_parity_allowed": parity_guard.allowed_keys,
                    "batch_run_id": batch_run_id,
                    "operation": "import_queue_lineage_takeover",
                    "integrity_check": "deferred",
                    "foreign_key_check": "inserted_rows_only",
                    "batch_integrity_check": "pending",
                    "authorization": "interactive terminal confirmation for import queue",
                }
                evidence_files: list[dict[str, str]] = []
                for run in takeover.runs:
                    candidate = run.source_path
                    if candidate.exists() and candidate not in before_evidence:
                        evidence_files.append(
                            {"path": str(candidate), "sha256": merge._sha256(candidate)}
                        )
                record["created_evidence_files"] = evidence_files
                record["evidence_directory"] = str(evidence_directory)
                record["evidence_directory_existed"] = evidence_directory_existed
                changelog = (
                    root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
                    if clone_target is None
                    else target.parent / "clone-merge-changelog.jsonl"
                )
                merge._append_log(changelog, record)
            except BaseException:
                merge._restore(backup_path, target, original_hash)
                for run in takeover.runs:
                    evidence_path = run.source_path
                    if evidence_path in before_evidence:
                        continue
                    if (
                        evidence_path.is_file()
                        and not evidence_path.is_symlink()
                        and merge._sha256(evidence_path) == run.source_sha256
                    ):
                        evidence_path.unlink()
                if not evidence_directory_existed:
                    with suppress(OSError):
                        evidence_directory.rmdir()
                raise
            if batch_record_observer is not None:
                batch_record_observer(
                    {
                        "source": str(source),
                        "manifest": str(manifest_path),
                        "backup": str(backup_path),
                        "after_sha256": merge._sha256(target),
                        "created_evidence_files": record["created_evidence_files"],
                        "evidence_directory": str(evidence_directory),
                        "evidence_directory_existed": record["evidence_directory_existed"],
                    }
                )
            print(
                f"Lineage takeover recorded: {takeover.cohort_count} cohorts across "
                f"{len(takeover.runs)} runs; added {json.dumps(result['added_rows'])}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit("This module is called by msa_import_queue.py")
