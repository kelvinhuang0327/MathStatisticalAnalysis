#!/usr/bin/env python3
"""Read-only, shared planning inventory with a crash-recoverable cache."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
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
    state_output = run("ps", "-axo", "pid=,stat=,command=", timeout=8)
    paused: list[dict[str, Any]] = []
    by_pid = {row["pid"]: row for row in rows}
    for line in state_output.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and "T" in parts[1]:
            pid = int(parts[0])
            paused.append(
                {"pid": pid, "state": parts[1], "command": parts[2], "memory": by_pid.get(pid)}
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
                result.append(event)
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


def collect_slots() -> Any:
    raise RuntimeError(
        "msa_heavy_slot.py status writes or removes lock records; no read-only output available"
    )


SOURCES = {
    "claims": collect_claims,
    "tasks": collect_tasks,
    "prs": collect_prs,
    "processes": collect_processes,
    "space": collect_space,
    "checkout": collect_git,
    "heavy_slots": collect_slots,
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
    result: dict[str, Any] = {"created_at": stamp(), "main_commit": commit, "fields": {}}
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
        if proc.is_alive():
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                proc.terminate()
        proc.join(timeout=0.1)
        receive.close()
    return result


def valid(snapshot: Any, commit: str, max_age: float) -> bool:
    try:
        age = (datetime.now(UTC) - parsed_time(snapshot["created_at"])).total_seconds()
        return snapshot["main_commit"] == commit and 0 <= age < max_age
    except (KeyError, TypeError, ValueError):
        return False


def read_cache() -> Any:
    try:
        return load_object(CACHE / "snapshot.json")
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
    fields = result["fields"]
    lines = [
        "近 3 小時已被認領的題目",
        json.dumps(fields["claims"], ensure_ascii=False),
        "需要 Owner 處理的急件",
    ]
    space = fields["space"]["value"]
    if isinstance(space, dict) and space["available_bytes"] < 5 * 1024**3:
        lines.append(f"可用空間低於 5 GiB: {space['available_bytes'] / 1024**3:.2f} GiB")
    processes = fields["processes"]["value"]
    if isinstance(processes, dict):
        for row in cast(list[Any], processes["over_2_gib"]):
            lines.append(f"程序超過 2 GiB: {row}")
        if processes["paused"]:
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
