#!/usr/bin/env python3
"""Plan or run a sequence of independently verified replay imports."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from contextlib import closing, redirect_stderr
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
    initial_backup_reclaim_bytes: int = 0
    initial_backup_unknown: int = 0
    retained_backup_signature: list[object] | None = None
    expected_target_identity: dict[str, Any] | None = None


class _QueueSpaceLease:
    """Hold a PID-bound space lease for the queue without double-counting."""

    def __init__(self, root: Path, *, code: str | None = None) -> None:
        self.root = root
        self.code = code or f"msa-import-queue-{os.getpid()}"
        self.held = False
        self.need_gib: float | None = None
        self.paths: tuple[Path, ...] = ()

    def acquire(self, estimate: SpaceEstimate, paths: Sequence[Path]) -> tuple[bool, str]:
        if self.held:
            self.release()
        need_gib = _lease_need_gib(estimate)
        unique_paths = tuple(dict.fromkeys(paths))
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


def _inventory(sources: list[Path], target: Path) -> list[Item]:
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
        if merge._activated_holds(target, source):
            raise ValueError(f"{source}: import would hold previously activated cohorts")
        initial = estimate_stage(
            source, target, floor_bytes=clone_space_requirement(source.stat().st_size)
        )
        # Later imports can rewrite a larger target than exists at plan time.
        # Do not cap the estimate by the original target's current size.
        estimate = estimate_space(
            initial.stage_bytes, initial.cells, initial.tickets, floor_bytes=initial.floor_bytes
        )
        items.append(Item(source, estimate, strategies, stage_sha256, manifest_sha256))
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
    retained_backup_bytes = old_backup_bytes
    errors: list[str] = []
    for index, item in enumerate(items):
        available = baseline_free - completed_permanent_bytes - retained_backup_bytes - reserved
        short = max(0, item.estimate.required_bytes - available)
        print(
            f"SPACE_STEP {index + 1}/{len(items)} "
            f"disk_free={free} completed_permanent={completed_permanent_bytes} "
            f"old_backup_retained={retained_backup_bytes} reserved_by_others={reserved} "
            f"available_for_peak={available} next_peak={item.estimate.required_bytes} short={short}"
        )
        if short:
            errors.append(
                f"insufficient space at step {index + 1} for {item.source}: "
                f"need {item.estimate.required_bytes}, available {available}, short {short}"
            )
        completed_permanent_bytes += item.estimate.growth_bytes
        retained_backup_bytes = item.estimate.rewrite_bytes
        item.remaining = (
            baseline_free - completed_permanent_bytes - retained_backup_bytes - reserved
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
        print("  Each successful stage keeps its new backup until the next stage validates.")
    for index, item in enumerate(items):
        activation = f"{len(item.projected_activation or [])} (projected)"
        print(
            f"{item.source} | {len(item.strategies)} | {item.estimate.cells} | "
            f"{item.estimate.tickets} | {activation} | "
            f"{item.estimate.required_bytes / GIB:.2f} | "
            f"{item.remaining / GIB:.2f} | {item.backup_path}"
        )
        if index + 1 < len(items):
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
) -> tuple[list[Item], list[str]]:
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
    initial_backup_reclaim = sum(row.private_bytes or 0 for row in initial_backup_rows)
    initial_backup_unknown = sum(row.private_bytes is None for row in initial_backup_rows)
    items = _inventory(sources, target)
    for item in items:
        item.backup_path = _planned_backup_path(target, clone_target)
        item.backup_plan_signature = backup_signature
        item.initial_backup_paths = initial_backup_paths
        item.initial_backup_reclaim_bytes = initial_backup_reclaim
        item.initial_backup_unknown = initial_backup_unknown
        item.expected_target_identity = target_identity
    if space_lease is not None and items:
        max_item = max(items, key=lambda item: item.estimate.required_bytes)
        space_lease.acquire(max_item.estimate, _queue_lease_paths(items, target))
    for item in items:
        item.projected_activation = _project_activation(item, target)
        item.approval = json.loads(json.dumps({
            "source": str(item.source),
            "stage_sha256": item.stage_sha256,
            "manifest_sha256": item.manifest_sha256,
            "cells": item.estimate.cells,
            "tickets": item.estimate.tickets,
            "activation": item.projected_activation,
            "backup_path": str(item.backup_path),
        }, sort_keys=True))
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
    snapshot: dict[str, Any] = {
        "items": latest.get("items", []) if latest is not None else [],
        "reason": latest.get("reason") if latest is not None else latest_error,
        "pid": latest.get("pid") if latest is not None else None,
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
    if latest_error is not None:
        snapshot["latest_result_error"] = latest_error
    return snapshot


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


def _run(
    items: list[Item],
    target: Path,
    clone_target: Path | None,
    *,
    run_state: dict[str, Any] | None = None,
    space_lease: _QueueSpaceLease | None = None,
    space_wait_max_minutes: float = SPACE_WAIT_MAX_MINUTES,
    space_wait_poll_seconds: float = SPACE_WAIT_POLL_SECONDS,
) -> int:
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
        lock_path = _state_path().with_name("queue.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(lock_fd)
            run_state["phase"] = "LOCK_CONFLICT"
            run_state["reason"] = "another import queue is running"
            _write_run_state(run_state)
            print("another import queue is running", file=sys.stderr)
            return 1
        state = run_state
        state["phase"] = "RUNNING"
        state["reason"] = None
        result = 1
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
                    state["phase"] = "RUNNING"
                    state["space_wait"] = None
                    state["items"][index]["state"] = "進行中"
                    _write_run_state(state)
                    _write_state(state)

                    def confirm(value: dict[str, Any], *, expected: Item = item) -> bool:
                        if value != expected.approval:
                            raise ValueError(f"approved preview changed: {expected.source}")
                        return True

                    # Hand off space reservation to msa_merge so queue and merge
                    # leases never double-count the same import.
                    active_lease.release()
                    error_output = StderrRecorder(sys.stderr)
                    with redirect_stderr(error_output):
                        code = merge._merge_and_activate_single_version_cohorts(
                            item.source,
                            execute=True,
                            clone_target=clone_target,
                            allow_identical_overlap=False,
                            accept_activated_holds=False,
                            confirmation=confirm,
                            backup_path=item.backup_path,
                        )
                    if code:
                        detail = error_output.text.strip()
                        raise ValueError(
                            detail or f"import failed for {item.source} (exit {code})"
                        )
                    state["items"][index]["state"] = "完成"
                    _write_run_state(state)
                    _write_state(state)
                    cleanup_code, cleanup_message, retained_signature = _cleanup_older_backups(
                        items, index, target, clone_target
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
                        remaining_items = items[index + 1 :]
                        max_remaining = max(
                            remaining_items, key=lambda entry: entry.estimate.required_bytes
                        )
                        active_lease.acquire(
                            max_remaining.estimate,
                            _queue_lease_paths(remaining_items, target),
                        )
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
        finally:
            try:
                _write_run_state(state)
                _write_state(state)
                _write_state(state, summary=True)
            finally:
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
    expected_delete = (
        {str(path) for path in item.initial_backup_paths}
        if index == 0
        else {str(items[index - 1].backup_path)}
    )
    current_backup = str(item.backup_path)
    expected_paths = expected_delete | {current_backup}
    expected_existing: dict[str, list[object]] = {}
    if index == 0:
        for signature in item.backup_plan_signature:
            if len(signature) != 10 or not isinstance(signature[1], str):
                return 1, "invalid initial backup signature", None
            path = signature[1]
            expected_existing[path] = [path, *signature[2:]]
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
        if len(plan.kept) != 1 or str(plan.kept[0].path) != current_backup:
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
    code = backup_retention.execute_approved_cleanup(
        approve,
        runtime=_retention_runtime(target, clone_target),
        stdout=output,
    )
    details = output.getvalue()
    print(details, end="" if details.endswith("\n") else "\n")
    retained_signature = None
    if code == 0 and captured:
        retained_signature = _row_identity(captured[-1].kept[0])
    return code, details.strip(), retained_signature


def _backup_boundary_error(
    items: list[Item], index: int, target: Path, clone_target: Path | None
) -> str | None:
    if not items or items[index].backup_plan_signature is None:
        return "missing approved backup signature; queue stopped"
    plan = backup_retention.build_plan(_retention_runtime(target, clone_target), keep=1)
    if index == 0:
        if _retention_signature(plan) != items[index].backup_plan_signature:
            return "approved backup list changed after confirmation; queue stopped"
        return None
    previous = items[index - 1]
    if previous.backup_path is None or previous.retained_backup_signature is None:
        return "previous stage backup is not verified; queue stopped"
    candidates = [row for row in plan.rows if row.action in {"KEEP", "DELETE"}]
    if (
        len(candidates) != 1
        or plan.deletions
        or len(plan.kept) != 1
        or str(plan.kept[0].path) != str(previous.backup_path)
        or _row_identity(plan.kept[0]) != previous.retained_backup_signature
    ):
        return "backup set changed between imports; queue stopped before the next stage"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "run", "status"))
    parser.add_argument("--source", action="append", type=Path, default=[])
    parser.add_argument("--clone-target", type=Path)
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
    if len(args.source) < 2:
        parser.error("at least two --source paths are required")
    completed = False
    run_state = _new_run_state(args.source) if args.action == "run" else None
    queue_lease = (
        _QueueSpaceLease(lease_root(merge.canonical_project_root()))
        if args.action == "run"
        else None
    )
    try:
        with merge._interrupt_to_exception():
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
                freshness = merge.check_main_freshness("msa_merge", ["--execute"])
                retention_freshness = backup_retention.check_main_freshness(
                    backup_retention.TOOL_NAME,
                    ["--execute"],
                    repo_path=merge.canonical_project_root(),
                )
                if version or retention_version or freshness or retention_freshness:
                    code = version or retention_version or freshness or retention_freshness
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
            items, errors = _plan(
                args.source,
                target,
                clone_target=args.clone_target,
                space_lease=queue_lease,
            )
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
        if args.action == "run":
            send_macos_notification(
                "匯入佇列完成。" if completed else "匯入佇列已停止, 請查看狀態。"
            )


if __name__ == "__main__":
    raise SystemExit(main())
