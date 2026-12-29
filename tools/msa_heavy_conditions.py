#!/usr/bin/env python3
"""Evaluate declared preconditions for heavy jobs without holding queue locks."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import msa_merge_space, msa_space_lease  # noqa: E402

GIB = 1024**3
CUSTOM_CHECK_TIMEOUT_SECONDS = 20.0
SPACE_CACHE_SECONDS = 30.0


@dataclass(frozen=True)
class ConditionResult:
    satisfied: bool
    missing: tuple[str, ...] = ()
    impossible: bool = False


@dataclass(frozen=True)
class SpaceLeaseSpec:
    code: str
    need_gib: float
    paths: tuple[str, ...] = ()
    root: Path | None = None
    max_heavy: int = msa_space_lease.MAX_HEAVY_LEASES
    hours: float = 12.0

    def resolved_root(self, project_root: Path = ROOT) -> Path:
        if self.root is not None:
            return self.root
        return msa_merge_space.lease_root(project_main_root(project_root))

    def can_acquire(self, *, project_root: Path = ROOT) -> tuple[bool, str]:
        return msa_space_lease.can_acquire_lease(
            self.resolved_root(project_root),
            code=self.code,
            need_gib=self.need_gib,
            paths=self.paths,
            max_heavy=self.max_heavy,
        )

    def acquire(self, *, pid: int | None = None, project_root: Path = ROOT) -> tuple[bool, str]:
        return msa_space_lease.acquire_lease(
            self.resolved_root(project_root),
            code=self.code,
            need_gib=self.need_gib,
            paths=self.paths,
            pid=os.getpid() if pid is None else pid,
            max_heavy=self.max_heavy,
            hours=self.hours,
        )

    def release(self, *, project_root: Path = ROOT) -> bool:
        return msa_space_lease.release_lease(
            self.resolved_root(project_root),
            code=self.code,
        )


def _executable_exists(executable: str, environment: Mapping[str, str]) -> bool:
    if not executable:
        return False
    if os.sep in executable:
        path = Path(executable)
        return path.is_file() and os.access(path, os.X_OK)
    return shutil.which(executable, path=environment.get("PATH")) is not None


def validate_command(command: list[str], environment: Mapping[str, str], label: str) -> None:
    """Reject malformed commands at submit time, before a job directory exists."""
    if not command or not _executable_exists(command[0], environment):
        first = command[0] if command else "<missing>"
        raise ValueError(
            f"{label} first word is not an executable: {first!r}; "
            "pass environment variables with --env NAME"
        )


def _directory_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        metadata = path.stat()
    except FileNotFoundError:
        return None
    return metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns


def project_main_root(project_root: Path) -> Path:
    """Resolve the shared main checkout for this checkout or one of its worktrees."""
    environment = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    try:
        result = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(project_root),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            env=environment,
        )
    except (OSError, subprocess.SubprocessError):
        return project_root
    if result.returncode != 0 or not result.stdout.strip():
        return project_root
    return Path(result.stdout.strip()).resolve().parent


class ConditionChecker:
    """Recheck a JSON-safe condition set; only space snapshots are cached."""

    def __init__(
        self,
        conditions: Mapping[str, object],
        *,
        project_root: Path,
        jobs_root: Path,
        cwd: Path,
        environment: Mapping[str, str],
        task_id: str,
        space_root: Path | None = None,
        clock: Any = time.monotonic,
        space_snapshot: Any | None = None,
    ) -> None:
        self.conditions = conditions
        self.project_root = project_root
        self.main_root = project_main_root(project_root)
        self.jobs_root = jobs_root
        self.cwd = cwd
        self.environment = dict(environment)
        self.task_id = task_id
        self.space_root = space_root or msa_merge_space.lease_root(self.main_root)
        self.clock = clock
        self._space_snapshot_provider = space_snapshot or self._read_space_snapshot
        self._space_cache: tuple[
            float, tuple[int, int, int] | None, int, tuple[str, ...]
        ] | None = None

    def _read_space_snapshot(self) -> tuple[int, tuple[str, ...]]:
        available = shutil.disk_usage(self.cwd).free
        reserved, holders = msa_merge_space.reserved_by_others(
            self.space_root, available, own_code=self.task_id
        )
        return max(0, available - reserved), tuple(holders)

    def _space_snapshot(self, *, force: bool) -> tuple[int, tuple[str, ...]]:
        now = float(self.clock())
        signature = _directory_signature(self.space_root)
        cached = self._space_cache
        if (
            not force
            and cached is not None
            and now - cached[0] < SPACE_CACHE_SECONDS
            and cached[1] == signature
        ):
            return cached[2], cached[3]
        available, holders = cast(tuple[int, tuple[str, ...]], self._space_snapshot_provider())
        self._space_cache = (now, signature, available, holders)
        return available, holders

    def _check_main_current(self) -> str | None:
        command_base = [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(self.project_root),
        ]
        git_environment = {
            **self.environment,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        try:
            common = subprocess.run(
                [*command_base, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
                env=git_environment,
            )
            if common.returncode != 0:
                return "main checkout: cannot resolve git common directory"
            main_root = Path(common.stdout.strip()).resolve().parent
            head = subprocess.run(
                [*command_base, "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
                env=git_environment,
            )
            origin = subprocess.run(
                [*command_base, "rev-parse", "refs/remotes/origin/main"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
                env=git_environment,
            )
            if head.returncode != 0 or origin.returncode != 0:
                return "main checkout: HEAD or origin/main is unavailable"
            main_command = [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(main_root),
            ]
            main_head = subprocess.run(
                [*main_command, "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
                env=git_environment,
            )
            if main_head.returncode != 0:
                return "main checkout: HEAD is unavailable"
            if main_head.stdout.strip() != origin.stdout.strip():
                return (
                    "main checkout does not equal origin/main "
                    f"({main_head.stdout.strip()[:12]} != {origin.stdout.strip()[:12]})"
                )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"main checkout check failed: {type(exc).__name__}"
        return None

    def _check_job_success(self, value: object) -> str | None:
        if not isinstance(value, dict):
            return "previous job condition is malformed"
        job_condition = cast(dict[str, object], value)
        task_id = job_condition.get("task_id")
        name = job_condition.get("name")
        if not isinstance(task_id, str) or not isinstance(name, str):
            return "previous job condition is malformed"
        path = self.jobs_root / task_id / name / "job.json"
        try:
            loaded: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return f"job {task_id}/{name} has no readable job.json"
        if not isinstance(loaded, dict):
            return f"job {task_id}/{name} has an invalid job.json"
        record = cast(dict[str, Any], loaded)
        if record.get("state") == "succeeded" and record.get("exit_code") == 0:
            return None
        return f"job {task_id}/{name} is not successfully finished (state={record.get('state')})"

    def _check_job_finished(self, value: object) -> tuple[str | None, bool]:
        if not isinstance(value, dict):
            return "finished job condition is malformed", True
        data = cast(dict[str, object], value)
        task_id, name = data.get("task_id"), data.get("name")
        if not isinstance(task_id, str) or not isinstance(name, str):
            return "finished job condition is malformed", True
        path = self.jobs_root / task_id / name / "job.json"
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return f"job {task_id}/{name} has no readable job.json", False
        if not isinstance(record, dict):
            return f"job {task_id}/{name} has an invalid job.json", True
        record = cast(dict[str, Any], record)
        state = record.get("state")
        terminal_states = (
            "succeeded",
            "failed",
            "interrupted",
            "condition_impossible",
            "disappeared",
            "stopped",
            "stopped_resources",
            "time_limit",
            "condition_timeout",
        )
        if state in terminal_states:
            if state == "succeeded" and record.get("exit_code") == 0:
                return None, False
            return f"job {task_id}/{name} finished with state={state}", True
        return f"job {task_id}/{name} is still running (state={state})", False

    def _check_custom(self, value: object) -> tuple[str | None, bool]:
        if not isinstance(value, list):
            return "custom check is malformed", True
        values = cast(list[object], value)
        if not values or not all(isinstance(part, str) for part in values):
            return "custom check is malformed", True
        command = cast(list[str], values)
        try:
            validate_command(command, self.environment, "custom check")
            result = subprocess.run(
                command,
                cwd=self.cwd,
                env=self.environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=CUSTOM_CHECK_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return f"custom check {command[0]} timed out after 20 seconds", False
        except (OSError, ValueError) as exc:
            return f"custom check {command[0]} failed: {type(exc).__name__}", True
        if result.returncode == 78:
            detail = (result.stderr.strip() or result.stdout.strip())[:300]
            suffix = f": {detail}" if detail else ""
            return (
                f"custom check {command[0]} declared condition impossible (exit 78){suffix}",
                True,
            )
        if result.returncode != 0:
            return f"custom check {command[0]} exited {result.returncode}", False
        return None, False

    def check(self, *, force_space: bool = False) -> ConditionResult:
        missing: list[str] = []
        impossible = False
        free_gib = self.conditions.get("free_gib")
        if free_gib is not None:
            try:
                if not isinstance(free_gib, (str, int, float)):
                    raise ValueError("invalid free-space threshold")
                required_gib = float(free_gib)
                if not math.isfinite(required_gib) or required_gib < 0:
                    raise ValueError("invalid free-space threshold")
                available, holders = self._space_snapshot(force=force_space)
                actual_gib = available / GIB
                if actual_gib < required_gib:
                    reason = f"free space after reservations {actual_gib:.3f} GiB"
                    missing.append(f"{reason} < required {required_gib:.3f} GiB")
                    missing.extend(holders)
            except (OSError, TypeError, ValueError, RuntimeError, OverflowError) as exc:
                missing.append(f"free-space condition could not be verified: {type(exc).__name__}")

        if self.conditions.get("main_current") is True:
            reason = self._check_main_current()
            if reason is not None:
                missing.append(reason)

        job_success = self.conditions.get("job_success")
        if job_success is not None:
            reason = self._check_job_success(job_success)
            if reason is not None:
                missing.append(reason)

        job_finished = self.conditions.get("job_finished")
        if job_finished is not None:
            reason, is_impossible = self._check_job_finished(job_finished)
            impossible = impossible or is_impossible
            if reason is not None:
                missing.append(reason)

        files = self.conditions.get("files", [])
        if isinstance(files, list):
            for raw_path in cast(list[object], files):
                if not isinstance(raw_path, str):
                    missing.append("required file condition is malformed")
                    continue
                path = Path(raw_path)
                if not path.is_file():
                    missing.append(f"file does not exist: {path}")
        else:
            missing.append("required file conditions are malformed")

        checks = self.conditions.get("checks", [])
        if isinstance(checks, list):
            for command in cast(list[object], checks):
                reason, is_impossible = self._check_custom(command)
                impossible = impossible or is_impossible
                if reason is not None:
                    missing.append(reason)
        else:
            missing.append("custom checks are malformed")

        return ConditionResult(not missing, tuple(missing), impossible)


def load_job_checker(directory: Path, *, environment: Mapping[str, str]) -> ConditionChecker:
    """Build the waiter-side checker from a submitted job record."""
    record: object = json.loads((directory / "job.json").read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("condition job record is not an object")
    loaded = cast(dict[str, Any], record)
    conditions = loaded.get("conditions")
    if not isinstance(conditions, dict):
        raise ValueError("condition job record has no condition object")
    job_directory = directory.resolve()
    return ConditionChecker(
        cast(dict[str, object], conditions),
        project_root=ROOT,
        jobs_root=job_directory.parents[1],
        cwd=Path(str(loaded.get("cwd", ROOT))),
        environment=environment,
        task_id=str(loaded.get("task_id", "")),
    )


def space_lease_from_record(record: Mapping[str, object]) -> SpaceLeaseSpec | None:
    """Parse an optional start-time space lease declaration from a job record."""
    raw = record.get("space_lease")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("job space_lease record is not an object")
    data = cast(dict[str, object], raw)
    code = data.get("code")
    need_gib = data.get("need_gib")
    paths_value = data.get("paths", [])
    root_value = data.get("root")
    if (
        not isinstance(code, str)
        or not code
        or not isinstance(need_gib, (int, float))
        or isinstance(need_gib, bool)
        or not math.isfinite(float(need_gib))
        or float(need_gib) <= 0
        or not isinstance(paths_value, list)
    ):
        raise ValueError("job space_lease record is invalid")
    paths: list[str] = []
    for item in cast(list[object], paths_value):
        if not isinstance(item, str) or not item:
            raise ValueError("job space_lease path is invalid")
        paths.append(item)
    if root_value is not None and not isinstance(root_value, str):
        raise ValueError("job space_lease root is invalid")
    return SpaceLeaseSpec(
        code=code,
        need_gib=float(need_gib),
        paths=tuple(paths),
        root=Path(root_value) if isinstance(root_value, str) and root_value else None,
    )


def load_job_space_lease(directory: Path) -> SpaceLeaseSpec | None:
    """Load the start-time space lease declaration from a job directory."""
    record: object = json.loads((directory / "job.json").read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("space lease job record is not an object")
    return space_lease_from_record(cast(dict[str, object], record))


def write_result(path: Path, result: ConditionResult) -> None:
    """Atomically publish the latest condition blockers outside the slot lock."""
    payload: dict[str, object] = {
        "satisfied": result.satisfied,
        "missing": list(result.missing),
        "impossible": result.impossible,
        "checked_at": time.time(),
    }
    payload = cast(dict[str, object], json.loads(json.dumps(payload)))
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)
