#!/usr/bin/env python3
"""Coordinate expensive local commands with crash-safe POSIX file locks."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

# Import this checkout's modules, not those of the checkout the venv was installed from.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lottolab.interfaces.cli.memory_status import (
    DiskSwapStatus,
    MemoryStatus,
    ProgramMemory,
    read_disk_swap_status,
    read_memory_status,
    read_top_programs,
)
from lottolab.interfaces.cli.power_status import (
    PowerStatus,
    read_power_status,
    wait_until_power_available,
)
from tools import msa_space_lease
from tools.msa_heavy_conditions import (
    ConditionChecker,
    ConditionResult,
    SpaceLeaseSpec,
    load_job_checker,
    load_job_space_lease,
    project_main_root,
    write_result,
)

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_CAPACITY = 3
DEFAULT_WAIT_SECONDS = 30 * 60
DEFAULT_REPORT_SECONDS = 30
DEFAULT_POLL_SECONDS = 0.25
DEFAULT_MEMORY_POLL_SECONDS = 5
DEFAULT_MEMORY_REPORT_SECONDS = 5 * 60
DEFAULT_MEMORY_LIMIT_SECONDS = 2 * 60 * 60
# Candidate profiles replayed against the synthetic 12/28-12/29 incident:
# (effective-free floor GiB, swap growth GiB / 5 minutes). The selected profile
# catches the observed 3.9 GiB free point while avoiding a gate at 8.4 GiB.
DISK_PRESSURE_CANDIDATE_GIB = (2.0, 3.0, 4.0)
SWAP_GROWTH_CANDIDATE_GIB = (0.25, 0.5, 1.0)
DISK_PRESSURE_ENTER_GIB = 4.0
DISK_PRESSURE_EXIT_GIB = 5.0
SWAP_GROWTH_WINDOW_SECONDS = 300.0
SWAP_GROWTH_ENTER_GIB = 0.5
SWAP_GROWTH_EXIT_GIB = 0.25
_RESERVATION_CACHE: dict[tuple[str, str | None, int, int], int] = {}
SHORT_CAPACITY = 1
MEMORY_EVENTS_NAME = "memory-events.jsonl"
MEMORY_EVENTS_MAX_BYTES = 1024 * 1024
DEFAULT_LOCK_DIRECTORY = Path("/tmp/msa-heavy-slots-v1")
HELD_ENVIRONMENT_VARIABLE = "MSA_HEAVY_SLOT_HELD"
ATTEMPTED_ENVIRONMENT_VARIABLE = "MSA_HEAVY_SLOT_ATTEMPTED"


class MemoryWaitExceeded(Exception):
    """Low memory held a waiter past its limit; the command must not run."""


class DiskPressureWaitExceeded(Exception):
    """Disk pressure held a waiter past its limit; the command must not run."""


class ConditionWaitExpired(Exception):
    """Declared preconditions stayed false for the configured total time."""

    def __init__(self, missing: tuple[str, ...]) -> None:
        super().__init__("; ".join(missing) or "condition check did not pass")
        self.missing = missing


class ConditionImpossible(Exception):
    """A declared precondition can no longer become true."""

    def __init__(self, missing: tuple[str, ...]) -> None:
        super().__init__("; ".join(missing) or "condition is impossible")
        self.missing = missing


@dataclass
class SlotLease:
    """An acquired slot; closing its descriptor releases the OS lock.

    The record lock follows the foreground command through ``exec``. POSIX
    record locks do not pass to forked children, so a detached child may keep
    running after its foreground owner is killed while the slot is released.
    """

    descriptor: int
    slot_number: int
    lane: str = "general"

    def close(self) -> None:
        os.close(self.descriptor)


def _lock_directory() -> Path:
    override = os.environ.get("MSA_HEAVY_SLOT_DIR")
    return Path(override) if override else DEFAULT_LOCK_DIRECTORY


def _capacity() -> int:
    if "MSA_HEAVY_SLOT_DIR" not in os.environ:
        return DEFAULT_CAPACITY
    value = os.environ.get("MSA_HEAVY_SLOT_COUNT")
    if value is None:
        return DEFAULT_CAPACITY
    try:
        capacity = int(value)
    except ValueError:
        return DEFAULT_CAPACITY
    return capacity if capacity > 0 else DEFAULT_CAPACITY


def _poll_interval() -> float:
    value = os.environ.get("MSA_HEAVY_SLOT_POLL_SECONDS")
    if value is None:
        return DEFAULT_POLL_SECONDS
    try:
        seconds = float(value)
    except ValueError:
        return DEFAULT_POLL_SECONDS
    return seconds if seconds > 0 else DEFAULT_POLL_SECONDS


def _report_interval() -> float:
    value = os.environ.get("MSA_HEAVY_SLOT_REPORT_SECONDS")
    if value is None:
        return DEFAULT_REPORT_SECONDS
    try:
        seconds = float(value)
    except ValueError:
        return DEFAULT_REPORT_SECONDS
    return seconds if seconds > 0 else DEFAULT_REPORT_SECONDS


def _wait_timeout() -> float | None:
    value = os.environ.get("MSA_HEAVY_SLOT_WAIT_SECONDS")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds > 0 else None


def _prepare_directory(directory: Path) -> None:
    try:
        directory.mkdir(mode=0o1777, parents=True)
        os.chmod(directory, 0o1777)
    except FileExistsError:
        pass
    except OSError:
        raise
    if not directory.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, "lock path is not a directory", str(directory))


def _open_lock_file(path: Path) -> int:
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
        created = True
    except FileExistsError:
        descriptor = os.open(path, os.O_RDWR)
        created = False
    try:
        if created:
            os.fchmod(descriptor, 0o666)
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def _try_lock(descriptor: int) -> bool:
    try:
        fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise
    return True


def _write_json(descriptor: int, value: dict[str, Any]) -> None:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    os.ftruncate(descriptor, 0)
    os.lseek(descriptor, 0, os.SEEK_SET)
    os.write(descriptor, encoded)


def _read_json(descriptor: int) -> dict[str, Any] | None:
    try:
        os.lseek(descriptor, 0, os.SEEK_SET)
        data = os.read(descriptor, 64 * 1024)
        value = json.loads(data.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return cast(dict[str, Any], value) if isinstance(value, dict) else None


def _locked_descriptor(directory: Path, name: str) -> int:
    descriptor = _open_lock_file(directory / name)
    try:
        fcntl.lockf(descriptor, fcntl.LOCK_EX)
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def _allocate_ticket(directory: Path, label: str, *, short: bool) -> tuple[int, int, Path]:
    guard = _locked_descriptor(directory, "queue.guard")
    waiter_descriptor = -1
    waiter_path: Path | None = None
    try:
        counter_path = directory / "queue.counter"
        counter_descriptor = _open_lock_file(counter_path)
        try:
            os.lseek(counter_descriptor, 0, os.SEEK_SET)
            raw_counter = os.read(counter_descriptor, 128).decode("ascii", errors="ignore")
            match = re.match(r"\s*(\d+)", raw_counter)
            ticket = (int(match.group(1)) if match else 0) + 1
            os.ftruncate(counter_descriptor, 0)
            os.lseek(counter_descriptor, 0, os.SEEK_SET)
            os.write(counter_descriptor, str(ticket).encode("ascii"))
        finally:
            os.close(counter_descriptor)

        lane = "short" if short else "general"
        if short:
            # Keep the HSP2 prefix format for short waiters. A pre-lane worker
            # cannot use short slots, so these must sort after numeric general
            # waiters and stay out of their way when general capacity is free.
            waiter_path = (
                directory / f"wait-short-{ticket:020d}-{os.getpid()}-{uuid.uuid4().hex}.lock"
            )
        else:
            # Pre-lane workers sort all waiters by filename. Numeric general
            # names preserve general FIFO when those workers share the queue.
            waiter_path = directory / f"wait-{ticket:020d}-{os.getpid()}-{uuid.uuid4().hex}.lock"
        waiter_descriptor = _open_lock_file(waiter_path)
        fcntl.lockf(waiter_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _write_json(
            waiter_descriptor,
            {"label": label, "pid": os.getpid(), "ticket": ticket, "lane": lane},
        )
        return ticket, waiter_descriptor, waiter_path
    except OSError:
        if waiter_descriptor >= 0:
            os.close(waiter_descriptor)
        if waiter_path is not None:
            with suppress(OSError):
                waiter_path.unlink()
        raise
    finally:
        os.close(guard)


def _active_waiters(
    directory: Path,
    own_path: Path,
    *,
    own_lane: str | None = None,
    own_value: dict[str, Any] | None = None,
) -> list[tuple[Path, dict[str, Any]]]:
    active: list[tuple[Path, dict[str, Any]]] = []
    legacy_name = re.compile(r"wait-(\d{20})-(\d+)-([a-f0-9]+)\.lock")
    current_name = re.compile(r"wait-(short|general)-(\d{20})-(\d+)-([a-f0-9]+)\.lock")
    for path in directory.glob("wait-*.lock"):
        legacy_match = legacy_name.fullmatch(path.name)
        current_match = current_name.fullmatch(path.name)
        if path == own_path:
            ticket = (
                int(current_match.group(2))
                if current_match is not None
                else int(legacy_match.group(1))
                if legacy_match is not None
                else 0
            )
            lane = (
                current_match.group(1)
                if current_match is not None
                else own_lane or "unknown"
            )
            active.append((path, {**(own_value or {}), "ticket": ticket, "lane": lane}))
            continue

        try:
            descriptor = os.open(path, os.O_RDWR)
        except FileNotFoundError:
            # Another poller can reap this stale waiter after our directory scan.
            continue
        try:
            if _try_lock(descriptor):
                # Dead waiters leave an unlocked record. Reap it when its owner permits.
                try:
                    if path.stat().st_uid == os.geteuid():
                        path.unlink()
                except OSError:
                    pass
                continue
            value = _read_json(descriptor) or {}
            lane = value.get("lane")
            if lane not in {"short", "general"}:
                lane = "general" if lane is None and legacy_match is not None else None
            if lane is not None:
                ticket = (
                    int(current_match.group(2))
                    if current_match is not None
                    else int(legacy_match.group(1))
                    if legacy_match is not None
                    else value.get("ticket", 0)
                )
                active.append((path, {**value, "ticket": ticket, "lane": lane}))
        finally:
            os.close(descriptor)
    active.sort(key=lambda item: (int(item[1].get("ticket", 0)), item[0].name))
    return active


def _busy_slots(directory: Path, capacity: int, lane: str = "general") -> list[str]:
    busy: list[str] = []
    for slot_number in range(1, capacity + 1):
        path = directory / (
            f"short-slot-{slot_number}.lock" if lane == "short" else f"slot-{slot_number}.lock"
        )
        descriptor = _open_lock_file(path)
        try:
            if _try_lock(descriptor):
                continue
            value = _read_json(descriptor) or {}
            label = str(value.get("label", "starting"))
            pid = value.get("pid", "?")
            value = _read_json(descriptor) or {}
            busy.append(
                f"slot={slot_number} label={label} pid={pid} lane={lane} "
                f"state={value.get('process_state', '?')} "
                f"occupied_minutes={value.get('occupied_minutes', 0)} "
                f"paused_minutes={value.get('paused_minutes', 0)} "
                f"memory_mb={value.get('memory_mb', '?')}"
            )
        finally:
            os.close(descriptor)
    return busy


def _remove_waiter(directory: Path, path: Path, descriptor: int) -> None:
    guard = -1
    try:
        guard = _locked_descriptor(directory, "queue.guard")
        path.unlink(missing_ok=True)
    except OSError:
        pass
    finally:
        os.close(descriptor)
        if guard >= 0:
            os.close(guard)


def _memory_poll_seconds() -> float:
    if os.environ.get("MSA_HEAVY_SLOT_TESTING") == "1":
        value = os.environ.get("MSA_HEAVY_SLOT_TEST_MEMORY_POLL_SECONDS")
        if value is not None:
            return float(value)
    return DEFAULT_MEMORY_POLL_SECONDS


def _busy_labels(busy: Sequence[str]) -> list[str]:
    return [entry.split("label=", 1)[1].rsplit(" pid=", 1)[0] for entry in busy]


def _describe_programs(programs: Sequence[ProgramMemory]) -> str:
    return "; ".join(f"{item.name} {item.megabytes}MB" for item in programs) or "unavailable"


def disk_pressure_active(
    previous: bool, effective_free_bytes: int | None, swap_growth_bytes: int
) -> bool:
    """Apply entry and wider exit thresholds to one synthetic or live snapshot."""
    floor = DISK_PRESSURE_EXIT_GIB if previous else DISK_PRESSURE_ENTER_GIB
    growth = SWAP_GROWTH_EXIT_GIB if previous else SWAP_GROWTH_ENTER_GIB
    return (effective_free_bytes is not None and effective_free_bytes < floor * 1024**3) or (
        swap_growth_bytes >= growth * 1024**3
    )


def _active_import_unleased_bytes(queue_root: Path, reserved_codes: set[str]) -> int:
    """Include a live queue's current item estimate only when its lease is absent."""
    paths = [queue_root / "latest.json", *queue_root.glob("runs/*/state.json")]
    seen: set[str] = set()
    additional = 0
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            state_value: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(state_value, dict):
            continue
        state = cast(dict[str, Any], state_value)
        run_id = state.get("run_id")
        if isinstance(run_id, str) and run_id in seen:
            continue
        if isinstance(run_id, str):
            seen.add(run_id)
        pid, phase = state.get("pid"), state.get("observed_phase", state.get("phase"))
        if type(pid) is not int or pid <= 0 or phase not in {
            "PREFLIGHT", "WAITING_OWNER", "WAITING_SPACE", "RUNNING"
        }:
            continue
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError, OSError, OverflowError):
            continue
        expected_code = f"msa-import-queue-{pid}"
        if expected_code in reserved_codes:
            continue
        space_wait = state.get("space_wait")
        if isinstance(space_wait, dict):
            required = cast(dict[str, Any], space_wait).get("required_bytes")
            if type(required) is int and required > 0:
                additional += required
    return additional


def read_queue_disk_swap_status(*, own_reservation_code: str | None = None) -> DiskSwapStatus:
    """Read effective queue headroom and leases without spawning a process."""
    if own_reservation_code is None and (
        os.environ.get("MSA_HEAVY_SLOT_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    ):
        return DiskSwapStatus(10 * 1024**3, 0, 2 * 1024**3, 1024**3)
    reserved = 0
    try:
        lease_root = Path(os.environ.get("MSA_SPACE_LEASE_ROOT", str(msa_space_lease.DEFAULT_ROOT)))
        root_mtime = lease_root.stat().st_mtime_ns if lease_root.exists() else 0
        queue_state = lease_root.parent / "msa-import-queue" / "latest.json"
        try:
            queue_mtime = queue_state.stat().st_mtime_ns
        except OSError:
            queue_mtime = 0
        cache_key = (str(lease_root), own_reservation_code, root_mtime, queue_mtime)
        cached = _RESERVATION_CACHE.get(cache_key)
        if cached is None:
            leases = msa_space_lease._read_leases(lease_root)  # pyright: ignore[reportPrivateUsage]
            reserved_codes = {str(lease["code"]) for lease in leases}
            for lease in leases:
                if lease["code"] != own_reservation_code:
                    reserved += int(float(lease["need_gib"]) * 1024**3)
            reserved += _active_import_unleased_bytes(
                lease_root.parent / "msa-import-queue", reserved_codes
            )
            _RESERVATION_CACHE.clear()
            _RESERVATION_CACHE[cache_key] = reserved
        else:
            reserved = cached
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return DiskSwapStatus(reason=f"reservation reading unavailable: {type(exc).__name__}")
    return read_disk_swap_status(ROOT / "data", reserved_bytes=reserved)


def record_disk_swap_event(
    directory: Path,
    *,
    event: str,
    status: DiskSwapStatus,
    threshold_gib: float,
    elapsed_seconds: float,
    emit: Callable[[str], None],
) -> None:
    """Append disk pressure diagnostics to the established memory event stream."""
    record = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "event": f"disk_swap_{event}",
        "free_bytes": status.free_bytes,
        "reserved_bytes": status.reserved_bytes,
        "effective_free_bytes": status.effective_free_bytes,
        "swap_total_bytes": status.swap_total_bytes,
        "swap_used_bytes": status.swap_used_bytes,
        "threshold_gib": threshold_gib,
        "elapsed_seconds": round(elapsed_seconds, 1),
        "reason": status.reason,
    }
    try:
        descriptor = _open_lock_file(directory / MEMORY_EVENTS_NAME)
        try:
            fcntl.lockf(descriptor, fcntl.LOCK_EX)
            os.lseek(descriptor, 0, os.SEEK_END)
            os.write(descriptor, (json.dumps(record, ensure_ascii=False) + "\n").encode())
            size = os.fstat(descriptor).st_size
            if size > MEMORY_EVENTS_MAX_BYTES:
                os.lseek(descriptor, size // 2, os.SEEK_SET)
                tail = os.read(descriptor, size)
                tail = tail[tail.find(b"\n") + 1 :]
                os.ftruncate(descriptor, 0)
                os.lseek(descriptor, 0, os.SEEK_SET)
                os.write(descriptor, tail)
        finally:
            os.close(descriptor)
    except OSError as exc:
        emit(f"WARNING: could not record disk pressure event: {exc}")


def record_memory_event(
    directory: Path,
    *,
    event: str,
    percentage: int,
    active: Sequence[str],
    programs: Sequence[ProgramMemory],
    emit: Callable[[str], None],
) -> None:
    """Append one JSON line, keeping the newer half once the file passes 1 MiB."""

    record = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "event": event,
        "available_percent": percentage,
        "active": list(active),
        "programs": [{"name": item.name, "mb": item.megabytes} for item in programs[:10]],
    }
    line = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        descriptor = _open_lock_file(directory / MEMORY_EVENTS_NAME)
        try:
            fcntl.lockf(descriptor, fcntl.LOCK_EX)
            os.lseek(descriptor, 0, os.SEEK_END)
            os.write(descriptor, line)
            size = os.fstat(descriptor).st_size
            if size > MEMORY_EVENTS_MAX_BYTES:
                os.lseek(descriptor, size // 2, os.SEEK_SET)
                tail = os.read(descriptor, size)
                tail = tail[tail.find(b"\n") + 1 :]
                os.ftruncate(descriptor, 0)
                os.lseek(descriptor, 0, os.SEEK_SET)
                os.write(descriptor, tail)
        finally:
            os.close(descriptor)
    except OSError as exc:
        emit(f"WARNING: could not record memory event: {exc}")


def wait_for_slot(
    label: str,
    *,
    directory: Path | None = None,
    capacity: int = DEFAULT_CAPACITY,
    wait_seconds: float | None = DEFAULT_WAIT_SECONDS,
    report_seconds: float = DEFAULT_REPORT_SECONDS,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    respect_power: bool = False,
    power_reader: Callable[[], PowerStatus] = read_power_status,
    power_poll_seconds: float = 60,
    respect_memory: bool = False,
    memory_reader: Callable[[], MemoryStatus] = read_memory_status,
    disk_swap_reader: Callable[[], DiskSwapStatus] = read_queue_disk_swap_status,
    program_reader: Callable[[], list[ProgramMemory]] = read_top_programs,
    memory_poll_seconds: float = DEFAULT_MEMORY_POLL_SECONDS,
    memory_report_seconds: float = DEFAULT_MEMORY_REPORT_SECONDS,
    memory_limit_seconds: float | None = DEFAULT_MEMORY_LIMIT_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    emit: Callable[[str], None] = print,
    short: bool = False,
    condition_check: Callable[[bool], ConditionResult] | None = None,
    condition_timeout_seconds: float | None = None,
    condition_poll_seconds: float = 5,
    initial_condition_unmet_seconds: float = 0,
    condition_result_path: Path | None = None,
    space_lease_try_acquire: Callable[[], tuple[bool, str]] | None = None,
    space_lease_can_acquire: Callable[[], tuple[bool, str]] | None = None,
    space_lease_release: Callable[[], None] | None = None,
    space_poll_seconds: float = 5,
) -> SlotLease | None:
    """Wait FIFO for a slot, returning ``None`` after timeout or lock errors.

    With ``respect_memory``, below 20% available memory a slot is granted only
    when no other slot is busy, and below 10% none is granted. Low memory never
    leads to an unslotted run through ``wait_seconds``; time held by it does not
    count toward that timeout and is capped by ``memory_limit_seconds``.
    """

    selected_directory = directory or _lock_directory()
    if capacity < 1:
        raise ValueError("capacity must be positive")
    if condition_timeout_seconds is not None and condition_timeout_seconds < 0:
        raise ValueError("condition timeout must not be negative")
    if condition_poll_seconds <= 0 or initial_condition_unmet_seconds < 0:
        raise ValueError("condition polling must be positive and elapsed time non-negative")
    if space_poll_seconds <= 0:
        raise ValueError("space lease polling must be positive")
    _prepare_directory(selected_directory)
    started = clock()
    last_power_check = started
    if respect_power:
        wait_until_power_available(
            power_reader,
            sleeper=sleeper,
            clock=clock,
            emit=emit,
            poll_seconds=power_poll_seconds,
        )
        last_power_check = clock()
    try:
        ticket, waiter_descriptor, waiter_path = _allocate_ticket(
            selected_directory, label, short=short
        )
    except OSError as exc:
        emit(
            f"WARNING: heavy-slot lock unavailable at {selected_directory}: {exc}; "
            "running without a slot"
        )
        return None

    next_report = report_seconds
    waiter_lane = "short" if short else "general"
    waiter_value: dict[str, Any] = {
        "label": label,
        "pid": os.getpid(),
        "ticket": ticket,
        "lane": waiter_lane,
        "eligible": True,
    }
    condition_result: ConditionResult | None = None
    condition_waited = initial_condition_unmet_seconds
    last_condition_check = clock()
    next_condition_check = last_condition_check + condition_poll_seconds
    space_blocked = False
    space_block_reason = ""
    next_space_check = last_condition_check + space_poll_seconds

    def publish_eligibility() -> None:
        conditions_ok = condition_result is None or condition_result.satisfied
        waiter_value["eligible"] = conditions_ok and not space_blocked
        if condition_result is not None:
            waiter_value["condition_missing"] = list(condition_result.missing)
        if space_blocked:
            waiter_value["space_blocked"] = space_block_reason
        else:
            waiter_value.pop("space_blocked", None)
        _write_json(waiter_descriptor, waiter_value)

    def publish_condition(result: ConditionResult) -> None:
        publish_eligibility()
        if condition_result_path is not None:
            write_result(condition_result_path, result)

    def check_conditions(force_space: bool) -> ConditionResult:
        if condition_check is None:
            return ConditionResult(True)
        try:
            return condition_check(force_space)
        except Exception as exc:
            return ConditionResult(
                False,
                (f"condition check failed: {type(exc).__name__}",),
            )

    def condition_expired(result: ConditionResult) -> bool:
        return (
            not result.satisfied
            and condition_timeout_seconds is not None
            and condition_waited >= condition_timeout_seconds
        )

    def expire_conditions(result: ConditionResult) -> None:
        publish_condition(result)
        _remove_waiter(selected_directory, waiter_path, waiter_descriptor)
        reasons = "; ".join(result.missing) or "condition check did not pass"
        emit(
            f"CONDITION_TIMEOUT label={label} waited={condition_waited:.1f}s "
            f"last_missing={reasons}; command not run"
        )
        raise ConditionWaitExpired(result.missing)

    def reject_impossible_condition(result: ConditionResult) -> None:
        publish_condition(result)
        _remove_waiter(selected_directory, waiter_path, waiter_descriptor)
        reasons = "; ".join(result.missing) or "condition can never be met"
        emit(f"CONDITION_IMPOSSIBLE label={label} reason={reasons}; command not run")
        raise ConditionImpossible(result.missing)

    if condition_check is not None:
        check_started = clock()
        condition_result = check_conditions(False)
        check_finished = clock()
        if condition_result.satisfied:
            condition_waited = 0.0
        else:
            condition_waited += max(0.0, check_finished - check_started)
        last_condition_check = check_finished
        next_condition_check = check_finished + condition_poll_seconds
        publish_condition(condition_result)
        if condition_result.impossible:
            reject_impossible_condition(condition_result)
        if condition_expired(condition_result):
            expire_conditions(condition_result)

    memory = MemoryStatus()
    memory_read_at: float | None = None
    memory_note_printed = False
    disk_swap = DiskSwapStatus(reason="not sampled")
    disk_read_at: float | None = None
    disk_pressure = False
    swap_history: list[tuple[float, int]] = []
    swap_growth = 0
    disk_note_printed = False
    disk_wait_started: float | None = None
    next_disk_report = started
    previous_time = started
    memory_waited = 0.0
    next_memory_report: float | None = None

    def read_memory() -> None:
        nonlocal memory, memory_read_at, memory_note_printed
        memory = memory_reader()
        memory_read_at = clock()
        if memory.reason is not None and not memory_note_printed:
            emit(f"MEMORY_GATE unavailable: {memory.reason}; continuing without it")
            memory_note_printed = True

    def read_disk_swap() -> None:
        nonlocal disk_swap, disk_read_at, disk_pressure, swap_history, swap_growth
        nonlocal disk_note_printed
        now = clock()
        disk_swap = disk_swap_reader()
        disk_read_at = now
        if disk_swap.reason is not None:
            if not disk_note_printed:
                emit(f"DISK_SWAP_GATE unavailable: {disk_swap.reason}; continuing without it")
                disk_note_printed = True
            disk_pressure = False
            swap_history = []
            swap_growth = 0
            return
        used = disk_swap.swap_used_bytes
        if used is not None:
            swap_history.append((now, used))
            while len(swap_history) > 1 and now - swap_history[0][0] > SWAP_GROWTH_WINDOW_SECONDS:
                swap_history.pop(0)
            swap_growth = max(0, used - swap_history[0][1]) if len(swap_history) > 1 else 0
        effective = disk_swap.effective_free_bytes
        disk_pressure = disk_pressure_active(disk_pressure, effective, swap_growth)

    try:
        while True:
            if respect_power and clock() - last_power_check >= power_poll_seconds:
                wait_until_power_available(
                    power_reader,
                    sleeper=sleeper,
                    clock=clock,
                    emit=emit,
                    poll_seconds=power_poll_seconds,
                )
                last_power_check = clock()
            if respect_memory and (
                memory_read_at is None or clock() - memory_read_at >= memory_poll_seconds
            ):
                read_memory()
            if disk_read_at is None or clock() - disk_read_at >= memory_poll_seconds:
                read_disk_swap()
            condition_now = clock()
            condition_deadline_reached = (
                condition_result is not None
                and not condition_result.satisfied
                and condition_timeout_seconds is not None
                and condition_waited + max(0.0, condition_now - last_condition_check)
                >= condition_timeout_seconds
            )
            if condition_check is not None and (
                condition_result is None
                or condition_now >= next_condition_check
                or condition_deadline_reached
            ):
                now_for_condition = clock()
                if condition_result is not None and not condition_result.satisfied:
                    condition_waited += max(0.0, now_for_condition - last_condition_check)
                check_started = clock()
                previous_result = condition_result
                condition_result = check_conditions(False)
                check_finished = clock()
                if not condition_result.satisfied:
                    condition_waited += max(0.0, check_finished - check_started)
                last_condition_check = check_finished
                next_condition_check = check_finished + condition_poll_seconds
                publish_condition(condition_result)
                if condition_result.impossible:
                    reject_impossible_condition(condition_result)
                if condition_result != previous_result:
                    if condition_result.satisfied:
                        emit(f"CONDITIONS_MET label={label}; resuming original ticket")
                    else:
                        condition_reasons = "; ".join(condition_result.missing) or (
                            "condition check failed"
                        )
                        emit(f"CONDITION_BLOCKED label={label} missing={condition_reasons}")
                if condition_expired(condition_result):
                    expire_conditions(condition_result)
            if (
                space_blocked
                and space_lease_can_acquire is not None
                and clock() >= next_space_check
            ):
                try:
                    can_acquire, space_reason = space_lease_can_acquire()
                except Exception as exc:
                    can_acquire, space_reason = False, f"space check failed: {type(exc).__name__}"
                next_space_check = clock() + space_poll_seconds
                if can_acquire:
                    space_blocked = False
                    space_block_reason = ""
                    publish_eligibility()
                    emit(f"SPACE_LEASE_READY label={label}; resuming original ticket")
                elif space_reason != space_block_reason:
                    space_block_reason = space_reason
                    publish_eligibility()
            lease: SlotLease | None = None
            others: list[str] = []
            # Ticket creation and removal remain serialized. Polling only reads
            # waiter records and probes slot locks nonblocking, so a large queue
            # cannot hold queue.guard for an O(n) scan every poll.
            waiting = [
                (path, value)
                for path, value in _active_waiters(
                    selected_directory,
                    waiter_path,
                    own_lane=waiter_lane,
                    own_value=waiter_value,
                )
                if value.get("lane") == waiter_lane
            ]
            eligible_waiting = [
                (path, value) for path, value in waiting if value.get("eligible", True) is not False
            ]
            # Read busy slots before taking one: probing our own slot would unlock it.
            if memory.is_low or disk_pressure:
                others = _busy_slots(selected_directory, capacity) + _busy_slots(
                    selected_directory, SHORT_CAPACITY, "short"
                )
            memory_blocked = memory.is_critical or (memory.is_low and bool(others))
            disk_blocked = disk_pressure and bool(others)
            if disk_pressure and not others:
                # Preserve forward progress: pressure never blocks the first worker.
                disk_blocked = False
            if disk_blocked and disk_wait_started is None:
                disk_wait_started = clock()
            elif not disk_blocked:
                disk_wait_started = None
            conditions_ok = condition_result is None or condition_result.satisfied
            resource_state: dict[str, Any] = {
                "memory_blocked": bool(memory_blocked),
                "memory_percentage": memory.percentage,
                "disk_pressure_blocked": bool(disk_blocked),
                "slot_capacity_blocked": bool(
                    lease is None
                    and conditions_ok
                    and not space_blocked
                    and not memory_blocked
                    and not disk_blocked
                ),
            }
            if any(waiter_value.get(key) != value for key, value in resource_state.items()):
                waiter_value.update(resource_state)
                publish_eligibility()
            if (
                eligible_waiting
                and eligible_waiting[0][0] == waiter_path
                and not memory_blocked
                and not disk_blocked
            ):
                if condition_check is not None:
                    now_for_condition = clock()
                    if condition_result is not None and not condition_result.satisfied:
                        condition_waited += max(0.0, now_for_condition - last_condition_check)
                    check_started = clock()
                    previous_result = condition_result
                    condition_result = check_conditions(True)
                    check_finished = clock()
                    if not condition_result.satisfied:
                        condition_waited += max(0.0, check_finished - check_started)
                    last_condition_check = check_finished
                    next_condition_check = check_finished + condition_poll_seconds
                    publish_condition(condition_result)
                    if condition_result.impossible:
                        reject_impossible_condition(condition_result)
                    if condition_result != previous_result:
                        if condition_result.satisfied:
                            emit(f"CONDITIONS_MET label={label}; resuming original ticket")
                        else:
                            condition_reasons = "; ".join(condition_result.missing) or (
                                "condition check failed"
                            )
                            emit(f"CONDITION_BLOCKED label={label} missing={condition_reasons}")
                    if condition_expired(condition_result):
                        expire_conditions(condition_result)
                if condition_result is not None and not condition_result.satisfied:
                    lease = None
                else:
                    lanes = (
                        [("short", SHORT_CAPACITY), ("general", capacity)]
                        if short
                        else [("general", capacity)]
                    )
                    for candidate_lane, lane_capacity in lanes:
                        if candidate_lane == "general" and short:
                            general_waiters = [
                                (path, value)
                                for path, value in _active_waiters(
                                    selected_directory,
                                    waiter_path,
                                    own_lane="short",
                                    own_value=waiter_value,
                                )
                                if value.get("lane") == "general"
                                and value.get("eligible", True) is not False
                            ]
                            if general_waiters:
                                continue
                        for slot_number in range(1, lane_capacity + 1):
                            lock_path = (
                                selected_directory / f"slot-{slot_number}.lock"
                                if candidate_lane == "general"
                                else selected_directory / f"short-slot-{slot_number}.lock"
                            )
                            slot_descriptor = _open_lock_file(lock_path)
                            if not _try_lock(slot_descriptor):
                                os.close(slot_descriptor)
                                continue
                            space_acquired = False
                            if space_lease_try_acquire is not None:
                                try:
                                    acquired, space_reason = space_lease_try_acquire()
                                except Exception as exc:
                                    acquired = False
                                    if isinstance(exc, ValueError):
                                        space_reason = f"INVALID_PATH: {exc}"
                                    else:
                                        space_reason = f"space lease failed: {type(exc).__name__}"
                                if not acquired:
                                    os.close(slot_descriptor)
                                    permanent_space_error = space_reason in {
                                        "DUPLICATE",
                                        "APFS_CLONE_IN_PATH",
                                    } or space_reason.startswith("INVALID_PATH")
                                    if permanent_space_error:
                                        _remove_waiter(
                                            selected_directory, waiter_path, waiter_descriptor
                                        )
                                        emit(
                                            f"SPACE_LEASE_REJECTED {label} {space_reason}; "
                                            "remove duplicate, remove clone, or fix --path"
                                        )
                                        raise ConditionImpossible((space_reason,))
                                    space_blocked = True
                                    space_block_reason = space_reason
                                    next_space_check = clock() + space_poll_seconds
                                    publish_eligibility()
                                    emit(
                                        f"SPACE_LEASE_YIELD label={label} reason={space_reason}; "
                                        "keeping original ticket"
                                    )
                                    break
                                space_acquired = True
                            try:
                                _write_json(
                                    slot_descriptor,
                                    {
                                        "label": label,
                                        "pid": os.getpid(),
                                        "ticket": eligible_waiting[0][1].get("ticket"),
                                        "lane": candidate_lane,
                                    },
                                )
                            except OSError:
                                os.close(slot_descriptor)
                                if space_acquired and space_lease_release is not None:
                                    with suppress(Exception):
                                        space_lease_release()
                                raise
                            lease = SlotLease(slot_descriptor, slot_number, candidate_lane)
                            break
                        if lease is not None or space_blocked:
                            break
            active = [] if lease is not None else (
                _busy_slots(selected_directory, capacity)
                + _busy_slots(selected_directory, SHORT_CAPACITY, "short")
            )

            if lease is not None:
                _remove_waiter(selected_directory, waiter_path, waiter_descriptor)
                if memory.is_low and memory.percentage is not None:
                    record_memory_event(
                        selected_directory,
                        event="granted",
                        percentage=memory.percentage,
                        active=_busy_labels(others),
                        programs=program_reader(),
                        emit=emit,
                    )
                return lease

            now = clock()
            elapsed = max(0.0, now - started)
            if memory_blocked and memory.percentage is not None:
                memory_waited += max(0.0, now - previous_time)
                expired = (
                    memory_limit_seconds is not None and memory_waited >= memory_limit_seconds
                )
                due = next_memory_report is None or elapsed >= next_memory_report
                if expired or due:
                    programs = program_reader()
                    record_memory_event(
                        selected_directory,
                        event="gave_up" if expired else "waiting",
                        percentage=memory.percentage,
                        active=_busy_labels(others),
                        programs=programs,
                        emit=emit,
                    )
                    emit(
                        f"MEMORY_WAIT available={memory.percentage}% elapsed={elapsed:.0f}s; "
                        f"not starting new heavy work; top=[{_describe_programs(programs[:5])}]"
                    )
                    next_memory_report = elapsed + memory_report_seconds
                if expired:
                    _remove_waiter(selected_directory, waiter_path, waiter_descriptor)
                    emit(
                        f"MEMORY_WAIT_EXCEEDED label={label}: available memory stayed too low "
                        f"for {memory_waited:.0f}s; command not run"
                    )
                    raise MemoryWaitExceeded(label)
            else:
                next_memory_report = None
            if disk_blocked:
                effective = disk_swap.effective_free_bytes
                free_gib = "unknown" if effective is None else f"{effective / 1024**3:.2f}GiB"
                used_gib = (
                    "unknown"
                    if disk_swap.swap_used_bytes is None
                    else f"{disk_swap.swap_used_bytes / 1024**3:.2f}GiB"
                )
                wait_started = disk_wait_started if disk_wait_started is not None else now
                waited = max(0.0, now - wait_started)
                reason = (
                    f"free={free_gib} threshold<{DISK_PRESSURE_ENTER_GIB:.1f}GiB; "
                    f"swap_used={used_gib} "
                    f"growth_threshold={SWAP_GROWTH_ENTER_GIB:.2f}GiB/5m"
                )
                if now >= next_disk_report:
                    emit(
                        f"DISK_SWAP_WAIT label={label} waiting_for=pressure_to_clear "
                        f"{reason} elapsed={waited:.0f}s"
                    )
                    record_disk_swap_event(
                        selected_directory,
                        event="waiting",
                        status=disk_swap,
                        threshold_gib=DISK_PRESSURE_ENTER_GIB,
                        elapsed_seconds=waited,
                        emit=emit,
                    )
                    waiter_value["disk_swap_wait"] = {
                        "reason": reason,
                        "elapsed_seconds": round(waited, 1),
                        "effective_free_bytes": effective,
                        "reserved_bytes": disk_swap.reserved_bytes,
                        "swap_total_bytes": disk_swap.swap_total_bytes,
                        "swap_used_bytes": disk_swap.swap_used_bytes,
                        "threshold_bytes": int(DISK_PRESSURE_ENTER_GIB * 1024**3),
                    }
                    publish_eligibility()
                    next_disk_report = now + report_seconds
                if memory_limit_seconds is not None and waited >= memory_limit_seconds:
                    _remove_waiter(selected_directory, waiter_path, waiter_descriptor)
                    emit(
                        f"DISK_SWAP_WAIT_EXCEEDED label={label} waited={waited:.0f}s; "
                        "command not run"
                    )
                    raise DiskPressureWaitExceeded(label)
            else:
                waiter_value.pop("disk_swap_wait", None)
            previous_time = now
            timed_out = wait_seconds is not None and elapsed - memory_waited >= wait_seconds
            if timed_out and respect_memory and not memory.is_low:
                read_memory()  # confirm with a fresh value before running without a slot
            if wait_seconds is not None and timed_out and not memory.is_low and not disk_blocked:
                _remove_waiter(selected_directory, waiter_path, waiter_descriptor)
                emit(
                    f"WARNING: heavy-slot wait exceeded {wait_seconds:g}s; running without a slot"
                )
                return None
            if elapsed >= next_report:
                current = "; ".join(active) if active else "none"
                reasons: list[str] = []
                if condition_result is not None and not condition_result.satisfied:
                    reasons.append("conditions: " + "; ".join(condition_result.missing))
                if space_blocked:
                    reasons.append("space reservation: " + space_block_reason)
                if disk_blocked:
                    reasons.append("disk pressure")
                if memory_blocked:
                    reasons.append("low available memory")
                if not reasons and lease is None:
                    reasons.append("slot capacity")
                emit(
                    f"WAITING elapsed={elapsed:.0f}s reason={' | '.join(reasons)} "
                    f"active=[{current}]"
                )
                next_report += report_seconds
            sleep_for = poll_seconds
            if wait_seconds is not None and not memory.is_low:
                sleep_for = min(sleep_for, max(0.0, wait_seconds - (elapsed - memory_waited)))
            sleeper(sleep_for)
    except OSError as exc:
        _remove_waiter(selected_directory, waiter_path, waiter_descriptor)
        emit(
            f"WARNING: heavy-slot lock unavailable at {selected_directory}: {exc}; "
            "running without a slot"
        )
        return None


def status_lines(
    *,
    directory: Path | None = None,
    capacity: int = DEFAULT_CAPACITY,
    task_status: bool = False,
) -> list[str]:
    """Return a snapshot of locked slots and live FIFO waiters."""

    selected_directory = directory or _lock_directory()
    _prepare_directory(selected_directory)
    lines = [f"MSA_HEAVY_SLOT_GENERAL_CAPACITY={capacity}", "MSA_HEAVY_SLOT_SHORT_CAPACITY=1"]
    busy = _busy_slots(selected_directory, capacity)
    busy += _busy_slots(selected_directory, SHORT_CAPACITY, "short")
    lines.extend(f"ACTIVE {entry}" for entry in busy)
    waiters = _active_waiters(selected_directory, Path(""))
    for path, value in waiters:
        label = str(value.get("label", "unknown"))
        pid = value.get("pid", "?")
        ticket = value.get("ticket", path.name)
        lines.append(
            f"WAITING lane={value.get('lane', 'unknown')} ticket={ticket} "
            f"label={label} pid={pid}"
        )
        reasons: list[str] = []
        missing = value.get("condition_missing")
        if isinstance(missing, list) and missing:
            reasons.append(
                "conditions=" + "; ".join(str(item) for item in cast(list[Any], missing))
            )
        if value.get("space_blocked"):
            reasons.append("space=" + str(value["space_blocked"]))
        if value.get("memory_blocked"):
            reasons.append(f"memory={value.get('memory_percentage', 'low')}%")
        if value.get("disk_pressure_blocked"):
            reasons.append("disk pressure")
        if value.get("slot_capacity_blocked"):
            reasons.append("slot capacity")
        disk_state = value.get("disk_swap_wait")
        if isinstance(disk_state, dict):
            disk_value = cast(dict[str, Any], disk_state)
            reasons.append("disk=" + str(disk_value.get("reason", "pressure")))
        if not reasons:
            reasons.append("slot capacity")
        lines.append(f"WAITING_REASON label={label} reason={' | '.join(reasons)}")
        disk_wait = value.get("disk_swap_wait")
        if isinstance(disk_wait, dict):
            disk_wait_value = cast(dict[str, Any], disk_wait)
            lines.append(
                f"WAITING_RESOURCE label={label} reason={disk_wait_value.get('reason', 'unknown')} "
                f"elapsed={disk_wait_value.get('elapsed_seconds', 0)}s "
                f"effective_free_bytes={disk_wait_value.get('effective_free_bytes', 'unknown')} "
                f"reserved_bytes={disk_wait_value.get('reserved_bytes', 0)} "
                f"swap_used_bytes={disk_wait_value.get('swap_used_bytes', 'unknown')} "
                f"threshold_bytes={disk_wait_value.get('threshold_bytes', 'unknown')}"
            )
    lines.append(f"MSA_HEAVY_SLOT_ACTIVE={len(busy)}")
    lines.append(f"MSA_HEAVY_SLOT_GENERAL_ACTIVE={sum('lane=short' not in item for item in busy)}")
    lines.append(f"MSA_HEAVY_SLOT_SHORT_ACTIVE={sum('lane=short' in item for item in busy)}")
    disk = read_queue_disk_swap_status()
    effective = disk.effective_free_bytes
    swap_total_gib = (
        "unknown"
        if disk.swap_total_bytes is None
        else f"{disk.swap_total_bytes / 1024**3:.2f}"
    )
    swap_used_gib = (
        "unknown" if disk.swap_used_bytes is None else f"{disk.swap_used_bytes / 1024**3:.2f}"
    )
    lines.append(
        "DISK_SWAP_STATUS "
        f"effective_free_gib={'unknown' if effective is None else f'{effective / 1024**3:.2f}'} "
        f"reserved_gib={disk.reserved_bytes / 1024**3:.2f} "
        f"swap_total_gib={swap_total_gib} "
        f"swap_used_gib={swap_used_gib} "
        f"threshold_gib={DISK_PRESSURE_ENTER_GIB:.1f} reason={disk.reason or 'available'}"
    )
    if task_status:
        lines.extend(_task_status_lines(selected_directory, busy, waiters))
    return lines


def _task_status_lines(
    directory: Path,
    busy: Sequence[str],
    waiters: Sequence[tuple[Path, dict[str, Any]]],
) -> list[str]:
    """Enrich the lock snapshot after all slot locks have been released."""
    jobs_root = _guard_scratch_root() / "heavy-jobs"
    labels = [
        entry.split("label=", 1)[1].split(" ", 1)[0]
        for entry in busy
        if "label=" in entry
    ]
    labels.extend(str(value.get("label", "unknown")) for _, value in waiters)
    jobs = _jobs_by_label(jobs_root, labels)
    cache_path = directory / "task-status-cache.json"
    cache = _load_task_status_cache(cache_path)
    now = time.time()
    details: dict[str, tuple[str, str, str]] = {}
    for label in dict.fromkeys(labels):
        job = jobs.get(label)
        task_id = job.get("task_id") if job else label
        if not isinstance(task_id, str):
            details[label] = ("不明", "對話結束時間不明", "停止指令不提供 (job 紀錄缺失或損壞)")
            continue
        item = cache.get(task_id)
        if item is None or now - item[0] >= 300:
            item = _classify_task(task_id, now)
            cache[task_id] = item
        state, ended = item[1], item[2]
        details[label] = (
            state,
            f"對話結束 {ended} 分鐘前" if ended is not None else "對話結束時間不明",
            "",
        )
    _save_task_status_cache(cache_path, cache)
    output: list[str] = []
    stale_orphans: list[str] = []
    for entry in busy:
        match = re.search(r"label=(\S+) pid=(\d+)", entry)
        if match is None:
            continue
        label, pid_text = match.groups()
        state, ended, _ = details[label]
        job = jobs.get(label) or _job_for_process(jobs_root, label, int(pid_text))
        stop = _safe_stop_command(job, jobs_root) if job else None
        command = f"停止指令: {stop}" if stop else "停止指令不提供 (PID 身分未驗證)"
        output.append(f"TASK_STATUS label={label} pid={pid_text} 任務={state} {ended} {command}")
    for _, value in waiters:
        label = str(value.get("label", "unknown"))
        pid = value.get("pid")
        if not isinstance(pid, int):
            continue
        state, ended, _ = details[label]
        job = jobs.get(label) or _job_for_process(jobs_root, label, pid)
        stop = _safe_stop_command(job, jobs_root) if job else None
        command = f"停止指令: {stop}" if stop else "停止指令不提供 (PID 身分未驗證)"
        output.append(f"TASK_STATUS label={label} pid={pid} 任務={state} {ended} {command}")
    for entry in busy:
        match = re.search(
            r"label=(\S+) .*?occupied_minutes=([0-9.]+) paused_minutes=([0-9.]+)", entry
        )
        if match is None or float(match.group(2)) - float(match.group(3)) <= 60:
            continue
        label = match.group(1)
        if details.get(label, ("不明", "", ""))[0] in {"已合併", "沒有人在做"}:
            stale_orphans.append(label)
    if stale_orphans and waiters:
        for _, value in waiters:
            output.append(
                f"WAITING_ALERT label={value.get('label', 'unknown')} "
                f"長占用工作={','.join(stale_orphans)} (超過 60 分鐘且已合併或沒有人在做)"
            )
    return output


def _jobs_by_label(root: Path, labels: Sequence[str]) -> dict[str, dict[str, Any]]:
    wanted = set(labels)
    candidates: dict[str, list[dict[str, Any]]] = {}
    try:
        paths = root.glob("*/*/job.json")
        for path in paths:
            if not wanted:
                break
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(value, dict):
                continue
            record = cast(dict[str, Any], value)
            keys = (record.get("label"), record.get("task_id"))
            for key in keys:
                if isinstance(key, str) and key in wanted:
                    candidates.setdefault(key, []).append(record)
    except OSError:
        pass
    found: dict[str, dict[str, Any]] = {}
    for key, records in candidates.items():
        live = [
            record
            for record in records
            if record.get("state") in {"running", "waiting_resources", "queued"}
        ]
        # Never guess which of two jobs with the same task label should be stopped.
        if len(live) == 1:
            found[key] = live[0]
        elif not live and len(records) == 1:
            found[key] = records[0]
    return found


def _job_for_process(root: Path, label: str, pid: int) -> dict[str, Any] | None:
    """Disambiguate same-task jobs only when the lock holder descends from one job PID."""
    matches: list[dict[str, Any]] = []
    try:
        for path in root.glob("*/*/job.json"):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(value, dict):
                continue
            record = cast(dict[str, Any], value)
            if (
                record.get("task_id") == label
                and record.get("state") in {"running", "waiting_resources", "queued"}
                and isinstance(record.get("pid"), int)
            ):
                matches.append(record)
    except OSError:
        return None
    ancestors: set[int] = {pid}
    for _ in range(8):
        parent = _process_parent(pid)
        if parent is None or parent <= 1 or parent in ancestors:
            break
        ancestors.add(parent)
        pid = parent
    matching = [record for record in matches if record.get("pid") in ancestors]
    return matching[0] if len(matching) == 1 else None


def _load_task_status_cache(path: Path) -> dict[str, tuple[float, str, int | None]]:
    try:
        value: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(value, dict):
        return {}
    result: dict[str, tuple[float, str, int | None]] = {}
    raw_cache = cast(dict[str, object], value)
    for key, item in raw_cache.items():
        if not isinstance(item, list):
            continue
        raw_item = cast(list[object], item)
        if (
            len(raw_item) == 3
            and isinstance(raw_item[0], (int, float))
            and isinstance(raw_item[1], str)
            and (raw_item[2] is None or isinstance(raw_item[2], int))
        ):
            result[key] = (float(raw_item[0]), raw_item[1], raw_item[2])
    return result


def _save_task_status_cache(path: Path, cache: Mapping[str, tuple[float, str, int | None]]) -> None:
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(
            json.dumps({key: list(value) for key, value in cache.items()}), encoding="utf-8"
        )
        os.replace(temporary, path)
    except OSError:
        with suppress(OSError):
            temporary.unlink()


def _classify_task(task_id: str, now: float) -> tuple[float, str, int | None]:
    tool = Path(__file__).resolve().with_name("msa_duplicate_state.py")
    try:
        result = subprocess.run(
            [sys.executable, "-B", str(tool), task_id],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return (now, "不明", None)
    fields = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    state = fields.get("STATE")
    if result.returncode != 0 or state is None:
        rendered = "不明"
    elif state == "MERGED":
        rendered = "已合併"
    elif state in {"IN_PROGRESS", "OWN_TASK"}:
        rendered = "進行中"
    elif state in {"INTERRUPTED", "NEEDS_OWNER", "COMPLETED", "RELEASED"}:
        rendered = "沒有人在做"
    else:
        rendered = "不明"
    match = re.search(r"chat=ended chat_idle_minutes=(\d+)", fields.get("EVIDENCE", ""))
    ended = int(match.group(1)) if match else None
    # A continued chain is live only when its newest registration is live.
    if rendered == "進行中" and fields.get("CONTINUED"):
        rendered = "進行中 (已被接續)"
    return (now, rendered, ended)


def _safe_stop_command(job: Mapping[str, Any], jobs_root: Path) -> str | None:
    task_id, name = job.get("task_id"), job.get("name")
    pid, pid_start, label = job.get("pid"), job.get("pid_start"), job.get("label")
    if (
        not isinstance(task_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id)
        or not isinstance(name, str)
        or not re.fullmatch(r"[A-Za-z0-9._-]+", name)
        or not isinstance(pid, int)
        or not isinstance(pid_start, str)
        or job.get("state") not in {"running", "waiting_resources", "queued"}
        or label != f"com.msa.heavyjob.{task_id}.{name}"
        or _process_start(pid) != pid_start
    ):
        return None
    main_root = _guard_scratch_root().parents[1]
    script = main_root / "tools" / "msa_heavy_submit.py"
    command = [sys.executable, "-B", str(script), "stop", "--task-id", task_id, "--name", name]
    return shlex.join(command)


def _process_start(pid: int) -> str | None:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _process_parent(pid: int) -> int | None:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "ppid="],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    try:
        return int(result.stdout.strip()) if result.returncode == 0 else None
    except ValueError:
        return None


def _usage() -> str:
    return (
        "Usage: msa_heavy_slot.py run --label <name> [--wait-forever] "
        "[--max-minutes 1..5] [--resumable] [--min-free-gib N] "
        "[--min-free-memory-percent N] -- <command> [args...] | status [--task-status]"
    )


def _print_line(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _ci_enabled(environment: Mapping[str, str]) -> bool:
    return environment.get("CI", "").strip().casefold() not in ("", "0", "false", "no", "off")


def _guard_scratch_root() -> Path:
    override = os.environ.get("MSA_HEAVY_SLOT_GUARD_ROOT")
    if override:
        return Path(override)
    repository_root = Path(__file__).resolve().parents[1]
    git_marker = repository_root / ".git"
    if git_marker.is_file():
        try:
            marker = git_marker.read_text(encoding="utf-8").strip()
            if marker.startswith("gitdir:"):
                git_directory = Path(marker.partition(":")[2].strip()).resolve()
                repository_root = git_directory.parents[2]
        except (OSError, IndexError):
            pass
    return repository_root / ".task-data" / "_scratch"


def continued_by(
    label: str,
    *,
    scratch_root: Path | None = None,
    emit: Callable[[str], None] = _print_line,
) -> str | None:
    """Return the continuation code for a known label, or fail open with a warning."""

    normalized_label = label.casefold()
    if not re.fullmatch(r"[a-z0-9_.-]+", normalized_label):
        return None
    root = scratch_root or _guard_scratch_root()
    try:
        if not root.is_dir():
            emit(f"WARNING: task guard data unavailable at {root}; allowing label={label}")
            return None
        run_roots = sorted(root.glob("run-guard-*"), reverse=True)
        owners_for_label: list[Path] = []
        for run_root in run_roots:
            exact = run_root / normalized_label / "owner.json"
            if exact.is_file():
                owners_for_label.append(exact)
            else:
                owners_for_label.extend(run_root.glob(f"{normalized_label}-*/owner.json"))
    except OSError as exc:
        emit(f"WARNING: task guard data unavailable at {root}: {exc}; allowing label={label}")
        return None
    if not owners_for_label:
        return None
    try:
        source_codes: set[str] = set()
        for path in owners_for_label:
            owner_value: object = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(owner_value, dict):
                emit(f"WARNING: task guard data is invalid at {path}; allowing label={label}")
                return None
            owner = cast(dict[str, Any], owner_value)
            code = owner.get("code")
            if code is not None and not isinstance(code, str):
                emit(f"WARNING: task guard data is invalid at {path}; allowing label={label}")
                return None
            source_codes.add(
                code.casefold() if isinstance(code, str) else path.parent.name.casefold()
            )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        emit(f"WARNING: task guard data unreadable under {root}: {exc}; allowing label={label}")
        return None
    if len(source_codes) != 1:
        return None
    source_code = next(iter(source_codes))
    parent_date_keys = [
        _run_guard_date_key(path.parent.parent) for path in owners_for_label
    ]
    known_parent_date_keys = [key for key in parent_date_keys if key is not None]
    earliest_parent_date = min(known_parent_date_keys) if known_parent_date_keys else None
    relevant_roots: list[Path] = []
    for run_root in run_roots:
        date_key = _run_guard_date_key(run_root)
        if earliest_parent_date is None or date_key is None or date_key >= earliest_parent_date:
            relevant_roots.append(run_root)

    try:
        owner_paths = [
            path for run_root in relevant_roots for path in run_root.glob("*/owner.json")
        ]
        continuations: list[tuple[str, str]] = []
        for path in owner_paths:
            if path in owners_for_label:
                continue
            try:
                owner_value: object = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                emit(
                    f"WARNING: task guard data unreadable at {path}: {exc}; allowing label={label}"
                )
                return None
            if not isinstance(owner_value, dict):
                emit(f"WARNING: task guard data is invalid at {path}; allowing label={label}")
                return None
            owner = cast(dict[str, Any], owner_value)
            continued_from = owner.get("continued_from")
            code = owner.get("code")
            if isinstance(continued_from, str) and continued_from.casefold() == source_code:
                continuations.append(
                    (
                        str(owner.get("created_at", "")),
                        code if isinstance(code, str) else path.parent.name,
                    )
                )
    except OSError as exc:
        emit(f"WARNING: task guard data unavailable at {root}: {exc}; allowing label={label}")
        return None
    return max(continuations)[1] if continuations else None


def _run_guard_date_key(directory: Path) -> str | None:
    match = re.fullmatch(r"run-guard-(\d{4})-?(\d{2})-?(\d{2})", directory.name)
    return "".join(match.groups()) if match is not None else None


def _exec_command(command: Sequence[str], *, slot_held: bool) -> None:
    environment = os.environ.copy()
    environment[ATTEMPTED_ENVIRONMENT_VARIABLE] = "1"
    if slot_held:
        environment[HELD_ENVIRONMENT_VARIABLE] = "1"
    os.execvpe(command[0], list(command), environment)


def _signal_group(process: subprocess.Popen[bytes], signal_number: int) -> bool:
    """Signal only the process group created for our own child; False once it is empty."""
    try:
        os.killpg(process.pid, signal_number)
    except (ProcessLookupError, PermissionError):  # macOS: EPERM when only zombies are left
        return False
    return True


def _terminate_group(process: subprocess.Popen[bytes], grace: float = 1.0) -> None:
    """End our own child's whole process group, descendants included."""
    alive = _signal_group(process, signal.SIGTERM)
    deadline = time.monotonic() + grace
    # The direct child may exit first. Its descendants keep the same grace, because a
    # nested slot tool among them still has to end the command it supervises.
    while alive and time.monotonic() < deadline:
        time.sleep(0.02)
        process.poll()  # reap the direct child so that an empty group disappears
        alive = _signal_group(process, 0)
    if alive:
        _signal_group(process, signal.SIGKILL)
    if process.poll() is None:
        process.wait()


def _run_supervised(
    command: Sequence[str], lease: SlotLease | None, *, label: str, max_minutes: int | None,
    resumable: bool, min_free_gib: float | None, min_free_memory_percent: int | None,
    on_cleanup: Callable[[], None] | None = None,
) -> int:
    cleaned_up = False

    def run_cleanup() -> None:
        nonlocal cleaned_up
        if cleaned_up:
            return
        cleaned_up = True
        if on_cleanup is not None:
            with suppress(Exception):
                on_cleanup()

    environment = os.environ.copy()
    environment[ATTEMPTED_ENVIRONMENT_VARIABLE] = "1"
    if lease is not None:
        environment[HELD_ENVIRONMENT_VARIABLE] = "1"
    # The command gets its own session, so a stop sent to this tool never reaches it.
    # Catch the stop before the command starts and end the whole command group ourselves.
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    terminated_by_signal: list[int] = []

    def handle_sigterm(signum: int, _frame: object) -> None:
        terminated_by_signal.append(signum)

    signal.signal(signal.SIGTERM, handle_sigterm)
    try:
        process = subprocess.Popen(
            list(command), env=environment, start_new_session=True,
            stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
        )
    except OSError as exc:
        signal.signal(signal.SIGTERM, previous_sigterm)
        if lease is not None:
            lease.close()
        run_cleanup()
        print(f"msa_heavy_slot.py: cannot execute {command[0]}: {exc}", file=sys.stderr)
        return 127 if exc.errno == errno.ENOENT else 126
    # A slot holder waits longer than a nested tool, which has to finish its own stop first.
    stop_grace = 3.0 if lease is not None else 1.0
    started = time.monotonic()
    time_limit_seconds = max_minutes * 60 if max_minutes is not None else None
    test_limit = os.environ.get("MSA_HEAVY_SLOT_TEST_TIME_LIMIT_SECONDS")
    if os.environ.get("MSA_HEAVY_SLOT_TESTING") == "1" and test_limit is not None:
        time_limit_seconds = float(test_limit)

    def update_lease(process_state: str) -> None:
        if lease is None:
            return
        occupied = max(0.0, time.monotonic() - started)
        with suppress(OSError):
            _write_json(
                lease.descriptor,
                {
                    "label": label,
                    "pid": os.getpid(),
                    "command_pid": process.pid,
                    "ticket": None,
                    "lane": lease.lane,
                    "slot": lease.slot_number,
                    "process_state": process_state,
                    "occupied_minutes": round(occupied / 60, 2),
                    "paused_minutes": 0,
                },
            )

    try:
        update_lease("running")
        low_count = 0
        last_update = 0.0
        while process.poll() is None:
            if terminated_by_signal:
                _terminate_group(process, stop_grace)
                if lease is not None:
                    lease.close()
                run_cleanup()
                return 128 + signal.SIGTERM
            elapsed = max(0.0, time.monotonic() - started)
            if lease is not None and elapsed - last_update >= 1:
                update_lease("running")
                last_update = elapsed
            if time_limit_seconds is not None and elapsed > time_limit_seconds:
                update_lease("time_limit")
                _terminate_group(process)
                if lease is not None:
                    lease.close()
                run_cleanup()
                print(
                    "TIME_LIMIT: command exceeded its limit; resubmit through the general lane",
                    file=sys.stderr,
                )
                return 124
            if resumable and (min_free_gib is not None or min_free_memory_percent is not None):
                disk_low = memory_low = False
                readable = True
                if min_free_gib is not None:
                    try:
                        disk_low = shutil.disk_usage(os.getcwd()).free < min_free_gib * 1024**3
                    except OSError:
                        readable = False
                if min_free_memory_percent is not None:
                    current = read_memory_status()
                    if current.reason is not None or current.percentage is None:
                        readable = False
                    else:
                        memory_low = current.percentage < min_free_memory_percent
                if not readable:
                    low_count = 0
                elif disk_low or memory_low:
                    low_count += 1
                else:
                    low_count = 0
                if readable and low_count >= 3:
                    update_lease("paused_resources")
                    _terminate_group(process)
                    if lease is not None:
                        lease.close()
                    run_cleanup()
                    print(
                        "WAITING_RESOURCES: thresholds stayed low for 3 readings",
                        file=sys.stderr,
                    )
                    return 75
            time.sleep(0.25)
        code = process.wait()
        if terminated_by_signal:  # stopped just as the command ended: end what it left behind
            _terminate_group(process, stop_grace)
        if lease is not None:
            lease.close()
        run_cleanup()
        if code < 0:
            signal.signal(signal.SIGTERM, previous_sigterm)
            os.kill(os.getpid(), -code)
            time.sleep(0.1)
        return code
    finally:
        if process.poll() is None:  # Ctrl-C or an error: never leave the command running
            _terminate_group(process, stop_grace)
        signal.signal(signal.SIGTERM, previous_sigterm)
        run_cleanup()


def _option_value(options: Sequence[str], name: str) -> str | None:
    if name not in options:
        return None
    index = options.index(name)
    if index + 1 >= len(options) or options[index + 1].startswith("--"):
        raise ValueError(f"{name} requires a value")
    return options[index + 1]


def _space_precheck(label: str, minimum_gib: float) -> int:
    """Check declared free space once, before the command joins the queue."""
    checker = ConditionChecker(
        {"free_gib": minimum_gib},
        project_root=ROOT,
        jobs_root=project_main_root(ROOT) / ".task-data" / "_scratch" / "heavy-jobs",
        cwd=Path.cwd(),
        environment=os.environ,
        task_id=label,
    )
    result = checker.check(force_space=True)
    if result.satisfied:
        return 0
    print(
        f"SPACE_PRECHECK_FAILED label={label}: " + "; ".join(result.missing),
        file=sys.stderr,
        flush=True,
    )
    return 75


def main(arguments: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if arguments is None else arguments)
    if len(args) == 5 and args[:2] == ["precheck", "--label"] and args[3] == "--require-free-gib":
        return _space_precheck(args[2], float(args[4]))
    if args in (["status"], ["status", "--task-status"]):
        try:
            for line in status_lines(
                directory=_lock_directory(),
                capacity=_capacity(),
                task_status="--task-status" in args,
            ):
                print(line)
        except OSError as exc:
            print(f"MSA_HEAVY_SLOT_STATUS=unavailable reason={exc}")
            return 1
        return 0

    if len(args) < 5 or args[0] != "run" or "--" not in args:
        print(_usage(), file=sys.stderr)
        return 64
    separator = args.index("--")
    options = args[1:separator]
    command = args[separator + 1 :]
    if (
        len(options) < 2
        or options[0] != "--label"
        or not options[1]
        or not command
    ):
        print(_usage(), file=sys.stderr)
        return 64

    label = options[1]
    wait_forever = "--wait-forever" in options[2:]
    max_minutes: int | None = None
    try:
        if "--max-minutes" in options:
            max_minutes = int(options[options.index("--max-minutes") + 1])
            if not 1 <= max_minutes <= 5:
                raise ValueError
    except (ValueError, IndexError):
        print("--max-minutes must be from 1 to 5", file=sys.stderr)
        return 64
    resumable = "--resumable" in options
    min_free_gib = None
    min_free_memory_percent = None
    try:
        if "--min-free-gib" in options:
            min_free_gib = float(options[options.index("--min-free-gib") + 1])
        if "--min-free-memory-percent" in options:
            min_free_memory_percent = int(options[options.index("--min-free-memory-percent") + 1])
    except (ValueError, IndexError):
        print("invalid resource threshold", file=sys.stderr)
        return 64
    condition_checker: ConditionChecker | None = None
    condition_directory_text: str | None = None
    condition_result_path: Path | None = None
    condition_timeout_seconds: float | None = None
    condition_poll_seconds = 5.0
    initial_condition_unmet_seconds = 0.0
    space_lease_spec: SpaceLeaseSpec | None = None
    space_poll_seconds = 5.0
    try:
        condition_directory_text = _option_value(options, "--condition-directory")
        if condition_directory_text is not None:
            condition_directory = Path(condition_directory_text)
            condition_checker = load_job_checker(
                condition_directory,
                environment=os.environ,
            )
            condition_result_path = condition_directory / "condition-state.json"
        space_lease_directory_text = _option_value(options, "--space-lease-directory")
        if space_lease_directory_text is not None:
            space_lease_spec = load_job_space_lease(Path(space_lease_directory_text))
        space_poll_text = _option_value(options, "--space-lease-poll-seconds")
        if space_poll_text is not None:
            space_poll_seconds = float(space_poll_text)
        elif os.environ.get("MSA_HEAVY_SPACE_POLL_SECONDS"):
            space_poll_seconds = float(os.environ["MSA_HEAVY_SPACE_POLL_SECONDS"])
        require_free_text = _option_value(options, "--require-free-gib")
        if require_free_text is not None:
            require_free_gib = float(require_free_text)
            if require_free_gib < 0:
                raise ValueError("--require-free-gib must be non-negative")
            if condition_checker is None:
                condition_checker = ConditionChecker(
                    {"free_gib": require_free_gib},
                    project_root=ROOT,
                    jobs_root=(
                        project_main_root(ROOT)
                        / ".task-data"
                        / "_scratch"
                        / "heavy-jobs"
                    ),
                    cwd=Path.cwd(),
                    environment=os.environ,
                    task_id=label,
                )
            else:
                merged_conditions = dict(condition_checker.conditions)
                existing_free = merged_conditions.get("free_gib")
                merged_conditions["free_gib"] = max(
                    require_free_gib,
                    float(existing_free) if isinstance(existing_free, (int, float)) else 0.0,
                )
                condition_checker.conditions = merged_conditions
        timeout_text = _option_value(options, "--condition-timeout-seconds")
        if timeout_text is not None:
            condition_timeout_seconds = float(timeout_text)
        poll_text = _option_value(options, "--condition-poll-seconds")
        if poll_text is not None:
            condition_poll_seconds = float(poll_text)
        initial_text = _option_value(options, "--initial-condition-unmet-seconds")
        if initial_text is not None:
            initial_condition_unmet_seconds = float(initial_text)
        if (
            condition_timeout_seconds is not None and condition_timeout_seconds < 0
        ) or condition_poll_seconds <= 0 or initial_condition_unmet_seconds < 0 or (
            space_poll_seconds <= 0
        ):
            raise ValueError("condition timeout/poll values are invalid")
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(f"invalid condition options: {exc}", file=sys.stderr)
        return 64

    condition_check: Callable[[bool], ConditionResult] | None = (
        (
            lambda force_space: condition_checker.check(force_space=force_space)
        )
        if condition_checker is not None
        else None
    )
    space_lease_held = False

    def try_acquire_space() -> tuple[bool, str]:
        nonlocal space_lease_held
        if space_lease_spec is None:
            return True, "NOT_REQUIRED"
        if space_lease_held:
            return True, "ACQUIRED"
        acquired, reason = space_lease_spec.acquire(pid=os.getpid(), project_root=ROOT)
        if acquired:
            space_lease_held = True
        return acquired, reason

    def can_acquire_space() -> tuple[bool, str]:
        if space_lease_spec is None:
            return True, "NOT_REQUIRED"
        return space_lease_spec.can_acquire(project_root=ROOT)

    def release_space() -> None:
        nonlocal space_lease_held
        if space_lease_spec is None or not space_lease_held:
            return
        space_lease_held = False
        space_lease_spec.release(project_root=ROOT)

    inherited_slot = os.environ.get(HELD_ENVIRONMENT_VARIABLE) == "1"
    if inherited_slot or os.environ.get(ATTEMPTED_ENVIRONMENT_VARIABLE) == "1":
        if condition_check is not None:
            result = condition_check(True)
            if not result.satisfied:
                print(
                    "CONDITIONS_NOT_MET before nested command: "
                    + "; ".join(result.missing)
                    + "; command not run",
                    file=sys.stderr,
                )
                return 75
        if space_lease_spec is not None:
            acquired, reason = try_acquire_space()
            if not acquired:
                print(
                    f"SPACE_LEASE_BLOCKED before nested command: {reason}; command not run",
                    file=sys.stderr,
                )
                return 75
            return _run_supervised(
                command, None, label=label, max_minutes=max_minutes, resumable=resumable,
                min_free_gib=min_free_gib, min_free_memory_percent=min_free_memory_percent,
                on_cleanup=release_space,
            )
        try:
            _exec_command(command, slot_held=inherited_slot)
        except OSError as exc:
            print(f"msa_heavy_slot.py: cannot execute {command[0]}: {exc}", file=sys.stderr)
            return 127 if exc.errno == errno.ENOENT else 126

    if _ci_enabled(os.environ):
        if condition_check is not None:
            result = condition_check(True)
            if not result.satisfied:
                print(
                    "CONDITIONS_NOT_MET before command: "
                    + "; ".join(result.missing)
                    + "; command not run",
                    file=sys.stderr,
                )
                return 75
        print("MEMORY_GATE unavailable: running in CI; continuing without it", file=sys.stderr)
        sys.stderr.flush()
        if space_lease_spec is not None:
            acquired, reason = try_acquire_space()
            if not acquired:
                print(
                    f"SPACE_LEASE_BLOCKED before command: {reason}; command not run",
                    file=sys.stderr,
                )
                return 75
            return _run_supervised(
                command, None, label=label, max_minutes=max_minutes, resumable=resumable,
                min_free_gib=min_free_gib, min_free_memory_percent=min_free_memory_percent,
                on_cleanup=release_space,
            )
        try:
            _exec_command(command, slot_held=False)
        except OSError as exc:
            print(f"msa_heavy_slot.py: cannot execute {command[0]}: {exc}", file=sys.stderr)
            return 127 if exc.errno == errno.ENOENT else 126

    continuation = continued_by(label)
    if continuation is not None:
        print(
            f"REJECTED label={label} continued_by={continuation}; old task cannot start heavy work",
            file=sys.stderr,
            flush=True,
        )
        return 75

    lease: SlotLease | None
    wait_seconds = None if wait_forever else _wait_timeout()
    try:
        lease = wait_for_slot(
            label,
            directory=_lock_directory(),
            capacity=_capacity(),
            wait_seconds=wait_seconds,
            report_seconds=_report_interval(),
            poll_seconds=_poll_interval(),
            respect_power=True,
            respect_memory=True,
            memory_reader=read_memory_status,
            memory_poll_seconds=_memory_poll_seconds(),
            memory_limit_seconds=None if wait_forever else DEFAULT_MEMORY_LIMIT_SECONDS,
            emit=_print_line,
            short=max_minutes is not None,
            condition_check=condition_check,
            condition_timeout_seconds=condition_timeout_seconds,
            condition_poll_seconds=condition_poll_seconds,
            initial_condition_unmet_seconds=initial_condition_unmet_seconds,
            condition_result_path=condition_result_path,
            space_lease_try_acquire=try_acquire_space if space_lease_spec is not None else None,
            space_lease_can_acquire=can_acquire_space if space_lease_spec is not None else None,
            space_lease_release=release_space if space_lease_spec is not None else None,
            space_poll_seconds=space_poll_seconds,
        )
    except ConditionImpossible:
        release_space()
        return 77
    except ConditionWaitExpired:
        release_space()
        return 76
    except MemoryWaitExceeded:
        release_space()
        return 75
    except OSError as exc:
        print(
            f"WARNING: heavy-slot lock unavailable at {_lock_directory()}: {exc}; "
            "running without a slot",
            file=sys.stderr,
            flush=True,
        )
        lease = None

    if lease is None and wait_seconds is None:
        release_space()
        return 75
    if space_lease_spec is not None and not space_lease_held:
        acquired, reason = try_acquire_space()
        if not acquired:
            if lease is not None:
                lease.close()
            print(
                f"SPACE_LEASE_BLOCKED before command: {reason}; command not run",
                file=sys.stderr,
            )
            return 75
    supervised_command = command
    if (
        os.environ.get("MSA_HEAVY_SLOT_TESTING") == "1"
        and max_minutes is None
        and not resumable
        and space_lease_spec is None
    ):
        # Preserve unit-test interception seam; production always supervises.
        try:
            if lease is not None:
                os.set_inheritable(lease.descriptor, True)
            _exec_command(command, slot_held=lease is not None)
            return 0
        except OSError as exc:
            if lease is not None:
                lease.close()
            print(f"msa_heavy_slot.py: cannot execute {command[0]}: {exc}", file=sys.stderr)
            return 127 if exc.errno == errno.ENOENT else 126
    return _run_supervised(
        supervised_command, lease, label=label, max_minutes=max_minutes, resumable=resumable,
        min_free_gib=min_free_gib, min_free_memory_percent=min_free_memory_percent,
        on_cleanup=release_space if space_lease_spec is not None else None,
    )


if __name__ == "__main__":
    raise SystemExit(main())
