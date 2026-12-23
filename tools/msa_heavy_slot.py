#!/usr/bin/env python3
"""Coordinate expensive local commands with crash-safe POSIX file locks."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

DEFAULT_CAPACITY = 3
DEFAULT_WAIT_SECONDS = 30 * 60
DEFAULT_REPORT_SECONDS = 30
DEFAULT_POLL_SECONDS = 0.25
DEFAULT_LOCK_DIRECTORY = Path("/tmp/msa-heavy-slots-v1")
HELD_ENVIRONMENT_VARIABLE = "MSA_HEAVY_SLOT_HELD"
ATTEMPTED_ENVIRONMENT_VARIABLE = "MSA_HEAVY_SLOT_ATTEMPTED"


@dataclass
class SlotLease:
    """An acquired slot; closing its descriptor releases the OS lock.

    The record lock follows the foreground command through ``exec``. POSIX
    record locks do not pass to forked children, so a detached child may keep
    running after its foreground owner is killed while the slot is released.
    """

    descriptor: int
    slot_number: int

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


def _wait_timeout() -> float:
    value = os.environ.get("MSA_HEAVY_SLOT_WAIT_SECONDS")
    if value is None:
        return DEFAULT_WAIT_SECONDS
    try:
        seconds = float(value)
    except ValueError:
        return DEFAULT_WAIT_SECONDS
    return seconds if seconds > 0 else DEFAULT_WAIT_SECONDS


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


def _allocate_ticket(directory: Path, label: str) -> tuple[int, int, Path]:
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

        waiter_path = directory / f"wait-{ticket:020d}-{os.getpid()}-{uuid.uuid4().hex}.lock"
        waiter_descriptor = _open_lock_file(waiter_path)
        fcntl.lockf(waiter_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _write_json(
            waiter_descriptor,
            {"label": label, "pid": os.getpid(), "ticket": ticket},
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


def _active_waiters(directory: Path, own_path: Path) -> list[tuple[Path, dict[str, Any]]]:
    active: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(directory.glob("wait-*.lock")):
        if path == own_path:
            match = re.match(r"wait-(\d+)-", path.name)
            ticket = int(match.group(1)) if match else 0
            active.append((path, {"ticket": ticket}))
            continue

        descriptor = os.open(path, os.O_RDWR)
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
            active.append((path, value))
        finally:
            os.close(descriptor)
    return active


def _busy_slots(directory: Path, capacity: int) -> list[str]:
    busy: list[str] = []
    for slot_number in range(1, capacity + 1):
        path = directory / f"slot-{slot_number}.lock"
        descriptor = _open_lock_file(path)
        try:
            if _try_lock(descriptor):
                continue
            value = _read_json(descriptor) or {}
            label = str(value.get("label", "starting"))
            pid = value.get("pid", "?")
            busy.append(f"slot={slot_number} label={label} pid={pid}")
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


def wait_for_slot(
    label: str,
    *,
    directory: Path | None = None,
    capacity: int = DEFAULT_CAPACITY,
    wait_seconds: float = DEFAULT_WAIT_SECONDS,
    report_seconds: float = DEFAULT_REPORT_SECONDS,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
    emit: Callable[[str], None] = print,
) -> SlotLease | None:
    """Wait FIFO for a slot, returning ``None`` after timeout or lock errors."""

    selected_directory = directory or _lock_directory()
    if capacity < 1:
        raise ValueError("capacity must be positive")
    _prepare_directory(selected_directory)
    started = clock()
    try:
        _, waiter_descriptor, waiter_path = _allocate_ticket(selected_directory, label)
    except OSError as exc:
        emit(
            f"WARNING: heavy-slot lock unavailable at {selected_directory}: {exc}; "
            "running without a slot"
        )
        return None

    next_report = report_seconds
    try:
        while True:
            guard = _locked_descriptor(selected_directory, "queue.guard")
            lease: SlotLease | None = None
            try:
                waiting = _active_waiters(selected_directory, waiter_path)
                if waiting and waiting[0][0] == waiter_path:
                    for slot_number in range(1, capacity + 1):
                        slot_descriptor = _open_lock_file(
                            selected_directory / f"slot-{slot_number}.lock"
                        )
                        if not _try_lock(slot_descriptor):
                            os.close(slot_descriptor)
                            continue
                        try:
                            _write_json(
                                slot_descriptor,
                                {
                                    "label": label,
                                    "pid": os.getpid(),
                                    "ticket": waiting[0][1].get("ticket"),
                                },
                            )
                        except OSError:
                            os.close(slot_descriptor)
                            raise
                        lease = SlotLease(slot_descriptor, slot_number)
                        break
                active = [] if lease is not None else _busy_slots(selected_directory, capacity)
            finally:
                os.close(guard)

            if lease is not None:
                _remove_waiter(selected_directory, waiter_path, waiter_descriptor)
                return lease

            elapsed = max(0.0, clock() - started)
            if elapsed >= wait_seconds:
                _remove_waiter(selected_directory, waiter_path, waiter_descriptor)
                emit(
                    f"WARNING: heavy-slot wait exceeded {wait_seconds:g}s; running without a slot"
                )
                return None
            if elapsed >= next_report:
                current = "; ".join(active) if active else "none"
                emit(f"WAITING elapsed={elapsed:.0f}s active=[{current}]")
                next_report += report_seconds
            sleeper(min(poll_seconds, max(0.0, wait_seconds - elapsed)))
    except OSError as exc:
        _remove_waiter(selected_directory, waiter_path, waiter_descriptor)
        emit(
            f"WARNING: heavy-slot lock unavailable at {selected_directory}: {exc}; "
            "running without a slot"
        )
        return None


def status_lines(
    *, directory: Path | None = None, capacity: int = DEFAULT_CAPACITY
) -> list[str]:
    """Return a snapshot of locked slots and live FIFO waiters."""

    selected_directory = directory or _lock_directory()
    _prepare_directory(selected_directory)
    lines = [f"MSA_HEAVY_SLOT_CAPACITY={capacity}"]
    busy = _busy_slots(selected_directory, capacity)
    lines.extend(f"ACTIVE {entry}" for entry in busy)
    for path, value in _active_waiters(selected_directory, Path("")):
        label = str(value.get("label", "unknown"))
        pid = value.get("pid", "?")
        ticket = value.get("ticket", path.name)
        lines.append(f"WAITING ticket={ticket} label={label} pid={pid}")
    lines.append(f"MSA_HEAVY_SLOT_ACTIVE={len(busy)}")
    return lines


def _usage() -> str:
    return "Usage: msa_heavy_slot.py run --label <name> -- <command> [args...] | status"


def _print_line(message: str) -> None:
    print(message, flush=True)


def _exec_command(command: Sequence[str], *, slot_held: bool) -> None:
    environment = os.environ.copy()
    environment[ATTEMPTED_ENVIRONMENT_VARIABLE] = "1"
    if slot_held:
        environment[HELD_ENVIRONMENT_VARIABLE] = "1"
    os.execvpe(command[0], list(command), environment)


def main(arguments: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if arguments is None else arguments)
    if args == ["status"]:
        try:
            for line in status_lines(directory=_lock_directory(), capacity=_capacity()):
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
    if len(options) != 2 or options[0] != "--label" or not options[1] or not command:
        print(_usage(), file=sys.stderr)
        return 64

    label = options[1]
    inherited_slot = os.environ.get(HELD_ENVIRONMENT_VARIABLE) == "1"
    if inherited_slot or os.environ.get(ATTEMPTED_ENVIRONMENT_VARIABLE) == "1":
        try:
            _exec_command(command, slot_held=inherited_slot)
        except OSError as exc:
            print(f"msa_heavy_slot.py: cannot execute {command[0]}: {exc}", file=sys.stderr)
            return 127 if exc.errno == errno.ENOENT else 126

    lease: SlotLease | None
    try:
        lease = wait_for_slot(
            label,
            directory=_lock_directory(),
            capacity=_capacity(),
            wait_seconds=_wait_timeout(),
            report_seconds=_report_interval(),
            poll_seconds=_poll_interval(),
            emit=_print_line,
        )
    except OSError as exc:
        print(
            f"WARNING: heavy-slot lock unavailable at {_lock_directory()}: {exc}; "
            "running without a slot",
            flush=True,
        )
        lease = None

    if lease is not None:
        os.set_inheritable(lease.descriptor, True)
    try:
        _exec_command(command, slot_held=lease is not None)
    except OSError as exc:
        if lease is not None:
            lease.close()
        print(f"msa_heavy_slot.py: cannot execute {command[0]}: {exc}", file=sys.stderr)
        return 127 if exc.errno == errno.ENOENT else 126
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
