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
import subprocess
import sys
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

MAIN = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
SCRATCH = MAIN / ".task-data" / "_scratch"
CACHE = SCRATCH / "planner-snapshot"
PYTHON = MAIN / ".venv" / "bin" / "python"
TIMEOUT = 30.0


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

    for path in sorted(root.glob("*.json")):
        record = load_object(path)
        events: Any = record.get("events")
        if not isinstance(events, list):
            raise ValueError(f"{path}: invalid events")
        for event_value in cast(list[Any], events):
            if not isinstance(event_value, dict):
                raise ValueError(f"{path}: invalid event")
            event = cast(dict[str, Any], event_value)
            if event.get("action") == "claim" and parsed_time(event.get("time")) >= cutoff:
                status, full_code, pr = msa_topic_claim.topic_run_status(SCRATCH, event, SCRATCH)
                result.append(
                    {
                        **event,
                        "run_status": status,
                        "execution_code": full_code,
                        "pr": pr,
                    }
                )
    return sorted(result, key=lambda row: str(row["time"]), reverse=True)


def collect_tasks() -> dict[str, Any]:
    active: list[dict[str, Any]] = []
    finished: list[dict[str, Any]] = []
    cutoff = datetime.now(UTC) - timedelta(hours=24)
    roots = sorted(SCRATCH.glob("run-guard-*"))
    if not roots:
        raise FileNotFoundError("no run-guard directories")
    for root in roots:
        for path in sorted(root.glob("*/owner.json")):
            if path.parent.name.startswith(
                ("goal-", "branch-", "pr-", "output-root-", "continued-")
            ):
                continue
            owner = load_object(path)
            code = owner.get("code")
            if not isinstance(code, str) or path.parent.name != code:
                continue
            done = path.with_name("DONE")
            if done.exists():
                record = load_object(done)
                if parsed_time(record.get("finished_at")) >= cutoff:
                    finished.append(record)
            elif not path.with_name("RELEASED").exists():
                active.append(owner)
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
    descriptor = os.open(path, os.O_RDONLY)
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
    if not directory.is_dir():
        raise FileNotFoundError(directory)
    capacity = 3
    if "MSA_HEAVY_SLOT_DIR" in os.environ:
        try:
            configured = int(os.environ.get("MSA_HEAVY_SLOT_COUNT", "3"))
            if configured > 0:
                capacity = configured
        except ValueError:
            pass
    active: list[dict[str, Any]] = []
    # HSP provides a separate short lane in addition to general capacity.
    for lane, count in (("general", capacity), ("short", 1)):
        for number in range(1, count + 1):
            prefix = "short-slot" if lane == "short" else "slot"
            path = directory / f"{prefix}-{number}.lock"
            try:
                record = read_locked_record(path)
            except FileNotFoundError:
                continue
            if record is not None:
                active.append({**record, "slot": number, "lane": lane})
    waiting: list[dict[str, Any]] = []
    for path in directory.glob("wait-*.lock"):
        try:
            record = read_locked_record(path)
        except FileNotFoundError:
            # A completed waiter can disappear after the directory scan.
            continue
        if record is not None:
            ticket = record.get("ticket")
            if not isinstance(ticket, int) or isinstance(ticket, bool):
                raise ValueError(f"{path}: invalid ticket")
            lane = record.get("lane")
            if lane is None and path.name.startswith("wait-short-"):
                lane = "short"
            elif lane is None:
                lane = "general"
            if lane not in ("general", "short"):
                raise ValueError(f"{path}: invalid lane")
            waiting.append({**record, "lane": lane})
    waiting.sort(key=lambda item: int(item["ticket"]))
    return {"capacity": capacity, "short_capacity": 1, "active": active, "waiting": waiting}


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
    except Exception as exc:
        payload = {"at": stamp(), "value": "UNKNOWN", "reason": f"{type(exc).__name__}: {exc}"}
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
        "schema_version": 3,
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
                        "reason": "source exited without result",
                    }
                pending.remove(name)
            elif not proc.is_alive():
                result["fields"][name] = {
                    "at": stamp(),
                    "value": "UNKNOWN",
                    "reason": f"source exited {proc.exitcode}",
                }
                pending.remove(name)
        if pending:
            time.sleep(0.02)
    for name in pending:
        result["fields"][name] = {"at": stamp(), "value": "UNKNOWN", "reason": "source timed out"}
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
        return snapshot["main_commit"] == commit and has_forecast_source and 0 <= age < max_age
    except (KeyError, TypeError, ValueError):
        return False


def read_cache() -> Any:
    try:
        value = load_object(CACHE / "snapshot.json")
        return value if value.get("schema_version") == 3 else None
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
            owners: set[int] = {
                entry["pid"] for entry in cast(list[dict[str, Any]], slots["active"])
            }
            blocked = [
                row
                for row in cast(list[dict[str, Any]], processes["paused"])
                if row["pid"] in owners or owners.intersection(cast(list[int], row["ancestors"]))
            ]
            if blocked:
                lines.append("暫停程序占用名額: " + json.dumps(blocked, ensure_ascii=False))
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
