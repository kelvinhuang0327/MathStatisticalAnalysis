#!/usr/bin/env python3
"""Plan or run a sequence of independently verified replay imports."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.interfaces.cli.power_status import parse_pmset_battery_output
from tools import msa_merge as merge
from tools.msa_merge_lineage_decisions import (
    _RUN_LINKS_COHORT_SQL,
    _declaring_runs,
    _selection_manifest_filter,
)
from tools.msa_merge_runtime import (
    _process_is_alive,
    confirm_owner_write,
    prevent_idle_sleep,
    send_macos_notification,
)
from tools.msa_merge_safety import GIB, clone_space_requirement
from tools.msa_merge_space import (
    SpaceEstimate,
    estimate_space,
    estimate_stage,
    lease_root,
    reserved_by_others,
)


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


def _space(items: list[Item], target: Path) -> list[str]:
    free = shutil.disk_usage(target.parent).free
    reserved, _ = reserved_by_others(lease_root(merge.canonical_project_root()), free)
    free -= reserved
    errors: list[str] = []
    for item in items:
        if free < item.estimate.required_bytes:
            errors.append(
                f"insufficient space for {item.source}: "
                f"need {item.estimate.required_bytes}, available {free}"
            )
        free -= item.estimate.preview_peak_bytes
        item.remaining = free
    return errors


def _table(items: list[Item]) -> None:
    print("source | strategies | cells | tickets | activations | required GiB | remaining GiB")
    for item in items:
        activation = f"{len(item.projected_activation or [])} (projected)"
        print(
            f"{item.source} | {len(item.strategies)} | {item.estimate.cells} | "
            f"{item.estimate.tickets} | {activation} | "
            f"{item.estimate.required_bytes / GIB:.2f} | {item.remaining / GIB:.2f}"
        )
        print(f"  stage_sha256={item.stage_sha256} manifest_sha256={item.manifest_sha256}")
        if item.approval is not None:
            print(json.dumps(item.approval, ensure_ascii=False, sort_keys=True))
        else:
            print(
                json.dumps({"projected_activation": item.projected_activation}, ensure_ascii=False)
            )


def _plan(sources: list[Path], target: Path) -> tuple[list[Item], list[str]]:
    root = merge.canonical_project_root()
    registry = merge.verify_registry(root)
    if registry.status != "OK":
        raise ValueError(f"registry verification is {registry.status}")
    merge.require_project_database_write_ready(target)
    merge._prepare_import_target(target)
    print("TARGET_INTEGRITY_OK", flush=True)
    items = _inventory(sources, target)
    for item in items:
        item.projected_activation = _project_activation(item, target)
        item.approval = json.loads(json.dumps({
            "source": str(item.source),
            "stage_sha256": item.stage_sha256,
            "manifest_sha256": item.manifest_sha256,
            "cells": item.estimate.cells,
            "tickets": item.estimate.tickets,
            "activation": item.projected_activation,
        }, sort_keys=True))
    errors = _space(items, target)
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


def _run(items: list[Item], target: Path, clone_target: Path | None) -> int:
    if not _visible_terminal():
        print("a visible interactive terminal is required", file=sys.stderr)
        return 1
    if _low_battery():
        print("low battery: connect power before importing", file=sys.stderr)
        return 1
    sys.stdout.flush()
    send_macos_notification("匯入清單已顯示, 請回終端機確認。")
    if (
        confirm_owner_write(
            "Import the listed files? [y/N] ", notification_message="請回終端機確認匯入清單。"
        )
        != "y"
    ):
        print("Cancelled")
        return 1
    lock_path = _state_path().with_name("queue.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(lock_fd)
        print("another import queue is running", file=sys.stderr)
        return 1
    state: dict[str, Any] = {
        "items": [{"source": str(item.source), "state": "未開始"} for item in items],
        "reason": None,
        "pid": os.getpid(),
    }
    result = 1
    try:
        _write_state(state)
        with merge._interrupt_to_exception():
            for index, item in enumerate(items):
                if _low_battery():
                    raise ValueError("low battery: connect power before continuing")
                errors = _space(items[index:], target)
                if errors:
                    raise ValueError(errors[0])
                state["items"][index]["state"] = "進行中"
                _write_state(state)
                source = merge._resolve_stage_source(item.source)
                manifest = source.parent / "MERGE_PENDING.json"
                if (
                    source != item.source
                    or manifest.is_symlink()
                    or not manifest.is_file()
                    or merge.source_database_hash(source) != item.stage_sha256
                    or merge._sha256(manifest) != item.manifest_sha256
                ):
                    raise ValueError(f"approved source or manifest changed: {item.source}")

                def confirm(value: dict[str, Any], *, expected: Item = item) -> bool:
                    if value != expected.approval:
                        raise ValueError(f"approved preview changed: {expected.source}")
                    return True

                code = merge._merge_and_activate_single_version_cohorts(
                    item.source,
                    execute=True,
                    clone_target=clone_target,
                    allow_identical_overlap=False,
                    accept_activated_holds=False,
                    confirmation=confirm,
                )
                if code:
                    raise ValueError(f"import failed for {item.source} (exit {code})")
                state["items"][index]["state"] = "完成"
                _write_state(state)
        result = 0
    except BaseException as exc:
        state["reason"] = f"{type(exc).__name__}: {exc}"
        for item_state in state["items"]:
            if item_state["state"] == "進行中":
                item_state["state"] = "停止"
        print(state["reason"], file=sys.stderr)
    finally:
        try:
            _write_state(state)
            _write_state(state, summary=True)
        finally:
            os.close(lock_fd)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "run", "status"))
    parser.add_argument("--source", action="append", type=Path, default=[])
    parser.add_argument("--clone-target", type=Path)
    args = parser.parse_args(argv)
    if args.action == "status":
        try:
            state: dict[str, Any] = json.loads(_state_path().read_text(encoding="utf-8"))
            if state.get("reason") is None and any(
                item.get("state") == "進行中" for item in state.get("items", [])
            ):
                pid = state.get("pid")
                if isinstance(pid, int) and not _process_is_alive(pid):
                    state["reason"] = "執行程序已結束; 請先檢查匯入復原狀態。"
            print(json.dumps(state, ensure_ascii=False, indent=2))
            return 0
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            print(f"status unavailable: {exc}", file=sys.stderr)
            return 1
    if len(args.source) < 2:
        parser.error("at least two --source paths are required")
    completed = False
    try:
        with merge._interrupt_to_exception():
            if args.action == "run":
                if not _visible_terminal():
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
                freshness = merge.check_main_freshness("msa_merge", ["--execute"])
                if version or freshness:
                    return version or freshness
                if _low_battery():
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
            items, errors = _plan(args.source, target)
            if errors:
                return 1
            result = _run(items, target, args.clone_target) if args.action == "run" else 0
            completed = result == 0
            return result
    except Exception as exc:
        print(f"msa_import_queue: {exc}", file=sys.stderr)
        return 1
    finally:
        if args.action == "run":
            send_macos_notification(
                "匯入佇列完成。" if completed else "匯入佇列已停止, 請查看狀態。"
            )


if __name__ == "__main__":
    raise SystemExit(main())
