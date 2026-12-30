#!/usr/bin/env python3
"""Run a heavy job once as a one-shot launchd job behind the heavy-slot FIFO queue.

The job belongs to launchd (parent pid 1), so it keeps running, and keeps its queue
ticket, after the app or shell that submitted it is killed. Each task id and job name
runs at most once. Records live under
``<main checkout>/.task-data/_scratch/heavy-jobs/<task id>/<job name>/``; nothing is
written to ``~/Library/LaunchAgents``. A submit, status, or wait command can restore
eligible jobs after a reboot without changing their original queue order.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

SUBMIT_HELP = """\
Queue one command as a launchd job. It keeps running when the app is force quit.

environment:
  only PATH, PYTHONPATH and variables named with --env are passed on.

after a reboot (restored by the next submit, status or wait):
  never started            queued again under the same name, in submit order
  started, --resumable     restored through its resume path
  started, not resumable   stays "disappeared" and is never rerun automatically

conditions (--require-*):
  unmet conditions refuse the submit unless --wait-for-conditions keeps the ticket.
  --require-check: exit 1 means not yet; exit 78 means it can never hold, so the
  queue ends the job at once.

space (--reserve-space-gib, --reserve-space-path):
  reserved only when the job really starts, so queued jobs hold no space. If the
  reservation fails, the job steps aside and keeps its place. It is released when
  the job ends, fails, is stopped, disappears, or the machine reboots.

when the machine is busy:
  on battery below 40% new heavy work waits for power. Below 20% available memory
  only one job is admitted, and only when no other heavy job runs; below 10% none
  is. Running jobs are not stopped. Waiting over 2 hours for memory exits 75 unless
  the wait is unlimited.
  Never pause a job with kill -STOP: it keeps its memory and its slot.
"""

TOOL = Path(__file__).resolve()
ROOT = TOOL.parents[1]
SLOT_TOOL = ROOT / "tools" / "msa_heavy_slot.py"
LABEL_PREFIX = "com.msa.heavyjob."
LAUNCHCTL_VARIABLE = "MSA_HEAVYJOB_LAUNCHCTL"  # test seam
SAVED_PYTHONPATH_VARIABLE = "MSA_HEAVYJOB_PYTHONPATH"
LAUNCHCTL_NOT_FOUND = 113
DEFAULT_ENVIRONMENT_NAMES = ("PATH", "PYTHONPATH")
SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASSWORD", re.IGNORECASE)
TERMINAL = {
    "succeeded",
    "failed",
    "stopped",
    "disappeared",
    "time_limit",
    "stopped_resources",
    "condition_timeout",
    "condition_impossible",
}
RECOVERY_STATES = {"queued", "running", "waiting_resources"}
RECOVERY_LOCK_NAME = ".reboot-recovery.lock"
RECOVERY_STATE_NAME = ".reboot-recovery.json"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import msa_space_lease  # noqa: E402
from tools.msa_heavy_conditions import (  # noqa: E402
    ConditionChecker,
    space_lease_from_record,
    validate_command,
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _task_name(value: str) -> str:
    # No dot: the launchd label is prefix + task id + "." + job name.
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("task id may contain only letters, digits, underscore, and hyphen")
    return value


def _job_name(value: str) -> str:
    if value in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9._-]+", value):
        raise ValueError("job name may contain only letters, digits, dot, underscore, and hyphen")
    return value


def _label(task_id: str, name: str) -> str:
    return f"{LABEL_PREFIX}{_task_name(task_id)}.{_job_name(name)}"


def _read(directory: Path) -> dict[str, Any] | None:
    try:
        value: object = json.loads((directory / "job.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def _write(directory: Path, record: dict[str, Any]) -> None:
    temporary = directory / "job.tmp"
    temporary.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, directory / "job.json")


@contextmanager
def _locked(directory: Path) -> Generator[None]:
    with (directory / "job.lock").open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def _pid_start(pid: int) -> str | None:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            # The job runs without the submitter's locale or TZ; keep one date format.
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def _launchctl(*arguments: str) -> subprocess.CompletedProcess[str]:
    program = os.environ.get(LAUNCHCTL_VARIABLE, "/bin/launchctl")
    try:
        return subprocess.run(
            [program, *arguments], capture_output=True, text=True, check=False, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess([program, *arguments], 126, "", str(exc))


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _query(label: str) -> tuple[str, int | None]:
    """Return (gone | running | exited | pending | unknown, pid) for one launchd label."""

    result = _launchctl("print", f"{_domain()}/{label}")
    if result.returncode == LAUNCHCTL_NOT_FOUND:
        return "gone", None
    if result.returncode != 0:
        return "unknown", None
    pid = re.search(r"^\tpid = (\d+)$", result.stdout, re.MULTILINE)
    if pid is not None:
        return "running", int(pid.group(1))
    state = re.search(r"^\tstate = (.+)$", result.stdout, re.MULTILINE)
    runs = re.search(r"^\truns = (\d+)$", result.stdout, re.MULTILINE)
    if state and state.group(1) == "not running" and runs and int(runs.group(1)) > 0:
        return "exited", None
    return "pending", None


def _bootout(label: str) -> None:
    if not label.startswith(LABEL_PREFIX):
        raise ValueError(f"refusing to boot out a label outside {LABEL_PREFIX}: {label}")
    _launchctl("bootout", f"{_domain()}/{label}")


def _system_boot_time() -> datetime | None:
    """Return this macOS boot's UTC start time, or None when it cannot be read."""

    try:
        result = subprocess.run(
            ["sysctl", "-n", "kern.boottime"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    match = re.search(r"\bsec\s*=\s*(\d+)", result.stdout)
    if match is None:
        return None
    usec_match = re.search(r"\busec\s*=\s*(\d+)", result.stdout)
    try:
        boot_time = datetime.fromtimestamp(int(match.group(1)), UTC)
        microseconds = int(usec_match.group(1)) if usec_match is not None else 0
        return boot_time + timedelta(microseconds=microseconds)
    except (OverflowError, OSError, ValueError):
        return None


def _submitted_before_boot(record: dict[str, Any], boot_time: datetime) -> bool:
    value = record.get("submitted_at")
    if not isinstance(value, str):
        return False
    try:
        submitted_at = datetime.fromisoformat(value)
    except ValueError:
        return False
    return submitted_at.tzinfo is not None and boot_time > submitted_at


def _recovery_environment(record: dict[str, Any]) -> tuple[dict[str, str] | None, str | None]:
    raw_names: object = record.get("environment_names", list(DEFAULT_ENVIRONMENT_NAMES))
    if not isinstance(raw_names, list):
        return None, "環境變數名稱紀錄無效"
    name_values = cast(list[object], raw_names)
    if any(not isinstance(name, str) for name in name_values):
        return None, "環境變數名稱紀錄無效"
    names = [name for name in name_values if isinstance(name, str)]
    lock_directory: object = record.get("lock_directory")
    if lock_directory is not None and not isinstance(lock_directory, str):
        return None, "heavy-slot 鎖目錄紀錄無效"
    if isinstance(lock_directory, str):
        names = [name for name in names if name != "MSA_HEAVY_SLOT_DIR"]
    pythonpath_fallback: str | None = None
    cwd_value: object = record.get("cwd")
    if (
        "PYTHONPATH" in names
        and "PYTHONPATH" not in os.environ
        and isinstance(cwd_value, str)
    ):
        source_path = Path(cwd_value) / "src"
        if (source_path / "lottolab").is_dir():
            names = [name for name in names if name != "PYTHONPATH"]
            pythonpath_fallback = str(source_path)
    try:
        environment = _job_environment(names)
    except ValueError as exc:
        return None, f"環境變數無法還原: {exc}"
    if isinstance(lock_directory, str):
        environment["MSA_HEAVY_SLOT_DIR"] = lock_directory
    if pythonpath_fallback is not None:
        environment["PYTHONPATH"] = pythonpath_fallback
    return environment, None


def _recovery_path_problem(
    record: dict[str, Any], environment: dict[str, str]
) -> str | None:
    cwd_value = record.get("cwd")
    if not isinstance(cwd_value, str) or not cwd_value or not Path(cwd_value).is_dir():
        return "工作目錄不存在"
    command_value: object = record.get("command")
    if not isinstance(command_value, list) or not command_value:
        return "指令不存在或紀錄無效"
    command_parts = cast(list[object], command_value)
    if any(not isinstance(part, str) for part in command_parts):
        return "指令不存在或紀錄無效"
    command = [part for part in command_parts if isinstance(part, str)]
    try:
        _reject_command(command)
    except ValueError as exc:
        return str(exc)
    executable = command[0]
    path = Path(executable)
    if path.is_absolute():
        available = path.is_file() and os.access(path, os.X_OK)
    elif os.sep in executable:
        path = Path(cwd_value) / path
        available = path.is_file() and os.access(path, os.X_OK)
    else:
        available = shutil.which(executable, path=environment.get("PATH")) is not None
    return None if available else "指令不存在或不可執行"


def _mark_reboot_disappeared(
    directory: Path, record: dict[str, Any], boot_key: str, reason: str
) -> None:
    _release_job_space_lease(record)
    record.update(
        state="disappeared",
        ended_at=_now(),
        exit_code=None,
        unloaded=True,
        reboot_recovery_boot_time=boot_key,
        reboot_recovery_note="重開機後未恢復",
        reboot_recovery_reason=reason,
    )
    _write(directory, record)


def _release_job_space_lease(record: dict[str, Any]) -> None:
    try:
        spec = space_lease_from_record(record)
    except ValueError:
        return
    if spec is not None:
        with suppress(OSError, ValueError):
            spec.release(project_root=ROOT)


def _mark_reboot_recovered(
    directory: Path, record: dict[str, Any], boot_key: str
) -> None:
    previous_count = record.get("reboot_recovery_count", 0)
    count = previous_count if isinstance(previous_count, int) and previous_count >= 0 else 0
    record.update(
        reboot_recovery_boot_time=boot_key,
        reboot_recovery_count=count + 1,
        reboot_recovery_note="重開機後恢復",
    )
    record.pop("reboot_recovery_last_error", None)
    _write(directory, record)


def _recover_job_after_reboot(
    directory: Path, boot_time: datetime, boot_key: str
) -> bool:
    """Recover one eligible record. False means launchd needs another query."""

    with _locked(directory):
        record = _read(directory)
        if record is None or record.get("state") not in RECOVERY_STATES:
            return True
        if not _submitted_before_boot(record, boot_time):
            return True
        if record.get("reboot_recovery_boot_time") == boot_key:
            return True
        try:
            label = _label(str(record["task_id"]), str(record["name"]))
        except (KeyError, ValueError):
            return True
        launch_state, _ = _query(label)
        if launch_state == "unknown":
            return False
        if launch_state == "exited":
            _bootout(label)
            if _query(label)[0] == "gone":
                _mark_reboot_disappeared(
                    directory, record, boot_key, "重開機後工作已結束, 未重新送出"
                )
            return True
        if launch_state != "gone":
            if record.get("reboot_resume_pending") is True:
                _mark_reboot_recovered(directory, record, boot_key)
            return True

        started_value = record.get("started_at")
        started = isinstance(started_value, str) and bool(started_value)
        if started and not bool(record.get("resumable")):
            _mark_reboot_disappeared(
                directory, record, boot_key, "工作已開始且未標明 --resumable"
            )
            return True

        environment, environment_problem = _recovery_environment(record)
        if environment is None:
            _mark_reboot_disappeared(
                directory, record, boot_key, environment_problem or "無法還原工作環境"
            )
            return True
        path_problem = _recovery_path_problem(record, environment)
        if path_problem is not None:
            _mark_reboot_disappeared(directory, record, boot_key, path_problem)
            return True

        _release_job_space_lease(record)
        previous = dict(record)
        record.update(
            state="queued",
            ended_at=None,
            exit_code=None,
            pid=None,
            pid_start=None,
            unloaded=False,
            reboot_resume_pending=True,
        )
        _write(directory, record)
        log = str(directory / "output.log")
        job: dict[str, Any] = {
            "Label": label,
            "ProgramArguments": [sys.executable, "-B", str(TOOL), "_run", str(directory)],
            "RunAtLoad": True,
            "WorkingDirectory": str(record["cwd"]),
            "StandardOutPath": log,
            "StandardErrorPath": log,
            "ProcessType": "Interactive",
            "SoftResourceLimits": {"NumberOfFiles": 8192},
        }
        plist = directory / "job.plist"
        try:
            _write_plist(plist, {**job, "EnvironmentVariables": environment})
            result = _launchctl("bootstrap", _domain(), str(plist))
        except OSError:
            previous["reboot_recovery_last_error"] = "could not prepare launchd job"
            _write(directory, previous)
            return False
        finally:
            _write_plist(plist, job)
        if result.returncode == 0:
            _mark_reboot_recovered(directory, record, boot_key)
            return True
        if _query(label)[0] in {"pending", "running", "exited"}:
            _mark_reboot_recovered(directory, record, boot_key)
            return True
        previous["reboot_recovery_last_error"] = "launchctl bootstrap failed"
        _write(directory, previous)
        return False


def _recover_after_reboot(state_root: Path) -> None:
    if not state_root.is_dir():
        return
    boot_time = _system_boot_time()
    if boot_time is None:
        return
    boot_key = boot_time.isoformat(timespec="seconds")
    state_root = state_root.resolve()
    try:
        with (state_root / RECOVERY_LOCK_NAME).open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            state_path = state_root / RECOVERY_STATE_NAME
            try:
                state: object = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                state = None
            if (
                isinstance(state, dict)
                and cast(dict[str, object], state).get("boot_time") == boot_key
            ):
                return
            candidates: list[tuple[datetime, Path]] = []
            for job_file in state_root.glob("*/*/job.json"):
                record = _read(job_file.parent)
                if (
                    record is None
                    or record.get("state") not in RECOVERY_STATES
                    or not _submitted_before_boot(record, boot_time)
                ):
                    continue
                submitted_at = datetime.fromisoformat(str(record["submitted_at"]))
                candidates.append((submitted_at, job_file.parent))
            candidates.sort(key=lambda item: (item[0], str(item[1])))
            complete = True
            for _, directory in candidates:
                if not _recover_job_after_reboot(directory, boot_time, boot_key):
                    complete = False
            if complete:
                temporary = state_path.with_suffix(".tmp")
                temporary.write_text(
                    json.dumps({"boot_time": boot_key}, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                os.replace(temporary, state_path)
    except OSError as exc:
        print(f"warning: reboot recovery could not complete: {exc}", file=sys.stderr)


def _refresh_locked(directory: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Reconcile a record with launchd. The caller holds the job lock."""

    if record.get("state") == "waiting_resources":
        paused_seconds = float(record.get("paused_seconds", 0))
        paused_since = record.get("paused_since")
        if isinstance(paused_since, str):
            with suppress(ValueError):
                paused_seconds += max(
                    0.0,
                    (datetime.now(UTC) - datetime.fromisoformat(paused_since)).total_seconds(),
                )
        record["paused_seconds"] = int(paused_seconds)
        record["paused_minutes"] = round(paused_seconds / 60, 2)
    terminal = record.get("state") in TERMINAL
    if terminal and record.get("unloaded"):
        return record
    label = _label(str(record["task_id"]), str(record["name"]))
    state, _ = _query(label)
    if state == "exited":
        _bootout(label)
        state = _query(label)[0]
    elif state != "gone":
        if state == "unknown" and not terminal:
            print("warning: launchctl cannot be queried; state may be stale", file=sys.stderr)
        return record
    if not terminal:
        # launchd no longer runs it and no end record was written.
        record.update(state="disappeared", ended_at=_now(), exit_code=None)
    if state == "gone":
        _release_job_space_lease(record)
    record["unloaded"] = state == "gone"
    _write(directory, record)
    return record


def _load(directory: Path, task_id: str, name: str) -> dict[str, Any] | None:
    if _read(directory) is None:
        return None
    with _locked(directory):
        record = _read(directory)
        if record is None or record.get("task_id") != task_id or record.get("name") != name:
            return None
        return _refresh_locked(directory, record)


def _show(record: dict[str, Any]) -> None:
    print(json.dumps(record, ensure_ascii=False, sort_keys=True))


def _reject_command(command: Sequence[str]) -> None:
    """Refuse writes that need the owner: --execute, or anything that asks for y."""

    words = [word for argument in command for word in re.split(r"[\s;&|()<>'\"=]+", argument)]
    for word in words:
        if len(word) >= len("--exe") and "--execute".startswith(word):
            raise ValueError("refusing command containing --execute")
    names = {word.rsplit("/", 1)[-1] for word in words}
    needs_answer = (
        "add-writable" in names
        or "msa_promote.py" in names
        or ("msa_merge.py" in names and "--check" not in words)
        or any(re.search(r"(?:\byes\b|\becho\s+['\"]?y['\"]?)[^|]*\|", arg) for arg in command)
        or command[0].rsplit("/", 1)[-1] == "yes"
    )
    if needs_answer:
        raise ValueError("refusing command that needs the owner to type y")


def _job_environment(extra_names: Sequence[str]) -> dict[str, str]:
    for name in extra_names:
        if SECRET_NAME.search(name):
            raise ValueError(f"refusing to pass a secret-looking variable: {name}")
        if name not in os.environ:
            raise ValueError(f"environment variable is not set: {name}")
    names = [*DEFAULT_ENVIRONMENT_NAMES, *extra_names]
    return {name: os.environ[name] for name in names if name in os.environ}


def _write_plist(path: Path, value: dict[str, Any]) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        plistlib.dump(value, stream)


def _submit(
    directory: Path,
    task_id: str,
    name: str,
    command: list[str],
    environment_names: Sequence[str],
    lock_directory: str | None,
    *,
    max_minutes: int | None = None,
    resumable: bool = False,
    min_free_gib: float | None = None,
    min_free_memory_percent: int | None = None,
    max_retries: int = 100,
    max_total_hours: float = 24,
    conditions: dict[str, object] | None = None,
    wait_for_conditions: bool = False,
    condition_timeout_minutes: float = 24 * 60,
    condition_poll_seconds: float = 5,
    reserve_space_gib: float | None = None,
    reserve_space_paths: Sequence[str] = (),
) -> int:
    _reject_command(command)
    environment = _job_environment(environment_names)
    validate_command(command, environment, "command")
    if reserve_space_paths and reserve_space_gib is None:
        raise ValueError("--reserve-space-path requires --reserve-space-gib")
    safe_space_lease: dict[str, object] | None = None
    if reserve_space_gib is not None:
        if not math.isfinite(reserve_space_gib) or reserve_space_gib <= 0:
            raise ValueError("--reserve-space-gib must be a positive finite number")
        validated_space_paths = list(
            dict.fromkeys(
                msa_space_lease.validate_lease_path(raw_path)
                for raw_path in reserve_space_paths
            )
        )
        lease_root_override = os.environ.get("MSA_SPACE_LEASE_ROOT")
        safe_space_lease = cast(
            dict[str, object],
            json.loads(
                json.dumps(
                    {
                        "code": f"hj-{task_id}.{name}",
                        "need_gib": float(reserve_space_gib),
                        "paths": validated_space_paths,
                        "root": (
                            str(Path(lease_root_override).resolve())
                            if lease_root_override
                            else None
                        ),
                    }
                )
            ),
        )
    if conditions is not None and not conditions:
        conditions = None
    if wait_for_conditions and conditions is None:
        raise ValueError("--wait-for-conditions requires at least one --require-* condition")
    if (
        not math.isfinite(condition_timeout_minutes)
        or condition_timeout_minutes <= 0
        or not math.isfinite(condition_poll_seconds)
        or condition_poll_seconds <= 0
    ):
        raise ValueError("condition timeout and polling interval must be positive and finite")
    safe_conditions: dict[str, object] | None = None
    initial_condition_missing: tuple[str, ...] = ()
    if conditions is not None:
        raw_checks = conditions.get("checks", [])
        if not isinstance(raw_checks, list):
            raise ValueError("custom checks are malformed")
        for check in cast(list[object], raw_checks):
            if not isinstance(check, list) or not all(
                isinstance(part, str) for part in cast(list[object], check)
            ):
                raise ValueError("custom check is malformed")
            check_command = cast(list[str], check)
            validate_command(check_command, environment, "custom check")
        safe_conditions = cast(dict[str, object], json.loads(json.dumps(conditions)))
        checker = ConditionChecker(
            safe_conditions,
            project_root=ROOT,
            jobs_root=directory.parent.parent,
            cwd=Path.cwd(),
            environment=environment,
            task_id=task_id,
        )
        initial = checker.check(force_space=True)
        if not initial.satisfied:
            initial_condition_missing = initial.missing
            print("CONDITIONS_NOT_MET at submit:", file=sys.stderr)
            for reason in initial.missing:
                print(f"  - {reason}", file=sys.stderr)
                if initial.impossible:
                    print("Not queued: a required condition can never be met.", file=sys.stderr)
                    return 78
            if not wait_for_conditions:
                print(
                    "Not queued. Add --wait-for-conditions to keep the FIFO ticket and wait.",
                    file=sys.stderr,
                )
                return 75
    if lock_directory:
        environment["MSA_HEAVY_SLOT_DIR"] = str(Path(lock_directory).resolve())
    label = _label(task_id, name)
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    with _locked(directory):
        existing = _read(directory)
        if existing is not None:
            _show(_refresh_locked(directory, existing))
            print(
                "already submitted; a job name runs once, use a new name to run again",
                file=sys.stderr,
            )
            return 0
        if _query(label)[0] != "gone":
            raise ValueError(f"launchd label is already loaded or cannot be queried: {label}")
        record: dict[str, Any] = {
            "task_id": task_id,
            "name": name,
            "label": label,
            "command": command,
            "cwd": os.getcwd(),
            "environment_names": sorted(environment),
            "lock_directory": str(Path(lock_directory).resolve()) if lock_directory else None,
            "state": "queued",
            "submitted_at": _now(),
            "started_at": None,
            "ended_at": None,
            "exit_code": None,
            "pid": None,
            "pid_start": None,
            "max_minutes": max_minutes,
            "resumable": resumable,
            "min_free_gib": min_free_gib,
            "min_free_memory_percent": min_free_memory_percent,
            "max_retries": max_retries,
            "max_total_hours": max_total_hours,
            "retry_count": 0,
        }
        if safe_conditions is not None:
            record.update(
                conditions=safe_conditions,
                condition_timeout_minutes=condition_timeout_minutes,
                condition_poll_seconds=condition_poll_seconds,
                condition_initial_missing=list(initial_condition_missing),
                condition_last_missing=list(initial_condition_missing),
            )
        if safe_space_lease is not None:
            record["space_lease"] = safe_space_lease
        _write(directory, record)
        log = str(directory / "output.log")
        job: dict[str, Any] = {
            "Label": label,
            "ProgramArguments": [sys.executable, "-B", str(TOOL), "_run", str(directory)],
            "RunAtLoad": True,  # no KeepAlive: launchd never restarts it
            "WorkingDirectory": record["cwd"],
            "StandardOutPath": log,
            "StandardErrorPath": log,
            "ProcessType": "Interactive",  # no background CPU or I/O throttling
            "SoftResourceLimits": {"NumberOfFiles": 8192},
        }
        plist = directory / "job.plist"
        _write_plist(plist, {**job, "EnvironmentVariables": environment})
        try:
            result = _launchctl("bootstrap", _domain(), str(plist))
        finally:
            _write_plist(plist, job)  # launchd has its copy; keep no values on disk
        if result.returncode != 0:
            (directory / "job.json").unlink()  # nothing ran, so the name stays free
            print(
                f"launchctl bootstrap failed rc={result.returncode}: {result.stderr.strip()}\n"
                f"plist kept at {plist}",
                file=sys.stderr,
            )
            return 1
        _show(record)
    return 0


def _run(directory: Path) -> int:
    """The launchd job: queue for a slot, run the command once, record the result."""

    claimed_here = True
    try:
        os.close(os.open(directory / "claimed", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        claimed_here = False

    def forward(signal_number: int, _frame: object) -> None:
        signal.signal(signal_number, signal.SIG_IGN)
        if os.getpgrp() == os.getpid():
            os.killpg(os.getpid(), signal_number)

    # launchd signals only this process on bootout; pass it on to the whole job.
    signal.signal(signal.SIGTERM, forward)
    with _locked(directory):
        record = _read(directory)
        if record is None or record.get("state") != "queued":
            return 0
        if not claimed_here and record.get("reboot_resume_pending") is not True:
            print("msa_heavy_submit.py: this job already ran once", file=sys.stderr)
            return 0
        record["reboot_resume_pending"] = False
        record.update(pid=os.getpid(), pid_start=_pid_start(os.getpid()))
        _write(directory, record)
    print(f"[{record['submitted_at']}] SUBMITTED", flush=True)
    environment = os.environ.copy()
    if "PYTHONPATH" in environment:
        environment[SAVED_PYTHONPATH_VARIABLE] = environment["PYTHONPATH"]
    environment["PYTHONPATH"] = str(ROOT / "src")  # the slot tool imports lottolab
    extra_slot_options: list[str] = []
    if record.get("max_minutes") is not None:
        extra_slot_options.extend(["--max-minutes", str(record["max_minutes"])])
    if record.get("resumable"):
        extra_slot_options.append("--resumable")
    if record.get("min_free_gib") is not None:
        extra_slot_options.extend(["--min-free-gib", str(record["min_free_gib"])])
    if record.get("min_free_memory_percent") is not None:
        extra_slot_options.extend(
            ["--min-free-memory-percent", str(record["min_free_memory_percent"])]
        )
    if record.get("conditions") is not None:
        elapsed_from_submit = max(
            0.0,
            (
                datetime.now(UTC) - datetime.fromisoformat(str(record["submitted_at"]))
            ).total_seconds(),
        )
        total_condition_seconds = float(record["condition_timeout_minutes"]) * 60
        initially_missing = bool(record.get("condition_initial_missing"))
        initial_waited = (
            min(total_condition_seconds, elapsed_from_submit) if initially_missing else 0.0
        )
        extra_slot_options.extend(
            [
                "--condition-directory",
                str(directory),
                "--condition-timeout-seconds",
                str(total_condition_seconds),
                "--initial-condition-unmet-seconds",
                str(initial_waited),
                "--condition-poll-seconds",
                str(record["condition_poll_seconds"]),
            ]
        )
    if record.get("space_lease") is not None:
        extra_slot_options.extend(["--space-lease-directory", str(directory)])
    code = 1
    try:
        while True:
            code = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SLOT_TOOL),
                    "run",
                    "--label",
                    str(record["task_id"]),
                    "--wait-forever",
                    *extra_slot_options,
                    "--",
                    sys.executable,
                    "-B",
                    str(TOOL),
                    "_execute",
                    str(directory),
                ],
                stdin=subprocess.DEVNULL,
                env=environment,
                check=False,
            ).returncode
            if code == 76 and record.get("conditions") is not None:
                condition_state: dict[str, Any] | None = None
                try:
                    loaded: object = json.loads(
                        (directory / "condition-state.json").read_text(encoding="utf-8")
                    )
                    if isinstance(loaded, dict):
                        condition_state = cast(dict[str, Any], loaded)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    pass
                with _locked(directory):
                    record = _read(directory) or record
                    record.update(
                        state="condition_timeout",
                        ended_at=_now(),
                        exit_code=76,
                        condition_timeout_reason="conditions remained unsatisfied",
                        condition_last_missing=(
                            condition_state.get("missing", []) if condition_state else []
                        ),
                    )
                    _write(directory, record)
                break
            if code == 77 and record.get("conditions") is not None:
                condition_state: dict[str, Any] | None = None
                try:
                    loaded: object = json.loads(
                        (directory / "condition-state.json").read_text(encoding="utf-8")
                    )
                    if isinstance(loaded, dict):
                        condition_state = cast(dict[str, Any], loaded)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    pass
                with _locked(directory):
                    record = _read(directory) or record
                    record.update(
                        state="condition_impossible",
                        ended_at=_now(),
                        exit_code=77,
                        condition_impossible_reason=(
                            condition_state.get("missing", []) if condition_state else []
                        ),
                    )
                    _write(directory, record)
                break
            if code != 75 or not record.get("resumable"):
                break
            with _locked(directory):
                record = _read(directory) or record
                retries = int(record.get("retry_count", 0)) + 1
                elapsed = (
                    datetime.now(UTC) - datetime.fromisoformat(record["submitted_at"])
                ).total_seconds()
                paused_since = record.get("paused_since") or _now()
                record.update(
                    state="waiting_resources",
                    retry_count=retries,
                    last_retry_at=_now(),
                    paused_since=paused_since,
                )
                exhausted = retries > int(record.get("max_retries", 100)) or elapsed >= float(
                    record.get("max_total_hours", 24)
                ) * 3600
                if exhausted:
                    record.update(
                        state="stopped_resources",
                        ended_at=_now(),
                        exit_code=75,
                        resource_stop_reason="retry limit or 24-hour total limit exhausted",
                        final_disk_free_gib=_disk_free_gib(record),
                    )
                _write(directory, record)
            if exhausted:
                break
            time.sleep(float(os.environ.get("MSA_HEAVY_RESOURCE_RETRY_SECONDS", "5")))
    finally:
        _release_job_space_lease(record)
    with _locked(directory):
        record = _read(directory) or record
        if record.get("state") not in TERMINAL:
            if code == 124 and record.get("max_minutes") is not None:
                record["state"] = "time_limit"
            else:
                record["state"] = "succeeded" if code == 0 else "failed"
        record.update(ended_at=_now(), exit_code=code)
        _write(directory, record)
    print(f"[{record['ended_at']}] END exit_code={code}", flush=True)
    _bootout(_label(str(record["task_id"]), str(record["name"])))
    return 0


def _disk_free_gib(record: dict[str, Any]) -> float | None:
    try:
        return round(shutil.disk_usage(str(record["cwd"])).free / 1024**3, 3)
    except (OSError, KeyError, TypeError):
        return None


def _execute(directory: Path) -> int:
    """Runs once a slot is held: record the start, then become the command."""

    with _locked(directory):
        record = _read(directory)
        if record is None or record.get("state") not in {"queued", "waiting_resources"}:
            return 1
        now = datetime.now(UTC)
        paused_since = record.get("paused_since")
        if isinstance(paused_since, str):
            with suppress(ValueError):
                paused_seconds = float(record.get("paused_seconds", 0))
                paused_seconds += max(
                    0.0, (now - datetime.fromisoformat(paused_since)).total_seconds()
                )
                record["paused_seconds"] = int(paused_seconds)
                record["paused_minutes"] = round(paused_seconds / 60, 2)
        record.update(
            state="running",
            started_at=record.get("started_at") or now.isoformat(timespec="seconds"),
            resumed_at=now.isoformat(timespec="seconds"),
            paused_since=None,
        )
        _write(directory, record)
    print(f"[{record['started_at']}] STARTED", flush=True)
    environment = os.environ.copy()
    saved = environment.pop(SAVED_PYTHONPATH_VARIABLE, None)
    environment.pop("PYTHONPATH", None)
    if saved is not None:
        environment["PYTHONPATH"] = saved
    command = [str(part) for part in record["command"]]
    try:
        os.execvpe(command[0], command, environment)
    except OSError as exc:
        print(f"msa_heavy_submit.py: cannot execute {command[0]}: {exc}", file=sys.stderr)
        return 127 if isinstance(exc, FileNotFoundError) else 126


def _wait_until_ended(pid: int, started: str, seconds: float = 15.0) -> bool:
    """True once this exact process is gone; launchd ends a job after bootout returns."""
    deadline = time.monotonic() + seconds
    while _pid_start(pid) == started:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _stop(directory: Path, task_id: str, name: str) -> int:
    label = _label(task_id, name)
    if _load(directory, task_id, name) is None:
        print("job not found", file=sys.stderr)
        return 1
    with _locked(directory):
        record = _read(directory)
        if record is None or record.get("label") != label:
            print(f"refusing: record does not carry the label {label}", file=sys.stderr)
            return 1
        if record.get("state") in TERMINAL:
            _show(record)
            return 0
        state, pid = _query(label)
        if state == "unknown":
            print("refusing: launchd cannot be queried", file=sys.stderr)
            return 1
        recorded = record.get("pid")
        if (
            pid is not None
            and recorded is not None
            and (pid != recorded or _pid_start(pid) != record.get("pid_start"))
        ):
            print("refusing: pid identity changed", file=sys.stderr)
            return 1
        started = _pid_start(pid) if pid is not None else None
        record.update(state="stopped", ended_at=_now(), exit_code=-signal.SIGTERM)
        _write(directory, record)
    _bootout(label)  # outside the lock: the job records its own exit while stopping
    # The main process ends only after the command it runs, so its end proves the stop.
    ended = pid is None or started is None or _wait_until_ended(pid, started)
    _release_job_space_lease(record)
    record = _load(directory, task_id, name) or record
    _show(record)
    if not ended:
        print(f"stop was sent, but pid {pid} is still running; check it again", file=sys.stderr)
        return 1
    return 0


def _default_state_root() -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    checkout = Path(result.stdout.strip()).parent if result.returncode == 0 else ROOT
    return checkout / ".task-data" / "_scratch" / "heavy-jobs"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, help=argparse.SUPPRESS)
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("submit", "status", "wait", "logs", "stop"):
        item = actions.add_parser(
            action,
            description=SUBMIT_HELP if action == "submit" else None,
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        item.add_argument("--task-id", required=True)
        item.add_argument("--name", required=True)
        if action == "submit":
            item.add_argument(
                "--env",
                action="append",
                default=[],
                metavar="NAME",
                help="pass this variable too (PATH and PYTHONPATH are always passed)",
            )
            item.add_argument("--lock-directory", help="alternate slot directory, for trials")
            item.add_argument("--max-minutes", type=int, choices=range(1, 6))
            item.add_argument("--resumable", action="store_true")
            item.add_argument("--min-free-gib", type=float)
            item.add_argument("--min-free-memory-percent", type=int, choices=range(1, 101))
            item.add_argument("--max-retries", type=int, default=100)
            item.add_argument("--max-total-hours", type=float, default=24)
            item.add_argument("--require-free-gib", type=float)
            item.add_argument("--require-main-current", action="store_true")
            item.add_argument("--require-job-success", metavar="TASK_ID/NAME")
            item.add_argument(
                "--require-job-finished",
                metavar="TASK_ID/NAME",
                help="wait for a job; stop if it finishes unsuccessfully",
            )
            item.add_argument("--require-file", action="append", default=[], metavar="PATH")
            item.add_argument(
                "--require-check",
                action="append",
                default=[],
                metavar="COMMAND",
                help=(
                    "quoted read-only command; its first word must be executable and "
                    "it times out after 20s"
                ),
            )
            item.add_argument(
                "--wait-for-conditions",
                action="store_true",
                help="keep the FIFO ticket when submit-time conditions are not met",
            )
            item.add_argument("--condition-timeout-minutes", type=float, default=24 * 60)
            item.add_argument("--condition-poll-seconds", type=float, default=5)
            item.add_argument(
                "--reserve-space-gib",
                type=float,
                help="reserve this many GiB only when the job actually starts",
            )
            item.add_argument(
                "--reserve-space-path",
                action="append",
                default=[],
                metavar="PATH",
                help="repeatable output path tracked by the start-time space reservation",
            )
            item.add_argument("command", nargs=argparse.REMAINDER)
        if action == "wait":
            item.add_argument("--poll-seconds", type=float, default=2)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if len(arguments) == 2 and arguments[0] in {"_run", "_execute"}:
        internal = _run if arguments[0] == "_run" else _execute
        return internal(Path(arguments[1]))
    args = _parser().parse_args(arguments)
    try:
        task_id, name = _task_name(args.task_id), _job_name(args.name)
        state_root = args.state_root or _default_state_root()
        if args.action in {"submit", "status", "wait"}:
            _recover_after_reboot(state_root)
        directory = state_root / task_id / name
        if args.action == "submit":
            command = args.command[1:] if args.command[:1] == ["--"] else args.command
            if not command:
                raise ValueError("submit requires a command after --")
            conditions: dict[str, object] = {}
            if args.require_free_gib is not None:
                if not math.isfinite(args.require_free_gib) or args.require_free_gib < 0:
                    raise ValueError("--require-free-gib must be a finite non-negative number")
                conditions["free_gib"] = args.require_free_gib
            if args.require_main_current:
                conditions["main_current"] = True
            if args.require_job_success:
                pair = args.require_job_success.split("/", 1)
                if len(pair) != 2:
                    raise ValueError("--require-job-success must be TASK_ID/NAME")
                conditions["job_success"] = {
                    "task_id": _task_name(pair[0]),
                    "name": _job_name(pair[1]),
                }
            if args.require_job_finished:
                pair = args.require_job_finished.split("/", 1)
                if len(pair) != 2:
                    raise ValueError("--require-job-finished must be TASK_ID/NAME")
                conditions["job_finished"] = {
                    "task_id": _task_name(pair[0]),
                    "name": _job_name(pair[1]),
                }
            required_files: list[str] = []
            for raw_path in args.require_file:
                path = Path(raw_path)
                if not path.is_absolute() or ".." in path.parts:
                    raise ValueError("--require-file must be an absolute path without '..'")
                required_files.append(str(path))
            if required_files:
                conditions["files"] = required_files
            checks: list[list[str]] = []
            for raw_command in args.require_check:
                try:
                    check_command = shlex.split(raw_command)
                except ValueError as exc:
                    raise ValueError(f"invalid --require-check command: {exc}") from exc
                checks.append(check_command)
            if checks:
                conditions["checks"] = checks
            if (
                args.max_retries < 0
                or args.max_total_hours <= 0
                or (args.min_free_gib is not None and args.min_free_gib < 0)
                or (
                    args.resumable
                    and args.min_free_gib is None
                    and args.min_free_memory_percent is None
                )
            ):
                raise ValueError("resource retry limits and thresholds must be positive")
            return _submit(
                directory,
                task_id,
                name,
                command,
                args.env,
                args.lock_directory,
                max_minutes=args.max_minutes, resumable=args.resumable,
                min_free_gib=args.min_free_gib,
                min_free_memory_percent=args.min_free_memory_percent,
                max_retries=args.max_retries, max_total_hours=args.max_total_hours,
                conditions=conditions or None,
                wait_for_conditions=args.wait_for_conditions,
                condition_timeout_minutes=args.condition_timeout_minutes,
                condition_poll_seconds=args.condition_poll_seconds,
                reserve_space_gib=args.reserve_space_gib,
                reserve_space_paths=args.reserve_space_path,
            )
        if args.action == "stop":
            return _stop(directory, task_id, name)
        record = _load(directory, task_id, name)
        if record is None:
            print("job not found", file=sys.stderr)
            return 1
        if args.action == "logs":
            log = directory / "output.log"
            if log.exists():
                sys.stdout.write(log.read_text(encoding="utf-8", errors="replace"))
            return 0
        while args.action == "wait" and record["state"] not in TERMINAL:
            time.sleep(max(0.05, args.poll_seconds))
            record = _load(directory, task_id, name)
            if record is None:
                print("job record vanished", file=sys.stderr)
                return 1
        _show(record)
        if args.action == "status":
            return 0
        code = record.get("exit_code")
        if not isinstance(code, int):
            return 1
        return code if code >= 0 else 128 - code
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
