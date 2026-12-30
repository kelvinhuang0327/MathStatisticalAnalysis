#!/usr/bin/env python3
"""Plan or run a sequence of independently verified replay imports.

The Owner approves the whole list, including the old backups to clear, with one y.
Each file is still previewed, backed up, written, compared row by row and recorded
with its SHA-256 before and after. The whole-database foreign_key_check and
integrity_check run once, after the last file. Until they pass, no file counts as
finished, and the pre-batch backup, every source stage and MERGE_PENDING.json stay.
If they fail, the database is restored to its pre-batch content. If the batch is
interrupted, new imports are refused until ``complete-batch-check`` has run.
"""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Sequence
from contextlib import closing, redirect_stderr, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.interfaces.cli.power_status import parse_pmset_battery_output
from tools import msa_backup_retention as backup_retention
from tools import msa_import_queue_takeover as queue_takeover
from tools import msa_merge as merge
from tools.msa_merge_lineage_decisions import (
    _RUN_LINKS_COHORT_SQL,
    _declaring_runs,
    _selection_manifest_filter,
)
from tools.msa_merge_runtime import (
    StderrRecorder,
    _process_is_alive,
    confirm_owner_write,
    failure_next_step,
    prevent_idle_sleep,
    send_macos_notification,
)
from tools.msa_merge_safety import GIB, clone_space_requirement
from tools.msa_merge_space import (
    _NO_SLOT_LIMIT,
    SpaceEstimate,
    _lease_need_gib,
    _run_lease_command,
    estimate_space,
    estimate_stage,
    lease_root,
    read_stage_counts,
    reserved_by_others,
)

SPACE_WAIT_POLL_SECONDS = 60.0
SPACE_WAIT_MAX_MINUTES = 60.0
_ACTIVE_PHASES = frozenset({"PREFLIGHT", "WAITING_OWNER", "WAITING_SPACE", "RUNNING"})
_PHASE_LABELS: dict[str, str] = {
    "PREFLIGHT": "檢查中",
    "WAITING_OWNER": "等 Owner",
    "WAITING_SPACE": "等空間",
    "RUNNING": "執行中",
    "COMPLETED": "完成",
    "REJECTED": "拒絕",
    "FAILED": "失敗",
    "PREFLIGHT_FAILED": "失敗",
    "TERMINAL_MISMATCH": "失敗",
    "LOCK_CONFLICT": "失敗",
    "INTERRUPTED": "中斷",
    "PID_REUSED": "中斷",
    "UNKNOWN": "未知",
    "IDLE": "閒置",
    "LAST_RESULT": "上次結果",
}


@dataclass
class Item:
    source: Path
    estimate: SpaceEstimate
    strategies: set[tuple[str, str, str]]
    stage_sha256: str
    manifest_sha256: str
    projected_activation: list[object] | None = None
    approval: dict[str, Any] | None = None
    remaining: int = 0
    backup_path: Path | None = None
    backup_plan_signature: list[list[object]] | None = None
    initial_backup_paths: tuple[Path, ...] = ()
    initial_backup_identities: tuple[list[object], ...] = ()
    initial_backup_reclaim_bytes: int = 0
    initial_backup_unknown: int = 0
    retained_backup_signature: list[object] | None = None
    expected_target_identity: dict[str, Any] | None = None
    take_over_lineage: bool = False


class _QueueSpaceLease:
    """Hold a PID-bound space lease for the queue without double-counting."""

    def __init__(self, root: Path, *, code: str | None = None) -> None:
        self.root = root
        self.code = code or f"msa-import-queue-{os.getpid()}"
        self.held = False
        self.need_gib: float | None = None
        self.paths: tuple[Path, ...] = ()

    def acquire(self, estimate: SpaceEstimate, paths: Sequence[Path]) -> tuple[bool, str]:
        need_gib = _lease_need_gib(estimate)
        unique_paths = tuple(dict.fromkeys(paths))
        if self.held and self.need_gib is not None and need_gib <= self.need_gib:
            self.paths = tuple(dict.fromkeys((*self.paths, *unique_paths)))
            return True, ""
        if self.held:
            self.release()
        arguments = [
            "acquire",
            "--code",
            self.code,
            "--need-gib",
            str(need_gib),
            "--pid",
            str(os.getpid()),
            "--max-heavy",
            str(_NO_SLOT_LIMIT),
        ]
        for path in unique_paths:
            arguments.extend(("--path", str(path)))
        status, output = _run_lease_command(self.root, arguments)
        if status == 0:
            self.held = True
            self.need_gib = need_gib
            self.paths = unique_paths
            if output:
                print(output, flush=True)
            return True, output
        return False, output

    def release(self) -> None:
        if not self.held:
            return
        self.held = False
        self.need_gib = None
        self.paths = ()
        status, output = _run_lease_command(self.root, ["release", "--code", self.code])
        if status == 0 and output:
            print(output, flush=True)


def _queue_lease_paths(items: Sequence[Item], target: Path) -> list[Path]:
    paths: list[Path] = [Path(f"{target}-journal")]
    for item in items:
        if item.backup_path is not None:
            paths.append(item.backup_path)
    return paths


def _early_batch_estimate(sources: Sequence[Path], target: Path) -> SpaceEstimate:
    """Conservatively estimate the entire queue using only source files and counts."""
    del target  # Preflight must not inspect the formal database, even for its size.
    estimates: list[SpaceEstimate] = []
    for source in sources:
        stage_bytes = source.stat().st_size
        cells, tickets = read_stage_counts(source)
        estimates.append(
            estimate_space(
                stage_bytes,
                cells,
                tickets,
                floor_bytes=clone_space_requirement(stage_bytes),
            )
        )
    if not estimates:
        raise ValueError("an import queue must contain at least one source")
    return estimate_space(
        sum(item.stage_bytes for item in estimates),
        sum(item.cells for item in estimates),
        sum(item.tickets for item in estimates),
        # The downstream per-item gate accounts for retained backups and each
        # item's write peak. Summing those peaks makes this early gate an upper bound.
        floor_bytes=sum(item.required_bytes for item in estimates),
        target_bytes=None,
    )


def _start_preflight_watch(
    target: Path, estimate: SpaceEstimate, started: float
) -> tuple[threading.Event, threading.Thread]:
    """Report progress and live free space while the full preflight is running."""
    stopped = threading.Event()

    def report() -> None:
        while not stopped.wait(60):
            try:
                free = shutil.disk_usage(target.parent).free
                enough = free >= estimate.required_bytes
                elapsed = int(time.monotonic() - started)
                print(
                    "PREFLIGHT_PROGRESS step=full database and source checks "
                    f"elapsed_seconds={elapsed} free_bytes={free} "
                    f"batch_required_bytes={estimate.required_bytes} "
                    f"enough={'yes' if enough else 'no; warning only'}",
                    flush=True,
                )
            except OSError as exc:
                print(f"PREFLIGHT_PROGRESS space check unavailable: {exc}", flush=True)

    thread = threading.Thread(target=report, name="import-queue-preflight-watch", daemon=True)
    thread.start()
    return stopped, thread


def _acquire_queue_lock(
    sources: Sequence[Path] = (),
) -> tuple[int | None, dict[str, Any] | None]:
    """Atomically reserve the queue before any target-wide preflight begins."""
    lock_path = _state_path().with_name("queue.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        candidates = [
            run for run in _read_run_states()
            if run.get("observed_phase") in _ACTIVE_PHASES
        ]
        if candidates:
            return None, candidates[0]
        try:
            value: Any = json.loads(lock_path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                metadata = cast(dict[str, Any], value)
                if isinstance(metadata.get("pid"), int):
                    return None, metadata
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        return None, None
    metadata = {
        "pid": os.getpid(),
        "pid_start": _process_start_token(os.getpid()),
        "phase": "PREFLIGHT",
        "phase_label": _phase_label("PREFLIGHT"),
        "sources": [str(source) for source in sources],
    }
    payload = json.dumps(metadata, ensure_ascii=False).encode("utf-8")
    os.ftruncate(fd, 0)
    os.write(fd, payload)
    os.fsync(fd)
    return fd, None


def _release_queue_lock(fd: int | None) -> None:
    if fd is not None:
        os.close(fd)


def _print_lock_conflict(run: dict[str, Any] | None, sources: Sequence[Path]) -> None:
    if run is None:
        print("another import queue is running; return to the original window", file=sys.stderr)
        return
    run_sources = run.get("sources")
    if isinstance(run_sources, list):
        own = sorted(str(path) for path in cast(list[Any], run_sources))
        same_batch = True
    else:
        own = []
        same_batch = False
    current = sorted(str(path) for path in sources)
    same_batch = same_batch and own == current
    print(
        "another import queue is running: "
        f"PID {run.get('pid')} started {run.get('pid_start')} "
        f"phase={run.get('phase_label', run.get('phase'))}; "
        f"{'same batch' if same_batch else 'different batch'}; "
        "return to the original window",
        file=sys.stderr,
    )


def _target_identity(target: Path) -> dict[str, Any]:
    """Capture a lightweight, read-only identity of the target SQLite database."""
    stat_info = target.stat()
    with target.open("rb") as stream:
        header = stream.read(100)
    if len(header) < 100 or not header.startswith(b"SQLite format 3\x00"):
        raise ValueError(f"target is not a valid SQLite database: {target}")
    change_counter = int.from_bytes(header[24:28], "big")
    page_count = int.from_bytes(header[28:32], "big")
    schema_cookie = int.from_bytes(header[40:44], "big")
    version_valid_for = int.from_bytes(header[92:96], "big")
    wal_path = Path(f"{target}-wal")
    wal_identity: list[int] | None = None
    try:
        wal_stat = wal_path.stat()
    except FileNotFoundError:
        pass
    else:
        wal_identity = [wal_stat.st_size, wal_stat.st_mtime_ns]
    return cast(
        dict[str, Any],
        json.loads(
            json.dumps(
                {
                    "path": str(target),
                    "dev": stat_info.st_dev,
                    "ino": stat_info.st_ino,
                    "size": stat_info.st_size,
                    "mtime_ns": stat_info.st_mtime_ns,
                    "ctime_ns": stat_info.st_ctime_ns,
                    "change_counter": change_counter,
                    "page_count": page_count,
                    "schema_cookie": schema_cookie,
                    "version_valid_for": version_valid_for,
                    "wal": wal_identity,
                },
                sort_keys=True,
            )
        ),
    )


def _project_activation(item: Item, target: Path) -> list[object]:
    """Project source candidates from cohort identities, without cloning the target.

    The merge's own full preview remains authoritative before any write.
    """
    with closing(merge._readonly(item.source)) as stage, closing(merge._readonly(target)) as live:
        runs: list[tuple[object, object]] = []
        for lottery in ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO"):
            bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
            if bound is None:
                raise ValueError(f"missing selection boundary for {lottery}")
            runs.extend(stage.execute(
                "SELECT r.run_id,r.manifest_json FROM replay_backfill_runs r WHERE "
                "CASE WHEN json_valid(r.manifest_json) THEN "
                "json_extract(r.manifest_json,'$.lottery_type')=? ELSE 0 END"
                + _selection_manifest_filter(), (lottery, bound, bound, bound)
            ))
        manifests = {str(run_id): str(raw) for run_id, raw in runs}
        declarations = _declaring_runs(runs)
        candidates: list[object] = []
        for key in sorted(item.strategies):
            versions = {
                str(row[0]) for row in stage.execute(
                    "SELECT DISTINCT execution_version FROM replay_backfill_cells "
                    "WHERE lottery_type=? AND strategy_id=? AND strategy_version=?", key
                )
            }
            versions.update(
                str(row[0]) for row in live.execute(
                    "SELECT DISTINCT execution_version FROM replay_backfill_cells "
                    "WHERE lottery_type=? AND strategy_id=? AND strategy_version=?", key
                )
            )
            if len(versions) != 1 or live.execute(
                "SELECT 1 FROM replay_backfill_execution_lineage "
                "WHERE lottery_type=? AND strategy_id=? AND strategy_version=? LIMIT 1", key
            ).fetchone():
                continue
            version = next(iter(versions))
            for run_id in declarations.get((*key, version), []):
                if stage.execute(_RUN_LINKS_COHORT_SQL, (run_id, *key, version)).fetchone():
                    digest = hashlib.sha256(manifests[run_id].encode("utf-8")).hexdigest()
                    candidates.append([list(key), version, run_id, digest])
                    break
    return candidates


def _bounded_source(source: Path) -> set[tuple[str, str, str]]:
    """Refuse out-of-window rows before reading any stage results or run manifests."""
    with closing(merge._readonly(source)) as connection:
        for table in ("replay_backfill_cells", "replay_backfill_targets"):
            for lottery, bound in (
                (name, draw_upper_bound(name, DrawReadMode.EXPERIMENT))
                for name in ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
            ):
                if bound is None:
                    raise ValueError(f"missing selection boundary for {lottery}")
                if connection.execute(
                    f"SELECT 1 FROM {table} WHERE lottery_type=? AND "
                    "(target_draw_id='' OR target_draw_id GLOB '*[^0-9]*' OR "
                    "CAST(target_draw_id AS INTEGER)>?) LIMIT 1",
                    (lottery, bound),
                ).fetchone():
                    raise ValueError(f"{source}: draw outside selection boundary")
            if connection.execute(
                f"SELECT 1 FROM {table} WHERE lottery_type NOT IN "
                "('BIG_LOTTO','DAILY_539','POWER_LOTTO') LIMIT 1"
            ).fetchone():
                raise ValueError(f"{source}: unknown lottery")
        merge.verify_stage_selection_bounds(connection)
        return {
            tuple(row)
            for row in connection.execute(
                "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
                "FROM replay_backfill_strategy_inventory"
            )
        }


def _formal_freshness() -> int:
    """Refuse an outdated checkout when main changed code that this queue runs.

    The queue's dependencies include msa_merge and the backup cleanup. During the
    writes only the cleanup checks again, against its own code, so an unrelated
    merge to main cannot split an approved batch.
    """
    return merge.check_main_freshness(
        "msa_import_queue", ["--execute"]
    ) or backup_retention.check_main_freshness(
        backup_retention.TOOL_NAME,
        ["--execute"],
        repo_path=merge.canonical_project_root(),
    )


def _check_source_paths(sources: list[Path]) -> None:
    """Refuse mistyped sources before the target check, which takes minutes."""
    problems: list[str] = []
    seen: set[Path] = set()
    for source_arg in sources:
        if not source_arg.expanduser().is_absolute():
            full_path = Path(os.path.abspath(source_arg))
            hint = (
                f"請改用完整路徑: {full_path}"
                if full_path.is_file()
                else "從目前資料夾也找不到這個檔案"
            )
            problems.append(f"{source_arg}: 不是完整路徑, {hint}")
            continue
        try:
            source = merge._resolve_stage_source(source_arg)
        except (OSError, ValueError) as exc:
            problems.append(f"{source_arg}: {exc}")
            continue
        if source in seen:
            problems.append(f"{source_arg}: 重複列出")
        elif not source.is_file():
            problems.append(f"{source_arg}: 找不到檔案")
        elif not (source.parent / "MERGE_PENDING.json").is_file():
            problems.append(f"{source_arg}: 旁邊沒有 MERGE_PENDING.json")
        seen.add(source)
    if problems:
        raise ValueError(
            "來源檔路徑有問題, 還沒開始檢查正式庫, 沒有寫入任何資料:\n  - "
            + "\n  - ".join(problems)
        )


def _inventory(
    sources: list[Path],
    target: Path,
    *,
    clone_target: Path | None = None,
    take_over_sources: frozenset[Path] = frozenset(),
) -> list[Item]:
    items: list[Item] = []
    seen_sources: set[Path] = set()
    seen_strategies: set[tuple[str, str]] = set()
    for source_arg in sources:
        source = merge._resolve_stage_source(source_arg)
        if source in seen_sources:
            raise ValueError(f"duplicate source: {source}")
        seen_sources.add(source)
        strategies = _bounded_source(source)
        strategy_names = {(lottery, strategy) for lottery, strategy, _version in strategies}
        overlap = seen_strategies & strategy_names
        if overlap:
            raise ValueError(f"sources contain overlapping strategies: {sorted(overlap)}")
        seen_strategies.update(strategy_names)
        manifest, stage_sha256, manifest_sha256 = merge._stage_info(
            source, source.parent / "MERGE_PENDING.json"
        )
        merge._verify_store_commit(manifest["store_commit"])
        merge._check_target(target, source)
        take_over_lineage = source in take_over_sources
        if take_over_lineage:
            merge._verify_takeover_selection_bounds(source)
            takeover = merge._plan_takeover(
                target,
                source,
                merge._takeover_evidence_directory(
                    merge.canonical_project_root(), target, clone_target
                ),
            )
            merge._guard_takeover_source_parity_plan(
                takeover,
                merge._source_parity_registry_snapshot()[0],
                allow_names=(),
            )
        elif merge._activated_holds(target, source):
            raise ValueError(f"{source}: import would hold previously activated cohorts")
        initial = estimate_stage(
            source, target, floor_bytes=clone_space_requirement(source.stat().st_size)
        )
        # Later imports can rewrite a larger target than exists at plan time.
        # Do not cap the estimate by the original target's current size.
        estimate = estimate_space(
            initial.stage_bytes, initial.cells, initial.tickets, floor_bytes=initial.floor_bytes
        )
        items.append(
            Item(
                source,
                estimate,
                strategies,
                stage_sha256,
                manifest_sha256,
                take_over_lineage=take_over_lineage,
            )
        )
        print(f"SOURCE_CHECK_OK {source}", flush=True)
    items.sort(key=lambda item: (item.estimate.required_bytes, str(item.source)))
    for index, item in enumerate(items):
        with closing(merge._readonly(item.source)) as connection:
            for other in items[index + 1 :]:
                connection.execute(
                    "ATTACH DATABASE ? AS other", (other.source.as_uri() + "?mode=ro",)
                )
                try:
                    for table, key in (
                        ("replay_backfill_runs", "run_id"),
                        ("replay_backfill_cells", "cell_identity"),
                    ):
                        if connection.execute(
                            f"SELECT 1 FROM main.{table} a CROSS JOIN other.{table} b "
                            f"ON a.{key}=b.{key} LIMIT 1"
                        ).fetchone():
                            raise ValueError(
                                f"sources overlap on {table}.{key}: "
                                f"{item.source} and {other.source}"
                            )
                finally:
                    connection.execute("DETACH DATABASE other")
    return items


def _retention_runtime(target: Path, clone_target: Path | None) -> backup_retention.Runtime:
    if clone_target is None:
        return backup_retention.default_runtime()
    return backup_retention.Runtime(
        root=target.parent,
        private_size=backup_retention.private_size_for_path,
        open_check=lambda _path: None,
        freshness=lambda _args: 0,
        free_bytes=lambda path: shutil.disk_usage(path).free,
        now=lambda: datetime.now(UTC),
        lock_check=lambda _root: None,
        backups_override=target.parent,
        changelog_override=target.parent / "clone-merge-changelog.jsonl",
        log_override=target.parent / "queue-backup-retention.jsonl",
    )


def _row_identity(row: backup_retention.Row) -> list[object]:
    return json.loads(json.dumps([
        str(row.path),
        row.logical_bytes,
        row.mtime_ns,
        row.inode,
        row.device,
        row.mode,
        row.ctime_ns,
        row.change_counter,
        row.page_count,
    ]))


def _retention_signature(plan: backup_retention.Plan) -> list[list[object]]:
    return json.loads(json.dumps([list(row) for row in plan.signature()]))


def _planned_backup_path(target: Path, clone_target: Path | None) -> Path:
    root = merge.canonical_project_root()
    directory = root / "data" / "databases" / "backups" if clone_target is None else target.parent
    return directory / (
        f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3"
    )


def _space(
    items: list[Item],
    target: Path,
    *,
    backup_plan: backup_retention.Plan | None = None,
    own_code: str | None = None,
) -> list[str]:
    free = shutil.disk_usage(target.parent).free
    reserved, _ = reserved_by_others(
        lease_root(merge.canonical_project_root()), free, own_code=own_code
    )
    old_rows = (
        tuple(row for row in backup_plan.rows if row.action in {"KEEP", "DELETE"})
        if backup_plan is not None
        else ()
    )
    old_backup_bytes = sum(row.private_bytes or 0 for row in old_rows)
    baseline_free = free + old_backup_bytes
    completed_permanent_bytes = 0
    errors: list[str] = []
    for index, item in enumerate(items):
        if index == 0:
            retained_backup_bytes = old_backup_bytes
            pre_batch_extra = 0
        else:
            retained_backup_bytes = sum(
                items[j].estimate.rewrite_bytes for j in range(index)
            )
            pre_batch_extra = sum(
                items[j].estimate.rewrite_bytes for j in range(index - 1)
            )
        available = baseline_free - completed_permanent_bytes - retained_backup_bytes - reserved
        short = max(0, item.estimate.required_bytes - available)
        print(
            f"SPACE_STEP {index + 1}/{len(items)} "
            f"disk_free={free} completed_permanent={completed_permanent_bytes} "
            f"old_backup_retained={retained_backup_bytes} "
            f"pre_batch_backup_retained={pre_batch_extra} "
            f"reserved_by_others={reserved} "
            f"available_for_peak={available} next_peak={item.estimate.required_bytes} short={short}"
        )
        if short:
            extra_note = (
                f"（含整批檢查通過前多保留的整批前備份 {pre_batch_extra} bytes）"  # noqa: RUF001
                if pre_batch_extra > 0
                else ""
            )
            errors.append(
                f"insufficient space at step {index + 1} for {item.source}: "
                f"need {item.estimate.required_bytes}, available {available}, "
                f"short {short}{extra_note}"
            )
        completed_permanent_bytes += item.estimate.growth_bytes
        retained_after_step = sum(
            items[j].estimate.rewrite_bytes for j in range(index + 1)
        )
        item.remaining = (
            baseline_free - completed_permanent_bytes - retained_after_step - reserved
        )
    return errors


def _table(items: list[Item]) -> None:
    print(
        "source | strategies | cells | tickets | activations | required GiB | "
        "after-cleanup GiB | planned backup"
    )
    if items:
        print(
            "  initial eligible old backup bytes "
            f"{items[0].initial_backup_reclaim_bytes}; "
            f"private-size unknown {items[0].initial_backup_unknown}"
        )
        for path in items[0].initial_backup_paths:
            print(f"  DELETE_AFTER_FIRST_SUCCESS {path}")
        print(
            f"  KEEP_UNTIL_BATCH_CHECK_PASSES {items[0].backup_path} "
            "(pre-batch backup; removed after the batch-end full integrity check passes)"
        )
        print(
            "  All sources and MERGE_PENDING.json are kept until the batch-end "
            "full integrity check passes."
        )
    for index, item in enumerate(items):
        activation = f"{len(item.projected_activation or [])} (projected)"
        print(
            f"{item.source} | {len(item.strategies)} | {item.estimate.cells} | "
            f"{item.estimate.tickets} | {activation} | "
            f"{item.estimate.required_bytes / GIB:.2f} | "
            f"{item.remaining / GIB:.2f} | {item.backup_path}"
        )
        if index == 0 and len(items) > 1:
            print(f"  DELETE_AFTER_BATCH_CHECK_PASSES {item.backup_path}")
        elif index > 0 and index + 1 < len(items):
            print(f"  DELETE_AFTER_NEXT_SUCCESS {item.backup_path}")
        print(f"  stage_sha256={item.stage_sha256} manifest_sha256={item.manifest_sha256}")
        if item.approval is not None:
            print(json.dumps(item.approval, ensure_ascii=False, sort_keys=True))
        else:
            print(
                json.dumps({"projected_activation": item.projected_activation}, ensure_ascii=False)
            )


def _plan(
    sources: list[Path],
    target: Path,
    *,
    clone_target: Path | None = None,
    space_lease: _QueueSpaceLease | None = None,
    take_over_sources: frozenset[Path] = frozenset(),
) -> tuple[list[Item], list[str]]:
    merge._check_batch_integrity_pending(target)
    _check_source_paths(sources)
    root = merge.canonical_project_root()
    registry = merge.verify_registry(root)
    if registry.status != "OK":
        raise ValueError(f"registry verification is {registry.status}")
    merge.require_project_database_write_ready(target)
    merge._prepare_import_target(target)
    print("TARGET_INTEGRITY_OK", flush=True)
    target_identity = _target_identity(target)
    backup_runtime = _retention_runtime(target, clone_target)
    backup_plan = backup_retention.build_plan(backup_runtime, keep=1)
    backup_signature = _retention_signature(backup_plan)
    initial_backup_rows = tuple(
        row for row in backup_plan.rows if row.action in {"KEEP", "DELETE"}
    )
    initial_backup_paths = tuple(row.path for row in initial_backup_rows)
    initial_backup_identities = tuple(_row_identity(row) for row in initial_backup_rows)
    initial_backup_reclaim = sum(row.private_bytes or 0 for row in initial_backup_rows)
    initial_backup_unknown = sum(row.private_bytes is None for row in initial_backup_rows)
    normalized_takeover = frozenset(merge._resolve_stage_source(path) for path in take_over_sources)
    if not normalized_takeover.issubset(
        frozenset(merge._resolve_stage_source(path) for path in sources)
    ):
        raise ValueError("every --take-over-lineage-source must also be listed with --source")
    items = _inventory(
        sources,
        target,
        clone_target=clone_target,
        take_over_sources=normalized_takeover,
    )
    for item in items:
        item.backup_path = _planned_backup_path(target, clone_target)
        item.backup_plan_signature = backup_signature
        item.initial_backup_paths = initial_backup_paths
        item.initial_backup_identities = initial_backup_identities
        item.initial_backup_reclaim_bytes = initial_backup_reclaim
        item.initial_backup_unknown = initial_backup_unknown
        item.expected_target_identity = target_identity
    if space_lease is not None and items:
        exact = estimate_space(
            sum(item.estimate.stage_bytes for item in items),
            sum(item.estimate.cells for item in items),
            sum(item.estimate.tickets for item in items),
            floor_bytes=sum(item.estimate.required_bytes for item in items),
        )
        print(
            "EXACT_SPACE_ESTIMATE "
            f"sources={len(items)} cells={exact.cells} tickets={exact.tickets} "
            f"required={exact.required_bytes} ({exact.required_bytes / GIB:.3f} GiB)",
            flush=True,
        )
        space_lease.acquire(exact, _queue_lease_paths(items, target))
    for item in items:
        item.projected_activation = _project_activation(item, target)
        approval: dict[str, Any] = {
            "source": str(item.source),
            "stage_sha256": item.stage_sha256,
            "manifest_sha256": item.manifest_sha256,
            "cells": item.estimate.cells,
            "tickets": item.estimate.tickets,
            "activation": item.projected_activation,
            "backup_path": str(item.backup_path),
        }
        if item.take_over_lineage:
            approval["take_over_lineage"] = True
            approval["takeover_preview"] = merge._format_takeover(
                merge._plan_takeover(
                    target,
                    item.source,
                    merge._takeover_evidence_directory(
                        merge.canonical_project_root(), target, clone_target
                    ),
                )
            )
        item.approval = json.loads(json.dumps(approval, sort_keys=True))
    errors = _space(
        items,
        target,
        backup_plan=backup_plan,
        own_code=space_lease.code if space_lease is not None and space_lease.held else None,
    )
    _table(items)
    for error in errors:
        print(error, file=sys.stderr)
    return items, errors


def _state_path() -> Path:
    return (
        merge.canonical_project_root()
        / ".task-data"
        / "_scratch"
        / "msa-import-queue"
        / "latest.json"
    )


def _run_state_path(run_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("invalid import queue run id")
    return _state_path().with_name("runs") / run_id / "state.json"


def _load_run_state(run_id: str) -> dict[str, Any]:
    path = _run_state_path(run_id)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"run state is missing or unsafe: {run_id}")
    value: Any = json.loads(path.read_text(encoding="utf-8"))
    state = cast(dict[str, Any], value) if isinstance(value, dict) else {}
    if not isinstance(value, dict) or state.get("run_id") != run_id:
        raise ValueError("run state is damaged or has the wrong identity")
    return state


def _stop_run(run_id: str) -> int:
    """Ask an unstarted queue to interrupt itself and verify its cleanup."""
    try:
        state = _load_run_state(run_id)
        phase = state.get("phase")
        if phase == "RUNNING":
            print(
                "stop refused: the import has started writing; use the recovery flow",
                file=sys.stderr,
            )
            return 1
        if phase not in {"PREFLIGHT", "WAITING_OWNER", "WAITING_SPACE"}:
            print(f"stop refused: run is not stoppable (phase={phase})", file=sys.stderr)
            return 1
        pid = state.get("pid")
        token = state.get("pid_start")
        if not isinstance(pid, int) or not isinstance(token, str):
            raise ValueError("run state has no reliable PID/start-time identity")
        if not _process_is_alive(pid) or _process_start_token(pid) != token:
            print("stop refused: run process is no longer the recorded process", file=sys.stderr)
            return 1
        if not _visible_terminal():
            print("stop requires a visible interactive terminal", file=sys.stderr)
            return 1
        if confirm_owner_write(
            "Stop this pre-write import run? [y/N] ",
            notification_message="請回終端機確認停止尚未寫入的匯入佇列。",
        ) != "y":
            print("Cancelled")
            return 1
        state = _load_run_state(run_id)
        if state.get("phase") == "RUNNING":
            print(
                "stop refused: run entered RUNNING while waiting for confirmation",
                file=sys.stderr,
            )
            return 1
        if state.get("phase") not in {"PREFLIGHT", "WAITING_OWNER", "WAITING_SPACE"}:
            print(f"stop refused: run phase changed to {state.get('phase')}", file=sys.stderr)
            return 1
        if _process_start_token(pid) != token:
            print("stop refused: process identity changed", file=sys.stderr)
            return 1
        os.kill(pid, signal.SIGINT)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            time.sleep(0.1)
            state = _load_run_state(run_id)
            if state.get("phase") not in {"PREFLIGHT", "WAITING_OWNER", "WAITING_SPACE", "RUNNING"}:
                print(f"STOP_CLEANUP_OK run_id={run_id} phase={state.get('phase')}")
                return 0
        print("stop requested, but cleanup has not completed; inspect status", file=sys.stderr)
        return 1
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        print(f"stop failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _process_start_token(pid: int) -> str | None:
    """Return a stable OS start token so a reused PID is not called live."""
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def _new_run_state(sources: list[Path]) -> dict[str, Any]:
    """Create a unique status record without touching the previous queue result."""
    root = _state_path().with_name("runs")
    root.mkdir(parents=True, exist_ok=True)
    run_id = ""
    for _ in range(5):
        candidate = uuid.uuid4().hex
        try:
            root.joinpath(candidate).mkdir()
        except FileExistsError:
            continue
        run_id = candidate
        break
    if not run_id:
        raise RuntimeError("could not reserve a unique import queue run id")
    now = datetime.now(UTC).isoformat(timespec="seconds")
    state: dict[str, Any] = {
        "run_id": run_id,
        "phase": "PREFLIGHT",
        "created_at": now,
        "updated_at": now,
        "pid": os.getpid(),
        "pid_start": _process_start_token(os.getpid()),
        "sources": [str(source) for source in sources],
        "items": [],
        "current_item": None,
        "total_items": len(sources),
        "item_progress": None,
        "space_wait": None,
        "reason": None,
    }
    _write_run_state(state)
    return state


def _write_run_state(state: dict[str, Any]) -> None:
    run_id = state.get("run_id")
    if not isinstance(run_id, str):
        raise ValueError("missing import queue run id")
    destination = _run_state_path(run_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    fd, name = tempfile.mkstemp(dir=destination.parent, prefix=".state-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _phase_label(phase: object) -> str:
    if isinstance(phase, str):
        return _PHASE_LABELS.get(phase, phase)
    return "未知"


def _item_progress(current_item: object, total_items: object) -> str | None:
    if (
        isinstance(current_item, int)
        and isinstance(total_items, int)
        and current_item > 0
        and total_items > 0
    ):
        return f"{current_item}/{total_items}"
    return None


def _derive_item_counts(state: dict[str, Any]) -> tuple[int | None, int]:
    raw_items = state.get("items")
    items = cast(list[Any], raw_items) if isinstance(raw_items, list) else []
    raw_sources = state.get("sources")
    sources = cast(list[Any], raw_sources) if isinstance(raw_sources, list) else []
    raw_total = state.get("total_items")
    total = (
        raw_total
        if isinstance(raw_total, int) and raw_total > 0
        else (len(items) if items else len(sources))
    )
    raw_current = state.get("current_item")
    if isinstance(raw_current, int) and raw_current > 0:
        return raw_current, total
    for idx, entry in enumerate(items, start=1):
        if isinstance(entry, dict) and cast(dict[str, Any], entry).get("state") in {
            "進行中",
            "等空間",
        }:
            return idx, total
    completed_count = sum(
        1
        for entry in items
        if isinstance(entry, dict) and cast(dict[str, Any], entry).get("state") == "完成"
    )
    if completed_count > 0:
        return completed_count, total
    return None, total


def _read_run_states() -> list[dict[str, Any]]:
    root = _state_path().with_name("runs")
    try:
        paths = sorted(
            root.glob("*/state.json"), key=lambda path: path.stat().st_mtime_ns, reverse=True
        )
    except OSError:
        return []
    states: list[dict[str, Any]] = []
    for path in paths[:100]:
        run_id = path.parent.name
        try:
            if path.is_symlink() or not re.fullmatch(r"[0-9a-f]{32}", run_id):
                raise ValueError("invalid run state path")
            value = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("run state is not an object")
            state = cast(dict[str, Any], value)
            if state.get("run_id") != run_id:
                raise ValueError("run state identity mismatch")
            phase = state.get("phase")
            observed_phase = phase
            if phase in _ACTIVE_PHASES:
                pid = state.get("pid")
                pid_start = state.get("pid_start")
                if not isinstance(pid, int) or pid <= 0 or not isinstance(pid_start, str):
                    observed_phase = "UNKNOWN"
                    state["observed_reason"] = "missing process identity"
                elif not _process_is_alive(pid):
                    observed_phase = "INTERRUPTED"
                    state["observed_reason"] = "recorded process is no longer alive"
                elif _process_start_token(pid) != pid_start:
                    observed_phase = "PID_REUSED"
                    state["observed_reason"] = "recorded PID now belongs to another process"
            state["observed_phase"] = observed_phase
            state["phase_label"] = _phase_label(observed_phase)
            current_item, total_items = _derive_item_counts(state)
            state["current_item"] = current_item
            state["total_items"] = total_items
            state["item_progress"] = _item_progress(current_item, total_items)
            states.append(state)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            states.append({
                "run_id": run_id,
                "phase": "UNKNOWN",
                "observed_phase": "UNKNOWN",
                "phase_label": _phase_label("UNKNOWN"),
                "current_item": None,
                "total_items": 0,
                "item_progress": None,
                "reason": f"unreadable run state: {type(exc).__name__}",
            })
    return states


def _status_snapshot() -> dict[str, Any]:
    latest: dict[str, Any] | None = None
    latest_error: str | None = None
    try:
        value = json.loads(_state_path().read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise ValueError("latest queue state is not an object")
        latest = cast(dict[str, Any], value)
    except FileNotFoundError:
        pass
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        latest_error = f"{type(exc).__name__}: {exc}"

    runs = _read_run_states()
    active = [
        run for run in runs
        if run.get("observed_phase") in _ACTIVE_PHASES
    ]
    uncertain = [
        run for run in runs if run.get("observed_phase") in {"UNKNOWN", "PID_REUSED"}
    ]
    current = active[0] if active else (uncertain[0] if uncertain else (runs[0] if runs else None))
    if current is not None:
        status = current.get("observed_phase", "UNKNOWN")
        current_item = current.get("current_item")
        total_items = current.get("total_items", 0)
    elif latest is not None:
        latest_items = latest.get("items")
        parsed_items = cast(list[Any], latest_items) if isinstance(latest_items, list) else None
        status = "COMPLETED" if parsed_items and all(
            isinstance(item, dict) and cast(dict[str, Any], item).get("state") == "完成"
            for item in parsed_items
        ) and latest.get("reason") is None else "LAST_RESULT"
        current_item, total_items = _derive_item_counts(latest)
    elif latest_error is not None:
        status = "UNKNOWN"
        current_item, total_items = None, 0
    else:
        status = "IDLE"
        current_item, total_items = None, 0
    # Keep the legacy top-level keys, but bind them to the same run as status.
    # The last completed/rejected run remains available under latest_result.
    scoped = current if current is not None else latest
    snapshot: dict[str, Any] = {
        "items": scoped.get("items", []) if scoped is not None else [],
        "reason": scoped.get("reason") if scoped is not None else latest_error,
        "pid": scoped.get("pid") if scoped is not None else None,
        "fields_scope": "current_run" if current is not None else (
            "latest_result" if latest is not None else "none"
        ),
        "status": status,
        "status_label": _phase_label(status),
        "current_item": current_item,
        "total_items": total_items,
        "item_progress": _item_progress(current_item, total_items),
        "current_run": current,
        "active_runs": active,
        "uncertain_runs": uncertain,
        "recent_runs": runs[:10],
        "latest_result": latest,
    }
    reason = snapshot.get("reason")
    if isinstance(reason, str) and reason:
        snapshot["next_step"] = failure_next_step(reason)
    try:
        target = merge._registered_backfill_database()
    except (OSError, RuntimeError, ValueError):
        target = None
    marker = merge._batch_integrity_marker(target) if target is not None else None
    if target is not None and marker is not None and os.path.lexists(marker):
        recovery: dict[str, Any] = {
            "marker": str(marker),
            "written": None,
            "blocks_import": True,
            "command": merge._batch_check_recovery_command(target),
        }
        try:
            data = _read_batch_marker(target)
            written = bool(data["written_items"])
            recovery["written"] = written
            recovery["reason"] = (
                "已有寫入，需先完成整批檢查" if written else  # noqa: RUF001
                "零寫入，待下次 run 核對正式庫 SHA-256 後自動解除"  # noqa: RUF001
            )
            if not written:
                sidecars = any(
                    Path(f"{target}{suffix}").exists()
                    for suffix in ("-wal", "-shm", "-journal")
                )
                prior_state = _load_or_init_run_state(str(data["run_id"]), None)
                prior_alive = False
                if prior_state is not None:
                    pid = prior_state.get("pid")
                    pid_start = prior_state.get("pid_start")
                    if isinstance(pid, int) and pid > 0:
                        try:
                            os.kill(pid, 0)
                        except ProcessLookupError:
                            pass
                        except PermissionError:
                            prior_alive = True
                        else:
                            token = _process_start_token(pid)
                            prior_alive = (
                                not isinstance(pid_start, str)
                                or token is None
                                or token == pid_start
                            )
                same_hash = merge._sha256(target) == data["batch_before_sha256"]
                recovery["blocks_import"] = sidecars or prior_alive or not same_hash
                recovery["hash_matches"] = same_hash
                recovery["sqlite_sidecars"] = sidecars
                recovery["original_process_alive"] = prior_alive
                if not recovery["blocks_import"]:
                    sources = data.get("planned_sources")
                    if isinstance(sources, list) and all(
                        isinstance(source, str) for source in cast(list[object], sources)
                    ):
                        run_command = [
                            str(merge.canonical_project_root() / ".venv/bin/python"),
                            "-B",
                            "tools/msa_import_queue.py",
                            "run",
                        ]
                        for source in cast(list[str], sources):
                            run_command.extend(["--source", source])
                        recovery["command"] = (
                            f"cd {shlex.quote(str(merge.canonical_project_root()))} && "
                            f"{shlex.join(run_command)}"
                        )
        except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            recovery["reason"] = f"標記損壞或無法解析：{type(exc).__name__}"  # noqa: RUF001
        snapshot["batch_recovery"] = recovery
    if latest_error is not None:
        snapshot["latest_result_error"] = latest_error
    return snapshot


def format_queue_status(snapshot: dict[str, Any] | None = None) -> str:
    """Render the active queue run separately from its previous result."""
    data = _status_snapshot() if snapshot is None else snapshot
    current = data.get("current_run")
    latest = data.get("latest_result")
    lines: list[str] = []
    current_run = cast(dict[str, Any], current) if isinstance(current, dict) else None
    latest_run = cast(dict[str, Any], latest) if isinstance(latest, dict) else None
    if current_run is not None and current_run.get("observed_phase") in _ACTIVE_PHASES:
        lines.append(
            "匯入佇列目前執行中: "
            f"PID {current_run.get('pid', '未知')}; "
            f"階段 {_phase_label(current_run.get('observed_phase'))}; "
            f"進度 {current_run.get('item_progress') or '尚未開始'}。"
        )
    elif current_run is not None:
        lines.append(
            "匯入佇列目前狀態: "
            f"PID {current_run.get('pid', '未知')}; "
            f"階段 {_phase_label(current_run.get('observed_phase'))}; "
            f"進度 {current_run.get('item_progress') or '尚未開始'}。"
        )
    else:
        lines.append("目前沒有匯入佇列執行中。")
    lines.append(f"佇列欄位範圍: {data.get('fields_scope', 'none')}.")
    if (
        latest_run is not None
        and latest_run is not current_run
        and (current_run is None or latest_run.get("run_id") != current_run.get("run_id"))
    ):
        lines.append(
            "上次佇列結果: "
            f"PID {latest_run.get('pid', '未知')}; "
            f"階段 {_phase_label(latest_run.get('phase'))}; "
            f"原因 {latest_run.get('reason') or '無'}。"
        )
    return "\n".join(lines)


def _write_state(state: dict[str, Any], *, summary: bool = False) -> None:
    destination = _state_path().with_name("summary.json") if summary else _state_path()
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=destination.parent, prefix=".queue-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def _visible_terminal() -> bool:
    """Require the list and the response to use the same terminal."""
    try:
        return (
            sys.stdin.isatty()
            and sys.stdout.isatty()
            and os.ttyname(sys.stdin.fileno()) == os.ttyname(sys.stdout.fileno())
        )
    except (OSError, ValueError):
        return False


def _low_battery() -> bool:
    """Refuse a write when macOS cannot establish its power source."""
    if sys.platform != "darwin":
        raise RuntimeError("cannot verify macOS power state on this platform")
    try:
        result = subprocess.run(
            ["/usr/bin/pmset", "-g", "batt"],
            capture_output=True, text=True, check=False, timeout=2,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("cannot determine power state") from exc
    source = re.search(r"Now drawing from ['\"]([^'\"]+)['\"]", result.stdout, re.IGNORECASE)
    if result.returncode or source is None:
        raise RuntimeError("cannot determine power state")
    source_name = source.group(1).casefold()
    if source_name == "ac power":
        return False
    if source_name != "battery power":
        raise RuntimeError("unknown power source")
    state = parse_pmset_battery_output(result.stdout)
    if not state.on_battery or state.percentage is None:
        raise RuntimeError("cannot determine battery percentage")
    return state.is_low_battery


def _space_wait_monotonic() -> float:
    return time.monotonic()


def _space_wait_sleep(seconds: float) -> None:
    time.sleep(seconds)


def _wait_for_item_space(
    item: Item,
    index: int,
    total: int,
    target: Path,
    state: dict[str, Any],
    *,
    own_code: str | None,
    poll_seconds: float,
    max_minutes: float,
) -> bool:
    """Wait until space is sufficient for ``item``, polling every ``poll_seconds``."""
    max_seconds = max(0.0, max_minutes * 60.0)
    started: float | None = None
    waited = False
    root = lease_root(merge.canonical_project_root())
    while True:
        errors = _space([item], target, own_code=own_code)
        if not errors:
            if waited:
                state["phase"] = "RUNNING"
                state["space_wait"] = None
                state["items"][index]["state"] = "未開始"
                _write_run_state(state)
                _write_state(state)
            return waited
        free = shutil.disk_usage(target.parent).free
        reserved, holders = reserved_by_others(root, free, own_code=own_code)
        available = free - reserved
        short = max(0, item.estimate.required_bytes - available)
        now = _space_wait_monotonic()
        if started is None:
            started = now
        elapsed = now - started
        waited = True
        state["phase"] = "WAITING_SPACE"
        state["current_item"] = index + 1
        state["total_items"] = total
        state["item_progress"] = f"{index + 1}/{total}"
        state["items"][index]["state"] = "等空間"
        state["space_wait"] = {
            "item_index": index + 1,
            "total_items": total,
            "source": str(item.source),
            "required_bytes": item.estimate.required_bytes,
            "available_bytes": available,
            "reserved_by_others_bytes": reserved,
            "short_bytes": short,
            "holders": holders,
            "elapsed_seconds": round(elapsed, 1),
            "max_seconds": round(max_seconds, 1),
        }
        _write_run_state(state)
        _write_state(state)
        print(
            f"SPACE_WAIT item={index + 1}/{total} source={item.source} "
            f"need={item.estimate.required_bytes} available={available} "
            f"reserved_by_others={reserved} short={short} ({short / GIB:.2f} GiB) "
            f"elapsed={elapsed:.0f}s/{max_seconds:.0f}s",
            flush=True,
        )
        if holders:
            for holder in holders:
                print(f"  {holder}", flush=True)
        else:
            print("  RESERVED_BY none (disk free space itself is short)", flush=True)
        if elapsed >= max_seconds:
            raise TimeoutError(
                f"timed out waiting for space before item {index + 1}/{total} "
                f"({item.source}): short {short} bytes ({short / GIB:.2f} GiB)"
            )
        sleep_for = min(poll_seconds, max(0.0, max_seconds - elapsed))
        if sleep_for > 0:
            _space_wait_sleep(sleep_for)
        if _low_battery():
            raise ValueError("low battery: connect power before continuing")


def _verify_item_ready(
    items: list[Item],
    index: int,
    target: Path,
    clone_target: Path | None,
    expected_target_identity: dict[str, Any],
) -> None:
    """Re-verify power, backups, target DB, registry, source, and manifest before write."""
    if _low_battery():
        raise ValueError("low battery: connect power before continuing")
    backup_boundary_error = _backup_boundary_error(items, index, target, clone_target)
    if backup_boundary_error is not None:
        raise ValueError(backup_boundary_error)
    if _target_identity(target) != expected_target_identity:
        raise ValueError(f"target database changed after confirmation: {target}")
    registry = merge.verify_registry(merge.canonical_project_root())
    if registry.status != "OK":
        raise ValueError(f"registry verification is {registry.status}")
    item = items[index]
    source = merge._resolve_stage_source(item.source)
    manifest = source.parent / "MERGE_PENDING.json"
    if (
        source != item.source
        or manifest.is_symlink()
        or not manifest.is_file()
        or merge.source_database_hash(source) != item.stage_sha256
        or merge._sha256(manifest) != item.manifest_sha256
        or item.backup_path is None
        or item.backup_path.exists()
        or item.backup_path.is_symlink()
    ):
        raise ValueError(f"approved source or manifest changed: {item.source}")


def _sync_dir_best_effort(directory: Path) -> None:
    try:
        merge.sync_directory(directory)
    except OSError:
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _write_batch_marker(target: Path, payload: dict[str, Any]) -> Path:
    marker = merge._batch_integrity_marker(target)
    if marker.parent.is_symlink():
        raise ValueError(f"batch integrity marker directory is a symlink: {marker.parent}")
    marker.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=marker.parent, prefix=".batch-check-")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, marker)
        _sync_dir_best_effort(marker.parent)
    finally:
        temporary.unlink(missing_ok=True)
    return marker


def _read_batch_marker(target: Path) -> dict[str, Any]:
    marker = merge._batch_integrity_marker(target)
    if not os.path.lexists(marker):
        raise FileNotFoundError(f"no pending batch integrity check marker: {marker}")
    if marker.is_symlink() or not marker.is_file():
        raise ValueError(f"pending batch integrity check marker is unsafe: {marker}")
    parsed: object = json.loads(marker.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("pending batch integrity check marker is not a JSON object")
    data = cast(dict[str, Any], parsed)
    for key in ("run_id", "target", "batch_before_sha256", "batch_backup_path", "status"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise ValueError(f"pending batch integrity check marker missing {key}")
    if data["target"] != str(target):
        raise ValueError("pending batch integrity check marker target mismatch")
    if data["status"] != "PENDING_BATCH_CHECK":
        raise ValueError(f"unexpected batch integrity check marker status: {data['status']}")
    if not isinstance(data.get("written_items"), list):
        raise ValueError("pending batch integrity check marker written_items invalid")
    return data


def _remove_batch_marker(target: Path) -> None:
    marker = merge._batch_integrity_marker(target)
    if os.path.lexists(marker):
        if marker.is_symlink():
            raise ValueError(f"refusing to remove symlink batch marker: {marker}")
        marker.unlink()
        _sync_dir_best_effort(marker.parent)


def _recover_zero_write_batch_marker(target: Path) -> bool:
    """Remove a provably untouched batch marker while both write locks are held."""
    marker = merge._batch_integrity_marker(target)
    if not os.path.lexists(marker):
        return False
    data = _read_batch_marker(target)
    if data["written_items"]:
        raise merge.PendingBatchIntegrityCheckError(
            "待整批檢查標記已有寫入，拒絕新匯入；請先執行 complete-batch-check"  # noqa: RUF001
        )
    if any(Path(f"{target}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        raise merge.PendingBatchIntegrityCheckError(
            "零寫入標記仍有 SQLite 附屬檔，拒絕新匯入；請先執行 --recover-check"  # noqa: RUF001
        )
    prior_state = _load_or_init_run_state(str(data["run_id"]), None)
    if prior_state is not None:
        pid = prior_state.get("pid")
        pid_start = prior_state.get("pid_start")
        if isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                raise merge.PendingBatchIntegrityCheckError(
                    "原匯入程序仍可能存活，拒絕自動解除待整批檢查標記"  # noqa: RUF001
                ) from None
            else:
                token = _process_start_token(pid)
                if not isinstance(pid_start, str) or token is None or token == pid_start:
                    raise merge.PendingBatchIntegrityCheckError(
                        "原匯入程序仍在執行，拒絕自動解除待整批檢查標記"  # noqa: RUF001
                    )
    if merge._sha256(target) != data["batch_before_sha256"]:
        raise merge.PendingBatchIntegrityCheckError(
            "零寫入標記的正式庫 SHA-256 已改變，拒絕自動解除；請人工檢查"  # noqa: RUF001
        )
    _remove_batch_marker(target)
    print("已核對零寫入且正式庫 SHA-256 未變；解除殘留標記並繼續匯入。", flush=True)  # noqa: RUF001
    return True


def _cleanup_evidence_files(written_items: list[dict[str, Any]]) -> None:
    for entry in reversed(written_items):
        evidence_list = entry.get("created_evidence_files")
        if isinstance(evidence_list, list):
            for raw_item in cast(list[object], evidence_list):
                if not isinstance(raw_item, dict):
                    continue
                item = cast(dict[str, object], raw_item)
                path_raw = item.get("path")
                expected_sha = item.get("sha256")
                if not isinstance(path_raw, str) or not isinstance(expected_sha, str):
                    continue
                evidence_path = Path(path_raw)
                if (
                    evidence_path.is_file()
                    and not evidence_path.is_symlink()
                    and merge._sha256(evidence_path) == expected_sha
                ):
                    evidence_path.unlink()
        if not entry.get("evidence_directory_existed"):
            directory_raw = entry.get("evidence_directory")
            if isinstance(directory_raw, str):
                with suppress(OSError):
                    Path(directory_raw).rmdir()


def _batch_changelog_path(target: Path, clone_target: Path | None) -> Path:
    if clone_target is not None:
        return target.parent / "clone-merge-changelog.jsonl"
    return merge.canonical_project_root() / "data" / "databases" / "MERGE_CHANGELOG.jsonl"


def _load_or_init_run_state(
    run_id: str, supplied: dict[str, Any] | None
) -> dict[str, Any] | None:
    if supplied is not None:
        return supplied
    try:
        path = _run_state_path(run_id)
        if path.is_symlink() or not path.is_file():
            return None
        parsed: object = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            return cast(dict[str, Any], parsed)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return None


def _finalize_pending_batch(
    target: Path,
    clone_target: Path | None,
    *,
    state: dict[str, Any] | None = None,
    lock_held: bool = False,
    partial_failure: bool = False,
) -> int:
    """Run the single batch-end full integrity check, or roll back the entire batch."""
    lock_fd: int | None = None
    if not lock_held:
        lock_path = _state_path().with_name("queue.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(lock_fd)
            raise RuntimeError("another import queue is running") from exc
    try:
        with merge._acquire_writer_lock(target):
            marker_data = _read_batch_marker(target)
            run_id = str(marker_data["run_id"])
            batch_before_sha256 = str(marker_data["batch_before_sha256"])
            batch_backup_path = Path(str(marker_data["batch_backup_path"]))
            written_items = cast(list[dict[str, Any]], marker_data["written_items"])
            latest_backup_raw = marker_data.get("latest_backup_path")
            latest_backup_path = (
                Path(latest_backup_raw)
                if isinstance(latest_backup_raw, str) and latest_backup_raw
                else batch_backup_path
            )
            effective_state = _load_or_init_run_state(run_id, state)
            sidecars = tuple(
                Path(f"{target}{suffix}") for suffix in ("-wal", "-shm", "-journal")
            )
            if any(path.exists() or path.is_symlink() for path in sidecars):
                if not partial_failure:
                    raise ValueError(
                        "target has SQLite sidecars; run msa_merge.py --recover-check first"
                    )
                # Opening the target read-write lets SQLite roll back a hot journal left
                # by an interrupted queue item before the verified pre-batch backup replaces it.
                with closing(
                    sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, timeout=30)
                ) as recovery_connection:
                    recovery_connection.execute("PRAGMA schema_version").fetchone()
                if any(path.exists() or path.is_symlink() for path in sidecars):
                    raise ValueError(
                        "interrupted target still has SQLite sidecars after hot-journal recovery"
                    )
            if not written_items:
                if merge._sha256(target) != batch_before_sha256:
                    raise ValueError(
                        "target changed despite zero written batch items; inspect backup"
                    )
                _remove_batch_marker(target)
                return 0
            if partial_failure:
                rollback_cause = (
                    "interruption"
                    if effective_state is not None
                    and effective_state.get("phase") == "INTERRUPTED"
                    else "failure"
                )
                if (
                    batch_backup_path.is_symlink()
                    or not batch_backup_path.is_file()
                    or merge._sha256(batch_backup_path) != batch_before_sha256
                ):
                    raise RuntimeError(
                        f"pre-batch backup {batch_backup_path} missing or SHA-256 mismatch; "
                        "cannot restore after an interrupted batch"
                    )
                interrupted_sha256 = merge._sha256(target)
                merge._restore(batch_backup_path, target, batch_before_sha256)
                _cleanup_evidence_files(written_items)
                merge._append_log(
                    _batch_changelog_path(target, clone_target),
                    {
                        "time_utc": datetime.now(UTC).isoformat(),
                        "task_id": run_id,
                        "operation": "import_queue_batch_rollback",
                        "target": str(target),
                        "before_sha256": interrupted_sha256,
                        "after_sha256": batch_before_sha256,
                        "restored_from_backup": str(batch_backup_path),
                        "integrity_check": f"not_run_after_{rollback_cause}",
                        "foreign_key_check": f"not_run_after_{rollback_cause}",
                        "reason": f"queue item {rollback_cause}; restored entire batch",
                        "batch_run_id": run_id,
                        "written_sources": [
                            str(entry.get("source", "")) for entry in written_items
                        ],
                    },
                )
                if effective_state is not None:
                    written_sources = {
                        str(entry.get("source", "")) for entry in written_items
                    }
                    for item_state in cast(
                        list[dict[str, Any]], effective_state.get("items", [])
                    ):
                        if item_state.get("source") in written_sources or item_state.get(
                            "state"
                        ) in {"進行中", "停止", "等空間"}:
                            item_state["state"] = "已還原"
                    # Preserve the original failure class (notably KeyboardInterrupt)
                    # captured by _run before this rollback path was entered.
                    if effective_state.get("phase") not in {"FAILED", "INTERRUPTED"}:
                        effective_state["phase"] = "FAILED"
                    if not effective_state.get("reason"):
                        effective_state["reason"] = (
                            f"queue item {rollback_cause}; entire batch restored to "
                            "pre-batch SHA-256"
                        )
                    _write_run_state(effective_state)
                    _write_state(effective_state)
                    _write_state(effective_state, summary=True)
                _remove_batch_marker(target)
                print(
                    f"BATCH_ABORTED: restored entire batch to {batch_before_sha256}; "
                    "all source files retained",
                    file=sys.stderr,
                )
                return 1
            try:
                merge._verify_target_integrity(target)
            except BaseException as check_exc:
                failed_sha256 = merge._sha256(target)
                if (
                    batch_backup_path.is_symlink()
                    or not batch_backup_path.is_file()
                    or merge._sha256(batch_backup_path) != batch_before_sha256
                ):
                    raise RuntimeError(
                        f"pre-batch backup {batch_backup_path} missing or SHA-256 mismatch; "
                        f"cannot restore after batch integrity failure: {check_exc}"
                    ) from check_exc
                merge._restore(batch_backup_path, target, batch_before_sha256)
                _cleanup_evidence_files(written_items)
                merge._append_log(
                    _batch_changelog_path(target, clone_target),
                    {
                        "time_utc": datetime.now(UTC).isoformat(),
                        "task_id": run_id,
                        "operation": "import_queue_batch_rollback",
                        "target": str(target),
                        "before_sha256": failed_sha256,
                        "after_sha256": batch_before_sha256,
                        "restored_from_backup": str(batch_backup_path),
                        "integrity_check": "failed",
                        "foreign_key_check": "failed",
                        "reason": f"{type(check_exc).__name__}: {check_exc}",
                        "batch_run_id": run_id,
                        "written_sources": [
                            str(entry.get("source", "")) for entry in written_items
                        ],
                    },
                )
                if effective_state is not None:
                    written_sources = {
                        str(entry.get("source", "")) for entry in written_items
                    }
                    for item_state in cast(list[dict[str, Any]], effective_state.get("items", [])):
                        if item_state.get("source") in written_sources:
                            item_state["state"] = "已還原"
                    effective_state["phase"] = "FAILED"
                    effective_state["reason"] = (
                        f"batch integrity check failed and rolled back: "
                        f"{type(check_exc).__name__}: {check_exc}"
                    )
                    _write_run_state(effective_state)
                    _write_state(effective_state)
                    _write_state(effective_state, summary=True)
                _remove_batch_marker(target)
                print(
                    f"BATCH_INTEGRITY_FAILED: rolled back to {batch_before_sha256}; "
                    f"sources retained; reason: {type(check_exc).__name__}: {check_exc}",
                    file=sys.stderr,
                )
                return 1

            # Passed the single full integrity check for the entire batch.
            verified_sha256 = merge._sha256(target)
            merge._append_log(
                _batch_changelog_path(target, clone_target),
                {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "task_id": run_id,
                    "operation": "import_queue_batch_integrity_check",
                    "target": str(target),
                    "before_sha256": verified_sha256,
                    "after_sha256": verified_sha256,
                    "batch_before_sha256": batch_before_sha256,
                    "batch_backup": str(batch_backup_path),
                    "latest_backup": str(latest_backup_path),
                    "integrity_check": "ok",
                    "foreign_key_check": "ok",
                    "batch_run_id": run_id,
                    "sources": [str(entry.get("source", "")) for entry in written_items],
                },
            )
            if clone_target is None:
                for entry in written_items:
                    for key in ("source", "manifest"):
                        raw_path = entry.get(key)
                        if isinstance(raw_path, str) and raw_path:
                            candidate = Path(raw_path)
                            if candidate.is_file() and not candidate.is_symlink():
                                candidate.unlink()
            _remove_batch_marker(target)
            if len(written_items) >= 2 and batch_backup_path != latest_backup_path:
                expected_delete = {str(batch_backup_path)}
                expected_keep = str(latest_backup_path)
                expected_all = expected_delete | {expected_keep}

                def approve_final_cleanup(plan: backup_retention.Plan) -> bool:
                    rows = [row for row in plan.rows if row.action in {"KEEP", "DELETE"}]
                    return (
                        {str(row.path) for row in rows} == expected_all
                        and {str(row.path) for row in plan.deletions} == expected_delete
                        and len(plan.kept) == 1
                        and str(plan.kept[0].path) == expected_keep
                    )

                cleanup_output = io.StringIO()
                cleanup_code = backup_retention.execute_approved_cleanup(
                    approve_final_cleanup,
                    runtime=_retention_runtime(target, clone_target),
                    stdout=cleanup_output,
                )
                details = cleanup_output.getvalue()
                print(details, end="" if details.endswith("\n") else "\n")
                if cleanup_code != 0:
                    raise RuntimeError(
                        "batch integrity check passed, but retiring the pre-batch backup failed"
                    )
            if effective_state is not None:
                written_sources = {
                    str(entry.get("source", "")) for entry in written_items
                }
                for item_state in cast(list[dict[str, Any]], effective_state.get("items", [])):
                    if item_state.get("source") in written_sources:
                        item_state["state"] = "完成"
                if not partial_failure:
                    effective_state["phase"] = "COMPLETED"
                    effective_state["reason"] = None
                effective_state["space_wait"] = None
                _write_run_state(effective_state)
                _write_state(effective_state)
                _write_state(effective_state, summary=True)
            print(
                f"BATCH_INTEGRITY_OK: verified {len(written_items)} written source(s); "
                f"sha256={verified_sha256}",
                flush=True,
            )
            return 0
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def _refuse_unrecoverable_batch_marker(target: Path) -> None:
    """Refuse before any run state is written, so the pending run's record survives.

    An untouched zero-write marker is left for the locked recovery step.
    """
    if not os.path.lexists(merge._batch_integrity_marker(target)):
        return
    data = _read_batch_marker(target)
    if data["written_items"] or merge._sha256(target) != data["batch_before_sha256"]:
        merge._check_batch_integrity_pending(target)


def _run(
    items: list[Item],
    target: Path,
    clone_target: Path | None,
    *,
    run_state: dict[str, Any] | None = None,
    space_lease: _QueueSpaceLease | None = None,
    space_wait_max_minutes: float = SPACE_WAIT_MAX_MINUTES,
    space_wait_poll_seconds: float = SPACE_WAIT_POLL_SECONDS,
    queue_lock_fd: int | None = None,
) -> int:
    _refuse_unrecoverable_batch_marker(target)
    if run_state is None:
        run_state = _new_run_state([item.source for item in items])
    run_state["items"] = [
        {"source": str(item.source), "backup": str(item.backup_path), "state": "未開始"}
        for item in items
    ]
    run_state["current_item"] = None
    run_state["total_items"] = len(items)
    run_state["item_progress"] = None
    run_state["space_wait"] = None
    run_state["phase"] = "WAITING_OWNER"
    _write_run_state(run_state)
    owned_lease = space_lease is None
    active_lease = (
        space_lease
        if space_lease is not None
        else _QueueSpaceLease(lease_root(merge.canonical_project_root()))
    )
    try:
        if owned_lease and items and not active_lease.held:
            max_item = max(items, key=lambda item: item.estimate.required_bytes)
            active_lease.acquire(max_item.estimate, _queue_lease_paths(items, target))
        expected_target_identity = (
            items[0].expected_target_identity
            if items and items[0].expected_target_identity is not None
            else _target_identity(target)
        )
        if not _visible_terminal():
            run_state["phase"] = "TERMINAL_MISMATCH"
            run_state["reason"] = "a visible interactive terminal is required"
            _write_run_state(run_state)
            print("a visible interactive terminal is required", file=sys.stderr)
            return 1
        if _low_battery():
            run_state["phase"] = "PREFLIGHT_FAILED"
            run_state["reason"] = "low battery: connect power before importing"
            _write_run_state(run_state)
            print("low battery: connect power before importing", file=sys.stderr)
            return 1
        sys.stdout.flush()
        run_state["phase"] = "WAITING_OWNER"
        _write_run_state(run_state)
        send_macos_notification("匯入清單已顯示, 請回終端機確認。")
        if (
            confirm_owner_write(
                "Import the listed files? [y/N] ", notification_message="請回終端機確認匯入清單。"
            )
            != "y"
        ):
            print("Cancelled")
            run_state["phase"] = "REJECTED"
            run_state["reason"] = "Owner declined the import list"
            _write_run_state(run_state)
            return 1
        lock_fd = queue_lock_fd
        owns_lock = lock_fd is None
        if lock_fd is None:
            lock_fd, conflict = _acquire_queue_lock([item.source for item in items])
            if lock_fd is None:
                run_state["phase"] = "LOCK_CONFLICT"
                run_state["reason"] = "another import queue is running"
                _write_run_state(run_state)
                _print_lock_conflict(conflict, [item.source for item in items])
                return 1
        if clone_target is None and (code := _formal_freshness()):
            run_state["phase"] = "PREFLIGHT_FAILED"
            run_state["reason"] = (
                "確認期間匯入或備份相依檔已更新, 沒有寫入任何資料; "
                "請更新主 checkout 後重跑 (檔案清單見上方 freshness 檢查)"
            )
            _write_run_state(run_state)
            print(run_state["reason"], file=sys.stderr)
            if owns_lock:
                os.close(lock_fd)
            return code
        state = run_state
        try:
            with merge._acquire_writer_lock(target):
                _recover_zero_write_batch_marker(target)
                merge._check_batch_integrity_pending(target)
        except BaseException as exc:
            state["phase"] = "FAILED"
            state["reason"] = f"{type(exc).__name__}: {exc}"
            _write_run_state(state)
            _write_state(state)
            print(state["reason"], file=sys.stderr)
            os.close(lock_fd)
            return 1
        state["phase"] = "RUNNING"
        state["reason"] = None
        result = 1
        written_items: list[dict[str, Any]] = []
        batch_before_sha256: str | None = None
        batch_marker_created = False
        stopped_between_items = False
        batch_backup_path = items[0].backup_path if items else None
        try:
            _write_run_state(state)
            _write_state(state)
            with merge._interrupt_to_exception():
                for index, item in enumerate(items):
                    state["current_item"] = index + 1
                    state["total_items"] = len(items)
                    state["item_progress"] = f"{index + 1}/{len(items)}"
                    if _low_battery():
                        raise ValueError("low battery: connect power before continuing")
                    _wait_for_item_space(
                        item,
                        index,
                        len(items),
                        target,
                        state,
                        own_code=active_lease.code if active_lease.held else None,
                        poll_seconds=space_wait_poll_seconds,
                        max_minutes=space_wait_max_minutes,
                    )
                    _verify_item_ready(
                        items, index, target, clone_target, expected_target_identity
                    )
                    if index == 0 and batch_backup_path is not None:
                        batch_before_sha256 = merge._sha256(target)
                        _write_batch_marker(
                            target,
                            {
                                "run_id": state["run_id"],
                                "status": "PENDING_BATCH_CHECK",
                                "target": str(target),
                                "clone_target": (
                                    str(clone_target) if clone_target is not None else None
                                ),
                                "batch_before_sha256": batch_before_sha256,
                                "batch_backup_path": str(batch_backup_path),
                                "latest_backup_path": str(batch_backup_path),
                                "current_target_sha256": batch_before_sha256,
                                "planned_sources": [str(entry.source) for entry in items],
                                "written_items": [],
                            },
                        )
                        batch_marker_created = True
                    state["phase"] = "RUNNING"
                    state["space_wait"] = None
                    state["items"][index]["state"] = "進行中"
                    _write_run_state(state)
                    _write_state(state)

                    def confirm(value: dict[str, Any], *, expected: Item = item) -> bool:
                        if value != expected.approval:
                            raise ValueError(f"approved preview changed: {expected.source}")
                        return True

                    observed_batch_record: list[dict[str, Any]] = []

                    # Hand off space reservation to msa_merge so queue and merge
                    # leases never double-count the same import.
                    active_lease.release()
                    error_output = StderrRecorder(sys.stderr)
                    with redirect_stderr(error_output):
                        if item.take_over_lineage:
                            code = queue_takeover.merge_takeover_item(
                                item.source,
                                target,
                                clone_target=clone_target,
                                backup_path=item.backup_path,
                                expected_approval=item.approval,
                                batch_run_id=str(state["run_id"]),
                                batch_record_observer=observed_batch_record.append,
                            )
                        else:
                            code = merge._merge_and_activate_single_version_cohorts(
                                item.source,
                                execute=True,
                                clone_target=clone_target,
                                allow_identical_overlap=False,
                                accept_activated_holds=False,
                                confirmation=confirm,
                                backup_path=item.backup_path,
                                defer_full_integrity_check=True,
                                defer_source_cleanup=True,
                                batch_run_id=str(state["run_id"]),
                                batch_record_observer=observed_batch_record.append,
                            )
                    if code:
                        detail = error_output.text.strip()
                        raise ValueError(
                            detail or f"import failed for {item.source} (exit {code})"
                        )
                    item_record: dict[str, Any] = (
                        observed_batch_record[-1]
                        if observed_batch_record
                        else {
                            "source": str(item.source),
                            "manifest": str(item.source.parent / "MERGE_PENDING.json"),
                            "backup": str(item.backup_path),
                            "after_sha256": merge._sha256(target),
                            "created_evidence_files": [],
                        }
                    )
                    written_items.append(item_record)
                    if batch_marker_created and batch_before_sha256 is not None:
                        _write_batch_marker(
                            target,
                            {
                                "run_id": state["run_id"],
                                "status": "PENDING_BATCH_CHECK",
                                "target": str(target),
                                "clone_target": (
                                    str(clone_target) if clone_target is not None else None
                                ),
                                "batch_before_sha256": batch_before_sha256,
                                "batch_backup_path": str(batch_backup_path),
                                "latest_backup_path": str(item.backup_path),
                                "current_target_sha256": item_record.get("after_sha256"),
                                "planned_sources": [str(entry.source) for entry in items],
                                "written_items": written_items,
                            },
                        )
                    state["items"][index]["state"] = "已寫入，待整批檢查"  # noqa: RUF001
                    _write_run_state(state)
                    _write_state(state)
                    if (
                        index == 1
                        and batch_backup_path is not None
                        and item.backup_path is not None
                    ):
                        # Keep both the pre-batch backup (B_0) and this backup (B_1).
                        current_plan = backup_retention.build_plan(
                            _retention_runtime(target, clone_target),
                            keep=1,
                            protect_paths=frozenset({batch_backup_path}),
                        )
                        current_row = next(
                            (
                                row
                                for row in current_plan.kept
                                if str(row.path) == str(item.backup_path)
                            ),
                            None,
                        )
                        if current_row is None:
                            raise ValueError(
                                "backup retention did not preserve the approved newest backup"
                            )
                        item.retained_backup_signature = _row_identity(current_row)
                        state["items"][index]["backup_cleanup"] = "保留整批前備份與最新備份"
                        state["items"][index]["retained_backup_signature"] = (
                            item.retained_backup_signature
                        )
                    else:
                        cleanup_code, cleanup_message, retained_signature = (
                            _cleanup_older_backups(items, index, target, clone_target)
                        )
                        state["items"][index]["backup_cleanup"] = cleanup_message
                        _write_run_state(state)
                        _write_state(state)
                        if cleanup_code:
                            raise ValueError(
                                f"backup retention refused after {item.source}; queue stopped"
                            )
                        state["items"][index]["backup_cleanup"] = "完成"
                        if retained_signature is None:
                            raise ValueError(
                                "backup retention did not preserve the approved newest backup"
                            )
                        item.retained_backup_signature = retained_signature
                        state["items"][index]["retained_backup_signature"] = retained_signature
                    expected_target_identity = _target_identity(target)
                    _write_run_state(state)
                    if index + 1 < len(items):
                        if clone_target is None and (code := _formal_freshness()):
                            stopped_between_items = True
                            raise ValueError(
                                "匯入或備份相依檔在批次執行期間更新; "
                                f"已停止下一份來源 (freshness exit {code})"
                            )
                        remaining_items = items[index + 1 :]
                        max_remaining = max(
                            remaining_items, key=lambda entry: entry.estimate.required_bytes
                        )
                        active_lease.acquire(
                            max_remaining.estimate,
                            _queue_lease_paths(remaining_items, target),
                        )
                if batch_marker_created:
                    final_code = _finalize_pending_batch(
                        target,
                        clone_target,
                        state=state,
                        lock_held=True,
                        partial_failure=False,
                    )
                    if final_code != 0:
                        return 1
            result = 0
            state["phase"] = "COMPLETED"
            state["space_wait"] = None
        except BaseException as exc:
            state["phase"] = "INTERRUPTED" if isinstance(exc, KeyboardInterrupt) else "FAILED"
            state["reason"] = f"{type(exc).__name__}: {exc}"
            state["space_wait"] = None
            for item_state in state["items"]:
                if item_state["state"] == "進行中":
                    item_state["state"] = "停止"
                elif item_state["state"] == "等空間":
                    item_state["state"] = "未開始"
            print(state["reason"], file=sys.stderr)
            if batch_marker_created:
                if written_items:
                    try:
                        _finalize_pending_batch(
                            target,
                            clone_target,
                            state=state,
                            lock_held=True,
                            # A code-change stop between items leaves only whole,
                            # committed items, so keep them and check the batch.
                            partial_failure=not stopped_between_items,
                        )
                    except BaseException as final_exc:
                        state["reason"] = (
                            f"{state['reason']}; batch check error: "
                            f"{type(final_exc).__name__}: {final_exc}"
                        )
                        print(state["reason"], file=sys.stderr)
                elif batch_before_sha256 is not None:
                    try:
                        if merge._sha256(target) == batch_before_sha256:
                            _remove_batch_marker(target)
                    except BaseException:
                        pass
        finally:
            try:
                _write_run_state(state)
                _write_state(state)
                _write_state(state, summary=True)
            finally:
                if owns_lock:
                    os.close(lock_fd)
        return result
    finally:
        if owned_lease:
            active_lease.release()


def _cleanup_older_backups(
    items: list[Item],
    index: int,
    target: Path,
    clone_target: Path | None,
) -> tuple[int, str, list[object] | None]:
    item = items[index]
    if item.backup_path is None or item.backup_plan_signature is None:
        return 1, "missing approved backup identity", None
    pre_batch_backup = items[0].backup_path if index >= 2 else None
    expected_delete = (
        {str(path) for path in item.initial_backup_paths}
        if index == 0
        else {str(items[index - 1].backup_path)}
    )
    current_backup = str(item.backup_path)
    expected_kept = {current_backup}
    if pre_batch_backup is not None:
        expected_kept.add(str(pre_batch_backup))
    expected_paths = expected_delete | expected_kept
    expected_existing: dict[str, list[object]] = {}
    if index == 0:
        for identity in item.initial_backup_identities:
            expected_existing[str(identity[0])] = identity
    for previous in items[:index]:
        if previous.backup_path is None or previous.retained_backup_signature is None:
            return 1, "missing prior queue backup", None
        expected_existing[str(previous.backup_path)] = previous.retained_backup_signature

    captured: list[backup_retention.Plan] = []

    def approve(plan: backup_retention.Plan) -> bool:
        rows = [row for row in plan.rows if row.action in {"KEEP", "DELETE"}]
        if {str(row.path) for row in rows} != expected_paths:
            return False
        if {str(row.path) for row in plan.deletions} != expected_delete:
            return False
        if {str(row.path) for row in plan.kept} != expected_kept:
            return False
        for row in rows:
            path = str(row.path)
            if path == current_backup:
                if row.action != "KEEP":
                    return False
                continue
            if expected_existing.get(path) != _row_identity(row):
                return False
        captured.append(plan)
        return True

    output = io.StringIO()
    protect: frozenset[Path] = (
        frozenset({pre_batch_backup}) if pre_batch_backup is not None else frozenset()
    )
    code = backup_retention.execute_approved_cleanup(
        approve,
        runtime=_retention_runtime(target, clone_target),
        stdout=output,
        protect_paths=protect,
    )
    details = output.getvalue()
    print(details, end="" if details.endswith("\n") else "\n")
    retained_signature = None
    if code == 0 and captured:
        kept_row = next(
            (row for row in captured[-1].kept if str(row.path) == current_backup),
            None,
        )
        if kept_row is not None:
            retained_signature = _row_identity(kept_row)
    return code, details.strip(), retained_signature


def _backup_boundary_error(
    items: list[Item], index: int, target: Path, clone_target: Path | None
) -> str | None:
    if not items or items[index].backup_plan_signature is None:
        return "missing approved backup signature; queue stopped"
    protect: frozenset[Path] = (
        frozenset({items[0].backup_path})
        if index >= 2 and items[0].backup_path is not None
        else frozenset()
    )
    plan = backup_retention.build_plan(
        _retention_runtime(target, clone_target),
        keep=1,
        protect_paths=protect,
    )
    if index == 0:
        if _retention_signature(plan) != items[index].backup_plan_signature:
            return "approved backup list changed after confirmation; queue stopped"
        return None
    previous = items[index - 1]
    if previous.backup_path is None or previous.retained_backup_signature is None:
        return "previous stage backup is not verified; queue stopped"
    candidates = [row for row in plan.rows if row.action in {"KEEP", "DELETE"}]
    if index == 1:
        if (
            len(candidates) != 1
            or plan.deletions
            or len(plan.kept) != 1
            or str(plan.kept[0].path) != str(previous.backup_path)
            or _row_identity(plan.kept[0]) != previous.retained_backup_signature
        ):
            return "backup set changed between imports; queue stopped before the next stage"
        return None
    pre_batch = items[0]
    if pre_batch.backup_path is None or pre_batch.retained_backup_signature is None:
        return "pre-batch backup is not verified; queue stopped"
    kept_by_path = {str(row.path): row for row in plan.kept}
    expected_paths = {str(pre_batch.backup_path), str(previous.backup_path)}
    if (
        len(candidates) != len(expected_paths)
        or plan.deletions
        or set(kept_by_path) != expected_paths
        or _row_identity(kept_by_path[str(pre_batch.backup_path)])
        != pre_batch.retained_backup_signature
        or _row_identity(kept_by_path[str(previous.backup_path)])
        != previous.retained_backup_signature
    ):
        return "backup set changed between imports; queue stopped before the next stage"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("plan", "run", "status", "stop", "complete-batch-check")
    )
    parser.add_argument("--source", action="append", type=Path, default=[])
    parser.add_argument(
        "--take-over-lineage-source",
        action="append",
        type=Path,
        default=[],
        metavar="STAGE",
        help="Mark one listed --source stage as a lineage takeover; repeatable.",
    )
    parser.add_argument("--clone-target", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument(
        "--space-wait-max-minutes", type=float, default=SPACE_WAIT_MAX_MINUTES
    )
    parser.add_argument(
        "--space-wait-poll-seconds", type=float, default=SPACE_WAIT_POLL_SECONDS
    )
    args = parser.parse_args(argv)
    if args.action == "status":
        print(json.dumps(_status_snapshot(), ensure_ascii=False, indent=2))
        return 0
    if args.action == "stop":
        if not args.run_id:
            parser.error("stop requires --run-id")
        return _stop_run(args.run_id)
    if args.action == "complete-batch-check":
        try:
            official_tool = merge.canonical_project_root() / "tools" / "msa_import_queue.py"
            if (
                args.clone_target is None
                and Path(__file__).resolve() != official_tool.resolve()
            ):
                raise ValueError("formal batch check requires the main checkout's queue tool")
            if args.clone_target is None:
                version = merge.check_official_tool_version(
                    "msa_merge", ["--execute"], tool_path=Path(merge.__file__)
                )
                retention_version = backup_retention.check_official_tool_version(
                    backup_retention.TOOL_NAME,
                    ["--execute"],
                    tool_path=Path(backup_retention.__file__),
                )
                freshness = _formal_freshness()
                if version or retention_version or freshness:
                    return version or retention_version or freshness
            target = (
                merge._registered_backfill_database()
                if args.clone_target is None
                else merge._validated_clone_target(
                    args.clone_target, merge.canonical_project_root()
                )
            )
            if not os.path.lexists(merge._batch_integrity_marker(target)):
                print("沒有待整批檢查的項目。")
                return 0
            marker = _read_batch_marker(target)
            run_id = str(marker["run_id"])
            run_state = _load_or_init_run_state(run_id, None)
            observed = next(
                (state for state in _read_run_states() if state.get("run_id") == run_id),
                None,
            )
            interrupted = (
                run_state is not None and run_state.get("phase") in {"FAILED", "INTERRUPTED"}
            ) or (
                observed is not None
                and observed.get("observed_phase") in {"INTERRUPTED", "PID_REUSED"}
            )
            return _finalize_pending_batch(
                target,
                args.clone_target,
                state=run_state,
                partial_failure=interrupted,
            )
        except Exception as exc:
            print(f"msa_import_queue: {exc}", file=sys.stderr)
            return 1
    if len(args.source) < 2:
        parser.error("at least two --source paths are required")
    completed = False
    run_state: dict[str, Any] | None = None
    queue_lock_fd: int | None = None
    queue_lease = (
        _QueueSpaceLease(lease_root(merge.canonical_project_root()))
        if args.action == "run"
        else None
    )
    if args.action == "run":
        queue_lock_fd, conflict = _acquire_queue_lock(args.source)
        if queue_lock_fd is None:
            _print_lock_conflict(conflict, args.source)
            return 1
        run_state = _new_run_state(args.source)
    try:
        with merge._interrupt_to_exception():
            early_estimate: SpaceEstimate | None = None
            if args.action == "run":
                if not _visible_terminal():
                    if run_state is not None:
                        run_state["phase"] = "TERMINAL_MISMATCH"
                        run_state["reason"] = "a visible interactive terminal is required"
                        _write_run_state(run_state)
                    print("a visible interactive terminal is required", file=sys.stderr)
                    return 1
                official_tool = merge.canonical_project_root() / "tools" / "msa_import_queue.py"
                if (
                    args.clone_target is None
                    and Path(__file__).resolve() != official_tool.resolve()
                ):
                    raise ValueError("formal imports require the main checkout's queue tool")
                version = merge.check_official_tool_version(
                    "msa_merge", ["--execute"], tool_path=Path(merge.__file__)
                )
                retention_version = backup_retention.check_official_tool_version(
                    backup_retention.TOOL_NAME,
                    ["--execute"],
                    tool_path=Path(backup_retention.__file__),
                )
                freshness = _formal_freshness()
                if version or retention_version or freshness:
                    code = version or retention_version or freshness
                    if run_state is not None:
                        run_state["phase"] = "PREFLIGHT_FAILED"
                        run_state["reason"] = f"official freshness check returned {code}"
                        _write_run_state(run_state)
                    return code
                if _low_battery():
                    if run_state is not None:
                        run_state["phase"] = "PREFLIGHT_FAILED"
                        run_state["reason"] = "low battery: connect power before importing"
                        _write_run_state(run_state)
                    print("low battery: connect power before importing", file=sys.stderr)
                    return 1
                if not prevent_idle_sleep(os.getpid()):
                    raise RuntimeError("cannot prevent idle sleep; refusing to run")
            elif sys.platform == "darwin" and not prevent_idle_sleep(os.getpid()):
                raise RuntimeError("cannot prevent idle sleep; refusing to plan")
            target = (
                merge._registered_backfill_database()
                if args.clone_target is None
                else merge._validated_clone_target(
                    args.clone_target, merge.canonical_project_root()
                )
            )
            if args.action == "run":
                if run_state is None:
                    raise RuntimeError("run state was not initialized")
                run_state["target"] = str(target)
                queue_lease = _QueueSpaceLease(
                    lease_root(merge.canonical_project_root())
                )
                _check_source_paths(args.source)
                early_estimate = _early_batch_estimate(args.source, target)
                early_paths = [target.parent, Path(f"{target}-journal")]
                print(
                    "EARLY_SPACE_ESTIMATE "
                    f"sources={len(args.source)} cells={early_estimate.cells} "
                    f"tickets={early_estimate.tickets} required={early_estimate.required_bytes} "
                    f"({early_estimate.required_bytes / GIB:.3f} GiB)",
                    flush=True,
                )
                acquired, lease_output = queue_lease.acquire(early_estimate, early_paths)
                if not acquired:
                    run_state["phase"] = "PREFLIGHT_FAILED"
                    run_state["reason"] = "insufficient space before full database check"
                    _write_run_state(run_state)
                    print(lease_output, file=sys.stderr)
                    return 1
            watcher: tuple[threading.Event, threading.Thread] | None = None
            if early_estimate is not None:
                watcher = _start_preflight_watch(target, early_estimate, time.monotonic())
            try:
                items, errors = _plan(
                    args.source,
                    target,
                    clone_target=args.clone_target,
                    space_lease=queue_lease,
                    take_over_sources=frozenset(args.take_over_lineage_source),
                )
            finally:
                if watcher is not None:
                    watcher[0].set()
                    watcher[1].join(timeout=2)
            if run_state is not None:
                run_state["items"] = [
                    {"source": str(item.source), "backup": str(item.backup_path), "state": "未開始"}
                    for item in items
                ]
                run_state["total_items"] = len(items)
            if errors:
                if run_state is not None:
                    run_state["phase"] = "PREFLIGHT_FAILED"
                    run_state["reason"] = "; ".join(errors)
                    _write_run_state(run_state)
                return 1
            result = (
                _run(
                    items,
                    target,
                    args.clone_target,
                    run_state=run_state,
                    space_lease=queue_lease,
                    space_wait_max_minutes=args.space_wait_max_minutes,
                    space_wait_poll_seconds=args.space_wait_poll_seconds,
                    queue_lock_fd=queue_lock_fd,
                )
                if args.action == "run" else 0
            )
            completed = result == 0
            return result
    except BaseException as exc:
        if run_state is not None:
            if isinstance(exc, KeyboardInterrupt):
                phase = "INTERRUPTED"
            elif run_state.get("phase") == "PREFLIGHT":
                phase = "PREFLIGHT_FAILED"
            else:
                phase = "FAILED"
            run_state["phase"] = phase
            run_state["reason"] = f"{type(exc).__name__}: {exc}"
            _write_run_state(run_state)
        print(f"msa_import_queue: {exc}", file=sys.stderr)
        return 1
    finally:
        if queue_lease is not None:
            queue_lease.release()
        _release_queue_lock(queue_lock_fd)
        if args.action == "run":
            send_macos_notification(
                "匯入佇列完成。" if completed else "匯入佇列已停止, 請查看狀態。"
            )


if __name__ == "__main__":
    raise SystemExit(main())
