#!/usr/bin/env python3
"""Inspect one heavy job without restoring jobs, changing queue state, or running checks."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lottolab.interfaces.cli.memory_status import read_memory_status  # noqa: E402
from lottolab.interfaces.cli.power_status import parse_pmset_battery_output  # noqa: E402
from tools.msa_heavy_conditions import project_main_root  # noqa: E402

MAX_RECORD_BYTES = 128 * 1024
ACTIVE_STATES = {"queued", "running", "waiting_resources"}


def safe_name(value: str, *, task: bool) -> str:
    pattern = r"[A-Za-z0-9_-]+" if task else r"[A-Za-z0-9._-]+"
    if value in {".", ".."} or re.fullmatch(pattern, value) is None:
        raise ValueError("任務代號或工作名稱格式錯誤")
    return value


def read_record(path: Path) -> dict[str, Any]:
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("紀錄不是一般檔案")
        with os.fdopen(fd, "rb", closefd=False) as file:
            data = file.read(MAX_RECORD_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_RECORD_BYTES:
        raise ValueError("紀錄過大,無法安全讀取")
    value: object = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("紀錄格式錯誤")
    return cast(dict[str, Any], value)


def process_evidence(record: dict[str, Any]) -> str:
    pid, expected = record.get("pid"), record.get("pid_start")
    if (
        isinstance(pid, bool)
        or not isinstance(pid, int)
        or pid <= 0
        or not isinstance(expected, str)
        or not expected
    ):
        return "無法核實:缺少程序識別"
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, subprocess.SubprocessError):
        return "無法核實:無法查詢程序"
    if result.returncode == 0 and result.stdout.strip() == expected:
        return "程序識別相符"
    if result.returncode == 0 and result.stdout.strip():
        return "程序識別不符;可能已重用 PID"
    return "無法核實:未找到相符程序"


def power_observation() -> dict[str, Any]:
    unknown: dict[str, Any] = {"source": "unknown", "battery_percent": None}
    if sys.platform != "darwin":
        return unknown
    try:
        result = subprocess.run(
            ["pmset", "-g", "batt"], capture_output=True, text=True, check=False, timeout=2
        )
    except (OSError, subprocess.SubprocessError):
        return unknown
    if result.returncode != 0:
        return unknown
    source = re.search(r"Now drawing from ['\"]([^'\"]+)['\"]", result.stdout, re.IGNORECASE)
    if source is None:
        return unknown
    if source.group(1).casefold() == "ac power":
        return {"source": "ac", "battery_percent": None}
    if source.group(1).casefold() != "battery power":
        return unknown
    parsed = parse_pmset_battery_output(result.stdout)
    if not parsed.on_battery or parsed.percentage is None:
        return unknown
    return {"source": "battery", "battery_percent": parsed.percentage}


def condition_observation(directory: Path, record: dict[str, Any], now: float) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "unknown",
        "checked_at": None,
        "age_seconds": None,
        "satisfied": None,
        "impossible": None,
        "missing": [],
    }
    if not isinstance(record.get("conditions"), dict):
        result["status"] = "not_configured"
        return result
    try:
        condition = read_record(directory / "condition-state.json")
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return result
    checked = condition.get("checked_at")
    missing: object = condition.get("missing")
    if (
        isinstance(checked, bool)
        or not isinstance(checked, (int, float))
        or checked <= 0
        or checked > now + 5
        or not math.isfinite(checked)
        or not isinstance(condition.get("satisfied"), bool)
        or not isinstance(condition.get("impossible"), bool)
        or not isinstance(missing, list)
        or not all(isinstance(item, str) for item in cast(list[object], missing))
        or (condition.get("satisfied") is True and bool(cast(list[object], missing)))
        or (condition.get("satisfied") is True and condition.get("impossible") is True)
    ):
        return result
    age = max(0.0, now - float(checked))
    raw_poll = record.get("condition_poll_seconds")
    try:
        poll = float(raw_poll) if isinstance(raw_poll, (int, float)) else 5.0
    except OverflowError:
        poll = 5.0
    if isinstance(raw_poll, bool) or not math.isfinite(poll) or poll <= 0:
        poll = 5.0
    result.update(
        status="recent" if age <= max(30.0, 2 * poll + 5) else "stale",
        checked_at=datetime.fromtimestamp(checked, UTC).isoformat(timespec="seconds"),
        age_seconds=round(age, 1),
        satisfied=condition["satisfied"],
        impossible=condition["impossible"],
        missing=cast(list[str], missing),
    )
    return result


def collect(root: Path, task_id: str, name: str, *, now: float | None = None) -> dict[str, Any]:
    safe_name(task_id, task=True)
    safe_name(name, task=False)
    jobs_root = (root / ".task-data" / "_scratch" / "heavy-jobs").resolve(strict=True)
    directory = (jobs_root / task_id / name).resolve(strict=True)
    if not directory.is_relative_to(jobs_root) or not directory.is_dir():
        raise ValueError("工作目錄不在允許範圍內")
    record = read_record(directory / "job.json")
    if record.get("task_id") != task_id or record.get("name") != name:
        raise ValueError("工作紀錄身分不符")
    instant = time.time() if now is None else now
    state = record.get("state") if isinstance(record.get("state"), str) else "unknown"
    process = process_evidence(record) if state in ACTIVE_STATES else "未檢查;紀錄已結束或狀態未知"
    condition = condition_observation(directory, record, instant)
    if state not in ACTIVE_STATES and condition["status"] in {"recent", "stale"}:
        condition["status"] = "historical"
    memory = read_memory_status()
    try:
        free = shutil.disk_usage(root).free
    except OSError:
        free = None
    return {
        "observed_at": datetime.fromtimestamp(instant, UTC).isoformat(timespec="seconds"),
        "task_id": task_id,
        "name": name,
        "recorded_state": state,
        "recorded_submitted_at": record.get("submitted_at"),
        "recorded_started_at": record.get("started_at"),
        "recorded_ended_at": record.get("ended_at"),
        "recorded_exit_code": record.get("exit_code"),
        "process_evidence": process,
        "condition_snapshot": condition,
        "power_observation": power_observation(),
        "memory_observation": {
            "available_percent": memory.percentage,
            "unavailable_reason": memory.reason,
        },
        "disk_observation": {"physical_free_bytes": free, "reservation_adjusted": False},
        "notice": (
            "僅為分時讀取的觀測;資源數值與條件紀錄不一定是目前等待原因。未重新執行條件或修改排程。"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-id", required=True, help="送出重工作時的任務代號")
    parser.add_argument("--name", required=True, help="送出重工作時的工作名稱")
    parser.add_argument("--json", action="store_true", help="輸出 JSON")
    args = parser.parse_args(argv)
    try:
        result = collect(project_main_root(ROOT), args.task_id, args.name)
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"無法讀取工作狀態:{exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"工作 {result['task_id']}/{result['name']}: 紀錄狀態 {result['recorded_state']}")
        print(f"程序: {result['process_evidence']}")
        if result["recorded_exit_code"] is not None:
            print(f"紀錄結束代碼: {result['recorded_exit_code']}")
        condition = result["condition_snapshot"]
        labels = {
            "recent": "近期記錄",
            "stale": "可能已過期",
            "historical": "工作結束前的歷史記錄",
            "not_configured": "未設定前置條件",
            "unknown": "未知",
        }
        label = labels.get(condition["status"], "未知")
        print(f"條件快照: {label}; 檢查時間 {condition['checked_at'] or '未知'}")
        if condition["satisfied"] is not None:
            outcome = (
                "無法達成"
                if condition["impossible"]
                else "已滿足"
                if condition["satisfied"]
                else "未滿足"
            )
            print(f"條件紀錄結果: {outcome}")
        for reason in condition["missing"]:
            print(f"  - {reason}")
        power, memory, disk = (
            result["power_observation"],
            result["memory_observation"],
            result["disk_observation"],
        )
        battery = power["battery_percent"]
        memory_percent = memory["available_percent"]
        battery_text = f"{battery}%" if battery is not None else "未知"
        memory_text = f"{memory_percent}%" if memory_percent is not None else "未知"
        source = {"ac": "外接電源", "battery": "電池", "unknown": "未知"}.get(
            power["source"], "未知"
        )
        print(f"電源觀測: {source}; 電池 {battery_text}")
        print(f"可用記憶體觀測: {memory_text}")
        free = disk["physical_free_bytes"]
        print(
            f"專案磁碟實體可用空間: {free / 1024**3:.2f} GiB (未扣預約)"
            if free is not None
            else "專案磁碟實體可用空間: 未知"
        )
        print(result["notice"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
