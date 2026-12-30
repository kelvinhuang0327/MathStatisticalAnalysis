#!/usr/bin/env python3
# ruff: noqa: RUF001 -- Traditional Chinese CLI output uses full-width punctuation.
"""Read-only, shared planning inventory with a crash-recoverable cache."""

from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

MAIN = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
SCRATCH = MAIN / ".task-data" / "_scratch"
CACHE = SCRATCH / "planner-snapshot"
PYTHON = MAIN / ".venv" / "bin" / "python"
TIMEOUT = 30.0
SCHEMA_VERSION = 4

# These collectors must either finish their entire promised scope or identify
# the snapshot as partial/unknown.  The limits keep a burst of stale metadata
# from consuming the whole snapshot deadline; they never turn skipped inputs
# into an empty or free result.
CLAIM_SCAN_BUDGET_SECONDS = 20.0
CLAIM_MAX_FILES = 20_000
CLAIM_MAX_FILE_BYTES = 8 * 1024 * 1024
CLAIM_MAX_TOTAL_BYTES = 128 * 1024 * 1024
CLAIM_MAX_EVENTS = 250_000
TASK_SCAN_BUDGET_SECONDS = 20.0
TASK_MAX_ROOTS = 512
TASK_MAX_DIRECTORIES = 50_000
TASK_MAX_FILE_BYTES = 8 * 1024 * 1024
TASK_MAX_TOTAL_BYTES = 256 * 1024 * 1024
TASK_READ_WORKERS = 8
TASK_READ_BATCH_SIZE = 64
SLOT_MAX_CAPACITY = 128
SLOT_MAX_WAITERS = 20_000


class IncompleteSourceScan(RuntimeError):
    """A bounded source scan stopped before its full coverage was established."""

    def __init__(self, source: str, reason: str, coverage: dict[str, Any]) -> None:
        self.source = source
        self.coverage = {**coverage, "complete": False}
        super().__init__(reason)


def _load_bounded_object(
    path: Path, *, source: str, max_bytes: int, coverage: dict[str, Any]
) -> tuple[dict[str, Any], int]:
    """Load one regular JSON object without following a symlink or reading unbounded bytes."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise IncompleteSourceScan(
            source, f"cannot open {path.name}: {type(exc).__name__}", coverage
        ) from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise IncompleteSourceScan(source, f"{path.name} is not a regular file", coverage)
        if metadata.st_size > max_bytes:
            raise IncompleteSourceScan(
                source,
                f"{path.name} exceeds the per-file byte limit",
                {**coverage, "file_bytes": metadata.st_size, "file_limit_bytes": max_bytes},
            )
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise IncompleteSourceScan(
                source,
                f"{path.name} grew beyond the per-file byte limit while being read",
                {**coverage, "file_limit_bytes": max_bytes},
            )
        try:
            value: Any = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IncompleteSourceScan(
                source, f"{path.name} is not valid UTF-8 JSON: {type(exc).__name__}", coverage
            ) from exc
        if not isinstance(value, dict):
            raise IncompleteSourceScan(source, f"{path.name} is not a JSON object", coverage)
        return cast(dict[str, Any], value), len(raw)
    finally:
        os.close(descriptor)


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def run(*args: str, timeout: float = 15) -> str:
    result = subprocess.run(
        args, cwd=MAIN, capture_output=True, text=True, timeout=timeout, check=True
    )
    return result.stdout


def git(*args: str) -> str:
    return run("git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args, timeout=5).strip()


def main_commit() -> str:
    # Fetch writes loose refs atomically. Read that ref directly on the hot path
    # so a cache hit does not have to start another process under memory pressure.
    git_dir = MAIN / ".git"
    ref_name = "refs/remotes/origin/main"
    try:
        value = (git_dir / ref_name).read_text(encoding="ascii").strip()
    except FileNotFoundError:
        value = ""
        try:
            for line in (git_dir / "packed-refs").read_text(encoding="ascii").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref_name:
                    value = parts[0]
                    break
        except FileNotFoundError:
            pass
    if len(value) in (40, 64) and all(char in "0123456789abcdef" for char in value):
        return value
    # Symbolic refs, reftable and malformed or absent refs are resolved by Git.
    return git("rev-parse", "--verify", "refs/remotes/origin/main^{commit}")


def collect_git() -> dict[str, Any]:
    head = git("rev-parse", "HEAD")
    main = main_commit()
    counts = git("rev-list", "--left-right", "--count", f"HEAD...{main}").split()
    return {
        "head": head,
        "main": main,
        "ahead": int(counts[0]),
        "behind": int(counts[1]),
        "changes": git("status", "--porcelain=v1"),
    }


def collect_space() -> dict[str, Any]:
    import shutil

    return {
        "available_bytes": shutil.disk_usage(MAIN).free,
        "swap": run("sysctl", "-n", "vm.swapusage", timeout=5).strip(),
    }


def collect_prs() -> list[Any]:
    output = run(
        "gh",
        "pr",
        "list",
        "--state",
        "open",
        "--limit",
        "1000",
        "--json",
        "number,title,mergeable,mergeStateStatus,url,headRefName",
        timeout=22,
    )
    value: Any = json.loads(output)
    if not isinstance(value, list):
        raise ValueError("GitHub returned a non-list")
    return cast(list[Any], value)


def collect_processes() -> dict[str, Any]:
    output = run(
        "top", "-l", "1", "-stats", "pid,command,state,mem", "-o", "mem", "-n", "9999", timeout=18
    )
    rows: list[dict[str, Any]] = []
    started = False
    for line in output.splitlines():
        if line.strip().startswith("PID ") and "MEM" in line:
            started = True
            continue
        if not started:
            continue
        columns = line.split()
        if len(columns) < 4 or not columns[0].isdigit():
            continue
        mem = columns[-1]
        suffix = mem[-1:].upper()
        try:
            amount = float(mem[:-1]) * {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}[suffix]
        except (ValueError, KeyError):
            continue
        rows.append(
            {
                "pid": int(columns[0]),
                "command": " ".join(columns[1:-2]),
                "state": columns[-2],
                "memory_mib": amount,
                "memory_raw": mem,
            }
        )
    if not started or not rows:
        raise ValueError("top did not return process memory rows")
    state_output = run("ps", "-axo", "pid=,ppid=,stat=,command=", timeout=8)
    paused: list[dict[str, Any]] = []
    by_pid = {row["pid"]: row for row in rows}
    states: list[list[str]] = []
    parents: dict[int, int] = {}
    for line in state_output.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit():
            states.append(parts)
            parents[int(parts[0])] = int(parts[1])
    for parts in states:
        if "T" in parts[2]:
            pid = int(parts[0])
            ancestors: list[int] = []
            parent = parents.get(pid, 0)
            while parent > 1 and parent not in ancestors:
                ancestors.append(parent)
                parent = parents.get(parent, 0)
            paused.append(
                {
                    "pid": pid,
                    "state": parts[2],
                    "command": parts[3],
                    "memory": by_pid.get(pid),
                    "ancestors": ancestors,
                }
            )
    rows.sort(key=lambda row: row["memory_mib"], reverse=True)
    return {
        "top_five": rows[:5],
        "over_2_gib": [row for row in rows if row["memory_mib"] > 2048],
        "paused": paused,
    }


def load_object(path: Path) -> dict[str, Any]:
    value: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected object")
    return cast(dict[str, Any], value)


def load_worktree_tool(name: str) -> Any:
    """Load a sibling tool from this snapshot worker's checkout."""
    path = Path(__file__).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"_msa_planner_snapshot_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load planner snapshot dependency: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parsed_time(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("missing timestamp")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("timestamp has no timezone")
    return result


def collect_claims() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    cutoff = datetime.now(UTC) - timedelta(hours=3)
    root = SCRATCH / "planner-claims"
    if not root.is_dir():
        raise FileNotFoundError(root)
    msa_topic_claim = load_worktree_tool("msa_topic_claim")

    started = time.monotonic()
    deadline = started + CLAIM_SCAN_BUDGET_SECONDS
    coverage: dict[str, Any] = {
        "scope": (
            "all regular *.json records under planner-claims; claim events in the last 3 hours"
        ),
        "files_seen": 0,
        "files_read": 0,
        "events_seen": 0,
        "recent_claims_checked": 0,
        "bytes_read": 0,
        "elapsed_seconds": 0.0,
    }
    paths: list[Path] = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if time.monotonic() >= deadline:
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan(
                        "claims", "planner-claims scan budget exceeded", coverage
                    )
                if not entry.name.endswith(".json"):
                    continue
                coverage["files_seen"] += 1
                if coverage["files_seen"] > CLAIM_MAX_FILES:
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan(
                        "claims", "planner-claims file limit exceeded", coverage
                    )
                try:
                    metadata = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan(
                        "claims",
                        f"cannot stat claim record {entry.name}: {type(exc).__name__}",
                        coverage,
                    ) from exc
                if not stat.S_ISREG(metadata.st_mode):
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan(
                        "claims", f"claim record {entry.name} is not a regular file", coverage
                    )
                if metadata.st_size > CLAIM_MAX_FILE_BYTES:
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan(
                        "claims",
                        f"claim record {entry.name} exceeds the per-file byte limit",
                        coverage,
                    )
                if coverage["bytes_read"] + metadata.st_size > CLAIM_MAX_TOTAL_BYTES:
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan(
                        "claims", "planner-claims total byte limit exceeded", coverage
                    )
                paths.append(Path(entry.path))
    except OSError as exc:
        coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
        raise IncompleteSourceScan(
            "claims", f"cannot enumerate planner-claims: {type(exc).__name__}", coverage
        ) from exc

    status_cache: dict[tuple[str, str, str | None], tuple[str, str | None, int | None]] = {}
    for path in sorted(paths):
        if time.monotonic() >= deadline:
            coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
            raise IncompleteSourceScan("claims", "planner-claims scan budget exceeded", coverage)
        try:
            record, size = _load_bounded_object(
                path, source="claims", max_bytes=CLAIM_MAX_FILE_BYTES, coverage=coverage
            )
        except IncompleteSourceScan as exc:
            coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
            raise IncompleteSourceScan("claims", str(exc), coverage) from exc
        coverage["files_read"] += 1
        coverage["bytes_read"] += size
        if coverage["bytes_read"] > CLAIM_MAX_TOTAL_BYTES:
            coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
            raise IncompleteSourceScan(
                "claims", "planner-claims total byte limit exceeded", coverage
            )
        events: Any = record.get("events")
        if not isinstance(events, list):
            coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
            raise IncompleteSourceScan("claims", f"{path.name}: invalid events", coverage)
        coverage["events_seen"] += len(cast(list[Any], events))
        if coverage["events_seen"] > CLAIM_MAX_EVENTS:
            coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
            raise IncompleteSourceScan("claims", "planner-claims event limit exceeded", coverage)
        for event_value in cast(list[Any], events):
            if time.monotonic() >= deadline:
                coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                raise IncompleteSourceScan(
                    "claims", "planner-claims scan budget exceeded", coverage
                )
            if not isinstance(event_value, dict):
                coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                raise IncompleteSourceScan("claims", f"{path.name}: invalid event", coverage)
            event = cast(dict[str, Any], event_value)
            if event.get("action") == "claim":
                try:
                    if parsed_time(event.get("time")) < cutoff:
                        continue
                except (TypeError, ValueError) as exc:
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan(
                        "claims", f"{path.name}: invalid claim timestamp", coverage
                    ) from exc
                code = str(event.get("code", ""))
                goal = str(event.get("goal", ""))
                draft_path = msa_topic_claim._draft_for(event, SCRATCH)
                key = (code, goal, str(draft_path) if draft_path is not None else None)
                if key not in status_cache:
                    try:
                        status_cache[key] = msa_topic_claim.topic_run_status(
                            SCRATCH, event, SCRATCH
                        )
                    except Exception as exc:
                        coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                        raise IncompleteSourceScan(
                            "claims", f"cannot resolve claim status: {type(exc).__name__}", coverage
                        ) from exc
                status, full_code, pr = status_cache[key]
                coverage["recent_claims_checked"] += 1
                result.append(
                    {
                        **event,
                        "run_status": status,
                        "execution_code": full_code,
                        "pr": pr,
                    }
                )
    coverage["complete"] = True
    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return sorted(result, key=lambda row: str(row["time"]), reverse=True)


def collect_tasks() -> dict[str, Any]:
    active: list[dict[str, Any]] = []
    finished: list[dict[str, Any]] = []
    cutoff = datetime.now(UTC) - timedelta(hours=24)
    started = time.monotonic()
    deadline = started + TASK_SCAN_BUDGET_SECONDS
    coverage: dict[str, Any] = {
        "scope": ("all run-guard roots; active owners and DONE records from the last 24 hours"),
        "roots_seen": 0,
        "directories_seen": 0,
        "owner_records_read": 0,
        "done_records_read": 0,
        "bytes_read": 0,
        "elapsed_seconds": 0.0,
    }
    roots: list[Path] = []
    pending_owners: list[tuple[Path, str, int]] = []

    def flush_owners() -> None:
        if not pending_owners:
            return
        batch = pending_owners.copy()
        pending_owners.clear()

        def read_owner(item: tuple[Path, str, int]) -> tuple[dict[str, Any], int]:
            return _load_bounded_object(
                item[0],
                source="tasks",
                max_bytes=TASK_MAX_FILE_BYTES,
                coverage=coverage,
            )

        with ThreadPoolExecutor(max_workers=TASK_READ_WORKERS) as executor:
            records = executor.map(read_owner, batch)
            for (_, directory_name, _), (owner, size) in zip(batch, records, strict=True):
                coverage["owner_records_read"] += 1
                coverage["bytes_read"] += size
                if coverage["bytes_read"] > TASK_MAX_TOTAL_BYTES:
                    raise IncompleteSourceScan(
                        "tasks", "run-guard total byte limit exceeded", coverage
                    )
                code = owner.get("code")
                if isinstance(code, str) and directory_name == code:
                    active.append(owner)

    try:
        with os.scandir(SCRATCH) as entries:
            for entry in entries:
                if not entry.name.startswith("run-guard-"):
                    continue
                coverage["roots_seen"] += 1
                if coverage["roots_seen"] > TASK_MAX_ROOTS:
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan("tasks", "run-guard root limit exceeded", coverage)
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        raise IncompleteSourceScan(
                            "tasks", f"unsafe run-guard root {entry.name}", coverage
                        )
                except OSError as exc:
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan(
                        "tasks",
                        f"cannot inspect run-guard root {entry.name}: {type(exc).__name__}",
                        coverage,
                    ) from exc
                roots.append(Path(entry.path))
    except OSError as exc:
        coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
        raise IncompleteSourceScan(
            "tasks", f"cannot enumerate run-guard roots: {type(exc).__name__}", coverage
        ) from exc
    roots.sort()
    if not roots:
        raise FileNotFoundError("no run-guard directories")
    for root in roots:
        if time.monotonic() >= deadline:
            coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
            raise IncompleteSourceScan("tasks", "run-guard scan budget exceeded", coverage)
        directories: list[os.DirEntry[str]] = []
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if entry.name.startswith(
                        ("goal-", "branch-", "pr-", "output-root-", "continued-")
                    ):
                        continue
                    try:
                        is_directory = entry.is_dir(follow_symlinks=False)
                        if entry.is_symlink():
                            raise IncompleteSourceScan(
                                "tasks", f"unsafe task directory {entry.name}", coverage
                            )
                    except OSError as exc:
                        coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                        raise IncompleteSourceScan(
                            "tasks",
                            f"cannot inspect task directory {entry.name}: {type(exc).__name__}",
                            coverage,
                        ) from exc
                    if not is_directory:
                        continue
                    coverage["directories_seen"] += 1
                    if coverage["directories_seen"] > TASK_MAX_DIRECTORIES:
                        coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                        raise IncompleteSourceScan(
                            "tasks", "run-guard task directory limit exceeded", coverage
                        )
                    directories.append(entry)
        except OSError as exc:
            coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
            raise IncompleteSourceScan(
                "tasks", f"cannot enumerate {root.name}: {type(exc).__name__}", coverage
            ) from exc
        directories.sort(key=lambda entry: entry.name)
        for entry in directories:
            if time.monotonic() >= deadline:
                flush_owners()
                coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                raise IncompleteSourceScan("tasks", "run-guard scan budget exceeded", coverage)
            directory = Path(entry.path)
            done_path = directory / "DONE"
            try:
                done_metadata = done_path.lstat()
            except FileNotFoundError:
                done_metadata = None
            except OSError as exc:
                coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                raise IncompleteSourceScan(
                    "tasks", f"cannot inspect DONE for {entry.name}: {type(exc).__name__}", coverage
                ) from exc
            if done_metadata is not None:
                record, size = _load_bounded_object(
                    done_path, source="tasks", max_bytes=TASK_MAX_FILE_BYTES, coverage=coverage
                )
                coverage["done_records_read"] += 1
                coverage["bytes_read"] += size
                if coverage["bytes_read"] > TASK_MAX_TOTAL_BYTES:
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan(
                        "tasks", "run-guard total byte limit exceeded", coverage
                    )
                if parsed_time(record.get("finished_at")) >= cutoff:
                    finished.append(record)
                continue
            released_path = directory / "RELEASED"
            try:
                released_metadata = released_path.lstat()
            except FileNotFoundError:
                released_metadata = None
            except OSError as exc:
                coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                raise IncompleteSourceScan(
                    "tasks",
                    f"cannot inspect RELEASED for {entry.name}: {type(exc).__name__}",
                    coverage,
                ) from exc
            if released_metadata is not None:
                if stat.S_ISLNK(released_metadata.st_mode):
                    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    raise IncompleteSourceScan(
                        "tasks", f"unsafe RELEASED marker in {entry.name}", coverage
                    )
                continue
            owner_path = directory / "owner.json"
            try:
                owner_metadata = owner_path.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                raise IncompleteSourceScan(
                    "tasks",
                    f"cannot inspect owner for {entry.name}: {type(exc).__name__}",
                    coverage,
                ) from exc
            if not stat.S_ISREG(owner_metadata.st_mode):
                coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                raise IncompleteSourceScan(
                    "tasks", f"unsafe owner record in {entry.name}", coverage
                )
            pending_bytes = sum(item[2] for item in pending_owners)
            total_bytes = coverage["bytes_read"] + pending_bytes + owner_metadata.st_size
            if total_bytes > TASK_MAX_TOTAL_BYTES:
                flush_owners()
                coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
                raise IncompleteSourceScan("tasks", "run-guard total byte limit exceeded", coverage)
            pending_owners.append((owner_path, directory.name, owner_metadata.st_size))
            if len(pending_owners) >= TASK_READ_BATCH_SIZE:
                flush_owners()
        flush_owners()
    coverage["complete"] = True
    coverage["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return {"active": active, "finished_24h": finished}


def lock_owner(descriptor: int) -> int | None:
    """Query a POSIX record lock without acquiring, releasing or changing it."""
    import struct

    if sys.platform == "darwin":
        layout = struct.Struct("@qqihh")
        query = layout.pack(0, 0, 0, fcntl.F_WRLCK, os.SEEK_SET)
        _, _, pid, kind, _ = layout.unpack(fcntl.fcntl(descriptor, fcntl.F_GETLK, query))
    elif sys.platform.startswith("linux"):
        layout = struct.Struct("@hhqqi")
        query = layout.pack(fcntl.F_WRLCK, os.SEEK_SET, 0, 0, 0)
        kind, _, _, _, pid = layout.unpack(fcntl.fcntl(descriptor, fcntl.F_GETLK, query))
    else:
        raise OSError("read-only lock inspection is unsupported on this platform")
    return None if kind == fcntl.F_UNLCK else pid


def read_locked_record(path: Path) -> dict[str, Any] | None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        owner = lock_owner(descriptor)
        if owner is None:
            return None
        with os.fdopen(os.dup(descriptor), "r", encoding="utf-8") as stream:
            value: Any = json.load(stream)
        if not isinstance(value, dict):
            raise ValueError(f"{path}: locked record is not an object")
        record = cast(dict[str, Any], value)
        if record.get("pid") != owner:
            raise ValueError(f"{path}: locked record does not match its owner")
        if lock_owner(descriptor) != owner:
            raise RuntimeError(f"{path}: lock changed while reading")
        return record
    finally:
        os.close(descriptor)


def collect_slots() -> dict[str, Any]:
    directory = Path(os.environ.get("MSA_HEAVY_SLOT_DIR", "/tmp/msa-heavy-slots-v1"))
    try:
        directory_metadata = directory.lstat()
    except FileNotFoundError as exc:
        raise FileNotFoundError(directory) from exc
    if not stat.S_ISDIR(directory_metadata.st_mode):
        raise NotADirectoryError(directory)
    capacity = 3
    config_error: str | None = None
    if "MSA_HEAVY_SLOT_DIR" in os.environ:
        try:
            configured = int(os.environ.get("MSA_HEAVY_SLOT_COUNT", "3"))
            if configured > 0:
                capacity = configured
            else:
                config_error = "MSA_HEAVY_SLOT_COUNT must be positive"
        except ValueError:
            config_error = "MSA_HEAVY_SLOT_COUNT is not an integer"
    active: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    unknown_general_slots: list[int] = []
    unknown_general_ranges: list[dict[str, int]] = []
    unknown_short_slots: list[int] = []
    coverage: dict[str, Any] = {
        "scope": "configured active slots and wait-*.lock records in one directory",
        "general_slots_expected": capacity,
        "general_slots_checked": 0,
        "short_slots_expected": 1,
        "short_slots_checked": 0,
        "waiting_records_seen": 0,
        "waiting_records_checked": 0,
        "waiting_directory_complete": True,
        "complete": True,
    }
    if config_error is not None:
        errors.append({"kind": "configuration", "reason": config_error})
    # HSP provides a separate short lane in addition to general capacity.
    general_to_check = min(capacity, SLOT_MAX_CAPACITY)
    if capacity > SLOT_MAX_CAPACITY:
        unknown_general_ranges.append({"first": SLOT_MAX_CAPACITY + 1, "last": capacity})
        errors.append(
            {
                "kind": "capacity_limit",
                "lane": "general",
                "first_unchecked_slot": SLOT_MAX_CAPACITY + 1,
                "last_unchecked_slot": capacity,
                "limit": SLOT_MAX_CAPACITY,
            }
        )
    for lane, count in (("general", general_to_check), ("short", 1)):
        for number in range(1, count + 1):
            prefix = "short-slot" if lane == "short" else "slot"
            path = directory / f"{prefix}-{number}.lock"
            try:
                record = read_locked_record(path)
            except FileNotFoundError:
                if lane == "general":
                    coverage["general_slots_checked"] += 1
                else:
                    coverage["short_slots_checked"] += 1
                continue
            except (OSError, ValueError, RuntimeError) as exc:
                if lane == "general":
                    unknown_general_slots.append(number)
                    coverage["general_slots_checked"] += 1
                else:
                    unknown_short_slots.append(number)
                    coverage["short_slots_checked"] += 1
                errors.append(
                    {
                        "kind": "active_slot_read",
                        "lane": lane,
                        "slot": number,
                        "record": path.name,
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
            if lane == "general":
                coverage["general_slots_checked"] += 1
            else:
                coverage["short_slots_checked"] += 1
            if record is not None:
                active.append({**record, "slot": number, "lane": lane})
    waiting: list[dict[str, Any]] = []
    try:
        with os.scandir(directory) as entries:
            waiting_paths: list[Path] = []
            for entry in entries:
                if not entry.name.startswith("wait-") or not entry.name.endswith(".lock"):
                    continue
                coverage["waiting_records_seen"] += 1
                if coverage["waiting_records_seen"] > SLOT_MAX_WAITERS:
                    coverage["waiting_directory_complete"] = False
                    errors.append(
                        {
                            "kind": "waiting_record_limit",
                            "limit": SLOT_MAX_WAITERS,
                            "records_seen_at_least": coverage["waiting_records_seen"],
                        }
                    )
                    break
                waiting_paths.append(Path(entry.path))
    except OSError as exc:
        coverage["waiting_directory_complete"] = False
        errors.append({"kind": "waiting_directory_read", "reason": f"{type(exc).__name__}: {exc}"})
        waiting_paths = []
    for path in sorted(waiting_paths):
        try:
            record = read_locked_record(path)
        except FileNotFoundError:
            # A completed waiter can disappear after the directory scan.
            coverage["waiting_records_checked"] += 1
            continue
        except (OSError, ValueError, RuntimeError) as exc:
            errors.append(
                {
                    "kind": "waiting_record_read",
                    "record": path.name,
                    "reason": f"{type(exc).__name__}: {exc}",
                }
            )
            coverage["waiting_records_checked"] += 1
            continue
        coverage["waiting_records_checked"] += 1
        if record is not None:
            ticket = record.get("ticket")
            if not isinstance(ticket, int) or isinstance(ticket, bool):
                errors.append(
                    {
                        "kind": "waiting_record_validation",
                        "record": path.name,
                        "reason": "invalid ticket",
                    }
                )
                continue
            lane = record.get("lane")
            if lane is None and path.name.startswith("wait-short-"):
                lane = "short"
            elif lane is None:
                lane = "general"
            if lane not in ("general", "short"):
                errors.append(
                    {
                        "kind": "waiting_record_validation",
                        "record": path.name,
                        "reason": "invalid lane",
                    }
                )
                continue
            waiting.append({**record, "lane": lane})
    waiting.sort(key=lambda item: int(item["ticket"]))
    coverage["complete"] = not errors
    general_unknown = (
        bool(unknown_general_slots or unknown_general_ranges) or config_error is not None
    )
    short_unknown = bool(unknown_short_slots)
    return {
        "status": "COMPLETE" if not errors else "PARTIAL",
        "capacity": capacity,
        "short_capacity": 1,
        "active": active,
        "waiting": waiting,
        "unknown_general_slots": unknown_general_slots,
        "unknown_general_ranges": unknown_general_ranges,
        "unknown_short_slots": unknown_short_slots,
        "free_general_slots": None
        if general_unknown
        else capacity - sum(row["lane"] == "general" for row in active),
        "free_short_slots": None
        if short_unknown
        else 1 - sum(row["lane"] == "short" for row in active),
        "errors": errors,
        "coverage": coverage,
    }


def collect_forward_forecast() -> dict[str, Any]:
    worktree_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(worktree_root))
    from tools import msa_forecast_due

    root = msa_forecast_due.main_checkout_root(worktree_root)
    return msa_forecast_due.collect_progress_summary(root)


SOURCES = {
    "claims": collect_claims,
    "tasks": collect_tasks,
    "prs": collect_prs,
    "processes": collect_processes,
    "space": collect_space,
    "checkout": collect_git,
    "heavy_slots": collect_slots,
    "forward_forecast": collect_forward_forecast,
}


def worker(name: str, connection: Any, read_end: Any = None, parent_pid: int | None = None) -> None:
    import threading

    # A forked writer must not retain its own read end. Otherwise a dead
    # coordinator leaves the pipe writable forever and prevents lock recovery.
    if read_end is not None:
        os.setsid()
        read_end.close()
    finished = threading.Event()
    if parent_pid is not None:

        def watch_parent() -> None:
            while not finished.wait(0.1):
                if os.getppid() != parent_pid:
                    os.killpg(os.getpgrp(), signal.SIGTERM)
                    return

        threading.Thread(target=watch_parent, daemon=True).start()

    def timed_out(signum: int, frame: Any) -> None:
        raise TimeoutError("source timed out")

    signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(int(TIMEOUT))
    try:
        data = SOURCES[name]()
        payload = {"at": stamp(), "value": data}
    except IncompleteSourceScan as exc:
        payload = {
            "at": stamp(),
            "value": "UNKNOWN",
            "status": "PARTIAL",
            "coverage": exc.coverage,
            "reason": str(exc),
        }
    except Exception as exc:
        payload = {
            "at": stamp(),
            "value": "UNKNOWN",
            "status": "UNKNOWN",
            "reason": f"{type(exc).__name__}: {exc}",
        }
    finally:
        signal.alarm(0)
    try:
        connection.send(payload)
    except (BrokenPipeError, OSError):
        pass
    finally:
        finished.set()
        connection.close()


def compute(commit: str, budget: float = TIMEOUT) -> dict[str, Any]:
    import multiprocessing as mp

    context = mp.get_context("fork")
    jobs: dict[str, tuple[Any, Any]] = {}
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "created_at": stamp(),
        "main_commit": commit,
        "fields": {},
    }
    end = time.monotonic() + budget
    for name in SOURCES:
        receive = send = None
        try:
            receive, send = context.Pipe(duplex=False)
            proc = context.Process(
                target=worker, args=(name, send, receive, os.getpid()), daemon=True
            )
            proc.start()
            send.close()
            jobs[name] = (proc, receive)
        except (OSError, RuntimeError) as exc:
            if receive is not None:
                receive.close()
            if send is not None:
                send.close()
            result["fields"][name] = {
                "at": stamp(),
                "value": "UNKNOWN",
                "status": "UNKNOWN",
                "reason": f"source launch failed: {exc}",
            }
    pending = set(jobs)
    while pending and time.monotonic() < end:
        for name in list(pending):
            proc, receive = jobs[name]
            if receive.poll():
                try:
                    result["fields"][name] = receive.recv()
                except EOFError:
                    result["fields"][name] = {
                        "at": stamp(),
                        "value": "UNKNOWN",
                        "status": "UNKNOWN",
                        "reason": "source exited without result",
                    }
                pending.remove(name)
            elif not proc.is_alive():
                result["fields"][name] = {
                    "at": stamp(),
                    "value": "UNKNOWN",
                    "status": "UNKNOWN",
                    "reason": f"source exited {proc.exitcode}",
                }
                pending.remove(name)
        if pending:
            time.sleep(0.02)
    for name in pending:
        result["fields"][name] = {
            "at": stamp(),
            "value": "UNKNOWN",
            "status": "UNKNOWN",
            "reason": "source timed out",
            "coverage": {
                "complete": False,
                "scope": "source did not return before the compute deadline",
            },
        }
    for proc, receive in jobs.values():
        # A worker may have sent its result but still be finishing its own cleanup.
        proc.join(timeout=0.1)
        if proc.is_alive():
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                # macOS can refuse a group signal even when our worker is ours.
                # Stop only that worker and preserve all already collected fields.
                with suppress(ProcessLookupError):
                    proc.terminate()
        proc.join(timeout=0.1)
        receive.close()
    return result


def valid(snapshot: Any, commit: str, max_age: float) -> bool:
    try:
        age = (datetime.now(UTC) - parsed_time(snapshot["created_at"])).total_seconds()
        fields = cast(dict[str, Any], snapshot["fields"])
        has_forecast_source = isinstance(fields.get("forward_forecast"), dict)
        return (
            snapshot.get("schema_version") == SCHEMA_VERSION
            and snapshot["main_commit"] == commit
            and has_forecast_source
            and 0 <= age < max_age
        )
    except (KeyError, TypeError, ValueError):
        return False


def read_cache() -> Any:
    try:
        value = load_object(CACHE / "snapshot.json")
        return value if value.get("schema_version") == SCHEMA_VERSION else None
    except (OSError, ValueError):
        return None


def snapshot(max_age: float, refresh: bool) -> dict[str, Any]:
    CACHE.mkdir(parents=True, exist_ok=True)
    started = time.time_ns()
    deadline = time.monotonic() + 40
    with (CACHE / "snapshot.lock").open("a+") as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline - 6:
                    raise TimeoutError("timed out waiting for the snapshot lock") from None
                time.sleep(0.05)
        try:
            commit = main_commit()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            remaining = min(TIMEOUT, max(0.0, deadline - time.monotonic() - 1))
            result = compute("UNKNOWN", remaining)
            result["main_commit_reason"] = f"{type(exc).__name__}: {exc}"
            return result
        prior = read_cache()
        try:
            changed = (CACHE / "snapshot.json").stat().st_mtime_ns >= started
        except FileNotFoundError:
            changed = False
        if valid(prior, commit, max_age) and (not refresh or changed):
            return prior
        remaining = min(TIMEOUT, deadline - time.monotonic() - 5)
        if remaining <= 0:
            raise TimeoutError("no time remaining to collect the snapshot")
        result = compute(commit, remaining)
        try:
            final_commit = main_commit()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result["main_commit"] = "UNKNOWN"
            result["main_commit_reason"] = f"{type(exc).__name__}: {exc}"
            return result
        if final_commit != commit:
            result["main_commit"] = "UNKNOWN"
            result["main_commit_reason"] = (
                "origin/main changed while collecting; snapshot not saved"
            )
            return result
        tmp = CACHE / f".snapshot-{os.getpid()}.tmp"
        tmp.write_text(
            json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(tmp, CACHE / "snapshot.json")
        return result


def render(result: dict[str, Any]) -> str:
    fields = cast(dict[str, Any], result["fields"])
    lines = [
        "近 3 小時已被認領的題目",
        json.dumps(fields["claims"], ensure_ascii=False),
        "需要 Owner 處理的急件",
    ]
    forecast_field_value = fields.get("forward_forecast")
    forecast_field = cast(dict[str, Any], forecast_field_value)
    if not isinstance(forecast_field_value, dict):
        forecast_field = {"value": "UNKNOWN", "reason": "快照缺少前瞻預測資料"}
    forecast = cast(object, forecast_field.get("value", "UNKNOWN"))
    if isinstance(forecast, dict):
        lines.append("前瞻預測：")
        for row in cast(list[dict[str, Any]], forecast["lotteries"]):
            lines.append(
                f"  {row['label']}：{row['status']}；下次期限 "
                f"{row['next_deadline_taipei'] or '無每週期限'}；剩餘 "
                f"{row['remaining'] or '—'}；未結算 {row['unsettled_count']} 筆；"
                f"開獎資料落後 {row['draws_behind']} 期。"
            )
        commands = cast(dict[str, str], forecast["commands"])
        lines.append("  預覽指令：" + commands["preview"])
        lines.append("  Owner 登記指令：" + commands["write_owner_only"])
    else:
        reason = cast(str, forecast_field.get("reason", "檢查失敗"))
        lines.append(f"前瞻預測：無法判斷（{reason}）")
    space = fields["space"]["value"]
    if isinstance(space, dict) and space["available_bytes"] < 5 * 1024**3:
        lines.append(f"可用空間低於 5 GiB: {space['available_bytes'] / 1024**3:.2f} GiB")
    processes = fields["processes"]["value"]
    if isinstance(processes, dict):
        for row in cast(list[Any], processes["over_2_gib"]):
            lines.append(f"程序超過 2 GiB: {row}")
        slots = fields["heavy_slots"]["value"]
        if isinstance(slots, dict):
            slot_data = cast(dict[str, Any], slots)
            if slot_data.get("status") != "COMPLETE":
                lines.append(
                    "重工作槽位狀態不完整，未讀名額不視為空閒: "
                    + json.dumps(
                        {
                            "unknown_general_slots": slot_data.get("unknown_general_slots", []),
                            "unknown_general_ranges": slot_data.get("unknown_general_ranges", []),
                            "unknown_short_slots": slot_data.get("unknown_short_slots", []),
                            "errors": slot_data.get("errors", []),
                            "coverage": slot_data.get("coverage", {}),
                        },
                        ensure_ascii=False,
                    )
                )
            owners: set[int] = {
                entry["pid"] for entry in cast(list[dict[str, Any]], slot_data["active"])
            }
            blocked = [
                row
                for row in cast(list[dict[str, Any]], processes["paused"])
                if row["pid"] in owners or owners.intersection(cast(list[int], row["ancestors"]))
            ]
            if blocked:
                lines.append("暫停程序占用名額: " + json.dumps(blocked, ensure_ascii=False))
            elif slot_data.get("status") != "COMPLETE" and processes["paused"]:
                lines.append(
                    "暫停程序 (名額關聯不完整): "
                    + json.dumps(processes["paused"], ensure_ascii=False)
                )
        elif processes["paused"]:
            lines.append(
                "暫停程序 (名額關聯未知): " + json.dumps(processes["paused"], ensure_ascii=False)
            )
    lines.append("完整快照")
    lines.append(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--max-age", type=float, default=600)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    if args.max_age <= 0:
        parser.error("--max-age must be positive")
    try:
        result = snapshot(args.max_age, args.refresh)
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f"UNKNOWN: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True) if args.json else render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
