#!/usr/bin/env python3
"""Merge one verified replay stage into the registered database, with terminal approval."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import argparse
import ctypes
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import (
    AbstractContextManager,
    ExitStack,
    closing,
    contextmanager,
    nullcontext,
    redirect_stderr,
    suppress,
)
from dataclasses import replace as dataclass_replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from stat import S_ISREG
from typing import Any, Literal, NamedTuple, cast

from fastapi.routing import APIRoute

if __package__:
    from .msa_main_freshness import check_main_freshness, check_official_tool_version
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.msa_main_freshness import check_main_freshness, check_official_tool_version

from tools import msa_merge_runtime

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.strategy_source_parity import (
    StrategySourceParity,
    StrategySourceParityRegistry,
    load_strategy_source_parity,
)
from lottolab.infrastructure.persistence.database_registry import verify_registry
from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
    is_project_scratch_database_boundary,
    project_database_environment,
    require_project_database_write_ready,
)
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    _EXECUTION_LINEAGE_OBJECT_NAMES,
    _LINEAGE_OBJECT_NAMES,
    EXECUTION_LINEAGE_SCHEMA_DDL,
    LINEAGE_SCHEMA_DDL,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    verify_cell_lineage_schema,
    verify_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    BASE_TABLES,
    TABLES_WITH_EXECUTION_LINEAGE,
    TABLES_WITH_LINEAGE,
    SQLiteBackfillStore,
    _acquire_writer_lock,
    validate_database_path,
)
from lottolab.infrastructure.persistence.replay_stage_manifest import (
    STAGE_MANIFEST_VERSION,
    validate_stage_merge_manifest,
)
from lottolab.interfaces.api.replay_backfill import create_replay_backfill_router
from lottolab.interfaces.cli.heavy_slot_dispatch import (
    maybe_exec_under_slot,
    require_space_before_queue,
)
from lottolab.interfaces.cli.power_status import owner_confirmation_power_reminder
from lottolab.interfaces.cli.replay_backfill import (
    _CELL_KEY_COLUMNS,
    _MERGE_TABLES,
    SCHEMA_VERSION,
    _copy_stage_rows,
    _registered_backfill_database,
    _resolve_stage_source,
    _table_count,
    _verify_stage_schema,
    source_database_hash,
)
from tools.msa_merge_lineage_chain import (
    ChainPlan,
    plan_latest_complete_chains,
    record_latest_complete_chains,
)
from tools.msa_merge_lineage_decisions import (
    ActivationPlan,
    plan_explicit_run_activations,
    plan_single_version_activations,
    record_explicit_run_activations,
    record_single_version_activations,
)
from tools.msa_merge_lineage_extend import (
    ExtensionPlan,
    plan_existing_chain_extensions,
    record_existing_chain_extensions,
)
from tools.msa_merge_lineage_takeover import (
    TakeoverBatchPlan,
    plan_stage_takeover,
    record_run_takeover,
    transaction_draw_cache,
    verify_stage_selection_bounds,
)
from tools.msa_merge_lineage_terminal import (
    TerminalEvidencePlan,
    plan_terminal_evidence_chains,
    record_terminal_evidence_chains,
)
from tools.msa_merge_runtime import (
    MergeExecutionStatus,
    ProgressReporter,
    configure_cache,
    confirm_owner_write,
    format_merge_status,
    interrupt_cleanup_notice,
    notification_text,
    prevent_idle_sleep,
    send_macos_notification,
    sha256_file,
    writer_lock,
)
from tools.msa_scratch_clone_guard import _record_from_sidecar, _sqlite_header_version
from tools.msa_stage_full_rank import (
    StageRank,
    apply_activated_holds,
    format_rank_report,
    inspect_stage,
    rank_approval,
    require_named_zero_rank_exceptions,
)
from tools.msa_takeover_rank_gate import check_takeover_rank_loss

if __package__:
    from .msa_repair_delta import (
        REPAIR_MANIFEST_VERSION,
        REPAIR_OPERATION,
        apply_repair_delta,
        capture_target_baseline,
        validate_delta_schema,
        validate_row_preconditions,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.msa_repair_delta import (
        REPAIR_MANIFEST_VERSION,
        REPAIR_OPERATION,
        apply_repair_delta,
        capture_target_baseline,
        validate_delta_schema,
        validate_row_preconditions,
    )

if __package__:
    from .msa_merge_preflight import (
        ACCEPT_ACTIVATED_HOLDS_FLAG,
        TAKE_OVER_LINEAGE_FLAG,
        ActivatedHold,
        SourcePreflightHooks,
        format_activated_holds,
        held_cohort_count,
        run_source_preflight,
    )
    from .msa_merge_safety import (
        BackupArtifact,
        FileIdentity,
        IntegrityEvidence,
        WholeDbReadTracker,
        _clonefile,
        _exchange_files,
        _integrity_evidence_digest,
        _rename_exclusive,
        clone_space_requirement,
        create_backup,
        file_identity,
        full_copy_space_requirement,
        promote_preview_with_backup,
        restore_backup,
        sync_directory,
        verify_database_integrity,
        verify_file_unchanged,
    )
    from .msa_merge_space import (
        SpaceEstimate,
        completion_note,
    ensure_import_space,
        estimate_space,
        estimate_stage,
        import_space_lease,
        lease_root,
        require_space,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.msa_merge_preflight import (
        ACCEPT_ACTIVATED_HOLDS_FLAG,
        TAKE_OVER_LINEAGE_FLAG,
        ActivatedHold,
        SourcePreflightHooks,
        format_activated_holds,
        held_cohort_count,
        run_source_preflight,
    )
    from tools.msa_merge_safety import (
        BackupArtifact,
        FileIdentity,
        IntegrityEvidence,
        WholeDbReadTracker,
        _clonefile,
        _exchange_files,
        _integrity_evidence_digest,
        _rename_exclusive,
        clone_space_requirement,
        create_backup,
        file_identity,
        full_copy_space_requirement,
        promote_preview_with_backup,
        restore_backup,
        sync_directory,
        verify_database_integrity,
        verify_file_unchanged,
    )
    from tools.msa_merge_space import (
        SpaceEstimate,
        completion_note,
        ensure_import_space,
        estimate_space,
        estimate_stage,
        import_space_lease,
        lease_root,
        require_space,
    )


def _accepts_read_tracker(function: Callable[..., Any]) -> bool:
    """True for the real helpers; test doubles with the old signature keep old behaviour."""
    import inspect

    return "tracker" in inspect.signature(function).parameters


def _sha256(path: Path) -> str:
    return sha256_file(path)


def _require_import_space(
    estimate: SpaceEstimate,
    target: Path,
    space_root: Path,
    *,
    label: str,
    own_code: str | None,
    preview_passed: bool,
    paths: Sequence[Path] = (),
    wait_if_insufficient: bool = True,
) -> str:
    if own_code is None:
        return require_space(
            estimate,
            shutil.disk_usage(target.parent).free,
            space_root,
            label=label,
        )
    return ensure_import_space(
        estimate,
        space_root,
        label=label,
        own_code=own_code,
        available_bytes=lambda: shutil.disk_usage(target.parent).free,
        preview_passed=preview_passed,
        paths=paths,
        wait_if_insufficient=wait_if_insufficient,
    )


def _readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _stage_info(source: Path, manifest_path: Path) -> tuple[dict[str, Any], str, str]:
    validate_database_path(source)
    if any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("stage has SQLite sidecars; checkpoint it before merging")
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("MERGE_PENDING.json is missing or a symlink")
    manifest_hash = _sha256(manifest_path)
    parsed: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("manifest must be an object")
    manifest = cast(dict[str, Any], parsed)
    if manifest.get("manifest_version") != STAGE_MANIFEST_VERSION:
        raise ValueError("a versioned per-run stage manifest is required")
    if manifest.get("db_path") != str(source):
        raise ValueError("manifest stage path does not match the source")
    stage_hash = source_database_hash(source)
    with closing(_readonly(source)) as connection:
        connection.execute("BEGIN")
        _verify_stage_schema(connection)
        validate_stage_merge_manifest(connection, manifest, db_sha256=stage_hash)
        for (payload,) in connection.execute("SELECT payload_json FROM replay_backfill_cells"):
            status = json.loads(payload).get("source_history_provenance_status")
            if not isinstance(status, str) or not status:
                raise ValueError("a stage cell is missing source history provenance")
    if _sha256(manifest_path) != manifest_hash or source_database_hash(source) != stage_hash:
        raise ValueError("stage or manifest changed during validation")
    return manifest, stage_hash, manifest_hash


def _verify_store_commit(commit: str) -> None:
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit, "origin/main"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError("stage store commit is not an ancestor of origin/main")
    result = subprocess.run(
        [
            "git",
            "cat-file",
            "-e",
            f"{commit}:src/lottolab/infrastructure/persistence/replay_backfill_store.py",
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError("stage store commit does not contain the replay store")


class MergeInterrupted(Exception):
    """A termination signal requested rollback while the merge owns its locks."""


@contextmanager
def _interrupt_to_exception() -> Generator[None]:
    previous: dict[signal.Signals, Any] = {}
    interrupted = False

    def handle(signum: int, _frame: Any) -> None:
        nonlocal interrupted
        # A second signal must not interrupt rollback or lease cleanup.
        if not interrupted:
            interrupted = True
            raise MergeInterrupted(f"interrupted by {signal.Signals(signum).name}")

    try:
        for signum in (signal.SIGHUP, signal.SIGTERM):
            previous[signum] = signal.signal(signum, handle)
        previous[signal.SIGINT] = signal.signal(signal.SIGINT, handle)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


class PendingBatchIntegrityCheckError(ValueError):
    """The target database has writes waiting for a batch-level full integrity check."""


def _batch_integrity_marker(target: Path) -> Path:
    directory = target.parent
    if target.parent.name == "databases" and target.parent.parent.name == "data":
        root = canonical_project_root()
        if target.parent == root / "data" / "databases":
            directory = root / ".task-data" / "_scratch" / "msa-merge-batch-integrity"
    return directory / f".{target.name}.pending-batch-check.json"


def _batch_check_recovery_command(target: Path, clone_target: Path | None = None) -> str:
    root = canonical_project_root()
    effective_clone = clone_target
    if effective_clone is None:
        try:
            if target != _registered_backfill_database():
                effective_clone = target
        except Exception:
            effective_clone = target
    command = [
        str(root / ".venv/bin/python"),
        "-B",
        "tools/msa_import_queue.py",
        "complete-batch-check",
    ]
    if effective_clone is not None:
        command.extend(["--clone-target", str(effective_clone)])
    return f"cd {shlex.quote(str(root))} && {shlex.join(command)}"


def _check_batch_integrity_pending(
    target: Path, *, allowed_batch_run_id: str | None = None
) -> None:
    batch_marker = _batch_integrity_marker(target)
    if not os.path.lexists(batch_marker):
        return
    command = _batch_check_recovery_command(target)
    if batch_marker.is_symlink() or not batch_marker.is_file():
        raise PendingBatchIntegrityCheckError(
            f"目標資料庫處於待整批檢查狀態（標記檔異常：{batch_marker}）；"  # noqa: RUF001
            f"拒絕所有新匯入。唯一補檢查指令：{command}"  # noqa: RUF001
        )
    write_state = "標記未提供有效 written_items"
    try:
        raw: object = json.loads(batch_marker.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("marker is not a JSON object")
        data = cast(dict[str, object], raw)
        run_id = data.get("run_id")
        marker_target = data.get("target")
        status = data.get("status")
        written_items = data.get("written_items")
        if isinstance(written_items, list):
            write_state = "已有寫入" if written_items else "零寫入 (待 run 核對 SHA-256)"
        if (
            allowed_batch_run_id is not None
            and status == "PENDING_BATCH_CHECK"
            and isinstance(run_id, str)
            and run_id == allowed_batch_run_id
            and isinstance(marker_target, str)
            and marker_target == str(target)
        ):
            return
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise PendingBatchIntegrityCheckError(
            f"目標資料庫處於待整批檢查狀態（標記檔無法解析：{exc}）；"  # noqa: RUF001
            f"拒絕所有新匯入。唯一補檢查指令：{command}"  # noqa: RUF001
        ) from exc
    raise PendingBatchIntegrityCheckError(
        f"目標資料庫處於待整批檢查狀態（{write_state}；標記：{batch_marker}）；"  # noqa: RUF001
        f"拒絕所有新匯入。唯一補檢查指令：{command}"  # noqa: RUF001
    )


def _promotion_recovery_marker(target: Path) -> Path:
    directory = target.parent
    if target.parent.name == "databases" and target.parent.parent.name == "data":
        root = canonical_project_root()
        if target.parent == root / "data" / "databases":
            directory = root / ".task-data" / "_scratch" / "msa-merge-promotion-recovery"
    return directory / f".{target.name}.promote-recovery.json"


def _check_recovery_needed(
    target: Path,
    lease: Path | None = None,
    *,
    allowed_batch_run_id: str | None = None,
) -> None:
    _check_batch_integrity_pending(target, allowed_batch_run_id=allowed_batch_run_id)
    marker = _promotion_recovery_marker(target)
    if marker.exists() or marker.is_symlink():
        raise ValueError("preview promotion recovery marker exists; run --recover-check")
    journal = Path(f"{target}-journal")
    if journal.exists() or journal.is_symlink():
        raise ValueError("target has SQLite sidecars; run --recover-check before retrying")
    if lease is not None and (lease.exists() or lease.is_symlink()):
        raise RuntimeError("WAITING_ON_LEASE: lease exists; run --recover-check before retrying")


def _recover_check(target: Path, lease: Path, lock: Path, log: Path, backups: Path) -> int:
    """Inspect recovery evidence without opening SQLite or creating any files."""
    journal = Path(f"{target}-journal")
    print(f"Target: {target}")
    marker = _promotion_recovery_marker(target)
    if marker.is_symlink():
        print("Preview promotion: unknown (recovery marker is a symlink); stop and inspect")
    elif marker.exists():
        try:
            data: object = json.loads(marker.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("marker is not an object")
            payload = cast(dict[str, object], data)
            before, after = payload.get("before_sha256"), payload.get("after_sha256")
            if payload.get("target") != str(target) or not all(
                isinstance(item, str) and re.fullmatch(r"[0-9a-f]{64}", item)
                for item in (before, after)
            ):
                raise ValueError("marker fields are invalid")
            current = _sha256(target)
            print(f"Preview promotion target SHA-256: {current}")
            preview_raw = payload.get("preview")
            backup_raw = payload.get("backup")
            if not isinstance(preview_raw, str) or not isinstance(backup_raw, str):
                raise ValueError("marker paths are invalid")
            preview = Path(preview_raw)
            backup = Path(backup_raw)
            if (
                preview.parent != target.parent
                or not preview.name.startswith(f".{target.name}.atomic-preview-")
                or not backup.is_absolute()
                or backup.parent not in {target.parent, target.parent / "backups"}
                or not backup.name.startswith(f"{target.name}.")
                or not backup.name.endswith(".sqlite3")
            ):
                raise ValueError("marker paths do not match the target")
            old_location = "unavailable"
            for candidate in (preview, backup):
                if (
                    candidate.is_file()
                    and not candidate.is_symlink()
                    and _sha256(candidate) == before
                ):
                    old_location = str(candidate)
                    break
            logged = False
            if log.is_file() and not log.is_symlink():
                lines = log.read_text(encoding="utf-8").splitlines()
                if lines:
                    last_record: object = json.loads(lines[-1])
                    if isinstance(last_record, dict):
                        entry = cast(dict[str, object], last_record)
                        logged = (
                            entry.get("target") == str(target)
                            and entry.get("before_sha256") == before
                            and entry.get("after_sha256") == after
                        )
            print(f"Preview promotion changelog matches: {logged}; old database: {old_location}")
            if current == before:
                print("Preview promotion: target is the old database; "
                      "inspect marker and backup before retrying.")
            elif current == after:
                if logged:
                    print("Preview promotion: target is new and recorded; "
                          "finish preserving the old backup before retrying.")
                else:
                    print("Preview promotion: target is new but not recorded; "
                          "restore the old database before retrying.")
            else:
                print("Preview promotion: target matches neither database; "
                      "stop and inspect backup.")
            print(f"Preview promotion marker: {marker}; backup: {payload.get('backup')}")
            root = canonical_project_root()
            command = [str(root / ".venv/bin/python"), "-B", "tools/msa_merge.py",
                       "--recover-preview-promotion"]
            if target.parent != root / "data" / "databases":
                command += ["--clone-target", str(target)]
            print(f"Next: cd {shlex.quote(str(root))} && {shlex.join(command)}")
            print("After reviewing the preview, append --execute and enter y in the terminal.")
        except (OSError, ValueError, UnicodeError) as exc:
            print(f"Preview promotion: unknown ({exc}); stop and inspect")
    else:
        preparations = sorted(marker.parent.glob(f"{marker.name}.preparing-*.json"))
        if preparations:
            try:
                current = _sha256(target)
                for preparation in preparations:
                    if preparation.is_symlink() or preparation.stat().st_size > 16384:
                        raise ValueError("unsafe preparation marker")
                    raw: object = json.loads(preparation.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        raise ValueError("invalid preparation marker")
                    data = cast(dict[str, object], raw)
                    before = data.get("before_sha256")
                    if (
                        data.get("target") != str(target)
                        or not isinstance(before, str)
                        or not re.fullmatch(r"[0-9a-f]{64}", before)
                    ):
                        raise ValueError("invalid preparation marker fields")
                    state = "old database" if current == before else "unknown database"
                    print(f"Preview preparation: target is the {state}; marker: {preparation}")
                    print("Next: confirm no writer is running; inspect the marker and preview.")
            except (OSError, ValueError, UnicodeError) as exc:
                print(f"Preview preparation: unknown ({exc}); stop and inspect")
    print(f"Journal exists: {journal.exists() or journal.is_symlink()}")
    if journal.is_symlink():
        print("Journal header: unknown (symlink)")
    elif journal.exists():
        with journal.open("rb") as stream:
            header = stream.read(28)
        valid = len(header) == 28 and header[:8] == bytes.fromhex("d9d505f920a163d7")
        pages = int.from_bytes(header[16:20], "big") if len(header) == 28 else 0
        sector = int.from_bytes(header[20:24], "big") if len(header) == 28 else 0
        page_size = int.from_bytes(header[24:28], "big") if len(header) == 28 else 0
        valid = valid and 512 <= sector <= 65536 and sector & (sector - 1) == 0
        valid = valid and 512 <= page_size <= 65536 and page_size & (page_size - 1) == 0
        print(f"Journal header valid: {valid}")
        print(f"Journal original size: {pages * page_size if valid else 'unknown'} bytes")
    print(f"Lease exists: {lease.exists() or lease.is_symlink()}")
    if lease.is_symlink():
        print("Lease expired: unknown (symlink)")
    elif lease.exists():
        try:
            payload: object = json.loads(lease.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("lease is not an object")
            lease_data = cast(dict[str, object], payload)
            end = datetime.fromisoformat(str(lease_data["expected_end_at"]))
            if end.tzinfo is None:
                raise ValueError("lease expiry has no timezone")
            print(f"Lease expired: {datetime.now(UTC) >= end}")
        except (OSError, ValueError, KeyError, TypeError):
            print("Lease expired: unknown (invalid or unreadable lease)")
        else:
            try:
                print(f"Lease creator: {_lease_creator_state(lease_data)}")
            except ValueError as exc:
                print(f"Lease creator: {exc}")
    if lock.is_symlink():
        print("Writer lock held: unknown (symlink)")
    elif not lock.exists():
        print("Writer lock held: False (lock file absent)")
    else:
        try:
            with lock.open("rb") as stream:
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    print("Writer lock held: True")
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                    print("Writer lock held: False")
        except OSError as exc:
            print(f"Writer lock held: unknown ({exc})")
    try:
        if log.is_symlink():
            raise ValueError("log is a symlink")
        lines = log.read_text(encoding="utf-8").splitlines()
        last: object = json.loads(lines[-1]) if lines else None
        after = (
            cast(dict[str, object], last).get("after_sha256", "unavailable")
            if isinstance(last, dict)
            else "unavailable"
        )
        print(f"Last MERGE_CHANGELOG after_sha256: {after}")
    except (OSError, ValueError, UnicodeError) as exc:
        print(f"Last MERGE_CHANGELOG after_sha256: unavailable ({exc})")
    try:
        if backups.is_symlink():
            raise ValueError("backup directory is a symlink")
        candidates = [
            p
            for p in backups.glob(f"{target.name}.*.sqlite3")
            if p.is_file() and not p.is_symlink()
        ]
        latest = max(candidates, key=lambda p: p.stat().st_mtime_ns, default=None)
        print(
            f"Latest backup: {latest} ({latest.stat().st_size} bytes)"
            if latest
            else "Latest backup: unavailable"
        )
    except (OSError, ValueError) as exc:
        print(f"Latest backup: unavailable ({exc})")
    print(
        "Recovery guidance (manual only): ensure no writer holds the lock; allow SQLite "
        "to recover the journal; verify the resulting hash against the appropriate "
        "known pre-merge hash or verified backup and inspect the changelog; only then "
        "preview --clear-stale-lease and have the Owner run it again with --execute, "
        "then retry. "
        "Do not proceed if evidence conflicts. SIGKILL cannot be intercepted."
    )
    return 0


def _lease_snapshot(lease: Path) -> tuple[list[int], str, dict[str, object]]:
    """Read one regular, parseable lease and the identity of the exact file read."""
    if not S_ISREG(lease.lstat().st_mode):
        raise ValueError("lease is not a regular file (symlinks are refused)")
    with os.fdopen(os.open(lease, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        metadata = os.fstat(stream.fileno())
        content = stream.read()
    try:
        text = content.decode("utf-8")
        payload: object = json.loads(text)
        if not isinstance(payload, dict):
            raise ValueError("lease is not an object")
        data = cast(dict[str, object], payload)
        task_id = data.get("task_id")
        if not isinstance(task_id, str) or not task_id or data.get("mode") != "WRITE":
            raise ValueError("task_id or WRITE mode is missing")
        for field in ("started_at", "expected_end_at"):
            if datetime.fromisoformat(str(data[field])).tzinfo is None:
                raise ValueError(f"{field} has no timezone")
    except (ValueError, KeyError) as exc:
        raise ValueError(f"lease content cannot be parsed: {exc}") from exc
    identity = [metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns]
    return identity, text, data


def _lease_creator_state(data: dict[str, object]) -> str:
    """Describe the recorded creator; raise while it may still be running."""
    if "creator_pid" not in data and "creator_start" not in data:
        return "not recorded (old lease format)"
    pid = data.get("creator_pid")
    start = data.get("creator_start")
    if not isinstance(pid, int) or pid <= 0 or not (start is None or isinstance(start, int)):
        raise ValueError("lease creator fields cannot be parsed")
    if start is None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return f"pid {pid} is gone"
        except OSError:
            pass
        raise ValueError(f"creator pid {pid} is alive and its start time was not recorded")
    blocker = _creator_blocker(pid, start)
    if blocker:
        raise ValueError(blocker)
    return f"pid {pid} is gone"


def _stale_lease_evidence(target: Path, lease: Path, log: Path) -> dict[str, Any]:
    """Every condition for clearing a lease, as JSON values; raise on the first failure."""
    identity, text, data = _lease_snapshot(lease)
    creator = _lease_creator_state(data)
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = Path(f"{target}{suffix}")
        if os.path.lexists(sidecar):
            raise ValueError(f"SQLite sidecar exists: {sidecar}; run --recover-check")
    others = _other_merge_processes()
    if others is None:
        raise ValueError("cannot list processes to rule out another import")
    if others:
        raise ValueError(
            "another msa_merge process is running: pid " + ", ".join(map(str, others))
        )
    if log.is_symlink() or not log.is_file():
        raise ValueError(f"changelog is missing or not a regular file: {log}")
    lines = [line for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    last: object = json.loads(lines[-1]) if lines else None
    record = cast(dict[str, object], last) if isinstance(last, dict) else {}
    after = record.get("after_sha256")
    if not isinstance(after, str) or re.fullmatch(r"[0-9a-f]{64}", after) is None:
        raise ValueError("last changelog entry has no after_sha256")
    metadata = target.lstat()
    if not S_ISREG(metadata.st_mode):
        raise ValueError(f"target is not a regular file: {target}")
    actual = _sha256(target)
    if actual != after:
        raise ValueError(
            f"database SHA-256 {actual} differs from the last changelog after_sha256 {after}"
        )
    return {
        "lease_identity": identity,
        "lease_text": text,
        "lease_creator": creator,
        "target_identity": [
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_size,
            metadata.st_mtime_ns,
        ],
        "target_sha256": actual,
        "changelog_task_id": record.get("task_id"),
    }


def _clear_stale_lease(
    target: Path, lease: Path, log: Path, clearance_log: Path, *, execute: bool
) -> int:
    """Preview or, after an interactive y, remove a lease that no writer owns."""
    print(f"Target: {target}\nLease: {lease}")
    if not os.path.lexists(lease):
        print("No lease exists; nothing to clear.")
        return 0
    with _acquire_writer_lock(target):
        evidence = _stale_lease_evidence(target, lease, log)
        print(f"Lease content: {evidence['lease_text']}")
        print(f"Lease creator: {evidence['lease_creator']}")
        print("Writer lock: acquired and held")
        print("SQLite sidecars: none")
        print("Other msa_merge processes: none")
        print(f"Database SHA-256 equals last after_sha256: {evidence['target_sha256']}")
        if not execute:
            print("Preview only; the lease was not changed. Add --execute to clear it.")
            return 0
        if confirm_owner_write(
            "Clear this stale lease? [y/N] ",
            notification_message=notification_text(0, 0),
        ) != "y":
            print("Cancelled")
            return 1
        if _stale_lease_evidence(target, lease, log) != evidence:
            raise ValueError("evidence changed after confirmation; the lease was not cleared")
        # A separate file, so readers of the last MERGE_CHANGELOG entry see no change.
        _append_log(
            clearance_log,
            {
                "time_utc": datetime.now(UTC).isoformat(),
                "operation": "clear_stale_lease",
                "target": str(target),
                "lease_path": str(lease),
                "before_sha256": evidence["target_sha256"],
                "after_sha256": evidence["target_sha256"],
                "evidence": evidence,
                "checks": [
                    "writer_lock_held",
                    "no_sqlite_sidecars",
                    "no_other_msa_merge_process",
                    "sha256_equals_last_changelog_after_sha256",
                    "same_regular_lease_file_before_and_after_confirmation",
                ],
                "authorization": "interactive terminal confirmation",
            },
        )
        lease.unlink()
    print(f"Stale lease cleared; record: {clearance_log}")
    return 0


@contextmanager
def _lease(path: Path, task_id: str) -> Generator[None]:
    if path.parent.is_symlink():
        raise ValueError("lease directory is a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    payload = {
        "task_id": task_id,
        "mode": "WRITE",
        "started_at": now.isoformat(),
        "expected_end_at": (now + timedelta(hours=1)).isoformat(),
        "authorization_path": "interactive terminal confirmation",
        "creator_pid": os.getpid(),
        "creator_start": _process_start(os.getpid()),
    }
    identity = None
    try:
        with path.open("x", encoding="utf-8") as stream:
            stat = os.fstat(stream.fileno())
            identity = (stat.st_dev, stat.st_ino)
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        content = "<symlink>" if path.is_symlink() else path.read_text(encoding="utf-8")
        raise RuntimeError(f"WAITING_ON_LEASE: {content}; run --recover-check") from exc
    except BaseException:
        if identity is not None:
            try:
                metadata = path.lstat()
                if (metadata.st_dev, metadata.st_ino) == identity:
                    path.unlink()
            except FileNotFoundError:
                pass
        raise
    try:
        yield
    finally:
        try:
            stat = path.lstat()
            if not path.is_symlink() and (stat.st_dev, stat.st_ino) == identity:
                path.unlink()
        except FileNotFoundError:
            pass


def _check_target(target: Path, source: Path, *, allow_identical_overlap: bool = False) -> str:
    """Refuse unsafe targets; return a summary of any cell-key overlap that is allowed.

    Without ``allow_identical_overlap`` any overlapping six-key cell is refused, as before.
    With it, overlapping cells are allowed only when every non-key column matches the
    target exactly; the importer then skips those rows and the readback verifies them.
    """
    # Byte-for-byte restore is only safe with a single, quiescent database file.
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("target has SQLite sidecars; refusing an unsafe snapshot")
    with closing(_readonly(target)) as connection:
        if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
            raise ValueError("target must use DELETE journal mode for byte-exact restore")
        _verify_stage_schema(connection)
        connection.execute("ATTACH DATABASE ? AS stage", (source.as_uri() + "?mode=ro",))
        predicates = " AND ".join(f't."{key}" = s."{key}"' for key in _CELL_KEY_COLUMNS)
        # CROSS JOIN keeps SQLite's loop order on the stage side, which is much
        # smaller than the registered target for ordinary imports.
        join = (
            "FROM stage.replay_backfill_cells s "
            f"CROSS JOIN replay_backfill_cells t ON {predicates}"
        )
        overlap = int(connection.execute(f"SELECT COUNT(*) {join}").fetchone()[0])
        if overlap == 0:
            return "no overlapping cell keys"
        if not allow_identical_overlap:
            raise ValueError("stage overlaps target cell keys")
        columns = [
            str(row[1])
            for row in connection.execute('PRAGMA main.table_info("replay_backfill_cells")')
        ]
        compared = [c for c in columns if c not in _CELL_KEY_COLUMNS and c != "cell_identity"]
        if not compared:
            raise ValueError("cell table has no comparable columns for identical overlap")
        identical = " AND ".join(f't."{c}" IS s."{c}"' for c in compared)
        conflicts = int(
            connection.execute(f"SELECT COUNT(*) {join} WHERE NOT ({identical})").fetchone()[0]
        )
        if conflicts:
            raise ValueError(
                f"stage overlaps target cell keys with different values: {conflicts} cells"
            )
        # The schemas make (cell_identity, ticket_position) and cell_identity
        # unique respectively, so bidirectional row containment compares the
        # complete child sets, including missing rows and NULL values.
        for table in ("replay_backfill_tickets", "replay_backfill_training"):
            child_columns = [
                str(row[1])
                for row in connection.execute(f'PRAGMA main.table_info("{table}")')
                if row[1] != "cell_identity"
            ]
            if not child_columns:
                raise ValueError(f"{table} has no comparable columns for identical overlap")
            identical_child = " AND ".join(
                f'a."{c.replace(chr(34), chr(34) * 2)}" IS b."{c.replace(chr(34), chr(34) * 2)}"'
                for c in child_columns
            )
            for left_db, left_cell, right_db, right_cell in (
                ("main", "t", "stage", "s"),
                ("stage", "s", "main", "t"),
            ):
                mismatch = connection.execute(
                    f'SELECT 1 {join} JOIN {left_db}."{table}" a '
                    f"ON a.cell_identity = {left_cell}.cell_identity "
                    f'WHERE NOT EXISTS (SELECT 1 FROM {right_db}."{table}" b '
                    f"WHERE b.cell_identity = {right_cell}.cell_identity "
                    f"AND {identical_child}) LIMIT 1"
                ).fetchone()
                if mismatch is not None:
                    raise ValueError(f"shared cell has different {table} rows")
        return f"{overlap} identical overlapping cell keys allowed"


def _decided_execution_versions(
    connection: sqlite3.Connection,
) -> dict[tuple[str, str, str], set[str]]:
    """Map each cohort with execution lineage decisions to the versions those decisions name."""
    has_lineage = connection.execute(
        "SELECT 1 FROM main.sqlite_master "
        "WHERE type='table' AND name='replay_backfill_execution_lineage'"
    ).fetchone()
    decided: dict[tuple[str, str, str], set[str]] = {}
    if has_lineage is None:
        return decided
    for row in connection.execute(
        "SELECT lottery_type,strategy_id,strategy_version,execution_version,"
        "replacement_execution_version FROM main.replay_backfill_execution_lineage"
    ):
        versions = decided.setdefault(
            (cast(str, row[0]), cast(str, row[1]), cast(str, row[2])), set()
        )
        versions.update(cast(str, version) for version in row[3:] if version is not None)
    return decided


def _outside_explicit_chain(
    decided: dict[tuple[str, str, str], set[str]], observed: Iterable[Sequence[object]]
) -> tuple[ActivatedHold, ...]:
    """Return observed cohort versions that the cohort's lineage decisions do not name.

    A cohort with any execution lineage decision resolves only while every observed
    execution version lies on its explicit chain; one more version makes the resolver
    report OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN and hold the cohort from the
    official ranking. Cohorts without decisions are not affected.
    """
    holds: set[ActivatedHold] = set()
    for row in observed:
        lottery_type, strategy_id, strategy_version, version = (str(value) for value in row)
        chain = decided.get((lottery_type, strategy_id, strategy_version))
        if chain is not None and version not in chain:
            holds.add((lottery_type, strategy_id, strategy_version, version))
    return tuple(sorted(holds))


def _activated_holds(target: Path, source: Path) -> tuple[ActivatedHold, ...]:
    """List stage execution versions that would hold target cohorts with lineage decisions.

    Reads only lineage decisions and cohort version identities, never results or draws.
    """
    with closing(_readonly(target)) as connection:
        decided = _decided_execution_versions(connection)
        if not decided:
            return ()
        connection.execute("ATTACH DATABASE ? AS stage", (source.as_uri() + "?mode=ro",))
        observed = connection.execute(
            "SELECT DISTINCT lottery_type,strategy_id,strategy_version,execution_version "
            "FROM stage.replay_backfill_cells"
        ).fetchall()
    return _outside_explicit_chain(decided, observed)


def _takeover_evidence_directory(root: Path, target: Path, clone_target: Path | None) -> Path:
    if clone_target is None:
        return root / ".task-data" / "_scratch" / "replay-lineage-takeover-evidence"
    return target.parent / "lineage-takeover-evidence"


def _verify_takeover_selection_bounds(source: Path) -> None:
    with closing(_readonly(source)) as run_database:
        run_database.execute("BEGIN")
        verify_stage_selection_bounds(run_database)


def _plan_takeover(target: Path, source: Path, evidence_directory: Path) -> TakeoverBatchPlan:
    """Plan every stage run and require an exact match with the holds being removed."""
    check_takeover_rank_loss(target, source)
    holds = tuple(sorted(_activated_holds(target, source)))
    with closing(_readonly(source)) as run_database, closing(_readonly(target)) as chains:
        run_database.execute("BEGIN")
        chains.execute("BEGIN")
        plan = plan_stage_takeover(run_database, chains, evidence_directory)
    if tuple(sorted(plan.held_versions)) != holds:
        raise ValueError(
            "lineage takeover refused: it does not match the versions the stage would hold"
        )
    return plan


def _format_takeover(plan: TakeoverBatchPlan) -> list[str]:
    lines = [
        f"TAKEOVER {'|'.join(item.cohort_key)} {item.chain_tip} -> {run.execution_version} "
        f"evaluated={item.evaluated} warmup_excluded={item.warmup} "
        f"previous_evaluated={item.tip_evaluated}"
        for run in plan.runs
        for item in run.cohorts
    ]
    if len(plan.runs) == 1:
        run = plan.runs[0]
        lines.append(
            f"TAKEOVER total: {len(run.cohorts)} cohorts; targets "
            f"{run.first_target}-{run.last_target} ({run.target_count}); run {run.run_id}"
        )
    else:
        lines.append(
            f"TAKEOVER total: {plan.cohort_count} cohorts across {len(plan.runs)} runs"
        )
        lines.extend(
            f"TAKEOVER run {run.run_id}: {len(run.cohorts)} cohorts; targets "
            f"{run.first_target}-{run.last_target} ({run.target_count}); "
            f"execution {run.execution_version}"
            for run in plan.runs
        )
    return lines


def _takeover_preview(target: Path, source: Path) -> list[str]:
    directory = _takeover_evidence_directory(canonical_project_root(), target, None)
    return _format_takeover(_plan_takeover(target, source, directory))


def _import_and_take_over(
    store: SQLiteBackfillStore,
    source: Path,
    target: Path,
    manifest: dict[str, Any],
    stage_hash: str,
    target_before_rows: dict[str, int],
    takeover: TakeoverBatchPlan,
) -> dict[str, Any]:
    """Import a stage and record every run's take-over in one transaction."""
    evidence_existed = {
        run.source_path for run in takeover.runs if run.source_path.exists()
    }
    try:
        total_rows = 0
        with closing(_readonly(source)) as stage:
            total_rows = sum(_table_count(stage, table) for table in _MERGE_TABLES)

        @contextmanager
        def cached_transaction() -> Generator[sqlite3.Connection]:
            with store._open_connection(target, write=True) as connection:
                configure_cache(connection)
                reporter = ProgressReporter("final import", total_rows)
                reporter.attach(connection)
                try:
                    yield connection
                finally:
                    reporter.close()

        with cached_transaction() as connection:
            result = _import_stage_from_snapshot(
                source,
                target,
                manifest,
                stage_hash,
                target_before_rows,
                transaction=lambda: nullcontext(connection),
                allow_identical_overlap=False,
            )
            draw_cache = transaction_draw_cache(connection)
            selection_ends: dict[str, int] = {}
            for plan in takeover.runs:
                selection_ends[plan.lottery_type] = max(
                    selection_ends.get(plan.lottery_type, plan.selection_end),
                    plan.selection_end,
                )
            for lottery_type, selection_end in selection_ends.items():
                draw_cache.draws_for(lottery_type, selection_end)
            for plan in takeover.runs:
                recorded = record_run_takeover(
                    connection,
                    plan.source_path.parent,
                    run_id=plan.run_id,
                    draw_cache=draw_cache,
                )
                if recorded != plan:
                    raise ValueError(
                        f"lineage takeover differs from the approved plan for run {plan.run_id}"
                    )
    except BaseException:
        for run in takeover.runs:
            if run.source_path not in evidence_existed:
                run.source_path.unlink(missing_ok=True)
        raise
    return result


def _source_preflight_hooks(
    *,
    allow_identical_overlap: bool = False,
    accept_activated_holds: bool = False,
    take_over_lineage: bool = False,
    include_full_rank: bool = False,
    allow_zero_rank_strategies: tuple[str, ...] = (),
) -> SourcePreflightHooks:
    return SourcePreflightHooks(
        canonical_root=canonical_project_root,
        verify_registry=verify_registry,
        registered_target=_registered_backfill_database,
        require_write_ready=require_project_database_write_ready,
        resolve_source=_resolve_stage_source,
        validate_database_path=validate_database_path,
        source_database_hash=source_database_hash,
        sha256_file=_sha256,
        readonly=_readonly,
        verify_stage_schema=_verify_stage_schema,
        validate_manifest=validate_stage_merge_manifest,
        verify_store_commit=_verify_store_commit,
        check_target=lambda target, source: _check_target(
            target, source, allow_identical_overlap=allow_identical_overlap
        ),
        manifest_version=STAGE_MANIFEST_VERSION,
        activated_holds=_activated_holds,
        accept_activated_holds=accept_activated_holds,
        takeover=_takeover_preview if take_over_lineage else None,
        selection_boundary=(
            _verify_takeover_selection_bounds if take_over_lineage else None
        ),
        full_rank=_inspect_source_rank if include_full_rank else None,
        allow_zero_rank_strategies=allow_zero_rank_strategies,
    )


def _run_source_preflight(
    source: Path,
    *,
    allow_identical_overlap: bool = False,
    accept_activated_holds: bool = False,
    take_over_lineage: bool = False,
    allow_zero_rank_strategies: tuple[str, ...] = (),
) -> int:
    _check_batch_integrity_pending(_registered_backfill_database())
    return run_source_preflight(
        source,
        _source_preflight_hooks(
            allow_identical_overlap=allow_identical_overlap,
            accept_activated_holds=accept_activated_holds,
            take_over_lineage=take_over_lineage,
            include_full_rank=True,
            allow_zero_rank_strategies=allow_zero_rank_strategies,
        ),
    )


def _inspect_source_rank(source: Path) -> tuple[StageRank, ...]:
    root = canonical_project_root().resolve()
    if not source.resolve().is_relative_to(root) or not (root / ".git").exists():
        return inspect_stage(source)
    scratch = (root / ".task-data" / "_scratch").resolve()
    cache = Path(
        os.environ.get("MSA_FULL_RANK_CACHE_DIR", str(scratch / "msa-stage-full-rank-cache"))
    )
    cache = cache.resolve()
    if not cache.is_relative_to(scratch) or cache == scratch:
        raise ValueError("full-rank cache must be inside project scratch")
    return inspect_stage(source, cache_directory=cache)


def _is_repair_delta_source(source: Path) -> bool:
    if not source.is_file() or source.is_symlink():
        return False
    try:
        with closing(_readonly(source)) as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='replay_repair_delta_schema'"
                ).fetchone()
                is not None
            )
    except sqlite3.Error:
        return False


def _repair_delta_info(
    source: Path,
    *,
    target: Path,
) -> tuple[dict[str, Any], str, str, Counter[str]]:
    source = _resolve_stage_source(source)
    validate_database_path(source)
    if any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("repair delta has SQLite sidecars; checkpoint it before merging")
    manifest_path = source.parent / "MERGE_PENDING.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("MERGE_PENDING.json is missing or a symlink")
    manifest_hash = _sha256(manifest_path)
    parsed: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("repair manifest must be an object")
    manifest = cast(dict[str, Any], parsed)
    if manifest.get("operation") != REPAIR_OPERATION:
        raise ValueError("repair manifest operation is incompatible")
    if manifest.get("manifest_version") != REPAIR_MANIFEST_VERSION:
        raise ValueError("repair manifest version is incompatible")
    if manifest.get("db_path") != str(source.resolve()):
        raise ValueError("repair manifest path does not match the delta source")
    task_id = manifest.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("repair manifest task_id is missing")
    stage_hash = _sha256(source)
    if manifest.get("stage_sha256") != stage_hash:
        raise ValueError("repair delta SHA-256 does not match its manifest")
    with closing(_readonly(source)) as delta, closing(_readonly(target)) as target_db:
        if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise ValueError("target has SQLite sidecars; refusing an unsafe snapshot")
        if target_db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
            raise ValueError("target must use DELETE journal mode for byte-exact restore")
        _verify_stage_schema(target_db)
        target_db.execute("BEGIN")
        total, counts = validate_delta_schema(delta)
        if manifest.get("changed_rows") != total:
            raise ValueError("repair manifest changed_rows does not match delta contents")
        table_rows = manifest.get("table_rows")
        if not isinstance(table_rows, dict) or table_rows != dict(counts):
            raise ValueError("repair manifest table_rows does not match delta contents")
        schema_hash, read_scope = capture_target_baseline(
            target_db,
            repair_delta=delta,
        )
        if manifest.get("target_schema_sha256") != schema_hash:
            raise ValueError("target schema differs from the repair baseline")
        if manifest.get("read_scope_sha256") != read_scope:
            raise ValueError(
                "target Big Lotto read-scope fingerprint differs from the repair baseline"
            )
        target_hash = _sha256(target)
        if manifest.get("target_sha256") != target_hash:
            raise ValueError("target SHA-256 differs from the pinned repair base")
        checked_rows, checked_counts = validate_row_preconditions(target_db, delta)
        if checked_rows != total or checked_counts != counts:
            raise ValueError("repair delta precondition counts are inconsistent")
    if _sha256(manifest_path) != manifest_hash or _sha256(source) != stage_hash:
        raise ValueError("repair source or manifest changed during validation")
    return manifest, stage_hash, manifest_hash, counts


def _repair_estimate(source: Path, target: Path, counts: Counter[str]) -> SpaceEstimate:
    # Rows outside the cell table are costed like tickets, the finer unit.
    cells = counts["replay_backfill_cells"]
    return estimate_space(
        source.stat().st_size,
        cells,
        sum(counts.values()) - cells,
        floor_bytes=clone_space_requirement(source.stat().st_size),
        target_bytes=target.stat().st_size,
    )


def _source_preflight_required_bytes(source: Path, clone_target: Path | None) -> int:
    """Compute the read-only space threshold before a merge check joins the slot queue."""
    root = canonical_project_root()
    target = (
        _registered_backfill_database()
        if clone_target is None
        else _validated_clone_target(clone_target, root)
    )
    resolved_source = _resolve_stage_source(source)
    if resolved_source == target:
        raise ValueError("stage and target must differ")
    if _is_repair_delta_source(resolved_source):
        manifest, _delta_hash, _manifest_hash, counts = _repair_delta_info(
            resolved_source,
            target=target,
        )
        if _sha256(target) != manifest["target_sha256"]:
            raise ValueError("target changed after repair preflight")
        estimate = _repair_estimate(resolved_source, target, counts)
    else:
        stage_size = resolved_source.stat().st_size
        estimate = estimate_stage(
            resolved_source,
            target,
            floor_bytes=clone_space_requirement(stage_size),
        )
    return estimate.required_bytes


def _repair_preflight(source: Path) -> int:
    root = canonical_project_root()
    registry = verify_registry(root)
    if registry.status != "OK":
        raise ValueError(f"registry verification is {registry.status}")
    target = _registered_backfill_database()
    _check_batch_integrity_pending(target)
    require_project_database_write_ready(target)
    manifest, delta_hash, manifest_hash, counts = _repair_delta_info(source, target=target)
    target_hash = _sha256(target)
    if target_hash != manifest["target_sha256"]:
        raise ValueError("target changed after repair preflight")
    estimate = _repair_estimate(source, target, counts)
    available_space = shutil.disk_usage(target.parent).free
    fallback_required = full_copy_space_requirement(target.stat().st_size)
    space_report = require_space(
        estimate, available_space, lease_root(root), label="the repair delta"
    )
    verified_registry = verify_registry(root)
    if (
        verified_registry.status != "OK"
        or verified_registry.registry_sha256 != registry.registry_sha256
    ):
        raise ValueError("registry changed during repair preflight")
    print(f"PASS registry: {registry.status} ({registry.registry_sha256})")
    print(f"PASS target fingerprint: {target_hash}")
    print(f"PASS repair delta SHA-256: {delta_hash}")
    print(f"PASS manifest SHA-256: {manifest_hash}")
    print(f"PASS row preconditions: {manifest['changed_rows']} rows {json.dumps(dict(counts))}")
    print(
        f"PASS space: available {available_space} bytes; full-copy fallback "
        f"{fallback_required} bytes; {space_report}"
    )
    return 0


def _merge_repair_delta(source: Path) -> int:
    root = canonical_project_root()
    registry = verify_registry(root)
    if registry.status != "OK":
        raise ValueError(f"registry verification is {registry.status}")
    target = _registered_backfill_database()
    _check_batch_integrity_pending(target)
    require_project_database_write_ready(target)
    source = _resolve_stage_source(source)
    manifest, stage_hash, manifest_hash, counts = _repair_delta_info(source, target=target)
    estimate = _repair_estimate(source, target, counts)
    fallback_required = full_copy_space_requirement(target.stat().st_size)
    space_root = lease_root(root)
    backup_directory = root / "data" / "databases" / "backups"
    backup = backup_directory / (
        f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3"
    )
    lease_paths = (backup, Path(f"{target}-journal"))
    with import_space_lease(
            estimate, space_root, paths=lease_paths, wait_on_capacity=True
        ) as space_code:
        print(
            f"Target: {target}\nRepair delta: {source}\nRows: {json.dumps(dict(counts))}\n"
            f"Target SHA-256: {manifest['target_sha256']}\nDelta SHA-256: {stage_hash}\n"
            f"Manifest SHA-256: {manifest_hash}\nBackup: {backup}\n"
            f"Full-copy fallback: {fallback_required} bytes"
        )
        print(
            _require_import_space(
                estimate,
                target,
                space_root,
                label="the repair delta",
                own_code=space_code,
                preview_passed=False,
                paths=lease_paths,
            )
        )
        if (
            source_database_hash(source) != stage_hash
            or _sha256(source.parent / "MERGE_PENDING.json") != manifest_hash
            or _sha256(target) != manifest["target_sha256"]
        ):
            raise ValueError("repair source, manifest or target changed while waiting for space")
        if confirm_owner_write(
            "Continue? [y/N] ",
            notification_message=notification_text(0, counts.get("replay_backfill_cells", 0)),
        ) != "y":
            print("Cancelled")
            return 1
        lease = root / "data" / "databases" / "locks" / f"{target.name}.lease.json"
        with (
            _lease(lease, str(manifest["task_id"])),
            _acquire_writer_lock(target),
        ):
            verified = verify_registry(root)
            if verified.status != "OK" or verified.registry_sha256 != registry.registry_sha256:
                raise ValueError("registry changed after confirmation")
            require_project_database_write_ready(target)
            current_manifest, current_delta_hash, current_manifest_hash, current_counts = (
                _repair_delta_info(source, target=target)
            )
            if (
                current_delta_hash != stage_hash
                or current_manifest_hash != manifest_hash
                or current_manifest != manifest
                or current_counts != counts
            ):
                raise ValueError("repair delta or manifest changed after confirmation")
            _require_import_space(
                estimate,
                target,
                space_root,
                label="the repair delta after acquiring the database writer lock",
                own_code=space_code,
                preview_passed=True,
                paths=lease_paths,
                wait_if_insufficient=False,
            )
            after_manifest, after_delta_hash, after_manifest_hash, after_counts = (
                _repair_delta_info(source, target=target)
            )
            if (
                after_delta_hash != current_delta_hash
                or after_manifest_hash != current_manifest_hash
                or after_manifest != current_manifest
                or after_counts != current_counts
                or _sha256(target) != manifest["target_sha256"]
            ):
                raise ValueError(
                    "repair source, manifest or target changed while waiting for space"
                )
            backup_artifact = _backup(
                target,
                backup,
                workload_bytes=source.stat().st_size,
                preserve_failed=True,
            )
            original_hash = backup_artifact.original_sha256
            if original_hash != manifest["target_sha256"]:
                raise ValueError("APFS backup does not match the pinned repair base")
            try:
                with (
                    closing(sqlite3.connect(target, timeout=120.0)) as target_db,
                    closing(_readonly(source)) as delta,
                ):
                    target_db.execute("PRAGMA foreign_keys=ON")
                    target_db.execute("PRAGMA busy_timeout=120000")
                    target_db.execute("BEGIN IMMEDIATE")
                    if _sha256(target) != original_hash:
                        raise ValueError("target changed before repair transaction")
                    changed_rows, changed_counts = apply_repair_delta(target_db, delta)
                    if target_db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                        raise ValueError("repair left foreign-key violations")
                    integrity = target_db.execute("PRAGMA quick_check").fetchone()
                    if integrity is None or integrity[0] != "ok":
                        raise ValueError("repair target quick_check failed")
                    target_db.commit()
                after_hash = _sha256(target)
                current_manifest_hash = _sha256(source.parent / "MERGE_PENDING.json")
                if _sha256(source) != stage_hash or current_manifest_hash != manifest_hash:
                    raise ValueError("repair source or manifest changed before changelog")
                record = {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "operation": REPAIR_OPERATION,
                    "task_id": manifest["task_id"],
                    "target": str(target),
                    "before_sha256": original_hash,
                    "after_sha256": after_hash,
                    "backup": str(backup),
                    "backup_kind": backup_artifact.kind,
                    "source": str(source),
                    "source_sha256": stage_hash,
                    "manifest": str(source.parent / "MERGE_PENDING.json"),
                    "manifest_sha256": manifest_hash,
                    "changed_rows": changed_rows,
                    "table_rows": dict(changed_counts),
                    "authorization": "interactive terminal confirmation",
                }
                _append_log(root / "data" / "databases" / "MERGE_CHANGELOG.jsonl", record)
            except BaseException:
                _restore(backup, target, original_hash)
                raise
        print(f"Repair delta applied; backup: {backup}; updated: {json.dumps(dict(counts))}")
        _post_merge_reclaim_hint(root)
        return 0


def _backup(
    target: Path,
    backup: Path,
    *,
    workload_bytes: int = 0,
    preserve_failed: bool = False,
    require_clone: bool = False,
    integrity_evidence: IntegrityEvidence | None = None,
    expected_target_sha256: str | None = None,
    expected_target_identity: FileIdentity | None = None,
    writer_lock_held: bool = False,
    tracker: WholeDbReadTracker | None = None,
) -> BackupArtifact:
    extra_kwargs: dict[str, Any] = {}
    if _accepts_read_tracker(create_backup):
        extra_kwargs = {
            "expected_target_sha256": expected_target_sha256,
            "expected_target_identity": expected_target_identity,
            "writer_lock_held": writer_lock_held,
            "tracker": tracker,
        }
    if require_clone:
        if preserve_failed:
            return create_backup(
                target,
                backup,
                workload_bytes=workload_bytes,
                preserve_failed=True,
                require_clone=True,
                integrity_evidence=integrity_evidence,
                **extra_kwargs,
            )
        return create_backup(
            target,
            backup,
            workload_bytes=workload_bytes,
            require_clone=True,
            integrity_evidence=integrity_evidence,
            **extra_kwargs,
        )
    if preserve_failed:
        return create_backup(
            target,
            backup,
            workload_bytes=workload_bytes,
            preserve_failed=True,
            integrity_evidence=integrity_evidence,
            **extra_kwargs,
        )
    return create_backup(
        target,
        backup,
        workload_bytes=workload_bytes,
        integrity_evidence=integrity_evidence,
        **extra_kwargs,
    )


class _ImportTargetSnapshot(NamedTuple):
    # Not a dataclass: tests load this file without registering it in sys.modules.
    sha256: str
    rows: dict[str, int]
    integrity: IntegrityEvidence
    file_identity: FileIdentity | None = None


def _default_changelog_path(target: Path, *, clone_target: Path | None = None) -> Path:
    if clone_target is not None:
        return target.parent / "clone-merge-changelog.jsonl"
    try:
        if target == _registered_backfill_database():
            return canonical_project_root() / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
    except Exception:
        pass
    return target.parent / "clone-merge-changelog.jsonl"


def _changelog_integrity_evidence(
    target: Path, target_sha256: str, changelog_path: Path | None
) -> IntegrityEvidence | None:
    """Reuse prior integrity_check only when the last changelog entry is a matching import."""
    if changelog_path is None or changelog_path.is_symlink() or not changelog_path.is_file():
        return None
    try:
        lines = [
            line
            for line in changelog_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if not lines:
            return None
        parsed: object = json.loads(lines[-1])
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    record = cast(dict[str, object], parsed)
    if record.get("target") != str(target):
        return None
    after_sha256 = record.get("after_sha256")
    if (
        not isinstance(after_sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", after_sha256) is None
        or after_sha256 != target_sha256
    ):
        return None
    operation = record.get("operation")
    if operation not in {
        "merge_and_activate_single_version_cohorts",
        "import_queue_batch_integrity_check",
    }:
        return None
    explicit_check = record.get("integrity_check", "ok")
    if explicit_check not in ("ok", True):
        return None
    if operation == "merge_and_activate_single_version_cohorts":
        # Legacy records omit integrity_check, but this operation writes its
        # record only after _verify_target_integrity succeeds.
        stage_sha256 = record.get("stage_sha256")
        if (
            not isinstance(stage_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", stage_sha256) is None
        ):
            return None
    elif explicit_check != "ok":
        return None
    return IntegrityEvidence(
        database_sha256=target_sha256,
        check="integrity_check",
        result="ok",
        evidence_sha256=_integrity_evidence_digest(target_sha256, "integrity_check", "ok"),
    )


def _announce_pre_confirmation_check() -> None:
    """Explain the long silent wait before the prompt; stderr keeps stdout unchanged."""
    print(
        "正在檢查正式庫（約 7–8 分鐘），完成後才會請你輸入 y；這段時間還沒有寫入。",  # noqa: RUF001
        file=sys.stderr,
        flush=True,
    )


def _prepare_import_target(
    target: Path,
    *,
    check_foreign_keys: bool = False,
    changelog_path: Path | None = None,
    writer_lock_held: bool = False,
    tracker: WholeDbReadTracker | None = None,
    allow_changelog_reuse: bool = True,
) -> _ImportTargetSnapshot:
    """Run stable integrity and foreign-key checks before the owner confirms a write."""
    if any(Path(f"{target}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("target has SQLite sidecars; refusing a hash-bound integrity snapshot")
    before_identity = file_identity(target)
    target_sha256 = _sha256(target)
    if tracker is not None:
        tracker.record_read("pre_confirmation", "prepare_target_initial", "sha256", "initial_hash")
    after_identity = file_identity(target)
    if before_identity != after_identity:
        raise ValueError("target changed while preparing the import snapshot")
    resolved_changelog = (
        changelog_path
        if changelog_path is not None
        else _default_changelog_path(target)
    )
    cached_integrity = (
        _changelog_integrity_evidence(target, target_sha256, resolved_changelog)
        if allow_changelog_reuse
        else None
    )
    if cached_integrity is not None:
        integrity = cached_integrity
        if tracker is not None:
            tracker.record_skipped(
                "pre_confirmation",
                "prepare_target_quick_check",
                "quick_check",
                "changelog_after_sha256+integrity_check",
            )
    elif _accepts_read_tracker(verify_database_integrity):
        integrity = verify_database_integrity(
            target,
            writer_lock_held=writer_lock_held,
            known_sha256=target_sha256,
            known_identity=after_identity,
            tracker=tracker,
            phase="pre_confirmation",
            hash_file=_sha256,
        )
    else:
        integrity = verify_database_integrity(target)
    with closing(_readonly(target)) as connection:
        connection.execute("BEGIN")
        if (
            check_foreign_keys
            and connection.execute("PRAGMA foreign_key_check").fetchone() is not None
        ):
            raise ValueError("target has foreign-key violations before confirmation")
        rows = {table: _table_count(connection, table) for table in _MERGE_TABLES}
    if not verify_file_unchanged(
        target,
        expected_sha256=integrity.database_sha256,
        expected_identity=after_identity,
        writer_lock_held=writer_lock_held,
        phase="pre_confirmation",
        step="prepare_target_after_counts",
        tracker=tracker,
        hash_file=_sha256,
    ):
        raise ValueError("target changed while preparing the import snapshot")
    return _ImportTargetSnapshot(integrity.database_sha256, rows, integrity, after_identity)




def _import_stage_from_snapshot(
    source: Path,
    target: Path,
    manifest: dict[str, Any],
    stage_hash: str,
    target_before_rows: dict[str, int],
    *,
    transaction: Callable[[], AbstractContextManager[sqlite3.Connection]],
    allow_identical_overlap: bool,
) -> dict[str, Any]:
    """``import_stage_database`` with write deltas in place of the two target recounts."""
    source = validate_database_path(source)
    target = validate_database_path(target)
    if source == target:
        raise ValueError("stage source and target database must differ")
    source_connection = _readonly(source)
    trigger_names: list[str] = []
    try:
        source_connection.execute("BEGIN")
        _verify_stage_schema(source_connection)
        if source_database_hash(source) != stage_hash:
            raise ValueError("stage changed before import")
        validate_stage_merge_manifest(source_connection, manifest, db_sha256=stage_hash)
        if source_database_hash(source) != stage_hash:
            raise ValueError("stage database changed during manifest validation")
        source_rows = {table: _table_count(source_connection, table) for table in _MERGE_TABLES}

        with transaction() as target_connection:
            try:
                # Guard all pre-existing rows. The importer only appends, so an unexpected
                # update or delete must abort the same transaction and trigger rollback.
                for index, table in enumerate(_MERGE_TABLES):
                    for action in ("DELETE", "UPDATE"):
                        name = f"_msa_merge_immutable_{index}_{action.lower()}"
                        target_connection.execute(
                            f'CREATE TEMP TRIGGER "{name}" BEFORE {action} ON main."{table}" '
                            "BEGIN SELECT RAISE(ABORT, 'merge cannot change existing rows'); END"
                        )
                        trigger_names.append(name)

                additions: dict[str, int] = {}
                skips: dict[str, int] = {}
                cell_identity_map: dict[str, str] = {}
                total_changes_before = target_connection.total_changes
                for table in _MERGE_TABLES:
                    changes_before = target_connection.total_changes
                    additions[table], skips[table] = _copy_stage_rows(
                        source_connection, target_connection, table, cell_identity_map
                    )
                    if target_connection.total_changes - changes_before != additions[table]:
                        raise ValueError(f"unreported target changes during import: {table}")
                    if additions[table] + skips[table] != source_rows[table]:
                        raise ValueError(f"source row coverage mismatch during import: {table}")
                expected_changes = sum(additions.values())
                if target_connection.total_changes - total_changes_before != expected_changes:
                    raise ValueError("unreported target row changes during import")
                if source_database_hash(source) != stage_hash:
                    raise ValueError("stage changed during import")
                if not allow_identical_overlap and any(skips.values()):
                    raise ValueError("identical overlap is not allowed for this import")
            finally:
                for name in reversed(trigger_names):
                    target_connection.execute(f'DROP TRIGGER IF EXISTS temp."{name}"')
        return {
            "schema_version": SCHEMA_VERSION,
            "validated_stage_manifest_version": manifest.get("manifest_version"),
            "source_rows": source_rows,
            "target_before_rows": dict(target_before_rows),
            "target_after_rows": {
                table: target_before_rows[table] + additions[table] for table in _MERGE_TABLES
            },
            "added_rows": additions,
            "skipped_rows": skips,
            "added_total": sum(additions.values()),
            "skipped_total": sum(skips.values()),
        }
    finally:
        source_connection.close()


def _restore(backup: Path, target: Path, original_hash: str) -> None:
    restore_backup(backup, target, original_hash)


def _verify_inserted_rows_foreign_keys(source: Path, target: Path) -> None:
    """Verify foreign-key integrity only for rows present in ``source``."""
    def _quote(identifier: str) -> str:
        return '"' + identifier.replace('"', '""') + '"'

    with closing(_readonly(target)) as connection:
        connection.execute("ATTACH DATABASE ? AS stage", (source.as_uri() + "?mode=ro",))
        try:
            for table in _MERGE_TABLES:
                fk_rows = connection.execute(
                    f"PRAGMA main.foreign_key_list({_quote(table)})"
                ).fetchall()
                if not fk_rows:
                    continue
                grouped: dict[int, tuple[str, list[tuple[int, str, str | None]]]] = {}
                for row in fk_rows:
                    fk_id = int(row[0])
                    seq = int(row[1])
                    parent = str(row[2])
                    from_col = str(row[3])
                    to_col = str(row[4]) if row[4] is not None else None
                    entry = grouped.setdefault(fk_id, (parent, []))
                    entry[1].append((seq, from_col, to_col))
                stage_pk_rows = sorted(
                    (
                        (int(row[5]), str(row[1]))
                        for row in connection.execute(
                            f"PRAGMA stage.table_info({_quote(table)})"
                        ).fetchall()
                        if int(row[5]) > 0
                    ),
                    key=lambda item: item[0],
                )
                pk_columns = [name for _, name in stage_pk_rows]
                for parent, cols in grouped.values():
                    cols.sort(key=lambda item: item[0])
                    parent_pk_cols = [
                        str(row[1])
                        for row in sorted(
                            (
                                r
                                for r in connection.execute(
                                    f"PRAGMA main.table_info({_quote(parent)})"
                                ).fetchall()
                                if int(r[5]) > 0
                            ),
                            key=lambda item: int(item[5]),
                        )
                    ]
                    pairs: list[tuple[str, str]] = []
                    for seq, from_col, to_col in cols:
                        resolved_to = (
                            to_col if to_col is not None else parent_pk_cols[seq]
                        )
                        pairs.append((from_col, resolved_to))
                    not_null = " AND ".join(
                        f"s.{_quote(fc)} IS NOT NULL" for fc, _ in pairs
                    )
                    parent_match = " AND ".join(
                        f"p.{_quote(tc)} = s.{_quote(fc)}" for fc, tc in pairs
                    )
                    stage_violation = connection.execute(
                        f"SELECT 1 FROM stage.{_quote(table)} s "
                        f"WHERE ({not_null}) AND NOT EXISTS ("
                        f"SELECT 1 FROM main.{_quote(parent)} p WHERE {parent_match}"
                        ") LIMIT 1"
                    ).fetchone()
                    if stage_violation is not None:
                        raise ValueError(
                            f"inserted rows in {table} have foreign-key violations"
                        )
                    if pk_columns:
                        pk_match = " AND ".join(
                            f"m.{_quote(col)} = s.{_quote(col)}" for col in pk_columns
                        )
                        m_not_null = " AND ".join(
                            f"m.{_quote(fc)} IS NOT NULL" for fc, _ in pairs
                        )
                        m_parent_match = " AND ".join(
                            f"p.{_quote(tc)} = m.{_quote(fc)}" for fc, tc in pairs
                        )
                        main_violation = connection.execute(
                            f"SELECT 1 FROM stage.{_quote(table)} s "
                            f"JOIN main.{_quote(table)} m ON {pk_match} "
                            f"WHERE ({m_not_null}) AND NOT EXISTS ("
                            f"SELECT 1 FROM main.{_quote(parent)} p WHERE {m_parent_match}"
                            ") LIMIT 1"
                        ).fetchone()
                        if main_violation is not None:
                            raise ValueError(
                                f"inserted rows in {table} have foreign-key violations"
                            )
        finally:
            connection.execute("DETACH DATABASE stage")


def _verify_target_integrity(target: Path) -> None:
    """Keep both post-write checks used by activation merges."""
    with closing(_readonly(target)) as connection:
        # Index lookups revisit pages; the 2 MB default rereads the database many times over.
        configure_cache(connection)
        reporter = ProgressReporter("integrity_check", 1)
        reporter.attach(connection)
        try:
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ValueError("merged target has foreign-key violations")
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("merged target integrity_check failed")
            reporter.finish(1)
        finally:
            reporter.close()


def _post_merge_reclaim_hint(root: Path) -> None:
    """Show read-only reclaim estimates and Owner commands after a successful write."""

    if root.resolve() != Path(__file__).resolve().parents[1]:
        print(_LEGACY_RECLAIM_NOTICE)
        return

    def required_nonnegative_int(value: object, field: str) -> int:
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"preview is missing valid {field}")
        return value

    tools_dir = Path(__file__).resolve().parent
    retention_command = [
        sys.executable,
        "-B",
        str(tools_dir / "msa_backup_retention.py"),
        "--json",
    ]
    holders_command = [
        sys.executable,
        "-B",
        str(tools_dir / "msa_scratch_clone_guard.py"),
        "holders",
    ]
    try:
        retention = subprocess.run(
            retention_command,
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if retention.returncode != 0:
            raise ValueError(f"backup preview exited {retention.returncode}")
        retention_value: object = json.loads(retention.stdout)
        if not isinstance(retention_value, dict):
            raise ValueError("backup preview JSON is not an object")
        retention_report = cast(dict[str, object], retention_value)
        counts_value = retention_report.get("counts")
        if not isinstance(counts_value, dict):
            raise ValueError("backup preview is missing counts")
        counts = cast(dict[str, object], counts_value)
        backup_count = required_nonnegative_int(counts.get("DELETE"), "DELETE count")
        backup_bytes = required_nonnegative_int(
            retention_report.get("estimated_delete_private_bytes_known"), "known bytes"
        )
        unknown_count = required_nonnegative_int(
            retention_report.get("delete_private_bytes_unknown_count"), "unknown count"
        )

        holders = subprocess.run(
            holders_command,
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if holders.returncode != 0:
            raise ValueError(f"clone holders preview exited {holders.returncode}")
        holders_prefix, json_marker, holders_body = holders.stdout.partition("JSON\n")
        if holders_prefix or not json_marker:
            raise ValueError("clone holders output is missing its JSON section")
        holders_json, table_marker, _ = holders_body.partition("\nTABLE\n")
        if not table_marker:
            raise ValueError("clone holders output is missing its table section")
        holders_value: object = json.loads(holders_json)
        if not isinstance(holders_value, dict):
            raise ValueError("clone holders JSON is not an object")
        holders_report = cast(dict[str, object], holders_value)
        clone_count = holders_report.get("delete_candidate_count")
        delete_list_value = holders_report.get("delete_list")
        delete_list_path = holders_report.get("delete_list_path")
        if not isinstance(delete_list_value, list):
            raise ValueError("clone holders output is missing its delete list")
        delete_list = cast(list[object], delete_list_value)
        if clone_count is None:
            # Older holders output exposes candidates as the generated delete list.
            clone_count = len(delete_list)
        else:
            clone_count = required_nonnegative_int(clone_count, "clone candidate count")
            if clone_count != len(delete_list):
                raise ValueError("clone candidate count does not match the delete list")
        if not isinstance(delete_list_path, str) or not delete_list_path:
            raise ValueError("clone holders output is missing its delete-list path")
    except Exception as exc:
        warning = " ".join(str(exc).split()) or type(exc).__name__
        print(f"清理提示警告：{warning}")  # noqa: RUF001
        return

    if backup_count == 0 and clone_count == 0:
        print("目前沒有可回收的舊備份或已釋放複本")
    else:
        backup_gib = backup_bytes / (1024**3)
        print(
            f"舊備份可刪 {backup_count} 份；精確估計私有空間 {backup_bytes} bytes "  # noqa: RUF001
            f"({backup_gib:.2f} GiB)，未知 {unknown_count} 份"  # noqa: RUF001
        )
        print(f"已釋放複本候選 {clone_count} 個")
        owner_python = root / ".venv" / "bin" / "python"
        retention_script = root / "tools" / "msa_backup_retention.py"
        delete_script = root / "tools" / "msa_delete.py"
        print(
            f"Owner 清理舊備份：{owner_python} -B {retention_script} --execute"  # noqa: RUF001
        )
        print(
            f"Owner 清理已釋放複本：{owner_python} -B {delete_script} "  # noqa: RUF001
            f"--execute --from-list {delete_list_path}"
        )
    print(
        "兩者可能共用區塊；一起清理的實際回收量可能大於分別預估之和，請以 df 為準。"  # noqa: RUF001
    )


def _readback(
    source: Path,
    target: Path,
    manifest: dict[str, Any],
    result: dict[str, Any],
    clone_only: bool = False,
    allow_identical_overlap: bool = False,
) -> None:
    for table in _MERGE_TABLES:
        added = result["added_rows"][table]
        skipped = result["skipped_rows"][table]
        # Strict merges require every stage row to be new; identical-overlap merges may skip
        # rows that the importer already verified as identical in the target.
        source_rows = result["source_rows"][table]
        if (skipped and not allow_identical_overlap) or added + skipped != source_rows:
            raise ValueError(f"row increment mismatch: {table}")
        if result["target_after_rows"][table] - result["target_before_rows"][table] != added:
            raise ValueError(f"row count mismatch: {table}")
    with closing(_readonly(target)) as connection:
        connection.execute("ATTACH DATABASE ? AS stage", (source.as_uri() + "?mode=ro",))
        for table in _MERGE_TABLES:
            columns = [
                str(row[1]) for row in connection.execute(f'PRAGMA stage.table_info("{table}")')
            ]
            if not columns:
                raise ValueError(f"stage table has no columns: {table}")
            matches = " AND ".join(f't."{column}" IS s."{column}"' for column in columns)
            if connection.execute(
                f'SELECT 1 FROM stage."{table}" s WHERE NOT EXISTS '
                f'(SELECT 1 FROM main."{table}" t WHERE {matches}) LIMIT 1'
            ).fetchone():
                raise ValueError(f"readback rows differ: {table}")
    before = SQLiteBackfillStore(source, read_only=True)
    after = SQLiteBackfillStore(target, read_only=True)
    router = create_replay_backfill_router(after)
    progress = next(
        route.endpoint
        for route in router.routes
        if isinstance(route, APIRoute) and route.name == "progress"
    )
    # Keep the full production list check. A scratch clone must never load
    # unrelated manifests, which may contain draws beyond the selection cutoff.
    runs = after.list_runs(run_ids=tuple(manifest["run_ids"])) if clone_only else after.list_runs()
    api_runs = {run["run_id"] for run in runs}
    for run_id in manifest["run_ids"]:
        if run_id not in api_runs or before.summary(run_id) != progress(run_id):
            raise ValueError(f"API readback differs for run {run_id}")


def _append_log(path: Path, record: dict[str, Any]) -> None:
    for field in ("before_sha256", "after_sha256"):
        value = record.get(field)
        if (
            not isinstance(value, str)
            or len(value) != 64
            or any(character not in "0123456789abcdef" for character in value)
        ):
            raise ValueError(f"MERGE_CHANGELOG record requires a lowercase SHA-256 {field}")
    if path.is_symlink():
        raise ValueError("merge log is a symlink")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    original_size = os.fstat(descriptor).st_size
    try:
        data = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode()
        while data:
            written = os.write(descriptor, data)
            if written <= 0:
                raise OSError("merge log write made no progress")
            data = data[written:]
        os.fsync(descriptor)
    except BaseException:
        os.ftruncate(descriptor, original_size)
        os.fsync(descriptor)
        raise
    finally:
        os.close(descriptor)


LineageLayer = Literal["cell", "execution"]
_CELL_LINEAGE_TABLES = set(TABLES_WITH_LINEAGE - BASE_TABLES)
_EXECUTION_LINEAGE_TABLES = set(TABLES_WITH_EXECUTION_LINEAGE - TABLES_WITH_LINEAGE)
_ALL_LINEAGE_TABLES = _CELL_LINEAGE_TABLES | _EXECUTION_LINEAGE_TABLES
_ALL_LINEAGE_OBJECT_NAMES = _LINEAGE_OBJECT_NAMES | _EXECUTION_LINEAGE_OBJECT_NAMES
_LINEAGE_PREFIXES = (
    "replay_backfill_lineage",
    "replay_backfill_cell_lineage",
    "replay_backfill_execution_lineage",
)


class _LineagePreflight:
    def __init__(
        self,
        *,
        target: Path,
        status: Literal["none", "cell", "complete"],
        target_size: int,
        free_space: int,
        required_space: int,
        basic_rows: dict[str, int],
        master_objects: tuple[tuple[str, str, str, str], ...],
        objects_to_install: tuple[str, ...],
        layers_to_install: tuple[LineageLayer, ...],
    ) -> None:
        self.target = target
        self.status = status
        self.target_size = target_size
        self.free_space = free_space
        self.required_space = required_space
        self.basic_rows = basic_rows
        self.master_objects = master_objects
        self.objects_to_install = objects_to_install
        self.layers_to_install = layers_to_install


def _master_snapshot(connection: sqlite3.Connection) -> tuple[tuple[str, str, str, str], ...]:
    rows = connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE type IN ('table','index','trigger','view') ORDER BY type,name"
    )
    return tuple(
        (
            cast(str, object_type),
            cast(str, name),
            cast(str, table_name),
            hashlib.sha256((sql or "").encode("utf-8")).hexdigest(),
        )
        for object_type, name, table_name, sql in rows
    )


def _basic_table_rows(connection: sqlite3.Connection) -> dict[str, int]:
    return {
        table: cast(int, connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        for table in sorted(BASE_TABLES)
    }


def _has_lineage_identity(name: str, table_name: str) -> bool:
    return (
        name in _ALL_LINEAGE_OBJECT_NAMES
        or table_name in _ALL_LINEAGE_TABLES
        or name.startswith(_LINEAGE_PREFIXES)
    )


def _lineage_state(connection: sqlite3.Connection) -> Literal["none", "cell", "complete"]:
    table_names = {
        cast(str, row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    objects = tuple(
        (cast(str, row[0]), cast(str, row[1]), cast(str, row[2]))
        for row in connection.execute(
            "SELECT type,name,tbl_name FROM sqlite_master "
            "WHERE type IN ('table','index','trigger','view')"
        )
    )
    lineage_names = {
        name
        for _, name, table_name in objects
        if not name.startswith("sqlite_") and _has_lineage_identity(name, table_name)
    }

    if table_names == set(BASE_TABLES):
        SQLiteBackfillStore.verify_schema(connection)
        if lineage_names:
            raise ValueError(
                "partial lineage schema objects exist without complete lineage tables: "
                + ", ".join(sorted(lineage_names))
            )
        return "none"

    if table_names == set(TABLES_WITH_LINEAGE):
        verify_cell_lineage_schema(connection)
        if lineage_names != _LINEAGE_OBJECT_NAMES:
            raise ValueError(
                "cell lineage schema objects are incomplete or unexpected: "
                + ", ".join(sorted(lineage_names ^ _LINEAGE_OBJECT_NAMES))
            )
        return "cell"

    if table_names == set(TABLES_WITH_EXECUTION_LINEAGE):
        verify_execution_lineage_schema(connection)
        expected_names = _LINEAGE_OBJECT_NAMES | _EXECUTION_LINEAGE_OBJECT_NAMES
        if lineage_names != expected_names:
            raise ValueError(
                "execution lineage schema objects are incomplete or unexpected: "
                + ", ".join(sorted(lineage_names ^ expected_names))
            )
        return "complete"

    raise ValueError(
        "target has an unsupported or incomplete replay lineage schema "
        f"(tables: {', '.join(sorted(table_names))}; lineage objects: "
        f"{', '.join(sorted(lineage_names)) or 'none'})"
    )


def _lineage_object_types(layers: tuple[LineageLayer, ...]) -> dict[str, str]:
    types: dict[str, str] = {}
    for layer in layers:
        statements = LINEAGE_SCHEMA_DDL if layer == "cell" else EXECUTION_LINEAGE_SCHEMA_DDL
        for statement in statements:
            words = statement.strip().split()
            if len(words) < 3 or words[0].upper() != "CREATE":
                raise ValueError(f"unsupported lineage schema statement: {statement}")
            if words[1].upper() == "UNIQUE":
                object_type, name = "index", words[3]
            else:
                object_type, name = words[1].lower(), words[2]
            types[name] = object_type
    return types


def _preflight_lineage_target(
    target: Path, *, include_basic_rows: bool = False
) -> _LineagePreflight:
    require_project_database_write_ready(target)
    if not target.is_file():
        raise FileNotFoundError(f"target database is missing: {target}")
    if not os.access(target, os.W_OK):
        raise PermissionError(f"target database is not writable: {target}")
    if not os.access(target.parent, os.W_OK):
        raise PermissionError(f"target database directory is not writable: {target.parent}")
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("target has SQLite sidecars; refusing an unsafe snapshot")

    with closing(_readonly(target)) as connection:
        if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
            raise ValueError("target must use DELETE journal mode for byte-exact restore")
        status = _lineage_state(connection)
        basic_rows = _basic_table_rows(connection) if include_basic_rows else {}
        master_objects = _master_snapshot(connection)

    layers: tuple[LineageLayer, ...]
    if status == "none":
        layers = ("cell", "execution")
    elif status == "cell":
        layers = ("execution",)
    else:
        layers = ()
    objects = tuple(sorted(_lineage_object_types(layers)))
    target_size = target.stat().st_size
    return _LineagePreflight(
        target=target,
        status=status,
        target_size=target_size,
        free_space=shutil.disk_usage(target.parent).free,
        required_space=clone_space_requirement(0) if layers else 0,
        basic_rows=basic_rows,
        master_objects=master_objects,
        objects_to_install=objects,
        layers_to_install=layers,
    )


def _print_lineage_preflight(preflight: _LineagePreflight) -> None:
    print(f"Target: {preflight.target}")
    print(f"Target size: {preflight.target_size} bytes")
    print(f"Free space: {preflight.free_space} bytes")
    print(f"Lineage status: {preflight.status}")
    print(f"PASS schema: lineage status {preflight.status}")
    if preflight.layers_to_install:
        print("不會改動任何資料列; 只會新增必要的 lineage schema marker rows")
        print(f"Install layers: {', '.join(preflight.layers_to_install)}")
        print(f"Install objects: {', '.join(preflight.objects_to_install)}")
        indexes = sorted(_expected_implicit_lineage_indexes(preflight.layers_to_install))
        print(f"SQLite-generated primary-key indexes: {', '.join(indexes)}")
        formula = f"0 * 2 + 2 GiB = {preflight.required_space} bytes"
        space_passed = preflight.free_space >= preflight.required_space
        print(
            f"{'PASS' if space_passed else 'FAIL'} space: available "
            f"{preflight.free_space} bytes {'≥' if space_passed else '<'} required {formula}"
        )
        fallback_required = full_copy_space_requirement(preflight.target_size)
        fallback_capacity = (
            "available" if preflight.free_space >= fallback_required else "insufficient"
        )
        print(
            "Full-copy fallback if clonefile is unavailable: "
            f"{preflight.target_size} bytes * 2 = {fallback_required} bytes; "
            f"capacity {fallback_capacity}"
        )
    else:
        print("不會改動任何資料列")
        print("PASS space: no backup required because lineage schema is already complete")


def _expected_implicit_lineage_indexes(layers: tuple[LineageLayer, ...]) -> set[str]:
    tables: set[str] = set()
    if "cell" in layers:
        tables.add("replay_backfill_cell_lineage")
    if "execution" in layers:
        tables.add("replay_backfill_execution_lineage")
    return {f"sqlite_autoindex_{table}_1" for table in tables}


def _readback_lineage_install(
    target: Path,
    before: _LineagePreflight,
    installed_layers: tuple[LineageLayer, ...],
) -> tuple[dict[str, int], tuple[tuple[str, str, str, str], ...]]:
    with closing(_readonly(target)) as connection:
        verify_execution_lineage_schema(connection)
        after_rows = _basic_table_rows(connection)
        after_objects = _master_snapshot(connection)

    if before.basic_rows != after_rows:
        raise ValueError("basic table row counts changed during lineage installation")

    before_non_lineage = {
        (name, sql_sha256)
        for _, name, table_name, sql_sha256 in before.master_objects
        if not _has_lineage_identity(name, table_name)
    }
    after_non_lineage = {
        (name, sql_sha256)
        for _, name, table_name, sql_sha256 in after_objects
        if not _has_lineage_identity(name, table_name)
    }
    if before_non_lineage != after_non_lineage:
        raise ValueError("non-lineage sqlite_master objects changed during installation")

    added = set(after_objects) - set(before.master_objects)
    added_names = {name for _, name, _, _ in added}
    expected_named = set(_lineage_object_types(installed_layers))
    expected_names = expected_named | _expected_implicit_lineage_indexes(installed_layers)
    if added_names != expected_names:
        raise ValueError(
            "new sqlite_master objects differ from the requested lineage layers: "
            f"expected {sorted(expected_names)}, observed {sorted(added_names)}"
        )
    expected_types = _lineage_object_types(installed_layers)
    for object_type, name, table_name, _ in added:
        if name in expected_types and object_type != expected_types[name]:
            raise ValueError(f"unexpected sqlite_master type for lineage object {name}")
        if name.startswith("sqlite_autoindex_") and (
            object_type != "index" or table_name not in _ALL_LINEAGE_TABLES
        ):
            raise ValueError(f"unexpected SQLite-generated lineage object {name}")
    return after_rows, after_objects


def _validated_clone_target(clone_target: Path, root: Path) -> Path:
    target = validate_database_path(clone_target)
    if not is_project_scratch_database_boundary(target, root):
        raise ValueError("--clone-target must be inside the ignored project scratch directory")
    if not target.is_file():
        raise FileNotFoundError(f"clone target is missing: {target}")
    if target == _registered_backfill_database():
        raise ValueError("--clone-target must not name the registered formal database")
    return target


def _recovery_target(clone_target: Path | None, root: Path) -> Path:
    """Resolve a recovery target even when the interrupted hardlink still exists."""
    try:
        return (
            _registered_backfill_database()
            if clone_target is None
            else _validated_clone_target(clone_target, root)
        )
    except ValueError:
        pass
    if clone_target is None:
        raw = project_database_environment({}).get("LOTTOLAB_REPLAY_BACKFILL_DB")
        if not raw:
            raise ValueError("database registry has no replay backfill read location")
        target = Path(raw)
    else:
        target = clone_target
    if not target.is_absolute() or ".." in target.parts:
        raise ValueError("recovery target must be an absolute path without traversal")
    if any(item.is_symlink() for item in (target, *target.parents)):
        raise ValueError("recovery target path contains a symlink")
    if clone_target is not None and not is_project_scratch_database_boundary(target, root):
        raise ValueError("--clone-target must be inside the ignored project scratch directory")
    info = target.stat()
    marker = _promotion_recovery_marker(target)
    if not S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("recovery target is not an owner-owned regular file")
    if info.st_nlink != 1 and not (
        info.st_nlink == 2 and marker.is_file() and not marker.is_symlink()
    ):
        raise ValueError("recovery target has unexpected hardlinks")
    return target


class _PromotionRecovery(NamedTuple):
    marker_sha256: str
    before_sha256: str
    after_sha256: str
    preview: Path
    backup: Path
    action: Literal["rollback", "finish_backup", "none"]


def _inspect_promotion_recovery(target: Path, log: Path) -> _PromotionRecovery:
    marker = _promotion_recovery_marker(target)
    if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 16384:
        raise ValueError("promotion recovery marker is missing or unsafe")
    marker_hash = _sha256(marker)
    raw: object = json.loads(marker.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("promotion recovery marker is invalid")
    data = cast(dict[str, object], raw)
    before = data.get("before_sha256")
    after = data.get("after_sha256")
    preview_raw = data.get("preview")
    backup_raw = data.get("backup")
    if (
        data.get("target") != str(target)
        or not isinstance(before, str)
        or not isinstance(after, str)
        or not re.fullmatch(r"[0-9a-f]{64}", before)
        or not re.fullmatch(r"[0-9a-f]{64}", after)
        or before == after
        or not isinstance(preview_raw, str)
        or not isinstance(backup_raw, str)
    ):
        raise ValueError("promotion recovery marker fields are invalid or ambiguous")
    preview, backup = Path(preview_raw), Path(backup_raw)
    if (
        preview.parent != target.parent
        or not preview.name.startswith(f".{target.name}.atomic-preview-")
        or backup.parent not in {target.parent, target.parent / "backups"}
        or not backup.name.startswith(f"{target.name}.")
        or not backup.name.endswith(".sqlite3")
        or any(item.is_symlink() for item in (preview, backup, backup.parent))
    ):
        raise ValueError("promotion recovery paths are unsafe")
    logged = False
    if log.is_symlink():
        raise ValueError("changelog is a symlink")
    if log.exists():
        lines = log.read_text(encoding="utf-8").splitlines()
        if lines:
            last: object = json.loads(lines[-1])
            if not isinstance(last, dict):
                raise ValueError("last changelog entry is invalid")
            entry = cast(dict[str, object], last)
            logged = (
                entry.get("target") == str(target)
                and entry.get("before_sha256") == before
                and entry.get("after_sha256") == after
            )
    current = _sha256(target)
    if current == before:
        if logged:
            raise ValueError("old target conflicts with the recorded new database")
        action: Literal["rollback", "finish_backup", "none"] = "none"
    elif current == after and preview.is_file() and _sha256(preview) == before:
        info = preview.stat()
        if not S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("recovery preview is not an owner-owned single-link file")
        if backup.exists():
            raise ValueError("backup already exists while old database is still in preview")
        action = "finish_backup" if logged else "rollback"
    elif current == after and logged and backup.is_file() and _sha256(backup) == before:
        info = backup.stat()
        if not S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
            raise ValueError("recovery backup is not an owner-owned single-link file")
        action = "none"
    else:
        raise ValueError("target, backup, preview and changelog cannot be reconciled")
    if _sha256(marker) != marker_hash:
        raise ValueError("promotion recovery marker changed during inspection")
    return _PromotionRecovery(marker_hash, before, after, preview, backup, action)


def _recover_promotion(target: Path, lease: Path, log: Path, *, execute: bool) -> int:
    plan = _inspect_promotion_recovery(target, log)
    print(f"Promotion recovery action: {plan.action}")
    if not execute or plan.action == "none":
        print("Preview only; no database or marker was changed.")
        if plan.action == "none":
            print(f"Next: preview tools/msa_delete.py {_promotion_recovery_marker(target)}")
        return 0
    if not sys.stdin.isatty():
        raise ValueError("interactive terminal confirmation is required")
    require_project_database_write_ready(target)
    if confirm_owner_write(
        "Recover preview promotion? [y/N] ", notification_message=notification_text(0, 0)
    ) != "y":
        print("Cancelled")
        return 1
    with _interrupt_to_exception(), _acquire_writer_lock(target):
        if lease.exists() or lease.is_symlink():
            _, _, lease_data = _lease_snapshot(lease)
            if _lease_creator_state(lease_data) == "not recorded (old lease format)":
                raise ValueError("cannot prove the lease creator is gone")
        require_project_database_write_ready(target)
        for suffix in ("-journal", "-wal", "-shm"):
            if os.path.lexists(f"{target}{suffix}"):
                raise ValueError("target has SQLite sidecars; refusing recovery")
        if _inspect_promotion_recovery(target, log) != plan:
            raise ValueError("promotion recovery evidence changed after confirmation")
        with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, timeout=5)) as guard:
            if guard.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise ValueError("promotion recovery requires DELETE journal mode")
            guard.execute("BEGIN IMMEDIATE")
            if plan.action == "rollback":
                _exchange_files(plan.preview, target)
                sync_directory(target.parent)
                if _sha256(target) != plan.before_sha256:
                    raise RuntimeError("recovered target hash does not match the old database")
            else:
                _rename_exclusive(plan.preview, plan.backup)
                sync_directory(plan.preview.parent)
                sync_directory(plan.backup.parent)
                if _sha256(plan.backup) != plan.before_sha256:
                    raise RuntimeError("recovered backup hash does not match the old database")
    print("Recovery action completed; inspect and retire the marker with tools/msa_delete.py.")
    return 0


def _install_lineage_schema(*, check_only: bool, clone_target: Path | None = None) -> int:
    root = canonical_project_root()
    registry_sha256: str | None = None
    try:
        if clone_target is None:
            registry = verify_registry(root)
            if registry.status != "OK":
                raise ValueError(f"registry verification is {registry.status}")
            registry_sha256 = registry.registry_sha256
            target = _registered_backfill_database()
        else:
            target = _validated_clone_target(clone_target, root)
    except Exception as exc:
        if check_only:
            print(f"FAIL registry: {exc}")
            print("FAIL schema: blocked by registry verification")
            print("FAIL space: blocked by registry verification")
            return 1
        raise
    if not check_only:
        recovery_dir = (
            root / "data" / "databases" / "locks" if clone_target is None else target.parent
        )
        _check_recovery_needed(target, recovery_dir / f"{target.name}.lease.json")
    if clone_target is None:
        print(f"PASS registry: registry OK; target {target}")
    else:
        print(f"PASS target: scratch clone; {target}")
    try:
        preflight = _preflight_lineage_target(target)
    except Exception as exc:
        if check_only:
            print(f"FAIL schema: {exc}", file=sys.stderr)
            print("FAIL space: blocked by schema verification")
            return 1
        raise
    _print_lineage_preflight(preflight)

    if preflight.status == "complete":
        print("已安裝")
        return 0
    fallback_required = full_copy_space_requirement(preflight.target_size)
    if preflight.free_space < preflight.required_space and preflight.free_space < fallback_required:
        print("insufficient space for clone-backed lineage installation", file=sys.stderr)
        return 1
    if check_only:
        print("Preflight: ready")
        return 0

    backup_directory = (
        root / "data" / "databases" / "backups" if clone_target is None else target.parent
    )
    backup = backup_directory / (
        f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3"
    )
    print(f"Backup path: {backup}")
    print(
        "Space requirement: available >= (0 bytes * 2) + 2 GiB = "
        f"{clone_space_requirement(0)} bytes"
    )
    if not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1
    if confirm_owner_write(
        "Install lineage schema? [y/N] ",
        notification_message=notification_text(0, 0),
    ) != "y":
        print("Cancelled")
        return 1

    lease_directory = (
        root / "data" / "databases" / "locks" if clone_target is None else target.parent
    )
    lease = lease_directory / f"{target.name}.lease.json"
    with (
        _interrupt_to_exception(),
        _lease(lease, "install-lineage-schema"),
        _acquire_writer_lock(target),
    ):
        _check_recovery_needed(target)
        if clone_target is None:
            verified = verify_registry(root)
            if verified.status != "OK" or verified.registry_sha256 != registry_sha256:
                raise ValueError("registry changed after confirmation")
        require_project_database_write_ready(target)
        locked_preflight = _preflight_lineage_target(target, include_basic_rows=True)
        if (
            locked_preflight.status != preflight.status
            or locked_preflight.master_objects != preflight.master_objects
        ):
            raise ValueError("target lineage schema changed after confirmation")
        locked_clone_required = clone_space_requirement(0)
        locked_fallback_required = full_copy_space_requirement(locked_preflight.target_size)
        if (
            locked_preflight.free_space < locked_clone_required
            and locked_preflight.free_space < locked_fallback_required
        ):
            raise ValueError("insufficient space for clone and full-copy fallback")

        backup_artifact = _backup(
            target, backup, workload_bytes=0, preserve_failed=clone_target is not None
        )
        original_hash = backup_artifact.original_sha256
        store = SQLiteBackfillStore(target)
        try:
            with store._open_connection(target, write=True) as connection:
                if "cell" in locked_preflight.layers_to_install:
                    install_cell_lineage_schema(connection)
                if "execution" in locked_preflight.layers_to_install:
                    install_execution_lineage_schema(connection)

            with closing(_readonly(target)) as connection:
                verify_execution_lineage_schema(connection)
            after_rows, after_objects = _readback_lineage_install(
                target,
                locked_preflight,
                locked_preflight.layers_to_install,
            )
            after_hash = _sha256(target)
            record = {
                "time_utc": datetime.now(UTC).isoformat(),
                "task_id": "install-lineage-schema",
                "operation": "install_lineage_schema",
                "target": str(target),
                "before_sha256": original_hash,
                "after_sha256": after_hash,
                "backup": str(backup),
                "backup_kind": backup_artifact.kind,
                "installed_layers": list(locked_preflight.layers_to_install),
                "basic_table_rows_before": locked_preflight.basic_rows,
                "basic_table_rows_after": after_rows,
                "basic_table_rows_unchanged": True,
                "non_lineage_objects_unchanged": True,
                "sqlite_master_objects_after": len(after_objects),
                "authorization": "interactive terminal confirmation",
            }
            log_path = (
                root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
                if clone_target is None
                else target.parent / "clone-merge-changelog.jsonl"
            )
            _append_log(log_path, record)
        except BaseException:
            _restore(backup, target, original_hash)
            raise

        print(
            "Lineage schema installed; "
            f"layers: {', '.join(locked_preflight.layers_to_install)}; "
            f"backup: {backup}"
        )
    _post_merge_reclaim_hint(root)
    return 0


def _activation_plan_identity(plan: ActivationPlan) -> tuple[object, ...]:
    return (
        tuple(
            (
                item.cohort_key,
                item.execution_version,
                item.run_id,
                item.source_sha256,
            )
            for item in plan.candidates
        ),
        tuple((item.cohort_key, item.execution_versions) for item in plan.multi_version_cohorts),
        tuple((item.cohort_key, item.reason) for item in plan.skipped),
    )


def _print_activation_plan(plan: ActivationPlan) -> None:
    print(f"Single-version ACTIVATE candidates: {len(plan.candidates)}")
    print(f"Multi-version cohorts (not activated): {len(plan.multi_version_cohorts)}")
    for item in plan.multi_version_cohorts:
        lottery_type, strategy_id, strategy_version = item.cohort_key
        versions = ",".join(item.execution_versions)
        print(f"MULTI_VERSION {lottery_type}|{strategy_id}|{strategy_version}|{versions}")
    print(f"Skipped single-version cohorts: {len(plan.skipped)}")
    for item in plan.skipped:
        lottery_type, strategy_id, strategy_version = item.cohort_key
        print(f"SKIPPED {lottery_type}|{strategy_id}|{strategy_version}|{item.reason}")
    for item in plan.candidates:
        lottery_type, strategy_id, strategy_version = item.cohort_key
        print(
            "ACTIVATE "
            f"{lottery_type}|{strategy_id}|{strategy_version}|{item.execution_version}|"
            f"run={item.run_id}|source={item.source_path}|sha256={item.source_sha256}"
        )


class _StrategySelection(NamedTuple):
    """The Owner's --only-strategy or --exclude-strategy names; empty selects all."""

    only: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


class _SourceParityGuardResult(NamedTuple):
    skipped: tuple[StrategySourceParity, ...] = ()
    allowed: tuple[StrategySourceParity, ...] = ()

    @property
    def skipped_keys(self) -> list[str]:
        return ["|".join(entry.key) for entry in self.skipped]

    @property
    def allowed_keys(self) -> list[str]:
        return ["|".join(entry.key) for entry in self.allowed]


def _source_parity_registry_snapshot() -> tuple[StrategySourceParityRegistry, str]:
    registry = load_strategy_source_parity()
    return registry, registry.source_sha256


def _verify_source_parity_snapshot(
    registry: StrategySourceParityRegistry, expected_sha256: str
) -> None:
    if _sha256(registry.source_path) != expected_sha256:
        raise ValueError("strategy source parity registry changed after preview")


def _source_parity_name_matches(name: str, key: tuple[str, str, str]) -> bool:
    return name in (key[1], "|".join(key))


def _guard_source_parity_candidates(
    candidates: Iterable[Any],
    registry: StrategySourceParityRegistry,
    *,
    allow_names: tuple[str, ...],
    batch: bool,
    should_guard: Callable[[Any], bool] | None = None,
) -> tuple[tuple[Any, ...], _SourceParityGuardResult]:
    """Apply the source-parity rule before any activation confirmation or write."""
    kept: list[Any] = []
    skipped: list[StrategySourceParity] = []
    allowed: list[StrategySourceParity] = []
    matched_allow_names: set[str] = set()
    rejected: list[str] = []
    for candidate in candidates:
        key = cast(tuple[str, str, str], candidate.cohort_key)
        if should_guard is not None and not should_guard(candidate):
            kept.append(candidate)
            continue
        parity = registry.resolve(*key)
        if parity is None or not parity.blocks_activation:
            kept.append(candidate)
            continue
        matching_names = [name for name in allow_names if _source_parity_name_matches(name, key)]
        if matching_names:
            matched_allow_names.update(matching_names)
            allowed.append(parity)
            kept.append(candidate)
            continue
        if batch:
            skipped.append(parity)
            continue
        repair = parity.repaired_strategy_id or "none"
        rejected.append(
            f"{'|'.join(key)}|{parity.conclusion}|{parity.reason}|repair={repair}"
        )

    unused = [name for name in allow_names if name not in matched_allow_names]
    if unused:
        raise ValueError(
            "--allow-source-mismatch did not match a blocked activation candidate: "
            + ", ".join(unused)
        )
    if rejected:
        raise ValueError(
            "source parity blocks explicit activation; repeat with "
            "--allow-source-mismatch for each strategy: "
            + "; ".join(rejected)
        )
    return tuple(kept), _SourceParityGuardResult(tuple(skipped), tuple(allowed))


def _guard_source_parity_plan(
    plan: Any,
    registry: StrategySourceParityRegistry,
    *,
    allow_names: tuple[str, ...],
    batch: bool,
    should_guard: Callable[[Any], bool] | None = None,
) -> tuple[Any, _SourceParityGuardResult]:
    candidates, result = _guard_source_parity_candidates(
        plan.candidates,
        registry,
        allow_names=allow_names,
        batch=batch,
        should_guard=should_guard,
    )
    return dataclass_replace(plan, candidates=candidates), result


def _guard_takeover_source_parity_plan(
    plan: TakeoverBatchPlan,
    registry: StrategySourceParityRegistry,
    *,
    allow_names: tuple[str, ...],
) -> _SourceParityGuardResult:
    cohorts = tuple(item for run in plan.runs for item in run.cohorts)
    _kept, result = _guard_source_parity_candidates(
        cohorts,
        registry,
        allow_names=allow_names,
        batch=False,
    )
    return result


def _print_source_parity_guard(result: _SourceParityGuardResult) -> None:
    print(f"Skipped by source parity: {len(result.skipped)}")
    for entry in result.skipped:
        print(
            "SKIPPED_SOURCE_PARITY "
            f"{'|'.join(entry.key)}|{entry.conclusion}|{entry.reason}|"
            f"repair={entry.repaired_strategy_id or 'none'}"
        )
    for entry in result.allowed:
        print(
            "ALLOWED_SOURCE_MISMATCH "
            f"{'|'.join(entry.key)}|{entry.conclusion}|{entry.reason}|"
            f"repair={entry.repaired_strategy_id or 'none'}"
        )


def _select_activation_candidates(
    plan: ActivationPlan, selection: _StrategySelection
) -> ActivationPlan:
    """Narrow the candidates; refuse any name that does not pick exactly pending work."""
    names = selection.only or selection.exclude
    if not names:
        return plan

    def matches(name: str, key: tuple[str, str, str]) -> bool:
        return name in (key[1], "|".join(key))

    not_pending = [
        *((item.cohort_key, "has several execution versions") for item in
          plan.multi_version_cohorts),
        *((item.cohort_key, item.reason) for item in plan.skipped),
    ]
    chosen: dict[tuple[str, str, str], str] = {}
    problems: list[str] = []
    for name in names:
        pending = [item.cohort_key for item in plan.candidates if matches(name, item.cohort_key)]
        if not pending:
            reasons = sorted({reason for key, reason in not_pending if matches(name, key)})
            problems.append(
                f"{name}: not waiting for activation ({', '.join(reasons)})"
                if reasons
                else f"{name}: unknown strategy"
            )
        for key in pending:
            if key in chosen:
                problems.append(f"{name}: repeats {chosen[key]}")
            chosen[key] = name
    if problems:
        raise ValueError("strategy selection refused: " + "; ".join(problems))
    keep = bool(selection.only)
    return dataclass_replace(
        plan,
        candidates=tuple(
            item for item in plan.candidates if (item.cohort_key in chosen) is keep
        ),
    )


_ALL_STRATEGIES = _StrategySelection()


@contextmanager
def _timed_step(label: str) -> Generator[None]:
    started = time.monotonic()
    yield
    print(f"Step {label}: {time.monotonic() - started:.1f}s", flush=True)


def _activate_single_version_cohorts(
    *,
    execute: bool,
    clone_target: Path | None,
    selection: _StrategySelection = _ALL_STRATEGIES,
    allow_source_mismatch: tuple[str, ...] = (),
) -> int:
    root = canonical_project_root()
    parity_registry, parity_sha256 = _source_parity_registry_snapshot()
    registry_sha256: str | None = None
    if clone_target is None:
        registry = verify_registry(root)
        if registry.status != "OK":
            raise ValueError(f"registry verification is {registry.status}")
        registry_sha256 = registry.registry_sha256
        target = _registered_backfill_database()
        require_project_database_write_ready(target)
        evidence_directory = root / ".task-data" / "_scratch" / "replay-lineage-activation-evidence"
        backup_directory = root / "data" / "databases" / "backups"
        lease = root / "data" / "databases" / "locks" / f"{target.name}.lease.json"
    else:
        target = validate_database_path(clone_target)
        if not is_project_scratch_database_boundary(target, root):
            raise ValueError("--clone-target must be inside the ignored project scratch directory")
        if not target.is_file():
            raise FileNotFoundError(f"clone target is missing: {target}")
        if target == _registered_backfill_database():
            raise ValueError("--clone-target must not name the registered formal database")
        evidence_directory = target.parent / "lineage-evidence"
        backup_directory = target.parent
        lease = target.parent / f"{target.name}.lease.json"

    if execute:
        _check_recovery_needed(target, lease)
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("target has SQLite sidecars; refusing an unsafe snapshot")
    if not os.access(target, os.W_OK) or not os.access(target.parent, os.W_OK):
        raise PermissionError(f"target is not writable: {target}")
    bounds = {
        lottery: cast(int, draw_upper_bound(lottery, DrawReadMode.EXPERIMENT))
        for lottery in ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
    }
    print(f"Planning bounded single-version activations for target: {target}", flush=True)
    with _timed_step("preview planning"), closing(_readonly(target)) as connection:
        verify_execution_lineage_schema(connection)
        full_plan = plan_single_version_activations(
            connection, evidence_directory, selection_bounds=bounds
        )
    selected_plan = _select_activation_candidates(full_plan, selection)
    plan, source_parity_guard = _guard_source_parity_plan(
        selected_plan,
        parity_registry,
        allow_names=allow_source_mismatch,
        batch=not bool(selection.only),
    )
    print(f"Target: {target}")
    _print_activation_plan(plan)
    _print_source_parity_guard(source_parity_guard)
    excluded = sorted(
        "|".join(item.cohort_key)
        for item in full_plan.candidates
        if item not in plan.candidates
    )
    if selection.only or selection.exclude:
        print(f"Excluded by selection (not activated): {len(excluded)}")
        for name in excluded:
            print(f"EXCLUDED {name}")
    if not execute:
        print("Preview only; no database or evidence files were written.")
        return 0
    if not plan.candidates:
        print("No new ACTIVATE decisions are required.")
        return 0
    required_space = clone_space_requirement(0)
    available_space = shutil.disk_usage(target.parent).free
    if available_space < required_space:
        raise ValueError(
            f"insufficient clone-backup space: available {available_space}, "
            f"required {required_space} bytes"
        )
    _announce_pre_confirmation_check()
    with _timed_step("pre-confirmation quick_check"):
        integrity_evidence = verify_database_integrity(target)
    if not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1
    if confirm_owner_write(
        "Write single-version ACTIVATE decisions? [y/N] ",
        notification_message=notification_text(
            len({candidate.cohort_key[1] for candidate in plan.candidates}), 0
        ),
    ) != "y":
        print("Cancelled")
        return 1

    root_backup_directory = backup_directory
    if clone_target is None:
        root_backup_directory.mkdir(parents=True, exist_ok=True)
        backup = root_backup_directory / (
            f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3"
        )
    else:
        backup = root_backup_directory / (
            f"{target.name}.{uuid.uuid4().hex}.pre-activation.sqlite3"
        )
    if backup.exists():
        raise FileExistsError(f"backup already exists: {backup}")

    selection_record: dict[str, Any] = {}
    if selection.only or selection.exclude:
        selection_record = {
            "only_strategy": list(selection.only),
            "exclude_strategy": list(selection.exclude),
            "excluded_by_selection": excluded,
        }
    with (
        _interrupt_to_exception(),
        _lease(lease, "activate-single-version-cohorts"),
        _acquire_writer_lock(target),
    ):
        _check_recovery_needed(target)
        _verify_source_parity_snapshot(parity_registry, parity_sha256)
        if clone_target is None:
            verified = verify_registry(root)
            if (
                registry_sha256 is None
                or verified.status != "OK"
                or verified.registry_sha256 != registry_sha256
            ):
                raise ValueError("registry changed after confirmation")
        with _timed_step("locked re-planning"), closing(_readonly(target)) as connection:
            verify_execution_lineage_schema(connection)
            locked_full_plan = plan_single_version_activations(
                connection, evidence_directory, selection_bounds=bounds
            )
        if _activation_plan_identity(locked_full_plan) != _activation_plan_identity(full_plan):
            raise ValueError("cohort activation plan changed after confirmation")
        locked_plan, locked_guard = _guard_source_parity_plan(
            _select_activation_candidates(locked_full_plan, selection),
            parity_registry,
            allow_names=allow_source_mismatch,
            batch=not bool(selection.only),
        )
        if (
            _activation_plan_identity(locked_plan) != _activation_plan_identity(plan)
            or locked_guard != source_parity_guard
        ):
            raise ValueError("cohort activation plan changed after confirmation")

        with _timed_step("backup (hashes, clone, quick_check)"):
            backup_artifact = _backup(
                target,
                backup,
                workload_bytes=0,
                preserve_failed=clone_target is not None,
                integrity_evidence=integrity_evidence,
            )
        if backup_artifact.original_sha256 != integrity_evidence.database_sha256:
            raise ValueError("target changed after integrity check; repeat the activation preview")
        try:
            store = SQLiteBackfillStore(target)
            with (
                _timed_step("write and readback"),
                store._open_connection(target, write=True) as connection,
            ):
                recorded = record_single_version_activations(
                    connection,
                    evidence_directory,
                    decision_actor="msa_merge",
                    selection_bounds=bounds,
                    select=lambda fresh: _guard_source_parity_plan(
                        _select_activation_candidates(fresh, selection),
                        parity_registry,
                        allow_names=allow_source_mismatch,
                        batch=not bool(selection.only),
                    )[0],
                )
            if _activation_plan_identity(recorded) != _activation_plan_identity(plan):
                raise ValueError("ACTIVATE readback differs from the approved plan")
            with _timed_step("result hash"):
                after_hash = _sha256(target)
            _append_log(
                root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
                if clone_target is None
                else target.parent / "clone-merge-changelog.jsonl",
                {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "task_id": "activate-single-version-cohorts",
                    "operation": "activate_single_version_cohorts",
                    "target": str(target),
                    "before_sha256": backup_artifact.original_sha256,
                    "after_sha256": after_hash,
                    "backup": str(backup),
                    "backup_kind": backup_artifact.kind,
                    "activated_cohorts": len(recorded.candidates),
                    "multi_version_cohorts_not_activated": len(recorded.multi_version_cohorts),
                    "authorization": "interactive terminal confirmation",
                    **selection_record,
                    "source_parity_skipped": source_parity_guard.skipped_keys,
                    "source_parity_allowed": source_parity_guard.allowed_keys,
                },
            )
        except BaseException:
            _restore(backup, target, backup_artifact.original_sha256)
            raise

    print(
        f"ACTIVATE decisions recorded: {len(recorded.candidates)}; "
        f"multi-version cohorts left unchanged: {len(recorded.multi_version_cohorts)}; "
        f"backup: {backup} ({backup_artifact.kind})"
    )
    _post_merge_reclaim_hint(root)
    return 0


def _activate_explicit_run(
    *,
    run_id: str,
    lottery_type: str,
    execute: bool,
    clone_target: Path | None,
    allow_source_mismatch: tuple[str, ...] = (),
) -> int:
    root = canonical_project_root()
    parity_registry, parity_sha256 = _source_parity_registry_snapshot()
    registry_sha256: str | None = None
    if clone_target is None:
        registry = verify_registry(root)
        if registry.status != "OK":
            raise ValueError(f"registry verification is {registry.status}")
        registry_sha256 = registry.registry_sha256
        target = _registered_backfill_database()
        backup_directory = root / "data" / "databases" / "backups"
        evidence_directory = root / ".task-data" / "_scratch" / "replay-lineage-activation-evidence"
        lease = root / "data" / "databases" / "locks" / f"{target.name}.lease.json"
    else:
        target = _validated_clone_target(clone_target, root)
        backup_directory = target.parent
        evidence_directory = target.parent / "lineage-evidence"
        lease = target.parent / f"{target.name}.lease.json"
    require_project_database_write_ready(target)
    if execute:
        _check_recovery_needed(target, lease)
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("target has SQLite sidecars; refusing an unsafe snapshot")
    upper_bound = draw_upper_bound(lottery_type, DrawReadMode.EXPERIMENT)
    if upper_bound is None:
        raise ValueError("experiment selection boundary is missing")

    def plan() -> tuple[Any, ...]:
        with closing(_readonly(target)) as connection:
            return plan_explicit_run_activations(
                connection,
                evidence_directory,
                run_id=run_id,
                lottery_type=lottery_type,
                selection_end=upper_bound,
            )

    candidates, source_parity_guard = _guard_source_parity_candidates(
        plan(),
        parity_registry,
        allow_names=allow_source_mismatch,
        batch=False,
    )
    print(f"Target: {target}\nRun: {run_id}\nNew ACTIVATE decisions: {len(candidates)}")
    for candidate in candidates:
        print(f"ACTIVATE {'|'.join(candidate.cohort_key)}|{candidate.execution_version}")
    _print_source_parity_guard(source_parity_guard)
    if not execute or not candidates:
        print("Preview only; no new decisions written.")
        return 0
    required = clone_space_requirement(0)
    available = shutil.disk_usage(target.parent).free
    if available < required:
        raise ValueError(
            f"insufficient clone-backup space: available {available}, required {required}"
        )
    if not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1
    if confirm_owner_write(
        "Write ACTIVATE decisions for this run? [y/N] ",
        notification_message=notification_text(
            len({candidate.cohort_key[1] for candidate in candidates}), 0
        ),
    ) != "y":
        print("Cancelled")
        return 1
    backup_directory.mkdir(parents=True, exist_ok=True)
    backup = backup_directory / f"{target.name}.{uuid.uuid4().hex}.pre-explicit-activation.sqlite3"
    with (
        _interrupt_to_exception(),
        _lease(lease, "activate-explicit-run"),
        _acquire_writer_lock(target),
    ):
        _check_recovery_needed(target)
        _verify_source_parity_snapshot(parity_registry, parity_sha256)
        if clone_target is None:
            verified = verify_registry(root)
            if verified.status != "OK" or verified.registry_sha256 != registry_sha256:
                raise ValueError("registry changed after confirmation")
        locked_candidates, locked_guard = _guard_source_parity_candidates(
            plan(),
            parity_registry,
            allow_names=allow_source_mismatch,
            batch=False,
        )
        if locked_candidates != candidates or locked_guard != source_parity_guard:
            raise ValueError("activation plan changed after confirmation")
        backup_artifact = _backup(
            target, backup, workload_bytes=0, preserve_failed=clone_target is not None
        )
        try:
            store = SQLiteBackfillStore(target)
            with store._open_connection(target, write=True) as connection:
                recorded = record_explicit_run_activations(
                    connection,
                    evidence_directory,
                    run_id=run_id,
                    lottery_type=lottery_type,
                    selection_end=upper_bound,
                )
            if recorded != candidates:
                raise ValueError("explicit activation readback differs from the approved plan")
            after_hash = _sha256(target)
            log_path = (
                root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
                if clone_target is None
                else target.parent / "clone-merge-changelog.jsonl"
            )
            _append_log(
                log_path,
                {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "operation": "activate_explicit_run",
                    "target": str(target),
                    "before_sha256": backup_artifact.original_sha256,
                    "after_sha256": after_hash,
                    "run_id": run_id,
                    "lottery_type": lottery_type,
                    "backup": str(backup),
                    "backup_kind": backup_artifact.kind,
                    "activated_cohorts": len(recorded),
                    "authorization": "interactive terminal confirmation",
                    "source_parity_skipped": source_parity_guard.skipped_keys,
                    "source_parity_allowed": source_parity_guard.allowed_keys,
                },
            )
        except BaseException:
            _restore(backup, target, backup_artifact.original_sha256)
            raise
    print(f"ACTIVATE decisions recorded: {len(recorded)}; backup: {backup}")
    _post_merge_reclaim_hint(root)
    return 0


def _chain_plan_identity(plan: ChainPlan) -> tuple[object, ...]:
    return (
        tuple(
            (
                item.cohort_key,
                tuple(
                    (link.execution_version, link.run_id, link.source_sha256) for link in item.links
                ),
            )
            for item in plan.candidates
        ),
        tuple((item.cohort_key, item.reason) for item in plan.skipped),
    )


def _print_chain_plan(plan: ChainPlan) -> None:
    print(f"Multi-version lineage chains: {len(plan.candidates)}")
    print(f"Skipped multi-version cohorts: {len(plan.skipped)}")
    for item in plan.skipped:
        lottery_type, strategy_id, strategy_version = item.cohort_key
        print(f"SKIPPED {lottery_type}|{strategy_id}|{strategy_version}|{item.reason}")
    for item in plan.candidates:
        lottery_type, strategy_id, strategy_version = item.cohort_key
        cohort = f"{lottery_type}|{strategy_id}|{strategy_version}"
        root = item.links[0]
        print(
            f"ACTIVATE {cohort}|{root.execution_version}|run={root.run_id}|"
            f"sha256={root.source_sha256}"
        )
        for prior, replacement in zip(item.links, item.links[1:], strict=False):
            print(
                f"SUPERSEDE {cohort}|{prior.execution_version}->"
                f"{replacement.execution_version}|run={replacement.run_id}|"
                f"complete={'yes' if replacement.complete else 'no'}|"
                f"sha256={replacement.source_sha256}"
            )
        print(f"EFFECTIVE {cohort}|{item.effective_execution_version}")


def _terminal_plan_identity(plan: TerminalEvidencePlan) -> tuple[object, ...]:
    return (
        tuple(
            (
                item.cohort_key,
                item.activate_terminal,
                item.terminal.execution_version,
                item.terminal.run_id,
                item.terminal.source_sha256,
                item.superseded_terminal,
                tuple((prior.execution_version, prior.source_sha256) for prior in item.priors),
            )
            for item in plan.candidates
        ),
        tuple((item.cohort_key, item.reason) for item in plan.skipped),
    )


def _extension_plan_identity(plan: ExtensionPlan) -> tuple[object, ...]:
    return (
        tuple(
            (
                item.cohort_key,
                item.chain_tip,
                tuple(
                    (
                        decision.execution_version,
                        decision.action,
                        decision.replacement_execution_version,
                        decision.reason,
                        decision.source_sha256,
                        decision.manifest_run_id,
                        decision.latest_complete_run,
                    )
                    for decision in item.decisions
                ),
            )
            for item in plan.candidates
        ),
        tuple((item.cohort_key, item.reason) for item in plan.skipped),
    )


def _print_terminal_plan(plan: TerminalEvidencePlan) -> None:
    print(f"Terminal-evidence lineage plans: {len(plan.candidates)}")
    print(f"Skipped multi-version cohorts: {len(plan.skipped)}")
    chained_by_lottery = Counter(item.cohort_key[0] for item in plan.candidates)
    skipped_by_lottery = Counter(item.cohort_key[0] for item in plan.skipped)
    skipped_reasons = Counter((item.cohort_key[0], item.reason) for item in plan.skipped)
    for lottery_type in sorted(chained_by_lottery.keys() | skipped_by_lottery.keys()):
        reasons = (
            ", ".join(
                f"{reason}:{count}"
                for (lottery, reason), count in sorted(skipped_reasons.items())
                if lottery == lottery_type
            )
            or "none"
        )
        print(
            f"LOTTERY {lottery_type}: will_chain={chained_by_lottery[lottery_type]}, "
            f"skipped={skipped_by_lottery[lottery_type]}, skip_reasons={reasons}"
        )
    for item in plan.skipped:
        lottery_type, strategy_id, strategy_version = item.cohort_key
        print(f"SKIPPED {lottery_type}|{strategy_id}|{strategy_version}|{item.reason}")
    for item in plan.candidates:
        cohort = "|".join(item.cohort_key)
        terminal = item.terminal
        action = "ACTIVATE" if item.activate_terminal else "KEEP-EXISTING"
        print(
            f"{action} {cohort}|{terminal.execution_version}|run={terminal.run_id}|"
            f"sha256={terminal.source_sha256}"
        )
        if item.superseded_terminal is not None:
            print(
                f"SUPERSEDE {cohort}|{item.superseded_terminal}->"
                f"{terminal.execution_version}|run={terminal.run_id}|"
                f"sha256={terminal.source_sha256}"
            )
        for prior in item.priors:
            within = prior.cells_within_selection
            print(
                f"RETIRE {cohort}|{prior.execution_version}|cells={prior.cells}|"
                f"within_selection={within}|"
                f"earliest_in_selection={'yes' if within > 0 else 'no'}|"
                f"latest_in_selection={'yes' if prior.cells and within == prior.cells else 'no'}|"
                f"sha256={prior.source_sha256}"
            )
        print(f"EFFECTIVE {cohort}|{item.effective_execution_version}")


def _print_extension_plan(plan: ExtensionPlan) -> None:
    decision_count = sum(len(item.decisions) for item in plan.candidates)
    supersedes = sum(
        decision.action == "SUPERSEDE" for item in plan.candidates for decision in item.decisions
    )
    retires = decision_count - supersedes
    for item in plan.skipped:
        print(f"SKIPPED {'|'.join(item.cohort_key)}|old_tip=unresolved|reason={item.reason}")
    for item in plan.candidates:
        cohort = "|".join(item.cohort_key)
        for decision in item.decisions:
            action = (
                f"SUPERSEDE->{decision.replacement_execution_version}"
                if decision.action == "SUPERSEDE"
                else "RETIRE"
            )
            print(
                f"{action} {cohort}|old_tip={item.chain_tip}|"
                f"outside={decision.execution_version}|reason={decision.reason}"
            )
    print(
        f"Existing-chain extension cohorts: {len(plan.candidates)}; "
        f"decisions: {decision_count}; SUPERSEDE: {supersedes}; RETIRE: {retires}; "
        f"skipped: {len(plan.skipped)}"
    )


def _commit_lineage_plan[LineagePlan](
    *,
    root: Path,
    target: Path,
    clone_target: Path | None,
    registry_sha256: str | None,
    lease: Path,
    backup_directory: Path,
    backup_path: Callable[[], Path],
    plan: LineagePlan,
    plan_identity: Callable[[LineagePlan], tuple[object, ...]],
    replan: Callable[[], LineagePlan],
    record: Callable[[sqlite3.Connection], LineagePlan],
    task_id: str,
    operation: str,
    confirmation: str,
    notification_message: str,
    plan_changed_error: str,
    details: Callable[[LineagePlan], dict[str, Any]],
    summary: Callable[[LineagePlan], str],
) -> int:
    """Run the shared guarded write path for source-backed lineage decisions."""
    required_space = clone_space_requirement(0)
    available_space = shutil.disk_usage(target.parent).free
    if available_space < required_space:
        raise ValueError(
            f"insufficient clone-backup space: available {available_space}, "
            f"required {required_space} bytes"
        )
    if not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1
    if confirm_owner_write(
        confirmation,
        notification_message=notification_message,
    ) != "y":
        print("Cancelled")
        return 1

    if clone_target is None:
        backup_directory.mkdir(parents=True, exist_ok=True)
    backup = backup_path()
    if backup.exists():
        raise FileExistsError(f"backup already exists: {backup}")

    with (
        _interrupt_to_exception(),
        _lease(lease, task_id),
        _acquire_writer_lock(target),
    ):
        _check_recovery_needed(target)
        if clone_target is None:
            verified = verify_registry(root)
            if (
                registry_sha256 is None
                or verified.status != "OK"
                or verified.registry_sha256 != registry_sha256
            ):
                raise ValueError("registry changed after confirmation")
            require_project_database_write_ready(target)
        locked_plan = replan()
        if plan_identity(locked_plan) != plan_identity(plan):
            raise ValueError(plan_changed_error)

        backup_artifact = _backup(
            target, backup, workload_bytes=0, preserve_failed=clone_target is not None
        )
        try:
            store = SQLiteBackfillStore(target)
            with store._open_connection(target, write=True) as connection:
                recorded = record(connection)
            if plan_identity(recorded) != plan_identity(plan):
                raise ValueError("lineage readback differs from the approved plan")
            after_hash = _sha256(target)
            _append_log(
                root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
                if clone_target is None
                else target.parent / "clone-merge-changelog.jsonl",
                {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "task_id": task_id,
                    "operation": operation,
                    "target": str(target),
                    "before_sha256": backup_artifact.original_sha256,
                    "after_sha256": after_hash,
                    "backup": str(backup),
                    "backup_kind": backup_artifact.kind,
                    **details(recorded),
                    "authorization": "interactive terminal confirmation",
                },
            )
        except BaseException:
            _restore(backup, target, backup_artifact.original_sha256)
            raise
    print(f"{summary(recorded)}; backup: {backup} ({backup_artifact.kind})")
    _post_merge_reclaim_hint(root)
    return 0


def _extend_existing_chains(
    *,
    execute: bool,
    clone_target: Path | None,
    allow_source_mismatch: tuple[str, ...] = (),
) -> int:
    root = canonical_project_root()
    parity_registry, parity_sha256 = _source_parity_registry_snapshot()
    registry_sha256: str | None = None
    registered_target = _registered_backfill_database()
    if clone_target is None:
        registry = verify_registry(root)
        if registry.status != "OK":
            raise ValueError(f"registry verification is {registry.status}")
        registry_sha256 = registry.registry_sha256
        target = registered_target
        require_project_database_write_ready(target)
        evidence_directory = root / ".task-data" / "_scratch" / "replay-lineage-extension-evidence"
        backup_directory = root / "data" / "databases" / "backups"
        lease = root / "data" / "databases" / "locks" / f"{target.name}.lease.json"
    else:
        target = validate_database_path(clone_target)
        if not is_project_scratch_database_boundary(target, root):
            raise ValueError("--clone-target must be inside the ignored project scratch directory")
        if not target.is_file():
            raise FileNotFoundError(f"clone target is missing: {target}")
        if target == registered_target:
            raise ValueError("--clone-target must not name the registered formal database")
        evidence_directory = target.parent / "lineage-extension-evidence"
        backup_directory = target.parent
        lease = target.parent / f"{target.name}.lease.json"

    if execute:
        _check_recovery_needed(target, lease)
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("target has SQLite sidecars; refusing an unsafe snapshot")
    writable = os.access(target, os.W_OK) and os.access(target.parent, os.W_OK)
    if clone_target is not None and not execute and not writable:
        record, error = _record_from_sidecar(Path(f"{target}.holder.json"))
        if error or record is None or record.get("released_at") is not None:
            raise ValueError("clone holder is missing, invalid or released")
        if record["source_path"] != str(registered_target.resolve(strict=True)):
            raise ValueError("clone holder source does not match registered database")
        expected_header = (
            record["source_change_counter"],
            record["source_page_count"],
            record["source_size_bytes"],
        )
        if _sqlite_header_version(target) != expected_header:
            raise ValueError("clone holder version does not match target")
    elif not writable:
        raise PermissionError(f"target is not writable: {target}")

    with closing(_readonly(target)) as connection:
        verify_execution_lineage_schema(connection)
        raw_plan = plan_existing_chain_extensions(connection, evidence_directory)
    plan, source_parity_guard = _guard_source_parity_plan(
        raw_plan,
        parity_registry,
        allow_names=allow_source_mismatch,
        batch=True,
        should_guard=lambda candidate: any(
            decision.action == "SUPERSEDE" for decision in candidate.decisions
        ),
    )
    print(f"Target: {target}")
    _print_extension_plan(plan)
    _print_source_parity_guard(source_parity_guard)
    if not execute:
        if clone_target is not None:
            print("Clone freshness relative to the registered database: UNKNOWN.")
        print("Preview only; no database or evidence files were written.")
        return 0
    if not plan.candidates:
        print("No existing lineage chains need extension.")
        return 0

    def replan_extension() -> ExtensionPlan:
        _verify_source_parity_snapshot(parity_registry, parity_sha256)
        with closing(_readonly(target)) as connection:
            verify_execution_lineage_schema(connection)
            raw = plan_existing_chain_extensions(connection, evidence_directory)
        return _guard_source_parity_plan(
            raw,
            parity_registry,
            allow_names=allow_source_mismatch,
            batch=True,
            should_guard=lambda candidate: any(
                decision.action == "SUPERSEDE" for decision in candidate.decisions
            ),
        )[0]

    def extension_details(recorded: ExtensionPlan) -> dict[str, Any]:
        return {
            "extended_cohorts": len(recorded.candidates),
            "superseded_versions": sum(
                decision.action == "SUPERSEDE"
                for item in recorded.candidates
                for decision in item.decisions
            ),
            "retired_versions": sum(
                decision.action == "RETIRE"
                for item in recorded.candidates
                for decision in item.decisions
            ),
            "skipped_cohorts": len(recorded.skipped),
        "source_parity_skipped": source_parity_guard.skipped_keys,
        "source_parity_allowed": source_parity_guard.allowed_keys,
        }

    return _commit_lineage_plan(
        root=root,
        target=target,
        clone_target=clone_target,
        registry_sha256=registry_sha256,
        lease=lease,
        backup_directory=backup_directory,
        backup_path=lambda: (
            backup_directory
            / (
                f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}"
                ".pre-extend-existing-lineage-chains.sqlite3"
            )
        ),
        plan=plan,
        plan_identity=_extension_plan_identity,
        replan=replan_extension,
        record=lambda connection: record_existing_chain_extensions(
            connection,
            evidence_directory,
            decision_actor="msa_merge",
            select=lambda fresh: _guard_source_parity_plan(
                fresh,
                parity_registry,
                allow_names=allow_source_mismatch,
                batch=True,
                should_guard=lambda candidate: any(
                    decision.action == "SUPERSEDE" for decision in candidate.decisions
                ),
            )[0],
        ),
        task_id="extend-existing-lineage-chains",
        operation="extend_existing_lineage_chains",
        confirmation="Extend existing lineage chains? [y/N] ",
        notification_message=notification_text(
            len({candidate.cohort_key[1] for candidate in plan.candidates}), 0
        ),
        plan_changed_error="existing-chain extension plan changed after confirmation",
        details=extension_details,
        summary=lambda recorded: (
            f"Existing lineage chains extended: {len(recorded.candidates)}; "
            f"decisions: {sum(len(item.decisions) for item in recorded.candidates)}"
        ),
    )


def _chain_terminal_evidence_cohorts(
    *,
    execute: bool,
    clone_target: Path | None,
    allow_leading_warmup: bool = False,
    only_strategy: tuple[str, ...] = (),
    allow_source_mismatch: tuple[str, ...] = (),
) -> int:
    root = canonical_project_root()
    parity_registry, parity_sha256 = _source_parity_registry_snapshot()
    registry_sha256: str | None = None
    if clone_target is None:
        registry = verify_registry(root)
        if registry.status != "OK":
            raise ValueError(f"registry verification is {registry.status}")
        registry_sha256 = registry.registry_sha256
        target = _registered_backfill_database()
        require_project_database_write_ready(target)
        evidence_directory = root / ".task-data" / "_scratch" / "replay-lineage-terminal-evidence"
        backup_directory = root / "data" / "databases" / "backups"
        lease = root / "data" / "databases" / "locks" / f"{target.name}.lease.json"
    else:
        target = validate_database_path(clone_target)
        if not is_project_scratch_database_boundary(target, root):
            raise ValueError("--clone-target must be inside the ignored project scratch directory")
        if not target.is_file():
            raise FileNotFoundError(f"clone target is missing: {target}")
        if target == _registered_backfill_database():
            raise ValueError("--clone-target must not name the registered formal database")
        evidence_directory = target.parent / "lineage-terminal-evidence"
        backup_directory = target.parent
        lease = target.parent / f"{target.name}.lease.json"

    if execute:
        _check_recovery_needed(target, lease)
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("target has SQLite sidecars; refusing an unsafe snapshot")
    writable = os.access(target, os.W_OK) and os.access(target.parent, os.W_OK)
    if clone_target is not None and not execute and not writable:
        record, error = _record_from_sidecar(Path(f"{target}.holder.json"))
        if error or record is None or record.get("released_at") is not None:
            raise ValueError("clone holder is missing, invalid or released")
        if record["source_path"] != str(_registered_backfill_database().resolve(strict=True)):
            raise ValueError("clone holder source does not match registered database")
        expected_header = (
            record["source_change_counter"],
            record["source_page_count"],
            record["source_size_bytes"],
        )
        if _sqlite_header_version(target) != expected_header:
            raise ValueError("clone holder version does not match target")
    elif not writable:
        raise PermissionError(f"target is not writable: {target}")
    def plan_terminal(connection: sqlite3.Connection) -> TerminalEvidencePlan:
        if allow_leading_warmup or only_strategy:
            return plan_terminal_evidence_chains(
                connection,
                evidence_directory,
                allow_leading_warmup=allow_leading_warmup,
                only_strategy=only_strategy,
                verify_undecided_activation_compatibility=True,
            )
        return plan_terminal_evidence_chains(connection, evidence_directory)

    with closing(_readonly(target)) as connection:
        verify_execution_lineage_schema(connection)
        raw_plan = plan_terminal(connection)
    plan, source_parity_guard = _guard_source_parity_plan(
        raw_plan,
        parity_registry,
        allow_names=allow_source_mismatch,
        batch=not bool(only_strategy),
        should_guard=lambda candidate: candidate.activate_terminal,
    )
    print(f"Target: {target}")
    _print_terminal_plan(plan)
    _print_source_parity_guard(source_parity_guard)
    if not execute:
        if clone_target is not None:
            print("Clone freshness relative to the registered database: UNKNOWN.")
        print("Preview only; no database or evidence files were written.")
        return 0
    if not plan.candidates:
        print("No new lineage chains are required.")
        return 0

    def replan_terminal() -> TerminalEvidencePlan:
        _verify_source_parity_snapshot(parity_registry, parity_sha256)
        with closing(_readonly(target)) as connection:
            verify_execution_lineage_schema(connection)
            raw = plan_terminal(connection)
        return _guard_source_parity_plan(
            raw,
            parity_registry,
            allow_names=allow_source_mismatch,
            batch=not bool(only_strategy),
            should_guard=lambda candidate: candidate.activate_terminal,
        )[0]

    def record_terminal(connection: sqlite3.Connection) -> TerminalEvidencePlan:
        if allow_leading_warmup or only_strategy:
            return record_terminal_evidence_chains(
                connection,
                evidence_directory,
                decision_actor="msa_merge",
                allow_leading_warmup=allow_leading_warmup,
                only_strategy=only_strategy,
                verify_undecided_activation_compatibility=True,
                select=lambda fresh: _guard_source_parity_plan(
                    fresh,
                    parity_registry,
                    allow_names=allow_source_mismatch,
                    batch=not bool(only_strategy),
                    should_guard=lambda candidate: candidate.activate_terminal,
                )[0],
            )
        return record_terminal_evidence_chains(
            connection,
            evidence_directory,
            decision_actor="msa_merge",
            select=lambda fresh: _guard_source_parity_plan(
                fresh,
                parity_registry,
                allow_names=allow_source_mismatch,
                batch=not bool(only_strategy),
                should_guard=lambda candidate: candidate.activate_terminal,
            )[0],
        )

    def terminal_details(recorded: TerminalEvidencePlan) -> dict[str, Any]:
        return {
            "chained_cohorts": len(recorded.candidates),
            "activated_terminals": sum(1 for item in recorded.candidates if item.activate_terminal),
            "retired_versions": sum(len(item.priors) for item in recorded.candidates),
            "skipped_cohorts": len(recorded.skipped),
            "source_parity_skipped": source_parity_guard.skipped_keys,
            "source_parity_allowed": source_parity_guard.allowed_keys,
        }

    return _commit_lineage_plan(
        root=root,
        target=target,
        clone_target=clone_target,
        registry_sha256=registry_sha256,
        lease=lease,
        backup_directory=backup_directory,
        backup_path=lambda: (
            backup_directory
            / f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3"
            if clone_target is None
            else backup_directory / f"{target.name}.{uuid.uuid4().hex}.pre-lineage-terminal.sqlite3"
        ),
        plan=plan,
        plan_identity=_terminal_plan_identity,
        replan=replan_terminal,
        record=record_terminal,
        task_id="chain-multi-version-cohorts-terminal-evidence",
        operation="chain_multi_version_cohorts_terminal_evidence",
        confirmation="Write terminal-evidence lineage decisions? [y/N] ",
        notification_message=notification_text(
            len({candidate.cohort_key[1] for candidate in plan.candidates}), 0
        ),
        plan_changed_error="terminal-evidence plan changed after confirmation",
        details=terminal_details,
        summary=lambda recorded: (
            f"Terminal-evidence lineage recorded: {len(recorded.candidates)}; "
            f"retired versions: {sum(len(item.priors) for item in recorded.candidates)}; "
            f"skipped cohorts: {len(recorded.skipped)}"
        ),
    )


def _chain_multi_version_cohorts(
    *,
    execute: bool,
    clone_target: Path | None,
    terminal_evidence_only: bool = False,
    allow_leading_warmup: bool = False,
    only_strategy: tuple[str, ...] = (),
    allow_source_mismatch: tuple[str, ...] = (),
) -> int:
    if terminal_evidence_only:
        return _chain_terminal_evidence_cohorts(
            execute=execute,
            clone_target=clone_target,
            allow_leading_warmup=allow_leading_warmup,
            only_strategy=only_strategy,
            allow_source_mismatch=allow_source_mismatch,
        )
    root = canonical_project_root()
    parity_registry, parity_sha256 = _source_parity_registry_snapshot()
    registry_sha256: str | None = None
    if clone_target is None:
        registry = verify_registry(root)
        if registry.status != "OK":
            raise ValueError(f"registry verification is {registry.status}")
        registry_sha256 = registry.registry_sha256
        target = _registered_backfill_database()
        require_project_database_write_ready(target)
        evidence_directory = root / ".task-data" / "_scratch" / "replay-lineage-chain-evidence"
        backup_directory = root / "data" / "databases" / "backups"
        lease = root / "data" / "databases" / "locks" / f"{target.name}.lease.json"
    else:
        target = validate_database_path(clone_target)
        if not is_project_scratch_database_boundary(target, root):
            raise ValueError("--clone-target must be inside the ignored project scratch directory")
        if not target.is_file():
            raise FileNotFoundError(f"clone target is missing: {target}")
        if target == _registered_backfill_database():
            raise ValueError("--clone-target must not name the registered formal database")
        evidence_directory = target.parent / "lineage-chain-evidence"
        backup_directory = target.parent
        lease = target.parent / f"{target.name}.lease.json"

    if execute:
        _check_recovery_needed(target, lease)
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("target has SQLite sidecars; refusing an unsafe snapshot")
    if not os.access(target, os.W_OK) or not os.access(target.parent, os.W_OK):
        raise PermissionError(f"target is not writable: {target}")
    with closing(_readonly(target)) as connection:
        verify_execution_lineage_schema(connection)
        raw_plan = plan_latest_complete_chains(connection, evidence_directory)
    plan, source_parity_guard = _guard_source_parity_plan(
        raw_plan,
        parity_registry,
        allow_names=allow_source_mismatch,
        batch=True,
    )
    print(f"Target: {target}")
    _print_chain_plan(plan)
    _print_source_parity_guard(source_parity_guard)
    if not execute:
        print("Preview only; no database or evidence files were written.")
        return 0
    if not plan.candidates:
        print("No new lineage chains are required.")
        return 0
    required_space = clone_space_requirement(0)
    available_space = shutil.disk_usage(target.parent).free
    if available_space < required_space:
        raise ValueError(
            f"insufficient clone-backup space: available {available_space}, "
            f"required {required_space} bytes"
        )
    if not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1
    if confirm_owner_write(
        "Write latest-complete lineage chains? [y/N] ",
        notification_message=notification_text(
            len({candidate.cohort_key[1] for candidate in plan.candidates}), 0
        ),
    ) != "y":
        print("Cancelled")
        return 1

    root_backup_directory = backup_directory
    if clone_target is None:
        root_backup_directory.mkdir(parents=True, exist_ok=True)
        backup = root_backup_directory / (
            f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3"
        )
    else:
        backup = root_backup_directory / (
            f"{target.name}.{uuid.uuid4().hex}.pre-lineage-chain.sqlite3"
        )
    if backup.exists():
        raise FileExistsError(f"backup already exists: {backup}")

    with (
        _interrupt_to_exception(),
        _lease(lease, "chain-multi-version-cohorts"),
        _acquire_writer_lock(target),
    ):
        _check_recovery_needed(target)
        if clone_target is None:
            verified = verify_registry(root)
            if (
                registry_sha256 is None
                or verified.status != "OK"
                or verified.registry_sha256 != registry_sha256
            ):
                raise ValueError("registry changed after confirmation")
        with closing(_readonly(target)) as connection:
            verify_execution_lineage_schema(connection)
            raw_locked_plan = plan_latest_complete_chains(connection, evidence_directory)
        locked_plan, locked_guard = _guard_source_parity_plan(
            raw_locked_plan,
            parity_registry,
            allow_names=allow_source_mismatch,
            batch=True,
        )
        if _chain_plan_identity(locked_plan) != _chain_plan_identity(plan):
            raise ValueError("lineage chain plan changed after confirmation")
        if locked_guard != source_parity_guard:
            raise ValueError("source parity activation plan changed after confirmation")
        _verify_source_parity_snapshot(parity_registry, parity_sha256)

        backup_artifact = _backup(
            target, backup, workload_bytes=0, preserve_failed=clone_target is not None
        )
        try:
            store = SQLiteBackfillStore(target)
            with store._open_connection(target, write=True) as connection:
                recorded = record_latest_complete_chains(
                    connection,
                    evidence_directory,
                    decision_actor="msa_merge",
                    select=lambda fresh: _guard_source_parity_plan(
                        fresh,
                        parity_registry,
                        allow_names=allow_source_mismatch,
                        batch=True,
                    )[0],
                )
            if _chain_plan_identity(recorded) != _chain_plan_identity(plan):
                raise ValueError("lineage chain readback differs from the approved plan")
            after_hash = _sha256(target)
            _append_log(
                root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
                if clone_target is None
                else target.parent / "clone-merge-changelog.jsonl",
                {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "task_id": "chain-multi-version-cohorts",
                    "operation": "chain_multi_version_cohorts",
                    "target": str(target),
                    "before_sha256": backup_artifact.original_sha256,
                    "after_sha256": after_hash,
                    "backup": str(backup),
                    "backup_kind": backup_artifact.kind,
                    "chained_cohorts": len(recorded.candidates),
                    "superseded_versions": sum(len(item.links) - 1 for item in recorded.candidates),
                    "skipped_cohorts": len(recorded.skipped),
                    "authorization": "interactive terminal confirmation",
                    "source_parity_skipped": source_parity_guard.skipped_keys,
                    "source_parity_allowed": source_parity_guard.allowed_keys,
                },
            )
        except BaseException:
            _restore(backup, target, backup_artifact.original_sha256)
            raise

    print(
        f"Lineage chains recorded: {len(recorded.candidates)}; "
        f"skipped cohorts: {len(recorded.skipped)}; "
        f"backup: {backup} ({backup_artifact.kind})"
    )
    _post_merge_reclaim_hint(root)
    return 0


# A preview is a full APFS clone of the target plus its SQLite journal. SIGKILL, a
# crash or a power loss can leave it behind. Finding leftovers opens no file in the
# database directory: every verdict comes from names, stat results, ps and lsof.
_PREVIEW_NAME = re.compile(
    r"\.(?P<database>[^/]+)\.atomic-preview-"
    r"(?:pid(?P<pid>[1-9][0-9]{0,8})-start(?P<start>[0-9]{1,20})-)?"
    r"[0-9a-f]{32}\.sqlite3(?P<sidecar>-journal|-wal|-shm)?"
)
_LEGACY_PREVIEW_MIN_AGE_SECONDS = 24 * 60 * 60
# "msa_merge.py" or "tools.msa_merge", but not msa_merge_safety or test_msa_merge_*.py.
_MERGE_COMMAND = re.compile(r"(?<![A-Za-z0-9_])msa_merge(?![A-Za-z0-9_])")


def _process_start(pid: int) -> int | None:
    """Kernel start time of a process, or None when it cannot be read."""
    try:
        if sys.platform == "darwin":
            proc_pidinfo = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidinfo
            proc_pidinfo.argtypes = (
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint64,
                ctypes.c_void_p,
                ctypes.c_int,
            )
            proc_pidinfo.restype = ctypes.c_int
            info = ctypes.create_string_buffer(136)  # struct proc_bsdinfo
            if proc_pidinfo(pid, 3, 0, info, len(info)) != len(info):  # PROC_PIDTBSDINFO
                return None
            seconds, microseconds = struct.unpack_from("=QQ", info.raw, 120)
            return seconds * 1_000_000 + microseconds
        fields = Path(f"/proc/{pid}/stat").read_text(errors="replace").rpartition(")")[2]
        return int(fields.split()[19])  # starttime in clock ticks since boot
    except (OSError, AttributeError, ValueError, IndexError):
        return None


def _atomic_preview_name(database: str) -> str:
    """Name a preview after its creator so a later run can tell whether it is gone."""
    pid = os.getpid()
    started = _process_start(pid)
    # Without a start time the name stays old-style, which has the stricter rule.
    creator = "" if started is None else f"pid{pid}-start{started}-"
    return f".{database}.atomic-preview-{creator}{uuid.uuid4().hex}.sqlite3"


def _creator_blocker(pid: int, start: int) -> str | None:
    """Why the recorded creator may still be running, or None when it is gone."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass  # alive and owned by another user
    except OSError as exc:
        return f"cannot check creator pid {pid}: {exc}"
    current = _process_start(pid)
    if current is None:
        return f"cannot read the start time of live pid {pid}"
    return f"creator pid {pid} is still running" if current == start else None


def _open_file_names() -> frozenset[str] | None:
    """Names of all files this user holds open; None unless lsof also saw our sentinel."""
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        with tempfile.NamedTemporaryFile(prefix="msa-merge-sentinel-") as sentinel:
            result = subprocess.run(
                [lsof, "-nP", "-w", "-F", "pn", "-u", str(os.getuid())],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=60,
                check=False,
            )
            sentinel_name = Path(sentinel.name).name
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or result.stderr:
        return None
    # Base names, so a differently spelled directory can only keep a file, not lose it.
    names = frozenset(
        line[1:].rpartition("/")[2] for line in result.stdout.splitlines() if line.startswith("n")
    )
    return names if sentinel_name in names else None


def _other_merge_processes() -> list[int] | None:
    """PIDs of other running msa_merge processes; None when they cannot be listed."""
    try:
        result = subprocess.run(
            ["/bin/ps", "-A", "-ww", "-o", "pid=,ppid=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    table: dict[int, tuple[int, str]] = {}
    for line in result.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) >= 2 and fields[0].isdigit() and fields[1].isdigit():
            table[int(fields[0])] = (int(fields[1]), fields[2] if len(fields) == 3 else "")
    if result.returncode != 0 or os.getpid() not in table:
        return None
    # This process and the shells that started it also name msa_merge.
    lineage: set[int] = set()
    current = os.getpid()
    while current in table and current not in lineage:
        lineage.add(current)
        current = table[current][0]
    shell_names = {
        "sh",
        "bash",
        "zsh",
        "dash",
        "ksh",
        "ksh93",
        "mksh",
        "pdksh",
        "oksh",
        "lksh",
        "posh",
        "ash",
        "csh",
        "tcsh",
        "fish",
        "yash",
        "nu",
        "elvish",
        "xonsh",
    }
    found: list[int] = []
    for pid, (_parent, command) in table.items():
        if pid in lineage:
            continue
        if not command.strip():
            # An empty command field is inconclusive; keep the preview protected.
            found.append(pid)
            continue
        if "python" not in command.lower() or _MERGE_COMMAND.search(command) is None:
            continue
        try:
            executable = shlex.split(command)[0]
        except (ValueError, IndexError):
            # Do not interpret malformed ps text as proof that a shell is harmless.
            found.append(pid)
            continue
        name = os.path.basename(executable).removeprefix("-").lower()
        if name not in shell_names:
            found.append(pid)
    return sorted(found)


def _writer_lock_may_be_held(
    directory: Path, database: str, open_names: frozenset[str] | None
) -> bool:
    """A flock needs an open descriptor, so a lock file that nobody has open is free."""
    formal = canonical_project_root() / "data" / "databases"
    lock_directory = formal / "locks" if directory.is_relative_to(formal) else directory
    lock = lock_directory / f"{database}.writer.lock"
    return os.path.lexists(lock) and (open_names is None or lock.name in open_names)


class _PreviewFile(NamedTuple):
    path: Path
    database: str
    identity: tuple[int, int]
    size: int
    stale: bool
    reason: str


def _inspect_previews(directory: Path, *, locked_database: str | None = None) -> list[_PreviewFile]:
    """Every preview file in ``directory`` and why it is or is not a leftover.

    A creator-stamped name is stale when that process is gone and nothing has the
    files open. An old-style name must also be unchanged (ctime, because a clone
    keeps the source mtime) for over 24 hours, with no msa_merge running and the
    writer lock free. Anything that cannot be checked keeps the file.
    """
    groups: dict[str, list[tuple[Path, re.Match[str], os.stat_result]]] = {}
    try:
        entries = sorted(directory.iterdir())
    except FileNotFoundError:
        return []
    for entry in entries:
        match = _PREVIEW_NAME.fullmatch(entry.name)
        if match is None:
            continue
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        base = entry.name.removesuffix(match["sidecar"] or "")
        groups.setdefault(base, []).append((entry, match, info))
    if not groups:
        return []

    open_names = _open_file_names()
    old_style = any(members[0][1]["pid"] is None for members in groups.values())
    processes = _other_merge_processes() if old_style else []
    found: list[_PreviewFile] = []
    for members in groups.values():
        match = members[0][1]
        database = match["database"]
        blockers: list[str] = []
        promotion_marker = _promotion_recovery_marker(directory / database)
        if promotion_marker.exists() or promotion_marker.is_symlink():
            blockers.append("preview promotion recovery marker exists")
        if open_names is None:
            blockers.append("lsof could not prove which files are open")
        elif any(path.name in open_names for path, _, _ in members):
            blockers.append("a process has it open")
        if match["pid"] is not None:
            evidence = f"creator pid {match['pid']} is gone; not open"
            creator = _creator_blocker(int(match["pid"]), int(match["start"]))
            if creator is not None:
                blockers.append(creator)
        else:
            evidence = (
                "old-style name unchanged for over 24 h; no msa_merge process; "
                "writer lock free; not open"
            )
            age = time.time() - max(info.st_ctime for _, _, info in members)
            if age <= _LEGACY_PREVIEW_MIN_AGE_SECONDS:
                blockers.append(
                    f"old-style name changed {age / 3600:.1f} h ago (must be over 24 h)"
                )
            if processes is None:
                blockers.append("cannot list processes")
            elif processes:
                blockers.append(f"msa_merge is running (pid {', '.join(map(str, processes))})")
            if database != locked_database and _writer_lock_may_be_held(
                directory, database, open_names
            ):
                blockers.append("writer lock may be held")
        for path, _, info in members:
            own = list(blockers)
            if not S_ISREG(info.st_mode) or info.st_nlink != 1:
                own.append("not a single-link regular file")
            found.append(
                _PreviewFile(
                    path=path,
                    database=database,
                    identity=(info.st_dev, info.st_ino),
                    size=info.st_size,
                    stale=not own,
                    reason="; ".join(own) if own else evidence,
                )
            )
    return found


def _warn_stale_previews(clone_target: Path | None) -> None:
    """Advisory only: a failure here must not change what the command does."""
    try:
        root = canonical_project_root()
        directory = root / "data" / "databases" if clone_target is None else clone_target.parent
        stale = [found for found in _inspect_previews(directory) if found.stale]
        if not stale:
            return
        command = [str(root / ".venv/bin/python"), "tools/msa_merge.py", "--clean-stale-previews"]
        if clone_target is not None:
            command += ["--clone-target", str(clone_target)]
        print(
            f"msa_merge: WARN {len(stale)} leftover preview files "
            f"({sum(found.size for found in stale)} bytes) in {directory}\n"
            f"  預覽: cd {shlex.quote(str(root))} && {shlex.join(command)}\n"
            f"  清除: 在上面的指令後面加 --execute, 並在終端機輸入 y",
            file=sys.stderr,
        )
    except Exception as exc:
        print(f"msa_merge: WARN leftover preview check failed: {exc}", file=sys.stderr)


def _delete_confirmed_preview(directory: Path, confirmed: _PreviewFile) -> bool:
    """Re-verify one confirmed file under the writer lock, then unlink it."""
    now = next(
        (
            found
            for found in _inspect_previews(directory, locked_database=confirmed.database)
            if found.path == confirmed.path
        ),
        None,
    )
    if now is None:
        print(f"SKIPPED {confirmed.path}: no longer present")
    elif not now.stale:
        print(f"SKIPPED {confirmed.path}: {now.reason}")
    elif now.identity != confirmed.identity:
        print(f"SKIPPED {confirmed.path}: replaced after confirmation")
    else:
        try:
            confirmed.path.unlink()
        except OSError as exc:
            print(f"FAILED {confirmed.path}: {exc}")
        else:
            print(f"DELETED {confirmed.path}")
            return True
    return False


def _clean_stale_previews(*, execute: bool, clone_target: Path | None) -> int:
    """List leftover previews; with ``execute``, delete them after a typed ``y``."""
    root = canonical_project_root()
    directory = (
        root / "data" / "databases"
        if clone_target is None
        else _validated_clone_target(clone_target, root).parent
    )
    previews = _inspect_previews(directory)
    print(f"Directory: {directory}")
    for found in previews:
        verdict = "STALE" if found.stale else "KEEP"
        print(f"{verdict} {found.path} ({found.size} bytes): {found.reason}")
    stale = [found for found in previews if found.stale]
    print(f"Stale preview files: {len(stale)}, {sum(found.size for found in stale)} bytes")
    if not execute:
        print("Preview only; nothing was deleted.")
        return 0
    if not stale:
        return 0
    if confirm_owner_write(
        f"Delete these {len(stale)} files? [y/N] ",
        notification_message=notification_text(0, 0),
    ) != "y":
        print("Cancelled")
        return 1
    failed = 0
    with _interrupt_to_exception():
        for database in sorted({found.database for found in stale}):
            selected = [found for found in stale if found.database == database]
            try:
                with _acquire_writer_lock(directory / database):
                    for found in selected:
                        failed += not _delete_confirmed_preview(directory, found)
            except PermissionError as exc:
                for found in selected:
                    print(f"SKIPPED {found.path}: {exc}")
                failed += len(selected)
    return 1 if failed else 0


def _preview_atomic_import(
    source: Path,
    target: Path,
    evidence_directory: Path,
    *,
    selection_bounds: dict[str, int],
    stage_run_ids: set[str],
    target_before_rows: dict[str, int] | None = None,
    preview_path: Path | None = None,
) -> tuple[dict[str, Any], ActivationPlan, tuple[tuple[str, str, str, str], ...]]:
    """Simulate the staged import on a temporary APFS clone and plan stage activations."""
    if preview_path is None:
        preview_path = target.parent / _atomic_preview_name(target.name)
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _clonefile(target, preview_path)
        os.chmod(preview_path, 0o600)
        with (
            closing(_readonly(source)) as stage,
            closing(sqlite3.connect(preview_path)) as preview,
        ):
            configure_cache(preview)
            # This clone is disposable and is always removed in the finally
            # block. A rollback journal would duplicate changed pages during
            # the simulation without protecting any durable data.
            preview.execute("PRAGMA journal_mode=OFF")
            preview.execute("PRAGMA foreign_keys=ON")
            stage.execute("BEGIN")
            preview.execute("BEGIN IMMEDIATE")
            total_rows = sum(_table_count(stage, table) for table in _MERGE_TABLES)
            reporter = ProgressReporter("atomic import preview", total_rows)
            reporter.attach(preview)
            try:
                if target_before_rows is None:
                    target_before_rows = {
                        table: _table_count(preview, table) for table in _MERGE_TABLES
                    }
                source_rows = {table: _table_count(stage, table) for table in _MERGE_TABLES}
                additions: dict[str, int] = {}
                skips: dict[str, int] = {}
                cell_identity_map: dict[str, str] = {}
                for table in _MERGE_TABLES:
                    additions[table], skips[table] = _copy_stage_rows(
                        stage, preview, table, cell_identity_map
                    )
                all_candidates = plan_single_version_activations(
                    preview, evidence_directory, selection_bounds=selection_bounds
                )
                plan = plan_single_version_activations(
                    preview,
                    evidence_directory,
                    selection_bounds=selection_bounds,
                    eligible_run_ids=stage_run_ids,
                )
                planned_cohorts = {candidate.cohort_key for candidate in plan.candidates}
                pending_outside_stage = tuple(
                    (*candidate.cohort_key, candidate.run_id)
                    for candidate in all_candidates.candidates
                    if candidate.run_id not in stage_run_ids
                    and candidate.cohort_key not in planned_cohorts
                )
                result = {
                    "source_rows": source_rows,
                    "target_before_rows": dict(target_before_rows),
                    "target_after_rows": {
                        table: target_before_rows[table] + additions[table]
                        for table in _MERGE_TABLES
                    },
                    "added_rows": additions,
                    "skipped_rows": skips,
                    "added_total": sum(additions.values()),
                    "skipped_total": sum(skips.values()),
                }
            finally:
                reporter.close()
                preview.rollback()
        return result, plan, pending_outside_stage
    except (MergeInterrupted, KeyboardInterrupt):
        interrupt_cleanup_notice()
        raise
    finally:
        # A first SIGHUP/SIGTERM arriving here is delivered only after the files are gone.
        mask = signal.pthread_sigmask(
            signal.SIG_BLOCK, {signal.SIGHUP, signal.SIGTERM, signal.SIGINT}
        )
        try:
            for suffix in ("", "-journal", "-wal", "-shm"):
                artifact = Path(f"{preview_path}{suffix}")
                if artifact.is_file() or artifact.is_symlink():
                    artifact.unlink()
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)


@contextmanager
def _committed_atomic_import_preview(
    source: Path,
    target: Path,
    evidence_directory: Path,
    manifest: dict[str, Any],
    stage_hash: str,
    *,
    selection_bounds: dict[str, int],
    stage_run_ids: set[str],
    target_before_rows: dict[str, int],
    allow_identical_overlap: bool,
    clone_only: bool,
    target_before_sha256: str,
) -> Generator[
    tuple[Path, dict[str, Any], ActivationPlan, tuple[tuple[str, str, str, str], ...]]
]:
    """Keep one fully imported preview alive until its caller finishes with it."""
    preview_path = target.parent / _atomic_preview_name(target.name)
    recovery = _promotion_recovery_marker(target)
    if recovery.parent.is_symlink():
        raise ValueError("recovery directory is a symlink")
    recovery.parent.mkdir(parents=True, exist_ok=True)
    preparation = recovery.with_name(f"{recovery.name}.preparing-{uuid.uuid4().hex}.json")
    try:
        with preparation.open("x", encoding="utf-8") as stream:
            json.dump(
                {"target": str(target), "preview": str(preview_path),
                 "before_sha256": target_before_sha256, "creator_pid": os.getpid()},
                stream, sort_keys=True,
            )
            stream.flush()
            os.fsync(stream.fileno())
        _clonefile(target, preview_path)
        os.chmod(preview_path, 0o600)
        with closing(sqlite3.connect(preview_path)) as preview:
            configure_cache(preview)
            preview.execute("PRAGMA journal_mode=OFF")
            preview.execute("PRAGMA foreign_keys=ON")
            preview.execute("BEGIN IMMEDIATE")
            try:
                result = _import_stage_from_snapshot(
                    source,
                    preview_path,
                    manifest,
                    stage_hash,
                    target_before_rows,
                    transaction=lambda: nullcontext(preview),
                    allow_identical_overlap=allow_identical_overlap,
                )
                all_candidates = plan_single_version_activations(
                    preview, evidence_directory, selection_bounds=selection_bounds
                )
                plan = plan_single_version_activations(
                    preview,
                    evidence_directory,
                    selection_bounds=selection_bounds,
                    eligible_run_ids=stage_run_ids,
                )
                planned_cohorts = {candidate.cohort_key for candidate in plan.candidates}
                pending = tuple(
                    (*candidate.cohort_key, candidate.run_id)
                    for candidate in all_candidates.candidates
                    if candidate.run_id not in stage_run_ids
                    and candidate.cohort_key not in planned_cohorts
                )
                preview.commit()
            except BaseException:
                preview.rollback()
                raise
        _readback(source, preview_path, manifest, result, clone_only, allow_identical_overlap)
        yield preview_path, result, plan, pending
    finally:
        mask = signal.pthread_sigmask(
            signal.SIG_BLOCK, {signal.SIGHUP, signal.SIGTERM, signal.SIGINT}
        )
        try:
            marker = _promotion_recovery_marker(target)
            if not marker.exists() and not marker.is_symlink():
                for suffix in ("", "-journal", "-wal", "-shm"):
                    artifact = Path(f"{preview_path}{suffix}")
                    if artifact.is_file() or artifact.is_symlink():
                        artifact.unlink()
            if preparation.is_file() and not preparation.is_symlink():
                preparation.unlink()
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _merge_and_activate_single_version_cohorts(
    source_arg: Path,
    *,
    execute: bool,
    clone_target: Path | None,
    allow_identical_overlap: bool,
    accept_activated_holds: bool,
    promote_preview: bool = False,
    preview_observer: Callable[[dict[str, Any]], None] | None = None,
    confirmation: Callable[[dict[str, Any]], bool] | None = None,
    allow_source_mismatch: tuple[str, ...] = (),
    allow_zero_rank_strategies: tuple[str, ...] = (),
    backup_path: Path | None = None,
    defer_full_integrity_check: bool = False,
    defer_source_cleanup: bool = False,
    batch_run_id: str | None = None,
    batch_record_observer: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """Lease ordinary writes before preflight; preserve preview promotion semantics."""
    batch_mode = (
        preview_observer is not None
        or confirmation is not None
        or backup_path is not None
        or defer_full_integrity_check
        or defer_source_cleanup
        or batch_run_id is not None
    )
    if (defer_full_integrity_check or defer_source_cleanup) and (
        not execute
        or confirmation is None
        or backup_path is None
        or promote_preview
        or not batch_run_id
    ):
        raise ValueError(
            "deferred batch integrity check requires execute=True, confirmation, "
            "backup_path, batch_run_id, and non-promote_preview mode"
        )
    if promote_preview and batch_mode:
        raise ValueError("preview promotion does not support the import queue")
    if not execute or promote_preview:
        with ExitStack() as cleanup:
            return _merge_and_activate_single_version_cohorts_impl(
                source_arg,
                execute=execute,
                clone_target=clone_target,
                allow_identical_overlap=allow_identical_overlap,
                accept_activated_holds=accept_activated_holds,
                preview_observer=preview_observer,
                confirmation=confirmation,
                allow_source_mismatch=allow_source_mismatch,
                allow_zero_rank_strategies=allow_zero_rank_strategies,
                backup_path=backup_path,
                promote_preview=promote_preview,
                cleanup=cleanup,
                defer_full_integrity_check=defer_full_integrity_check,
                defer_source_cleanup=defer_source_cleanup,
                batch_run_id=batch_run_id,
                batch_record_observer=batch_record_observer,
            )

    root = canonical_project_root()
    source = _resolve_stage_source(source_arg)
    target = (
        _registered_backfill_database()
        if clone_target is None
        else _validated_clone_target(clone_target, root)
    )
    require_project_database_write_ready(target)
    estimate = estimate_stage(
        source,
        target,
        floor_bytes=clone_space_requirement(source.stat().st_size),
    )
    backup_directory = (
        root / "data" / "databases" / "backups" if clone_target is None else target.parent
    )
    approved_backup = backup_path or backup_directory / (
        f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3"
    )
    if (
        approved_backup.parent != backup_directory
        or approved_backup.exists()
        or approved_backup.is_symlink()
    ):
        raise ValueError("approved backup path is outside the target backup directory or exists")
    preview = root / ".task-data" / "_scratch" / _atomic_preview_name(target.name)
    lease_paths = (preview, approved_backup, Path(f"{target}-journal"))
    with import_space_lease(
        estimate,
        lease_root(root),
        paths=lease_paths,
        wait_on_capacity=True,
    ) as space_code:
        return _merge_and_activate_single_version_cohorts_impl(
            source_arg,
            execute=execute,
            clone_target=clone_target,
            allow_identical_overlap=allow_identical_overlap,
            accept_activated_holds=accept_activated_holds,
            preview_observer=preview_observer,
            confirmation=confirmation,
            allow_source_mismatch=allow_source_mismatch,
            allow_zero_rank_strategies=allow_zero_rank_strategies,
            space_code=space_code,
            backup_path=approved_backup,
            preview_path=preview,
            defer_full_integrity_check=defer_full_integrity_check,
            defer_source_cleanup=defer_source_cleanup,
            batch_run_id=batch_run_id,
            batch_record_observer=batch_record_observer,
        )


def _merge_and_activate_single_version_cohorts_impl(
    source_arg: Path,
    *,
    execute: bool,
    clone_target: Path | None,
    allow_identical_overlap: bool,
    accept_activated_holds: bool,
    preview_observer: Callable[[dict[str, Any]], None] | None = None,
    confirmation: Callable[[dict[str, Any]], bool] | None = None,
    allow_source_mismatch: tuple[str, ...] = (),
    allow_zero_rank_strategies: tuple[str, ...] = (),
    space_code: str | None = None,
    backup_path: Path | None = None,
    preview_path: Path | None = None,
    promote_preview: bool = False,
    cleanup: ExitStack | None = None,
    defer_full_integrity_check: bool = False,
    defer_source_cleanup: bool = False,
    batch_run_id: str | None = None,
    batch_record_observer: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """Merge one stage and activate its eligible single-version cohorts atomically."""
    root = canonical_project_root()
    parity_registry, parity_sha256 = _source_parity_registry_snapshot()
    registry = verify_registry(root)
    if registry.status != "OK":
        raise ValueError(f"registry verification is {registry.status}")
    if clone_target is None:
        target = _registered_backfill_database()
    else:
        target = _validated_clone_target(clone_target, root)
    if clone_target is not None and target == _registered_backfill_database():
        raise ValueError("--clone-target must not name the registered formal database")
    scratch_root = root / ".task-data" / "_scratch"
    lock_directory = (
        scratch_root / "msa-merge-writer-locks" if scratch_root.is_dir() else None
    )
    import_lock = writer_lock(target, lock_directory) if execute else None
    assert not execute or import_lock is not None
    require_project_database_write_ready(target)
    recovery_directory = (
        root / "data" / "databases" / "locks" if clone_target is None else target.parent
    )
    lease = recovery_directory / f"{target.name}.lease.json"
    if execute:
        _check_recovery_needed(target, lease, allowed_batch_run_id=batch_run_id)

    source = _resolve_stage_source(source_arg)
    if source == target:
        raise ValueError("stage and target must differ")
    if _is_repair_delta_source(source):
        raise ValueError("atomic merge and activation requires a versioned replay stage")
    manifest_path = source.parent / "MERGE_PENDING.json"
    manifest, stage_hash, manifest_hash = _stage_info(source, manifest_path)
    _verify_store_commit(manifest["store_commit"])
    stage_size = source.stat().st_size
    estimate = estimate_stage(
        source, target, floor_bytes=clone_space_requirement(stage_size),
        promote_preview=promote_preview,
    )
    space_root = lease_root(root)
    initial_space_report = _require_import_space(
        estimate,
        target,
        space_root,
        label="APFS clone-backed preview",
        own_code=space_code,
        preview_passed=False,
        paths=tuple(path for path in (preview_path, backup_path) if path is not None),
    )

    overlap_summary = _check_target(target, source, allow_identical_overlap=allow_identical_overlap)
    activated_holds = _activated_holds(target, source)
    bounds = {
        lottery: cast(int, draw_upper_bound(lottery, DrawReadMode.EXPERIMENT))
        for lottery in ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
    }
    evidence_directory = (
        root / ".task-data" / "_scratch" / "replay-lineage-activation-evidence"
        if clone_target is None
        else target.parent / "lineage-evidence"
    )
    stage_run_ids = set(cast(list[str], manifest["run_ids"]))
    read_tracker = WholeDbReadTracker() if execute and not promote_preview else None
    changelog_path = _default_changelog_path(target, clone_target=clone_target)
    if execute:
        _announce_pre_confirmation_check()
    if not execute:
        prepared_target_snapshot = None
    elif _accepts_read_tracker(_prepare_import_target):
        prepared_target_snapshot = _prepare_import_target(
            target,
            check_foreign_keys=promote_preview,
            changelog_path=None if promote_preview else changelog_path,
            writer_lock_held=bool(not promote_preview and import_lock is not None),
            tracker=read_tracker,
            allow_changelog_reuse=not promote_preview,
        )
    else:
        prepared_target_snapshot = _prepare_import_target(
            target, check_foreign_keys=promote_preview
        )
    if prepared_target_snapshot is None:
        with closing(_readonly(target)) as connection:
            connection.execute("BEGIN")
            target_before_rows = {
                table: _table_count(connection, table) for table in _MERGE_TABLES
            }
    else:
        target_before_rows = prepared_target_snapshot.rows
    preview_space_code: str | None = None
    preview_before_confirmation_sha256: str | None = None
    raw_predicted_plan: ActivationPlan
    if promote_preview:
        assert cleanup is not None
        preview_space_code = cleanup.enter_context(import_space_lease(estimate, space_root))
        preview_result = cleanup.enter_context(
            _committed_atomic_import_preview(
                source, target, evidence_directory, manifest, stage_hash,
                selection_bounds=bounds, stage_run_ids=stage_run_ids,
                target_before_rows=target_before_rows,
                allow_identical_overlap=allow_identical_overlap,
                clone_only=clone_target is not None,
                target_before_sha256=(
                    prepared_target_snapshot.sha256
                    if prepared_target_snapshot is not None else _sha256(target)
                ),
            )
        )
        preview_path, predicted_result, raw_predicted_plan, predicted_pending = preview_result
        preview_before_confirmation_sha256 = _sha256(preview_path)
        if (
            prepared_target_snapshot is not None
            and _sha256(target) != prepared_target_snapshot.sha256
        ):
            raise ValueError("target changed during preview")
        if source_database_hash(source) != stage_hash or _sha256(manifest_path) != manifest_hash:
            raise ValueError("stage or manifest changed during preview")
    else:
        with _interrupt_to_exception():
            predicted_result, raw_predicted_plan, predicted_pending = _preview_atomic_import(
                source,
                target,
                evidence_directory,
                selection_bounds=bounds,
                stage_run_ids=stage_run_ids,
                target_before_rows=target_before_rows,
                preview_path=preview_path,
            )
    predicted_plan, source_parity_guard = _guard_source_parity_plan(
        raw_predicted_plan,
        parity_registry,
        allow_names=allow_source_mismatch,
        batch=True,
    )

    print(f"Target: {target}")
    print(f"Stage: {source}")
    print(f"Predicted import counts: {json.dumps(predicted_result, sort_keys=True)}")
    print("Predicted post-import activation plan:")
    _print_activation_plan(predicted_plan)
    _print_source_parity_guard(source_parity_guard)
    for lottery_type, strategy_id, strategy_version, run_id in predicted_pending:
        print(f"PENDING_OUTSIDE_STAGE {lottery_type}|{strategy_id}|{strategy_version}|run={run_id}")
    if activated_holds:
        for line in format_activated_holds(activated_holds):
            print(line)
        held_cohorts = held_cohort_count(activated_holds)
        if not accept_activated_holds:
            raise ValueError(
                f"refusing to merge: {held_cohorts} cohorts that already have lineage "
                "decisions would get execution versions outside their explicit chain, "
                "and the official ranking would hold them; extend their lineage chain "
                f"first, or rerun with {ACCEPT_ACTIVATED_HOLDS_FLAG} to accept the holds"
            )
        print(
            f"{ACCEPT_ACTIVATED_HOLDS_FLAG}: these {held_cohorts} cohorts will be held "
            "from the official ranking until their lineage chain covers the new versions"
        )
    else:
        print("WOULD_HOLD total: 0 cohorts, 0 execution versions")
    print(
        (initial_space_report if promote_preview else _require_import_space(
            estimate,
            target,
            space_root,
            label="APFS clone-backed import",
            own_code=space_code,
            preview_passed=True,
            paths=tuple(path for path in (preview_path, backup_path) if path is not None),
        ))
        + "; APFS clonefile is required"
    )
    if execute and (
        prepared_target_snapshot is None
        or (
            _sha256(target) != prepared_target_snapshot.sha256
            if promote_preview
            else not verify_file_unchanged(
                target,
                expected_sha256=prepared_target_snapshot.sha256,
                expected_identity=prepared_target_snapshot.file_identity,
                writer_lock_held=import_lock is not None,
                phase="pre_confirmation",
                step="pre_confirmation_after_space_wait",
                tracker=read_tracker,
                hash_file=_sha256,
            )
        )
        or source_database_hash(source) != stage_hash
        or _sha256(manifest_path) != manifest_hash
    ):
        raise ValueError("target, stage or manifest changed while waiting for space")
    backup_directory = (
        root / "data" / "databases" / "backups" if clone_target is None else target.parent
    )
    if backup_path is not None and (
        backup_path.parent != backup_directory
        or backup_path.exists()
        or backup_path.is_symlink()
    ):
        raise ValueError("approved backup path is outside the target backup directory or exists")
    ranks = _inspect_source_rank(source)
    ranks = apply_activated_holds(ranks, activated_holds)
    for line in format_rank_report(ranks):
        print(line)
    accepted_zero_rank = require_named_zero_rank_exceptions(ranks, allow_zero_rank_strategies)
    approval = json.loads(json.dumps({
        "source": str(source),
        "stage_sha256": stage_hash,
        "manifest_sha256": manifest_hash,
        "cells": estimate.cells,
        "tickets": estimate.tickets,
        "activation": _activation_plan_identity(predicted_plan)[0],
        "backup_path": str(backup_path) if backup_path is not None else None,
        "accepted_zero_rank_strategies": accepted_zero_rank,
        "full_rank": rank_approval(ranks),
    }, sort_keys=True))
    if preview_observer is not None:
        preview_observer(approval)
    if preview_observer is None and confirmation is None:
        print(
            ("預覽完成，等你輸入 y；按 y 後會驗證並將預覽換上，保留舊庫作備份。"  # noqa: RUF001
             if promote_preview else
             "預覽完成，等你輸入 y；按 y 後會再次預覽、建立備份、匯入資料、驗證並寫入異動紀錄。"),  # noqa: RUF001
            file=sys.stderr,
            flush=True,
        )
    if not execute:
        print("Preview only; no database or evidence files were written.")
        return 0
    if not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1

    backup = backup_path or backup_directory / (
        f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3"
    )
    print(f"Backup: {backup}")
    confirmed = (
        confirmation(approval)
        if confirmation is not None
        else confirm_owner_write(
            "Continue? [y/N] ",
            notification_message=notification_text(
                len(manifest.get("strategies", [])),
                manifest.get("table_rows", {}).get("replay_backfill_cells", 0),
            ),
        ) == "y"
    )
    if not confirmed:
        print("Cancelled")
        return 1

    held_space_code = preview_space_code if promote_preview else space_code
    write_space_lease = (
        nullcontext(held_space_code)
        if held_space_code is not None
        else import_space_lease(estimate, space_root)
    )
    with (
        _interrupt_to_exception(),
        write_space_lease as active_space_code,
        _lease(lease, str(manifest["task_id"])),
        _acquire_writer_lock(target),
    ):
        # _lease above has just created this task's lease. Its exclusive
        # creation already rejected a pre-existing lease; passing it here
        # would reject our own lease before any import work can begin.
        _check_recovery_needed(target, allowed_batch_run_id=batch_run_id)
        if promote_preview:
            assert cleanup is not None
            if any(Path(f"{target}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
                raise ValueError("target has SQLite sidecars after confirmation")
            target_guard = cleanup.enter_context(
                closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, timeout=5))
            )
            if target_guard.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise ValueError("preview promotion requires DELETE journal mode")
            target_guard.execute("BEGIN IMMEDIATE")
            if any(Path(f"{target}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
                raise ValueError("target acquired SQLite sidecars after confirmation")
        if not promote_preview:
            _require_import_space(
                estimate,
                target,
                space_root,
                label="APFS clone-backed import after acquiring the writer lock",
                own_code=active_space_code,
                preview_passed=True,
                paths=tuple(path for path in (preview_path, backup) if path is not None),
                wait_if_insufficient=False,
            )
        verified = verify_registry(root)
        if verified.status != "OK" or verified.registry_sha256 != registry.registry_sha256:
            raise ValueError("registry changed after confirmation")
        require_project_database_write_ready(target)
        if source_database_hash(source) != stage_hash or _sha256(manifest_path) != manifest_hash:
            raise ValueError("stage or manifest changed after confirmation")
        locked_overlap = _check_target(
            target, source, allow_identical_overlap=allow_identical_overlap
        )
        if locked_overlap != overlap_summary:
            raise ValueError("stage overlap changed after confirmation")
        if _activated_holds(target, source) != activated_holds:
            raise ValueError("activated cohort holds changed after confirmation")
        if promote_preview:
            assert preview_path is not None and prepared_target_snapshot is not None
            _verify_source_parity_snapshot(parity_registry, parity_sha256)
            if _sha256(target) != prepared_target_snapshot.sha256:
                raise ValueError("target changed after confirmation")
            if _sha256(preview_path) != preview_before_confirmation_sha256:
                raise ValueError("preview changed after confirmation")
            evidence_directory_existed = evidence_directory.exists()
            preexisting_evidence = {
                candidate.source_path
                for candidate in predicted_plan.candidates
                if candidate.source_path.exists()
            }
            try:
                store = SQLiteBackfillStore(preview_path)
                with store._open_connection(preview_path, write=True) as connection:
                    configure_cache(connection)
                    recorded = record_single_version_activations(
                        connection,
                        evidence_directory,
                        decision_actor="msa_merge",
                        selection_bounds=bounds,
                        eligible_run_ids=stage_run_ids,
                        select=lambda fresh: _guard_source_parity_plan(
                            fresh,
                            parity_registry,
                            allow_names=allow_source_mismatch,
                            batch=True,
                        )[0],
                    )
                    if _activation_plan_identity(recorded) != _activation_plan_identity(
                        predicted_plan
                    ):
                        raise ValueError("ACTIVATE readback differs from the approved plan")
                _readback(
                    source, preview_path, manifest, predicted_result,
                    clone_target is not None, allow_identical_overlap,
                )
                _verify_target_integrity(preview_path)
                integrity = verify_database_integrity(preview_path)
                if (
                    source_database_hash(source) != stage_hash
                    or _sha256(manifest_path) != manifest_hash
                    or _sha256(target) != prepared_target_snapshot.sha256
                ):
                    raise ValueError("target, stage or manifest changed before replacement")
                verified = verify_registry(root)
                if verified.status != "OK" or verified.registry_sha256 != registry.registry_sha256:
                    raise ValueError("registry changed before replacement")
                record: dict[str, Any] = {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "task_id": manifest["task_id"],
                    "operation": "merge_and_activate_single_version_cohorts",
                    "target": str(target),
                    "before_sha256": prepared_target_snapshot.sha256,
                    "after_sha256": integrity.database_sha256,
                    "backup": str(backup),
                    "backup_kind": "atomic_exchange",
                    "stage": str(source),
                    "stage_sha256": stage_hash,
                    "stage_size": source.stat().st_size,
                    "manifest": str(manifest_path),
                    "manifest_sha256": manifest_hash,
                    "manifest_size": manifest_path.stat().st_size,
                    "run_ids": manifest["run_ids"],
                    "counts": predicted_result,
                    "added_rows": predicted_result["added_rows"],
                    "skipped_rows": predicted_result["skipped_rows"],
                    "overlap_summary": overlap_summary,
                    "activated_cohorts": len(recorded.candidates),
                    "multi_version_cohorts_not_activated": len(recorded.multi_version_cohorts),
                    "activation_skipped_cohorts": len(recorded.skipped),
                    "authorization": "interactive terminal confirmation",
                    "source_parity_skipped": source_parity_guard.skipped_keys,
                    "source_parity_allowed": source_parity_guard.allowed_keys,
                    "accepted_zero_rank_strategies": accepted_zero_rank,
                }
                if activated_holds:
                    record["accepted_activated_holds"] = [
                        "|".join(hold) for hold in activated_holds
                    ]
                log_path = (
                    root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
                    if clone_target is None else target.parent / "clone-merge-changelog.jsonl"
                )

                def append_verified_record() -> None:
                    if (
                        source_database_hash(source) != stage_hash
                        or _sha256(manifest_path) != manifest_hash
                    ):
                        raise ValueError("stage or manifest changed before changelog")
                    final_registry = verify_registry(root)
                    if (
                        final_registry.status != "OK"
                        or final_registry.registry_sha256 != registry.registry_sha256
                    ):
                        raise ValueError("registry changed before changelog")
                    _verify_source_parity_snapshot(parity_registry, parity_sha256)
                    _append_log(log_path, record)

                if backup.parent.is_symlink():
                    raise ValueError("backup directory is a symlink")
                _verify_source_parity_snapshot(parity_registry, parity_sha256)
                backup.parent.mkdir(parents=True, exist_ok=True)
                marker = _promotion_recovery_marker(target)
                if marker.parent.is_symlink():
                    raise ValueError("recovery directory is a symlink")
                marker.parent.mkdir(parents=True, exist_ok=True)
                promote_preview_with_backup(
                    target, preview_path, backup,
                    marker,
                    original_sha256=prepared_target_snapshot.sha256,
                    preview_sha256=integrity.database_sha256,
                    record=append_verified_record,
                )
            except BaseException:
                if _sha256(target) == prepared_target_snapshot.sha256:
                    for candidate in predicted_plan.candidates:
                        evidence_path = candidate.source_path
                        if evidence_path in preexisting_evidence:
                            continue
                        if (
                            evidence_path.is_file()
                            and not evidence_path.is_symlink()
                            and evidence_path.read_bytes() == candidate.manifest_bytes
                        ):
                            evidence_path.unlink()
                    if not evidence_directory_existed:
                        with suppress(OSError):
                            evidence_directory.rmdir()
                raise
            if clone_target is None:
                source.unlink()
                manifest_path.unlink()
            print(
                "Merged and activated single-version cohorts using verified preview; "
                f"added: {json.dumps(predicted_result['added_rows'])}; "
                f"activated: {len(recorded.candidates)}; backup: {backup} (atomic exchange)"
            )
            print(completion_note(estimate, backup))
            print(
                "既有 SQLite 讀取交易會繼續看到舊庫；請結束長期持有的連線並重新開啟。"  # noqa: RUF001
            )
            _post_merge_reclaim_hint(root)
            return 0
        _verify_source_parity_snapshot(parity_registry, parity_sha256)
        locked_result, raw_locked_plan, locked_pending = _preview_atomic_import(
            source,
            target,
            evidence_directory,
            selection_bounds=bounds,
            stage_run_ids=stage_run_ids,
            target_before_rows=target_before_rows,
        )
        locked_plan, locked_guard = _guard_source_parity_plan(
            raw_locked_plan,
            parity_registry,
            allow_names=allow_source_mismatch,
            batch=True,
        )
        if (
            _activation_plan_identity(locked_plan) != _activation_plan_identity(predicted_plan)
            or locked_guard != source_parity_guard
            or locked_result != predicted_result
            or locked_pending != predicted_pending
        ):
            raise ValueError("import or activation plan changed after confirmation")
        if prepared_target_snapshot is None or not verify_file_unchanged(
            target,
            expected_sha256=prepared_target_snapshot.sha256,
            expected_identity=prepared_target_snapshot.file_identity,
            writer_lock_held=import_lock is not None,
            phase="post_confirmation",
            step="post_confirmation_after_locked_preview",
            tracker=read_tracker,
            hash_file=_sha256,
        ):
            raise ValueError("target changed after confirmation")
        _require_import_space(
            estimate,
            target,
            space_root,
            label="APFS clone-backed import after the locked preview",
            own_code=active_space_code,
            preview_passed=True,
            paths=tuple(path for path in (preview_path, backup) if path is not None),
            wait_if_insufficient=False,
        )

        if _accepts_read_tracker(_backup):
            backup_artifact = _backup(
                target,
                backup,
                workload_bytes=source.stat().st_size,
                preserve_failed=clone_target is not None,
                require_clone=True,
                integrity_evidence=prepared_target_snapshot.integrity,
                expected_target_sha256=prepared_target_snapshot.sha256,
                expected_target_identity=prepared_target_snapshot.file_identity,
                writer_lock_held=import_lock is not None,
                tracker=read_tracker,
            )
        else:
            backup_artifact = _backup(
                target,
                backup,
                workload_bytes=source.stat().st_size,
                preserve_failed=clone_target is not None,
                require_clone=True,
                integrity_evidence=prepared_target_snapshot.integrity,
            )
        original_hash = backup_artifact.original_sha256
        if original_hash != prepared_target_snapshot.sha256:
            raise ValueError("backup does not match the approved target snapshot")
        evidence_directory_existed = evidence_directory.exists()
        preexisting_evidence = {
            candidate.source_path
            for candidate in predicted_plan.candidates
            if candidate.source_path.exists()
        }
        try:
            store = SQLiteBackfillStore(target)
            with store._open_connection(target, write=True) as connection:
                configure_cache(connection)
                reporter = ProgressReporter(
                    "final import",
                    sum(cast(int, value) for value in manifest["table_rows"].values()),
                )
                reporter.attach(connection)

                try:
                    result = _import_stage_from_snapshot(
                        source,
                        target,
                        manifest,
                        stage_hash,
                        target_before_rows,
                        transaction=lambda: nullcontext(connection),
                        allow_identical_overlap=allow_identical_overlap,
                    )
                finally:
                    reporter.close()
                recorded = record_single_version_activations(
                    connection,
                    evidence_directory,
                    decision_actor="msa_merge",
                    selection_bounds=bounds,
                    eligible_run_ids=stage_run_ids,
                    select=lambda fresh: _guard_source_parity_plan(
                        fresh,
                        parity_registry,
                        allow_names=allow_source_mismatch,
                        batch=True,
                    )[0],
                )
                if _activation_plan_identity(recorded) != _activation_plan_identity(predicted_plan):
                    raise ValueError("ACTIVATE readback differs from the approved plan")
            _readback(
                source,
                target,
                manifest,
                result,
                clone_target is not None,
                allow_identical_overlap,
            )
            if defer_full_integrity_check:
                _verify_inserted_rows_foreign_keys(source, target)
            else:
                _verify_target_integrity(target)
                if read_tracker is not None:
                    read_tracker.record_read(
                        "post_confirmation",
                        "post_write_integrity",
                        "integrity_check",
                        "full_integrity_check",
                    )
            if (
                source_database_hash(source) != stage_hash
                or _sha256(manifest_path) != manifest_hash
            ):
                raise ValueError("stage or manifest changed before changelog")
            after_hash = _sha256(target)
            if read_tracker is not None:
                read_tracker.record_read(
                    "post_confirmation",
                    "post_write_after_hash",
                    "sha256",
                    "changelog_after_sha256",
                )
            record: dict[str, Any] = {
                "time_utc": datetime.now(UTC).isoformat(),
                "task_id": manifest["task_id"],
                "operation": "merge_and_activate_single_version_cohorts",
                "target": str(target),
                "before_sha256": original_hash,
                "after_sha256": after_hash,
                "backup": str(backup),
                "backup_kind": backup_artifact.kind,
                "stage": str(source),
                "stage_sha256": stage_hash,
                "stage_size": source.stat().st_size,
                "manifest": str(manifest_path),
                "manifest_sha256": manifest_hash,
                "manifest_size": manifest_path.stat().st_size,
                "run_ids": manifest["run_ids"],
                "counts": result,
                "added_rows": result["added_rows"],
                "skipped_rows": result["skipped_rows"],
                "overlap_summary": overlap_summary,
                "activated_cohorts": len(recorded.candidates),
                "multi_version_cohorts_not_activated": len(recorded.multi_version_cohorts),
                "activation_skipped_cohorts": len(recorded.skipped),
                "authorization": "interactive terminal confirmation",
                "source_parity_skipped": source_parity_guard.skipped_keys,
                "source_parity_allowed": source_parity_guard.allowed_keys,
                "accepted_zero_rank_strategies": accepted_zero_rank,
            }
            if defer_full_integrity_check:
                record["integrity_check"] = "deferred"
                record["foreign_key_check"] = "inserted_rows_only"
                record["batch_integrity_check"] = "pending"
                record["batch_run_id"] = batch_run_id
            if activated_holds:
                record["accepted_activated_holds"] = ["|".join(hold) for hold in activated_holds]
            log_path = (
                root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
                if clone_target is None
                else target.parent / "clone-merge-changelog.jsonl"
            )
            _append_log(log_path, record)
            if batch_record_observer is not None:
                created_evidence = [
                    {
                        "path": str(candidate.source_path),
                        "sha256": hashlib.sha256(candidate.manifest_bytes).hexdigest(),
                    }
                    for candidate in predicted_plan.candidates
                    if candidate.source_path not in preexisting_evidence
                ]
                batch_record_observer(
                    {
                        "task_id": str(manifest["task_id"]),
                        "before_sha256": original_hash,
                        "after_sha256": after_hash,
                        "backup": str(backup),
                        "source": str(source),
                        "manifest": str(manifest_path),
                        "stage_sha256": stage_hash,
                        "manifest_sha256": manifest_hash,
                        "created_evidence_files": created_evidence,
                        "evidence_directory": str(evidence_directory),
                        "evidence_directory_existed": evidence_directory_existed,
                    }
                )
        except BaseException:
            _restore(backup, target, original_hash)
            for candidate in predicted_plan.candidates:
                evidence_path = candidate.source_path
                if evidence_path in preexisting_evidence:
                    continue
                if (
                    evidence_path.is_file()
                    and not evidence_path.is_symlink()
                    and evidence_path.read_bytes() == candidate.manifest_bytes
                ):
                    evidence_path.unlink()
            if not evidence_directory_existed:
                with suppress(OSError):
                    evidence_directory.rmdir()
            raise

    if clone_target is None and not defer_source_cleanup:
        source.unlink()
        manifest_path.unlink()
    print(
        "Merged and activated single-version cohorts; "
        f"added: {json.dumps(result['added_rows'])}; "
        f"activated: {len(recorded.candidates)}; "
        f"multi-version cohorts not activated: {len(recorded.multi_version_cohorts)}; "
        f"backup: {backup} ({backup_artifact.kind})"
    )
    print(completion_note(estimate, backup))
    if read_tracker is not None:
        print(read_tracker.format_summary())
    _post_merge_reclaim_hint(root)
    return 0


def _main_impl(argv: list[str] | None = None, *, warn_stale_previews: bool = False) -> int:
    version_status = check_official_tool_version("msa_merge", argv, tool_path=Path(__file__))
    if version_status:
        return version_status
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source", type=Path, help="Stage DB in project scratch")
    mode.add_argument(
        "--recover-check", action="store_true", help="Inspect recovery evidence without writing"
    )
    mode.add_argument(
        "--recover-preview-promotion", action="store_true",
        help="Inspect or recover an interrupted preview promotion with Owner confirmation",
    )
    mode.add_argument(
        "--status", action="store_true", help="Show the latest merge execution status"
    )
    mode.add_argument(
        "--install-lineage-schema",
        action="store_true",
        help="Install only the replay cell and execution lineage schema",
    )
    mode.add_argument(
        "--activate-single-version-cohorts",
        action="store_true",
        help="Preview or record source-backed ACTIVATE decisions for single-version cohorts",
    )
    mode.add_argument(
        "--chain-multi-version-cohorts",
        action="store_true",
        help=(
            "Preview or record lineage chains that keep only each multi-version "
            "cohort's latest complete execution"
        ),
    )
    mode.add_argument(
        "--extend-existing-chains",
        action="store_true",
        help=(
            "Preview or record decisions that extend already-valid execution lineage chains "
            "over newly observed versions"
        ),
    )
    mode.add_argument("--activate-run", help="Explicitly activate the executions in one run")
    mode.add_argument(
        "--clear-stale-lease",
        action="store_true",
        help=(
            "Preview whether a leftover write lease is safe to remove; with --execute, "
            "remove it after confirmation"
        ),
    )
    mode.add_argument(
        "--clean-stale-previews",
        action="store_true",
        help=(
            "List preview clones left behind by an interrupted merge; with --execute, "
            "delete the stale ones after confirmation"
        ),
    )
    parser.add_argument(
        "--terminal-evidence-only",
        action="store_true",
        help=(
            "With --chain-multi-version-cohorts: require complete selection-window evidence "
            "only from each cohort's terminal (latest complete) execution; earlier executions "
            "are retired with identity-only evidence"
        ),
    )
    parser.add_argument(
        "--allow-leading-warmup",
        action="store_true",
        help=(
            "With terminal evidence and named --only-strategy selections: allow trusted, "
            "leading NOT_ELIGIBLE insufficient-history warmup cells"
        ),
    )
    parser.add_argument("--lottery-type", choices=("BIG_LOTTO", "DAILY_539", "POWER_LOTTO"))
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run all applicable merge checks without taking a lease or creating a backup",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Enable the interactive confirmation for a write operation",
    )
    parser.add_argument(
        "--clone-target",
        type=Path,
        help=(
            "Clone-only target under project scratch; never use the registered formal database path"
        ),
    )
    parser.add_argument(
        "--allow-identical-overlap",
        action="store_true",
        help=(
            "With --source: allow six-key cells that already exist in the target only when "
            "every column matches; those rows are skipped and reported. Any differing "
            "overlap is still refused."
        ),
    )
    parser.add_argument(
        ACCEPT_ACTIVATED_HOLDS_FLAG,
        action="store_true",
        help=(
            "With --source: merge even though the stage adds execution versions outside "
            "the explicit lineage chain of cohorts that already have lineage decisions; "
            "the official ranking holds those cohorts until their chain is extended."
        ),
    )
    parser.add_argument(
        TAKE_OVER_LINEAGE_FLAG,
        action="store_true",
        help=(
            "With --source: atomically move every held lineage chain to the stage's runs. "
            "Only leading warm-up cells may be incomplete; any other gap refuses the merge."
        ),
    )
    parser.add_argument(
        "--and-activate-single-version-cohorts",
        action="store_true",
        help=(
            "With --source, atomically import the stage and record source-backed "
            "ACTIVATE decisions for eligible single-version cohorts"
        ),
    )
    parser.add_argument(
        "--promote-preview", action="store_true",
        help="Promote the verified preview after confirmation; retain the old database as backup",
    )
    parser.add_argument(
        "--allow-source-mismatch",
        action="append",
        default=[],
        metavar="NAME",
        help=(
            "With an activation mode, allow one audited DIFFERENT or UNRESOLVED strategy; "
            "repeatable. NAME is a strategy_id or LOTTERY|strategy_id|strategy_version"
        ),
    )
    parser.add_argument(
        "--allow-zero-rank-strategy", action="append", default=[], metavar="NAME",
        help="Repeat for every strategy in a source with zero full-window ranks",
    )
    strategy_choice = parser.add_mutually_exclusive_group()
    for option, meaning in (("--only-strategy", "only these"), ("--exclude-strategy", "all but")):
        strategy_choice.add_argument(
            option,
            action="append",
            default=[],
            metavar="NAME",
            help=(
                f"With --activate-single-version-cohorts: activate {meaning}; repeatable. "
                "NAME is a strategy_id or LOTTERY|strategy_id|strategy_version"
            ),
        )
    args = parser.parse_args(argv)
    if args.allow_zero_rank_strategy and args.source is None:
        parser.error("--allow-zero-rank-strategy requires --source")
    if args.status:
        from tools import msa_import_queue

        print(
            format_merge_status(
                canonical_project_root()
                / ".task-data"
                / "_scratch"
                / "msa_merge_status"
                / "latest.json"
            )
        )
        print(msa_import_queue.format_queue_status())
        return 0
    named_selection_mode = args.activate_single_version_cohorts or (
        args.chain_multi_version_cohorts and args.terminal_evidence_only
    )
    if (args.only_strategy or args.exclude_strategy) and not named_selection_mode:
        parser.error(
            "--only-strategy and --exclude-strategy require "
            "--activate-single-version-cohorts or terminal-evidence chain mode"
        )
    if args.exclude_strategy and args.chain_multi_version_cohorts:
        parser.error("--exclude-strategy is only available with --activate-single-version-cohorts")
    if args.clear_stale_lease and args.check:
        parser.error("--clear-stale-lease cannot be combined with --check")
    if args.clone_target is not None and args.check and args.source is not None:
        parser.error("--check --source checks the registered target; omit --clone-target")
    if args.allow_identical_overlap and args.source is None:
        parser.error("--allow-identical-overlap applies only to --source merges")
    if args.accept_activated_holds and args.source is None:
        parser.error(f"{ACCEPT_ACTIVATED_HOLDS_FLAG} applies only to --source merges")
    if args.take_over_lineage:
        if args.source is None:
            parser.error(f"{TAKE_OVER_LINEAGE_FLAG} applies only to --source merges")
        if (
            args.accept_activated_holds
            or args.allow_identical_overlap
            or args.and_activate_single_version_cohorts
        ):
            parser.error(
                f"{TAKE_OVER_LINEAGE_FLAG} cannot be combined with "
                f"{ACCEPT_ACTIVATED_HOLDS_FLAG}, --allow-identical-overlap or "
                "--and-activate-single-version-cohorts"
            )
    if args.and_activate_single_version_cohorts and args.source is None:
        parser.error("--and-activate-single-version-cohorts requires --source")
    if args.promote_preview and not args.and_activate_single_version_cohorts:
        parser.error("--promote-preview requires --and-activate-single-version-cohorts")
    if args.allow_source_mismatch and not (
        args.activate_single_version_cohorts
        or args.chain_multi_version_cohorts
        or args.activate_run
        or args.and_activate_single_version_cohorts
        or args.extend_existing_chains
        or args.take_over_lineage
    ):
        parser.error("--allow-source-mismatch requires an activation mode")
    if args.terminal_evidence_only and not args.chain_multi_version_cohorts:
        parser.error("--terminal-evidence-only requires --chain-multi-version-cohorts")
    if args.allow_leading_warmup and not args.terminal_evidence_only:
        parser.error("--allow-leading-warmup requires --terminal-evidence-only")
    if args.allow_leading_warmup and not args.only_strategy:
        parser.error("--allow-leading-warmup requires at least one --only-strategy NAME")
    cohort_mode = (
        args.activate_single_version_cohorts
        or args.chain_multi_version_cohorts
        or args.extend_existing_chains
    )
    clone_target_mode = (
        args.source is not None
        or args.recover_check
        or args.recover_preview_promotion
        or args.install_lineage_schema
        or cohort_mode
        or bool(args.activate_run)
        or args.clean_stale_previews
        or args.clear_stale_lease
    )
    if args.clone_target is not None and not clone_target_mode:
        parser.error("--clone-target requires a database operation")
    if args.execute and not (
        args.activate_single_version_cohorts
        or args.chain_multi_version_cohorts
        or args.extend_existing_chains
        or args.activate_run
        or args.and_activate_single_version_cohorts
        or args.clean_stale_previews
        or args.recover_preview_promotion
        or args.clear_stale_lease
        or args.source is not None
    ):
        parser.error("--execute requires an activation mode or --clean-stale-previews")
    if bool(args.activate_run) != bool(args.lottery_type):
        parser.error("--activate-run and --lottery-type must be supplied together")
    if args.check and args.execute:
        parser.error("--check and --execute cannot be combined")
    if argv is None and args.check:
        required_gib = 3.0
        if args.source is not None and args.source.expanduser().resolve(strict=False).is_file():
            try:
                required_gib = _source_preflight_required_bytes(
                    args.source,
                    args.clone_target,
                ) / 1024**3
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                print(f"msa_merge: insufficient or unknown preflight space: {exc}", file=sys.stderr)
                return 1
        with require_space_before_queue(required_gib, failure_code=1):
            queued = maybe_exec_under_slot(
                "msa-merge-check",
                [sys.executable, "-B", str(Path(__file__).resolve()), *sys.argv[1:]],
            )
        if queued is not None:
            return queued
    if args.clean_stale_previews:
        if args.check:
            parser.error("--clean-stale-previews cannot be combined with --check")
        if args.execute:
            if not sys.stdin.isatty():
                print("interactive terminal confirmation is required", file=sys.stderr)
                return 1
            freshness_status = check_main_freshness("msa_merge", argv)
            if freshness_status:
                return freshness_status
        try:
            return _clean_stale_previews(execute=args.execute, clone_target=args.clone_target)
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if warn_stale_previews:
        _warn_stale_previews(args.clone_target)
    if args.recover_preview_promotion:
        if args.check:
            parser.error("--recover-preview-promotion cannot be combined with --check")
        try:
            root = canonical_project_root()
            target = _recovery_target(args.clone_target, root)
            directory = root / "data" / "databases" if args.clone_target is None else target.parent
            locks = directory / "locks" if args.clone_target is None else directory
            log = directory / (
                "MERGE_CHANGELOG.jsonl"
                if args.clone_target is None else "clone-merge-changelog.jsonl"
            )
            if args.execute:
                freshness_status = check_main_freshness("msa_merge", argv)
                if freshness_status:
                    return freshness_status
            return _recover_promotion(
                target, locks / f"{target.name}.lease.json", log, execute=args.execute
            )
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if args.recover_check:
        if args.check or args.execute:
            parser.error("--recover-check cannot be combined with --check or --execute")
        try:
            root = canonical_project_root()
            target = _recovery_target(args.clone_target, root)
            directory = root / "data" / "databases" if args.clone_target is None else target.parent
            locks = directory / "locks" if args.clone_target is None else directory
            backups = directory / "backups" if args.clone_target is None else directory
            log = directory / (
                "MERGE_CHANGELOG.jsonl"
                if args.clone_target is None
                else "clone-merge-changelog.jsonl"
            )
            return _recover_check(
                target,
                locks / f"{target.name}.lease.json",
                locks / f"{target.name}.writer.lock",
                log,
                backups,
            )
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    plain_merge = (
        args.source is not None and not args.check and not args.and_activate_single_version_cohorts
    )
    if (plain_merge or (args.clear_stale_lease and args.execute)) and not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1
    # Argument and terminal rejections above write nothing, so they run before
    # the freshness check, which keeps their tests independent of origin/main.
    freshness_status = check_main_freshness("msa_merge", argv)
    if freshness_status:
        return freshness_status
    if args.clear_stale_lease:
        try:
            root = canonical_project_root()
            if args.clone_target is None:
                target = _registered_backfill_database()
                directory = root / "data" / "databases"
                locks = directory / "locks"
                prefix = ""
            else:
                target = _validated_clone_target(args.clone_target, root)
                directory = locks = target.parent
                prefix = "clone-"
            return _clear_stale_lease(
                target,
                locks / f"{target.name}.lease.json",
                directory
                / ("clone-merge-changelog.jsonl" if prefix else "MERGE_CHANGELOG.jsonl"),
                directory / f"{prefix}lease-clearance-log.jsonl",
                execute=args.execute,
            )
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if args.check and args.source is not None and not args.and_activate_single_version_cohorts:
        try:
            if _is_repair_delta_source(args.source):
                if args.clone_target is not None:
                    raise ValueError("repair deltas only support the registered formal target")
                if args.take_over_lineage:
                    raise ValueError("repair deltas cannot take over lineage")
                return _repair_preflight(args.source)
            return _run_source_preflight(
                args.source,
                allow_identical_overlap=args.allow_identical_overlap,
                accept_activated_holds=args.accept_activated_holds,
                take_over_lineage=args.take_over_lineage,
                allow_zero_rank_strategies=tuple(args.allow_zero_rank_strategy),
            )
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if args.and_activate_single_version_cohorts:
        assert args.source is not None
        try:
            return _merge_and_activate_single_version_cohorts(
                args.source,
                execute=args.execute,
                clone_target=args.clone_target,
                allow_identical_overlap=args.allow_identical_overlap,
                accept_activated_holds=args.accept_activated_holds,
                promote_preview=args.promote_preview,
                allow_source_mismatch=tuple(args.allow_source_mismatch),
                allow_zero_rank_strategies=tuple(args.allow_zero_rank_strategy),
            )
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if args.install_lineage_schema:
        try:
            return _install_lineage_schema(check_only=args.check, clone_target=args.clone_target)
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if args.activate_single_version_cohorts:
        try:
            return _activate_single_version_cohorts(
                execute=args.execute,
                clone_target=args.clone_target,
                selection=_StrategySelection(
                    tuple(args.only_strategy), tuple(args.exclude_strategy)
                ),
                allow_source_mismatch=tuple(args.allow_source_mismatch),
            )
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if args.chain_multi_version_cohorts:
        try:
            return _chain_multi_version_cohorts(
                execute=args.execute,
                clone_target=args.clone_target,
                terminal_evidence_only=args.terminal_evidence_only,
                allow_leading_warmup=args.allow_leading_warmup,
                only_strategy=tuple(args.only_strategy),
                allow_source_mismatch=tuple(args.allow_source_mismatch),
            )
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if args.extend_existing_chains:
        try:
            return _extend_existing_chains(
                execute=args.execute,
                clone_target=args.clone_target,
                allow_source_mismatch=tuple(args.allow_source_mismatch),
            )
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if args.activate_run:
        try:
            return _activate_explicit_run(
                run_id=args.activate_run,
                lottery_type=args.lottery_type,
                execute=args.execute,
                clone_target=args.clone_target,
                allow_source_mismatch=tuple(args.allow_source_mismatch),
            )
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1
    assert args.source is not None
    try:
        root = canonical_project_root()
        registry = verify_registry(root)
        if registry.status != "OK":
            raise ValueError(f"registry verification is {registry.status}")
        target = (
            _registered_backfill_database()
            if args.clone_target is None
            else _validated_clone_target(args.clone_target, root)
        )
        scratch_root = root / ".task-data" / "_scratch"
        lock_directory = (
            scratch_root / "msa-merge-writer-locks"
            if scratch_root.is_dir()
            else None
        )
        _import_lock = writer_lock(target, lock_directory)
        recovery_dir = (
            root / "data" / "databases" / "locks" if args.clone_target is None else target.parent
        )
        _check_recovery_needed(target, recovery_dir / f"{target.name}.lease.json")
        require_project_database_write_ready(target)
        source = _resolve_stage_source(args.source)
        if source == target:
            raise ValueError("stage and target must differ")
        if _is_repair_delta_source(source):
            if args.clone_target is not None:
                raise ValueError("repair deltas only support the registered formal target")
            if args.take_over_lineage:
                raise ValueError("repair deltas cannot take over lineage")
            return _merge_repair_delta(source)
        if args.take_over_lineage:
            _verify_takeover_selection_bounds(source)
        manifest_path = source.parent / "MERGE_PENDING.json"
        manifest, stage_hash, manifest_hash = _stage_info(source, manifest_path)
        _verify_store_commit(manifest["store_commit"])
        stage_size = source.stat().st_size
        required_space = clone_space_requirement(stage_size)
        estimate = estimate_stage(source, target, floor_bytes=required_space)
        space_root = lease_root(root)
        plain_read_tracker = WholeDbReadTracker()
        plain_changelog_path = _default_changelog_path(target, clone_target=args.clone_target)
        if _accepts_read_tracker(_prepare_import_target):
            target_snapshot = _prepare_import_target(
                target,
                changelog_path=plain_changelog_path,
                writer_lock_held=True,
                tracker=plain_read_tracker,
            )
        else:
            target_snapshot = _prepare_import_target(target)
        takeover: TakeoverBatchPlan | None = None
        if args.take_over_lineage:
            # Validate before reserving space. The source and target hashes are
            # rechecked after admission and the plan is repeated under the lock.
            takeover = _plan_takeover(
                target,
                source,
                _takeover_evidence_directory(root, target, args.clone_target),
            )
        backup_directory = (
            root / "data" / "databases" / "backups"
            if args.clone_target is None
            else target.parent
        )
        backup = backup_directory / (
            f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3"
        )
        lease_paths = (backup, Path(f"{target}-journal"))
        with import_space_lease(
            estimate, space_root, paths=lease_paths, wait_on_capacity=True
        ) as space_code:
            if not verify_file_unchanged(
                target,
                expected_sha256=target_snapshot.sha256,
                expected_identity=target_snapshot.file_identity,
                writer_lock_held=True,
                phase="pre_confirmation",
                step="pre_confirmation_after_space_lease",
                tracker=plain_read_tracker,
                hash_file=_sha256,
            ):
                raise ValueError("target changed after integrity check; repeat the merge preview")
            if (
                source_database_hash(source) != stage_hash
                or _sha256(manifest_path) != manifest_hash
            ):
                raise ValueError("target, stage or manifest changed while waiting for import space")
            fallback_required = full_copy_space_requirement(target.stat().st_size)
            available_space = shutil.disk_usage(target.parent).free
            print(
                f"Target: {target}\nStage: {source}\nRows: {json.dumps(manifest['table_rows'])}\n"
                f"Backup: {backup}\n"
                f"Space requirement: available >= ({stage_size} bytes * 2) + 2 GiB "
                f"= {required_space} bytes; available {available_space} bytes\n"
                f"Full-copy fallback if clonefile is unavailable: "
                f"{target.stat().st_size} bytes * 2 = {fallback_required} bytes\n"
                f"Provenance: {json.dumps(manifest['strategies'], ensure_ascii=False)}"
            )
            space_report = _require_import_space(
                estimate,
                target,
                space_root,
                label="the import",
                own_code=space_code,
                preview_passed=False,
                paths=lease_paths,
            )
            print(space_report)
            activated_holds = _activated_holds(target, source)
            takeover_parity_registry: StrategySourceParityRegistry | None = None
            takeover_parity_sha256: str | None = None
            takeover_parity_guard = _SourceParityGuardResult()
            if args.take_over_lineage:
                takeover_parity_registry, takeover_parity_sha256 = (
                    _source_parity_registry_snapshot()
                )
                assert takeover is not None
                takeover_parity_guard = _guard_takeover_source_parity_plan(
                    takeover,
                    takeover_parity_registry,
                    allow_names=tuple(args.allow_source_mismatch),
                )
                _print_source_parity_guard(takeover_parity_guard)
                for line in (*format_activated_holds(activated_holds), *_format_takeover(takeover)):
                    print(line)
            elif activated_holds:
                for line in format_activated_holds(activated_holds):
                    print(line)
                held_cohorts = held_cohort_count(activated_holds)
                if not args.accept_activated_holds:
                    raise ValueError(
                        f"refusing to merge: {held_cohorts} cohorts that already have lineage "
                        "decisions would get execution versions outside their explicit chain, "
                        "and the official ranking would hold them; extend their lineage chain "
                        f"first, or rerun with {ACCEPT_ACTIVATED_HOLDS_FLAG} to accept the holds"
                    )
                print(
                    f"{ACCEPT_ACTIVATED_HOLDS_FLAG}: these {held_cohorts} cohorts will be held "
                    "from the official ranking until their lineage chain covers the new versions"
                )
            _announce_pre_confirmation_check()
            _require_import_space(
                estimate,
                target,
                space_root,
                label="the import before confirmation",
                own_code=space_code,
                preview_passed=True,
                paths=lease_paths,
            )
            ranks = _inspect_source_rank(source)
            if takeover is None:
                ranks = apply_activated_holds(ranks, activated_holds)
            for line in format_rank_report(ranks):
                print(line)
            accepted_zero_rank = require_named_zero_rank_exceptions(
                ranks, tuple(args.allow_zero_rank_strategy)
            )
            if (
                source_database_hash(source) != stage_hash
                or _sha256(manifest_path) != manifest_hash
                or not verify_file_unchanged(
                    target,
                    expected_sha256=target_snapshot.sha256,
                    expected_identity=target_snapshot.file_identity,
                    writer_lock_held=True,
                    phase="pre_confirmation",
                    step="pre_confirmation_after_space_wait",
                    tracker=plain_read_tracker,
                    hash_file=_sha256,
                )
            ):
                raise ValueError("target, stage or manifest changed while waiting for space")
            print(
                "預覽完成，等你輸入 y；按 y 後會建立備份、匯入資料、驗證並寫入異動紀錄。",  # noqa: RUF001
                file=sys.stderr,
                flush=True,
            )
            if confirm_owner_write(
                "Continue? [y/N] ",
                notification_message=notification_text(
                    len(manifest.get("strategies", [])),
                    manifest.get("table_rows", {}).get("replay_backfill_cells", 0),
                ),
            ) != "y":
                print("Cancelled")
                return 1
            lease_directory = (
                root / "data" / "databases" / "locks"
                if args.clone_target is None
                else target.parent
            )
            lease = lease_directory / f"{target.name}.lease.json"
            lease_context = (
                _lease(lease, str(manifest["task_id"]))
                if args.clone_target is None
                else nullcontext()
            )
            with (
                _interrupt_to_exception(),
                lease_context,
                _acquire_writer_lock(target),
            ):
                _check_recovery_needed(target)
                verified = verify_registry(root)
                if verified.status != "OK" or verified.registry_sha256 != registry.registry_sha256:
                    raise ValueError("registry changed after confirmation")
                require_project_database_write_ready(target)
                if (
                    source_database_hash(source) != stage_hash
                    or _sha256(manifest_path) != manifest_hash
                ):
                    raise ValueError("stage or manifest changed after confirmation")
                overlap_summary = _check_target(
                    target, source, allow_identical_overlap=args.allow_identical_overlap
                )
                if _activated_holds(target, source) != activated_holds:
                    raise ValueError("activated cohort holds changed after confirmation")
                if takeover is not None:
                    if takeover_parity_registry is None or takeover_parity_sha256 is None:
                        raise ValueError("source parity registry snapshot is missing")
                    _verify_source_parity_snapshot(
                        takeover_parity_registry, takeover_parity_sha256
                    )
                    locked_takeover = _plan_takeover(
                        target,
                        source,
                        takeover.runs[0].source_path.parent,
                    )
                    if locked_takeover != takeover:
                        raise ValueError("lineage takeover changed after confirmation")
                    locked_guard = _guard_takeover_source_parity_plan(
                        locked_takeover,
                        takeover_parity_registry,
                        allow_names=tuple(args.allow_source_mismatch),
                    )
                    if locked_guard != takeover_parity_guard:
                        raise ValueError("lineage takeover changed after confirmation")
                _require_import_space(
                    estimate,
                    target,
                    space_root,
                    label="the import after acquiring the writer lock",
                    own_code=space_code,
                    preview_passed=True,
                    paths=lease_paths,
                    wait_if_insufficient=False,
                )
                if (
                    not verify_file_unchanged(
                        target,
                        expected_sha256=target_snapshot.sha256,
                        expected_identity=target_snapshot.file_identity,
                        writer_lock_held=True,
                        phase="post_confirmation",
                        step="post_confirmation_after_writer_lock",
                        tracker=plain_read_tracker,
                        hash_file=_sha256,
                    )
                    or source_database_hash(source) != stage_hash
                    or _sha256(manifest_path) != manifest_hash
                ):
                    raise ValueError("target, stage or manifest changed while waiting for space")
                if _accepts_read_tracker(_backup):
                    backup_artifact = _backup(
                        target,
                        backup,
                        workload_bytes=source.stat().st_size,
                        preserve_failed=args.clone_target is not None,
                        integrity_evidence=target_snapshot.integrity,
                        expected_target_sha256=target_snapshot.sha256,
                        expected_target_identity=target_snapshot.file_identity,
                        writer_lock_held=True,
                        tracker=plain_read_tracker,
                    )
                else:
                    backup_artifact = _backup(
                        target,
                        backup,
                        workload_bytes=source.stat().st_size,
                        preserve_failed=args.clone_target is not None,
                        integrity_evidence=target_snapshot.integrity,
                    )
                original_hash = backup_artifact.original_sha256
                if original_hash != target_snapshot.sha256:
                    raise ValueError(
                        "target changed after integrity check; repeat the merge preview"
                    )
                store = SQLiteBackfillStore(target)
                try:
                    if takeover is None:
                        total_rows = sum(
                            cast(int, value) for value in manifest["table_rows"].values()
                        )

                        @contextmanager
                        def cached_transaction() -> Generator[sqlite3.Connection]:
                            with store._open_connection(target, write=True) as connection:
                                configure_cache(connection)
                                reporter = ProgressReporter("final import", total_rows)
                                reporter.attach(connection)
                                try:
                                    yield connection
                                finally:
                                    reporter.close()

                        result = _import_stage_from_snapshot(
                            source,
                            target,
                            manifest,
                            stage_hash,
                            target_snapshot.rows,
                            transaction=cached_transaction,
                            allow_identical_overlap=args.allow_identical_overlap,
                        )
                    else:
                        result = _import_and_take_over(
                            store,
                            source,
                            target,
                            manifest,
                            stage_hash,
                            target_snapshot.rows,
                            takeover,
                        )
                    _readback(
                        source,
                        target,
                        manifest,
                        result,
                        args.clone_target is not None,
                        args.allow_identical_overlap,
                    )
                    if (
                        source_database_hash(source) != stage_hash
                        or _sha256(manifest_path) != manifest_hash
                    ):
                        raise ValueError("stage or manifest changed before cleanup")
                    plain_after_hash = _sha256(target)
                    plain_read_tracker.record_read(
                        "post_confirmation",
                        "post_write_after_hash",
                        "sha256",
                        "changelog_after_sha256",
                    )
                    record = {
                        "time_utc": datetime.now(UTC).isoformat(),
                        "task_id": manifest["task_id"],
                        "target": str(target),
                        "before_sha256": original_hash,
                        "after_sha256": plain_after_hash,
                        "backup": str(backup),
                        "backup_kind": backup_artifact.kind,
                        "stage": str(source),
                        "stage_sha256": stage_hash,
                        "stage_size": source.stat().st_size,
                        "manifest": str(manifest_path),
                        "manifest_sha256": manifest_hash,
                        "manifest_size": manifest_path.stat().st_size,
                        "run_ids": manifest["run_ids"],
                        "counts": result,
                        "identical_overlap_allowed": args.allow_identical_overlap,
                        "overlap_summary": overlap_summary,
                        "authorization": "interactive terminal confirmation",
                        "accepted_zero_rank_strategies": accepted_zero_rank,
                    }
                    if takeover is not None:
                        record["lineage_takeover"] = {
                            "runs": [
                                {
                                    "run_id": run.run_id,
                                    "execution_version": run.execution_version,
                                    "superseded": [
                                        "|".join((*item.cohort_key, item.chain_tip))
                                        for item in run.cohorts
                                    ],
                                    "evidence": str(run.source_path),
                                    "evidence_sha256": run.source_sha256,
                                }
                                for run in takeover.runs
                            ]
                        }
                        record["source_parity_skipped"] = takeover_parity_guard.skipped_keys
                        record["source_parity_allowed"] = takeover_parity_guard.allowed_keys
                    elif activated_holds:
                        record["accepted_activated_holds"] = [
                            "|".join(hold) for hold in activated_holds
                        ]
                    log_path = (
                        root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
                        if args.clone_target is None
                        else target.parent / "clone-merge-changelog.jsonl"
                    )
                    _append_log(log_path, record)
                except BaseException:
                    _restore(backup, target, original_hash)
                    raise
                if args.clone_target is None:
                    source.unlink()
                    manifest_path.unlink()
                print(
                    "Merged successfully; backup: "
                    f"{backup}; added: {json.dumps(result['added_rows'])}"
                    f"; skipped identical: {json.dumps(result['skipped_rows'])}"
                    f"; overlap: {overlap_summary}"
                )
                if takeover is not None:
                    print(
                        f"Lineage takeover recorded: {takeover.cohort_count} cohorts across "
                        f"{len(takeover.runs)} run{'s' if len(takeover.runs) != 1 else ''}"
                    )
            print(completion_note(estimate, backup))
            print(plain_read_tracker.format_summary())
            _post_merge_reclaim_hint(root)
            return 0
    except Exception as exc:
        print(f"msa_merge: {exc}", file=sys.stderr)
        return 1


def _owner_execution_request(arguments: list[str]) -> tuple[bool, str]:
    """Recognize only interactive --execute paths that can reach a write prompt."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--clone-target", type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--install-lineage-schema", action="store_true")
    parser.add_argument("--activate-single-version-cohorts", action="store_true")
    parser.add_argument("--chain-multi-version-cohorts", action="store_true")
    parser.add_argument("--extend-existing-chains", action="store_true")
    parser.add_argument("--activate-run")
    parser.add_argument("--and-activate-single-version-cohorts", action="store_true")
    parser.add_argument("--recover-preview-promotion", action="store_true")
    parser.add_argument("--clean-stale-previews", action="store_true")
    parser.add_argument("--clear-stale-lease", action="store_true")
    try:
        args, _ = parser.parse_known_args(arguments)
    except SystemExit:
        return False, "lottolab.db"
    write_mode = bool(
        args.source
        or args.install_lineage_schema
        or args.activate_single_version_cohorts
        or args.chain_multi_version_cohorts
        or args.extend_existing_chains
        or args.activate_run
        or args.and_activate_single_version_cohorts
        or args.recover_preview_promotion
        or args.clean_stale_previews
        or args.clear_stale_lease
    )
    eligible = bool(
        args.execute
        and write_mode
        and not args.clone_target
        and not args.check
        and not args.status
        and _owner_cli_execution
        and sys.stdin.isatty()
    )
    source_filename = args.source.name if args.source is not None else "lottolab.db"
    return eligible, source_filename


def _execution_result_message(status: MergeExecutionStatus, result: int) -> str:
    counts = status.last_notification_message.split("; 請回", maxsplit=1)[0]
    if result == 0:
        reason = "匯入完成: 檢查與異動紀錄已完成."
    elif status.confirmation_rejected:
        reason = "未寫入: Owner 未輸入小寫 y."
    else:
        reason = "匯入失敗: 檢查或寫入未完成."
    return f"{counts}; {reason}"


def _execution_source_path(arguments: list[str], source_filename: str) -> str:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--source", type=Path)
    try:
        source = parser.parse_known_args(arguments)[0].source
    except (SystemExit, AttributeError):
        source = None
    if source is not None:
        return str(source.resolve())
    return str(canonical_project_root() / source_filename)


def main(argv: list[str] | None = None, *, warn_stale_previews: bool = False) -> int:
    arguments = list(sys.argv[1:]) if argv is None else argv
    eligible, source_filename = _owner_execution_request(arguments)
    if not eligible:
        return _main_impl(argv, warn_stale_previews=warn_stale_previews)

    status_path = (
        canonical_project_root()
        / ".task-data"
        / "_scratch"
        / "msa_merge_status"
        / "latest.json"
    )
    execution = MergeExecutionStatus(
        status_path, source_filename, _execution_source_path(arguments, source_filename)
    )
    try:
        execution_guard = writer_lock(status_path)
    except RuntimeError as exc:
        try:
            execution.finish(1, str(exc))
        except Exception as record_error:
            print(
                f"msa_merge: could not record execution result: {record_error}",
                file=sys.stderr,
                flush=True,
            )
        return 1
    execution.safe_update("預覽中")
    try:
        prevent_idle_sleep(execution.pid)
    except Exception as exc:
        print(f"msa_merge: could not start caffeinate: {exc}", file=sys.stderr, flush=True)
    restore_status = execution.activate()
    recorder = msa_merge_runtime.StderrRecorder(sys.stderr)
    try:
        with redirect_stderr(recorder):
            try:
                result = _main_impl(argv, warn_stale_previews=warn_stale_previews)
            except BaseException as exc:
                if isinstance(exc, KeyboardInterrupt):
                    code = 130
                elif isinstance(exc, SystemExit):
                    code = 0 if exc.code is None else (exc.code if isinstance(exc.code, int) else 1)
                else:
                    code = 1
                reason = (
                    "使用者以 Ctrl-C 中斷" if isinstance(exc, KeyboardInterrupt)
                    else f"{type(exc).__name__}: {exc}"
                )
                try:
                    execution.finish(code, reason or recorder.text)
                except Exception as record_error:
                    if not execution.status_write_failed:
                        print(
                            f"msa_merge: could not record execution result: {record_error}",
                            file=sys.stderr,
                            flush=True,
                        )
                send_macos_notification(_execution_result_message(execution, code))
                raise
        failure_text = recorder.text
        if result != 0 and not failure_text and execution.confirmation_rejected:
            failure_text = "Owner 未輸入小寫 y"
        try:
            execution.finish(result, failure_text)
        except Exception as record_error:
            if not execution.status_write_failed:
                print(
                    f"msa_merge: could not record execution result: {record_error}",
                    file=sys.stderr,
                    flush=True,
                )
        send_macos_notification(_execution_result_message(execution, result))
        return result
    finally:
        restore_status()
        execution_guard.close()


_LEGACY_RECLAIM_NOTICE = "舊的寫入前備份可用 tools/msa_backup_retention.py 預覽（只留最新 1 份）"  # noqa: RUF001
_owner_cli_execution = False


if __name__ == "__main__":
    _owner_cli_execution = True
    with owner_confirmation_power_reminder():
        raise SystemExit(main(warn_stale_previews=True))
