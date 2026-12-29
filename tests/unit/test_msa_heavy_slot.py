"""Crash-safe heavy-slot and command-passthrough tests."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "msa_heavy_slot.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("msa_heavy_slot_tested", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _environment(lock_directory: Path, *, capacity: int = 2) -> dict[str, str]:
    environment = os.environ.copy()
    guard_root = lock_directory.parent / "guard"
    guard_root.mkdir(parents=True, exist_ok=True)
    environment.pop("CI", None)
    environment.pop("PYTEST_CURRENT_TEST", None)
    environment.pop("MSA_HEAVY_SLOT_HELD", None)
    environment.pop("MSA_HEAVY_SLOT_ATTEMPTED", None)
    environment.pop("MSA_HEAVY_SLOT_WAIT_SECONDS", None)
    environment.pop("MSA_HEAVY_SLOT_REPORT_SECONDS", None)
    environment.update(
        {
            "MSA_HEAVY_SLOT_DIR": str(lock_directory),
            "MSA_HEAVY_SLOT_COUNT": str(capacity),
            "MSA_HEAVY_SLOT_POLL_SECONDS": "0.01",
            "MSA_HEAVY_SLOT_REPORT_SECONDS": "0.01",
            "MSA_HEAVY_SLOT_WAIT_SECONDS": "2",
            "MSA_HEAVY_SLOT_GUARD_ROOT": str(guard_root),
            "MSA_HEAVY_SLOT_TESTING": "1",
            "MSA_HEAVY_SLOT_TEST_MEMORY_PERCENT": "80",
            "MSA_HEAVY_SLOT_TEST_POWER_STATE": "ac",
        }
    )
    return environment


def _run_cli(
    lock_directory: Path,
    label: str,
    command: list[str],
    *,
    capacity: int = 2,
    timeout: float = 10,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(TOOL), "run", "--label", label, "--", *command],
        env=_environment(lock_directory, capacity=capacity),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _worker_code(state_path: Path, *, atomic: bool = True) -> str:
    return (
        "import fcntl, json, os, sys, time\n"
        f"state_path = {str(state_path)!r}\n"
        f"atomic = {atomic!r}\n"
        "def write_state(state):\n"
        "    temporary_path = state_path + f'.{os.getpid()}.tmp'\n"
        "    destination = temporary_path if atomic else state_path\n"
        "    with open(destination, 'w', encoding='utf-8') as temporary_file:\n"
        "        pause_ready = os.environ.pop('MSA_TEST_STATE_PAUSE_READY', None)\n"
        "        pause_release = os.environ.pop('MSA_TEST_STATE_PAUSE_RELEASE', None)\n"
        "        if pause_ready and pause_release:\n"
        "            open(pause_ready, 'w').close()\n"
        "            while not os.path.exists(pause_release): time.sleep(0.001)\n"
        "        json.dump(state, temporary_file)\n"
        "    if atomic: os.replace(temporary_path, state_path)\n"
        "lock = open(state_path + '.lock', 'a+', encoding='utf-8')\n"
        "fcntl.lockf(lock.fileno(), fcntl.LOCK_EX)\n"
        "try:\n"
        "    if os.path.exists(state_path):\n"
        "        state = json.loads(open(state_path, encoding='utf-8').read())\n"
        "    else:\n"
        "        state = {'active': 0, 'max_active': 0, 'started': [], 'completed': 0}\n"
        "    state['active'] += 1\n"
        "    state['max_active'] = max(state['max_active'], state['active'])\n"
        "    state['started'].append(sys.argv[1])\n"
        "    write_state(state)\n"
        "finally:\n"
        "    fcntl.lockf(lock.fileno(), fcntl.LOCK_UN)\n"
        "print('READY ' + sys.argv[1], flush=True)\n"
        "sys.stdin.readline()\n"
        "fcntl.lockf(lock.fileno(), fcntl.LOCK_EX)\n"
        "try:\n"
        "    state = json.loads(open(state_path, encoding='utf-8').read())\n"
        "    state['active'] -= 1\n"
        "    state['completed'] += 1\n"
        "    write_state(state)\n"
        "finally:\n"
        "    fcntl.lockf(lock.fileno(), fcntl.LOCK_UN)\n"
    )


def _spawn_worker(
    lock_directory: Path,
    state_path: Path,
    label: str,
    *,
    capacity: int = 2,
    wait_forever: bool = False,
    short: bool = False,
) -> subprocess.Popen[str]:
    command = [sys.executable, "-B", str(TOOL), "run", "--label", label]
    if wait_forever:
        command.append("--wait-forever")
    if short:
        command.extend(["--max-minutes", "1"])
    command.extend(
        [
            "--",
            sys.executable,
            "-B",
            "-c",
            _worker_code(state_path),
            label,
        ]
    )
    return subprocess.Popen(
        command,
        env=_environment(lock_directory, capacity=capacity),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )


def _waiter_for_ticket(
    lock_directory: Path, *, ticket: int, label: str, timeout: float = 5
) -> Path | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for path in lock_directory.glob("wait-*.lock"):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if value.get("ticket") == ticket and value.get("label") == label:
                return path
        time.sleep(0.005)
    return None


def _has_waiter_lane(lock_directory: Path, lane: str) -> bool:
    for path in lock_directory.glob("wait-*.lock"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if value.get("lane") == lane:
            return True
    return False


def _spawn_current_marker_worker(
    lock_directory: Path,
    starts_path: Path,
    label: str,
    *,
    short: bool = False,
    poll_seconds: float = 0.01,
) -> subprocess.Popen[str]:
    child_code = (
        "from pathlib import Path\n"
        "import sys\n"
        "with Path(sys.argv[1]).open('a', encoding='utf-8') as starts:\n"
        "    starts.write(sys.argv[2] + '\\n')\n"
        "    starts.flush()\n"
        "print('READY ' + sys.argv[2], flush=True)\n"
        "sys.stdin.readline()\n"
    )
    command = [sys.executable, "-B", str(TOOL), "run", "--label", label, "--wait-forever"]
    if short:
        command.extend(["--max-minutes", "1"])
    command.extend(["--", sys.executable, "-B", "-c", child_code, str(starts_path), label])
    environment = _environment(lock_directory, capacity=1)
    environment["MSA_HEAVY_SLOT_POLL_SECONDS"] = str(poll_seconds)
    return subprocess.Popen(
        command,
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )


def _spawn_legacy_scheduler_worker(
    lock_directory: Path,
    starts_path: Path,
    label: str,
) -> subprocess.Popen[str]:
    # This fixture preserves the pre-lane scheduler's filename sort and
    # queue.guard behavior. It only touches the isolated test lock directory.
    legacy_code = r'''
import errno, fcntl, json, os, sys, time, uuid
from pathlib import Path

directory = Path(sys.argv[1])
starts_path = Path(sys.argv[2])
label = sys.argv[3]
guard_path = directory / "queue.guard"
guard = os.open(guard_path, os.O_RDWR | os.O_CREAT, 0o666)
fcntl.lockf(guard, fcntl.LOCK_EX)
try:
    counter = os.open(directory / "queue.counter", os.O_RDWR | os.O_CREAT, 0o666)
    try:
        raw = os.read(counter, 128).decode("ascii", errors="ignore")
        ticket = int(raw.strip() or "0") + 1
        os.ftruncate(counter, 0)
        os.lseek(counter, 0, os.SEEK_SET)
        os.write(counter, str(ticket).encode("ascii"))
    finally:
        os.close(counter)
    waiter_path = directory / f"wait-{ticket:020d}-{os.getpid()}-{uuid.uuid4().hex}.lock"
    waiter = os.open(waiter_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
    fcntl.lockf(waiter, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.write(waiter, json.dumps({"label": label, "pid": os.getpid(), "ticket": ticket}).encode())
finally:
    os.close(guard)

announced = False
while True:
    guard = os.open(guard_path, os.O_RDWR | os.O_CREAT, 0o666)
    fcntl.lockf(guard, fcntl.LOCK_EX)
    lease = None
    try:
        waiting = sorted(directory.glob("wait-*.lock"))
        if waiting and waiting[0] == waiter_path:
            lease_path = directory / "slot-1.lock"
            lease = os.open(lease_path, os.O_RDWR | os.O_CREAT, 0o666)
            try:
                fcntl.lockf(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    os.close(lease)
                    lease = None
                else:
                    raise
            if lease is not None:
                os.ftruncate(lease, 0)
                os.write(lease, json.dumps({"label": label, "pid": os.getpid()}).encode())
                waiter_path.unlink(missing_ok=True)
                os.close(waiter)
    finally:
        os.close(guard)
    if lease is not None:
        break
    if not announced:
        print("WAITING legacy", file=sys.stderr, flush=True)
        announced = True
    time.sleep(0.01)

with starts_path.open("a", encoding="utf-8") as starts:
    starts.write(label + "\n")
    starts.flush()
print("READY " + label, flush=True)
sys.stdin.readline()
os.close(lease)
'''
    environment = _environment(lock_directory, capacity=1)
    environment["MSA_HEAVY_SLOT_POLL_SECONDS"] = "0.01"
    return subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            legacy_code,
            str(lock_directory),
            str(starts_path),
            label,
        ],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )


def _read_line(process: subprocess.Popen[str]) -> str:
    assert process.stdout is not None
    line = process.stdout.readline()
    assert line, process.stderr.read() if process.stderr is not None else "process exited early"
    return line.rstrip("\n")


def _read_stderr_line(process: subprocess.Popen[str]) -> str:
    assert process.stderr is not None
    line = process.stderr.readline()
    assert line
    return line.rstrip("\n")


def _read_until(process: subprocess.Popen[str], prefix: str) -> str:
    while True:
        line = _read_line(process)
        if line.startswith(prefix):
            return line


def _write_line(process: subprocess.Popen[str]) -> None:
    assert process.stdin is not None
    process.stdin.write("go\n")
    process.stdin.flush()


def _hold_waiter_record(path: Path, value: dict[str, Any]) -> subprocess.Popen[str]:
    code = (
        "import fcntl, os, sys\n"
        "descriptor = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o666)\n"
        "fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "os.ftruncate(descriptor, 0)\n"
        "os.write(descriptor, sys.argv[2].encode())\n"
        "print('HELD', flush=True)\n"
        "sys.stdin.readline()\n"
    )
    return subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(path), json.dumps(value)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )


def _wait_for_next_started(state_path: Path, current_count: int) -> list[str]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = cast(dict[str, Any], json.loads(state_path.read_text(encoding="utf-8")))
        started = cast(list[str], state["started"])
        if len(started) > current_count:
            return started
        time.sleep(0.01)
    raise AssertionError(f"no worker started after {current_count} workers")


def test_state_json_writer_never_exposes_a_truncated_file(tmp_path: Path) -> None:
    observations: dict[bool, object] = {}
    for atomic in (False, True):
        state_path = tmp_path / f"state-{atomic}.json"
        state_path.write_text(
            '{"active": 0, "max_active": 0, "started": [], "completed": 0}',
            encoding="utf-8",
        )
        ready_path = tmp_path / f"writer-ready-{atomic}"
        release_path = tmp_path / f"writer-release-{atomic}"
        environment = os.environ.copy()
        environment["MSA_TEST_STATE_PAUSE_READY"] = str(ready_path)
        environment["MSA_TEST_STATE_PAUSE_RELEASE"] = str(release_path)
        writer = subprocess.Popen(
            [sys.executable, "-B", "-c", _worker_code(state_path, atomic=atomic), "paused"],
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5
            while not ready_path.exists() and time.monotonic() < deadline:
                time.sleep(0.001)
            assert ready_path.exists(), "writer did not pause between open and write"
            if atomic:
                observations[atomic] = json.loads(state_path.read_text(encoding="utf-8"))
            else:
                with pytest.raises(json.JSONDecodeError):
                    json.loads(state_path.read_text(encoding="utf-8"))
                observations[atomic] = "JSONDecodeError"
        finally:
            release_path.touch()
            assert writer.wait(timeout=5) == 0, (
                writer.stderr.read() if writer.stderr is not None else "writer failed"
            )
    assert observations[False] == "JSONDecodeError"
    assert observations[True] == {
        "active": 0,
        "max_active": 0,
        "started": [],
        "completed": 0,
    }


def test_two_slots_serve_six_workers_in_fifo_order(tmp_path: Path) -> None:
    lock_directory = tmp_path / "locks"
    state_path = tmp_path / "state.json"
    processes: list[subprocess.Popen[str]] = []
    try:
        first = [
            _spawn_worker(lock_directory, state_path, f"active-{index}", wait_forever=True)
            for index in range(2)
        ]
        processes.extend(first)
        assert [_read_until(process, "READY ") for process in first] == [
            "READY active-0",
            "READY active-1",
        ]

        queued: list[subprocess.Popen[str]] = []
        for index in range(4):
            process = _spawn_worker(
                lock_directory, state_path, f"queued-{index}", wait_forever=True
            )
            processes.append(process)
            queued.append(process)
            assert _read_stderr_line(process).startswith("WAITING elapsed=")

        status = subprocess.run(
            [sys.executable, "-B", str(TOOL), "status"],
            env=_environment(lock_directory),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        assert status.returncode == 0, status.stderr
        waiter_lines = [
            line
            for line in status.stdout.splitlines()
            if line.startswith("WAITING lane=general ")
        ]
        waiter_labels = [line.split("label=", 1)[1].split(" ", 1)[0] for line in waiter_lines]
        waiter_tickets = [
            int(line.split("ticket=", 1)[1].split(" ", 1)[0]) for line in waiter_lines
        ]
        assert waiter_labels == [f"queued-{index}" for index in range(4)]
        assert waiter_tickets == sorted(set(waiter_tickets))

        started_count = 2
        for blocker, expected_label in zip(
            [first[0], first[1], queued[0], queued[1]],
            [f"queued-{index}" for index in range(4)],
            strict=True,
        ):
            _write_line(blocker)
            started = _wait_for_next_started(state_path, started_count)
            started_count += 1
            assert started[-1] == expected_label

        for process in queued[2:]:
            _write_line(process)
        assert [process.wait(timeout=5) for process in processes] == [0] * 6

        state = cast(dict[str, Any], json.loads(state_path.read_text(encoding="utf-8")))
        assert state["max_active"] == 2
        assert state["completed"] == 6
        assert state["started"][2:] == [f"queued-{index}" for index in range(4)]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_short_lane_uses_extra_slot_and_keeps_its_fifo_order(tmp_path: Path) -> None:
    lock_directory = tmp_path / "locks"
    state_path = tmp_path / "state.json"
    processes: list[subprocess.Popen[str]] = []
    releases = [tmp_path / "release-first", tmp_path / "release-second"]
    start_markers = [tmp_path / "started-first", tmp_path / "started-second"]

    def spawn_short(label: str, release: Path, start_marker: Path) -> subprocess.Popen[str]:
        code = (
                "import time\n"
                "from pathlib import Path\n"
                f"Path({str(start_marker)!r}).touch()\n"
                f"print('READY {label}', flush=True)\n"
                f"release = Path({str(release)!r})\n"
                "while not release.exists():\n"
                "    time.sleep(.01)\n"
        )
        return subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(TOOL),
                "run",
                "--label",
                label,
                "--wait-forever",
                "--max-minutes",
                "1",
                "--",
                sys.executable,
                "-B",
                "-c",
                code,
            ],
            env=_environment(lock_directory, capacity=3),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def wait_for_start(marker: Path, timeout: float = 10) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not marker.exists():
            time.sleep(0.01)
        return marker.exists()

    try:
        general = [
            _spawn_worker(
                lock_directory,
                state_path,
                f"general-{index}",
                capacity=3,
                wait_forever=True,
            )
            for index in range(3)
        ]
        processes.extend(general)
        assert [_read_until(process, "READY ") for process in general] == [
            "READY general-0",
            "READY general-1",
            "READY general-2",
        ]

        started_at = time.monotonic()
        short_first = spawn_short("short-first", releases[0], start_markers[0])
        processes.append(short_first)
        assert wait_for_start(start_markers[0])
        assert time.monotonic() - started_at < 10
        assert _read_until(short_first, "READY ") == "READY short-first"
        short_second = spawn_short("short-second", releases[1], start_markers[1])
        processes.append(short_second)
        general_waiter = _spawn_worker(
            lock_directory,
            state_path,
            "general-waiter",
            capacity=3,
            wait_forever=True,
        )
        processes.append(general_waiter)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(list(lock_directory.glob("wait-*.lock"))) < 2:
            time.sleep(0.01)
        status = subprocess.run(
            [sys.executable, "-B", str(TOOL), "status"],
            env=_environment(lock_directory, capacity=3),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        status_output = status.stdout
        assert "MSA_HEAVY_SLOT_GENERAL_ACTIVE=3" in status_output
        assert "MSA_HEAVY_SLOT_SHORT_ACTIVE=1" in status_output
        assert "WAITING lane=short" in status_output
        assert "WAITING lane=general" in status_output
        assert not start_markers[1].exists()

        _write_line(general[0])
        assert _read_until(general_waiter, "READY ") == "READY general-waiter"
        assert general[0].wait(timeout=5) == 0
        assert _has_waiter_lane(lock_directory, "short")
        started_at = time.monotonic()
        _write_line(general[1])
        assert wait_for_start(start_markers[1])
        assert time.monotonic() - started_at < 10
        assert _read_until(short_second, "READY ") == "READY short-second"

        releases[0].touch()
        assert short_first.wait(timeout=5) == 0
        for process in [general[2], general_waiter]:
            _write_line(process)
        releases[1].touch()
        assert [process.wait(timeout=5) for process in processes] == [0] * len(processes)
    finally:
        for release in releases:
            release.touch()
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_second_short_worker_borrows_idle_general_slot(tmp_path: Path) -> None:
    lock_directory = tmp_path / "locks"
    processes: list[subprocess.Popen[str]] = []
    markers = [tmp_path / "first-started", tmp_path / "second-started"]
    releases = [tmp_path / "first-release", tmp_path / "second-release"]

    def spawn_short(index: int) -> subprocess.Popen[str]:
        code = (
            "import time; from pathlib import Path\n"
            f"Path({str(markers[index])!r}).touch()\n"
            f"release = Path({str(releases[index])!r})\n"
            "while not release.exists():\n"
            "    time.sleep(.01)\n"
        )
        return subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(TOOL),
                "run",
                "--label",
                f"borrow-{index}",
                "--wait-forever",
                "--max-minutes",
                "1",
                "--",
                sys.executable,
                "-B",
                "-c",
                code,
            ],
            env=_environment(lock_directory, capacity=3),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    try:
        processes = [spawn_short(index) for index in range(2)]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not all(marker.exists() for marker in markers):
            time.sleep(0.01)
        assert all(marker.exists() for marker in markers)
        status = subprocess.run(
            [sys.executable, "-B", str(TOOL), "status"],
            env=_environment(lock_directory, capacity=3),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        assert "MSA_HEAVY_SLOT_GENERAL_ACTIVE=1" in status.stdout
        assert "MSA_HEAVY_SLOT_SHORT_ACTIVE=1" in status.stdout
        for release in releases:
            release.touch()
        assert [process.wait(timeout=5) for process in processes] == [0, 0]
    finally:
        for release in releases:
            release.touch()
        for process in processes:
            if process.poll() is None:
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
                if process.poll() is None:
                    process.kill()
                    process.wait()


def test_legacy_general_waiter_blocks_short_borrow_of_idle_general_slot(
    tmp_path: Path,
) -> None:
    lock_directory = tmp_path / "locks"
    lock_directory.mkdir()
    (lock_directory / "queue.counter").write_text("1", encoding="ascii")
    legacy_path = lock_directory / "wait-00000000000000000001-99999-aaaaaaaaaaaa.lock"
    legacy_holder = _hold_waiter_record(
        legacy_path,
        {"label": "legacy-general", "pid": 99999, "ticket": 1},
    )
    processes: list[subprocess.Popen[str]] = []
    state_path = tmp_path / "state.json"
    try:
        assert _read_line(legacy_holder) == "HELD"
        first = _spawn_worker(
            lock_directory,
            state_path,
            "short-first",
            capacity=1,
            wait_forever=True,
            short=True,
        )
        processes.append(first)
        assert _read_until(first, "READY ") == "READY short-first"
        second = _spawn_worker(
            lock_directory,
            state_path,
            "short-second",
            capacity=1,
            wait_forever=True,
            short=True,
        )
        processes.append(second)
        assert _read_stderr_line(second).startswith("WAITING elapsed=")

        status = subprocess.run(
            [sys.executable, "-B", str(TOOL), "status"],
            env=_environment(lock_directory, capacity=1),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        waiters = [line for line in status.stdout.splitlines() if line.startswith("WAITING ")]
        assert status.returncode == 0, status.stderr
        assert len(waiters) == 2
        assert "lane=general ticket=1 label=legacy-general" in waiters[0]
        assert "lane=short ticket=3 label=short-second" in waiters[1]
        time.sleep(0.1)
        state = cast(dict[str, Any], json.loads(state_path.read_text(encoding="utf-8")))
        assert state["started"] == ["short-first"]

        _write_line(first)
        assert _read_until(second, "READY ") == "READY short-second"
        _write_line(second)
        assert [process.wait(timeout=5) for process in processes] == [0, 0]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
        if legacy_holder.poll() is None:
            assert legacy_holder.stdin is not None
            legacy_holder.stdin.write("release\n")
            legacy_holder.stdin.flush()
            legacy_holder.wait(timeout=5)


def test_active_waiters_sorts_legacy_and_lane_tickets_numerically(tmp_path: Path) -> None:
    lock_directory = tmp_path / "locks"
    lock_directory.mkdir()
    records = [
        (
            lock_directory / "wait-00000000000000000012-99999-bbbbbbbbbbbb.lock",
            {"label": "legacy-12", "pid": 99999, "ticket": 12},
        ),
        (
            lock_directory / "wait-general-00000000000000000002-99998-cccccccccccc.lock",
            {"label": "general-2", "pid": 99998, "ticket": 2, "lane": "general"},
        ),
        (
            lock_directory / "wait-short-00000000000000000010-99997-dddddddddddd.lock",
            {"label": "short-10", "pid": 99997, "ticket": 10, "lane": "short"},
        ),
    ]
    holders = [_hold_waiter_record(path, value) for path, value in records]
    try:
        assert [_read_line(holder) for holder in holders] == ["HELD"] * len(holders)
        active = _load_module()._active_waiters(lock_directory, Path())
        assert [(value["label"], value["ticket"], value["lane"]) for _, value in active] == [
            ("general-2", 2, "general"),
            ("short-10", 10, "short"),
            ("legacy-12", 12, "general"),
        ]
    finally:
        for holder in holders:
            if holder.poll() is None:
                assert holder.stdin is not None
                holder.stdin.write("release\n")
                holder.stdin.flush()
                holder.wait(timeout=5)


def test_new_general_waiter_queues_behind_legacy_general_waiter(tmp_path: Path) -> None:
    lock_directory = tmp_path / "locks"
    lock_directory.mkdir()
    (lock_directory / "queue.counter").write_text("1", encoding="ascii")
    legacy_path = lock_directory / "wait-00000000000000000001-99999-aaaaaaaaaaaa.lock"
    legacy_holder = _hold_waiter_record(
        legacy_path,
        {"label": "legacy-general", "pid": 99999, "ticket": 1},
    )
    state_path = tmp_path / "state.json"
    current: subprocess.Popen[str] | None = None
    try:
        assert _read_line(legacy_holder) == "HELD"
        current = _spawn_worker(
            lock_directory,
            state_path,
            "current-general",
            capacity=1,
            wait_forever=True,
        )
        assert _read_stderr_line(current).startswith("WAITING elapsed=")

        status = subprocess.run(
            [sys.executable, "-B", str(TOOL), "status"],
            env=_environment(lock_directory, capacity=1),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        waiter_lines = [
            line for line in status.stdout.splitlines() if line.startswith("WAITING lane=general ")
        ]
        assert status.returncode == 0, status.stderr
        assert len(waiter_lines) == 2
        assert "ticket=1 label=legacy-general" in waiter_lines[0]
        assert "ticket=2 label=current-general" in waiter_lines[1]

        assert legacy_holder.stdin is not None
        legacy_holder.stdin.write("release\n")
        legacy_holder.stdin.flush()
        assert legacy_holder.wait(timeout=5) == 0
        assert _read_until(current, "READY ") == "READY current-general"
        _write_line(current)
        assert current.wait(timeout=5) == 0
    finally:
        if legacy_holder.poll() is None:
            assert legacy_holder.stdin is not None
            legacy_holder.stdin.write("release\n")
            legacy_holder.stdin.flush()
            legacy_holder.wait(timeout=5)
        if current is not None and current.poll() is None:
            current.kill()
            current.wait()


@pytest.mark.parametrize("first_scheduler", ["current", "legacy"])
def test_mixed_legacy_and_current_workers_keep_ticket_order(
    tmp_path: Path, first_scheduler: str
) -> None:
    lock_directory = tmp_path / "locks"
    lock_directory.mkdir()
    (lock_directory / "queue.counter").write_text("0", encoding="ascii")
    starts_path = tmp_path / "starts.txt"
    blocker_path = lock_directory / "slot-1.lock"
    blocker = os.open(blocker_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.lockf(blocker, fcntl.LOCK_EX | fcntl.LOCK_NB)
    current: subprocess.Popen[str] | None = None
    legacy: subprocess.Popen[str] | None = None
    blocker_open = True
    try:
        if first_scheduler == "current":
            current = _spawn_current_marker_worker(
                lock_directory, starts_path, "current-first", poll_seconds=1
            )
            first_label, second_label = "current-first", "legacy-second"
            assert _waiter_for_ticket(lock_directory, ticket=1, label=first_label) is not None
            assert _read_stderr_line(current).startswith("WAITING elapsed=")
            legacy = _spawn_legacy_scheduler_worker(lock_directory, starts_path, second_label)
        else:
            legacy = _spawn_legacy_scheduler_worker(
                lock_directory, starts_path, "legacy-first"
            )
            first_label, second_label = "legacy-first", "current-second"
            assert _waiter_for_ticket(lock_directory, ticket=1, label=first_label) is not None
            assert _read_stderr_line(legacy).startswith("WAITING legacy")
            current = _spawn_current_marker_worker(
                lock_directory, starts_path, second_label, poll_seconds=1
            )

        second_process = legacy if second_label.startswith("legacy") else current
        first_process = current if first_label.startswith("current") else legacy
        assert first_process is not None
        assert second_process is not None
        assert _waiter_for_ticket(lock_directory, ticket=2, label=second_label) is not None
        if second_process is current:
            assert _read_stderr_line(current).startswith("WAITING elapsed=")
        else:
            assert _read_stderr_line(legacy).startswith("WAITING legacy")

        os.close(blocker)
        blocker_open = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not starts_path.exists():
            time.sleep(0.005)
        assert starts_path.read_text(encoding="utf-8").splitlines() == [first_label]
        _write_line(first_process)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            starts = (
                starts_path.read_text(encoding="utf-8").splitlines()
                if starts_path.exists()
                else []
            )
            if len(starts) == 2:
                break
            time.sleep(0.005)
        assert starts_path.read_text(encoding="utf-8").splitlines() == [first_label, second_label]
        _write_line(second_process)
        assert first_process.wait(timeout=5) == 0
        assert second_process.wait(timeout=5) == 0
    finally:
        if blocker_open:
            os.close(blocker)
        for process in (legacy, current):
            if process is not None and process.poll() is None:
                if process.stdin is not None:
                    process.stdin.write("go\n")
                    process.stdin.flush()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=2)


def test_current_short_waiter_keeps_lane_with_legacy_general_worker(
    tmp_path: Path,
) -> None:
    lock_directory = tmp_path / "locks"
    lock_directory.mkdir()
    (lock_directory / "queue.counter").write_text("0", encoding="ascii")
    starts_path = tmp_path / "starts.txt"
    blocker_path = lock_directory / "slot-1.lock"
    blocker = os.open(blocker_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.lockf(blocker, fcntl.LOCK_EX | fcntl.LOCK_NB)
    short_blocker_path = lock_directory / "short-slot-1.lock"
    short_blocker = os.open(short_blocker_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.lockf(short_blocker, fcntl.LOCK_EX | fcntl.LOCK_NB)
    short_worker: subprocess.Popen[str] | None = None
    legacy: subprocess.Popen[str] | None = None
    blocker_open = True
    short_blocker_open = True
    try:
        short_worker = _spawn_current_marker_worker(
            lock_directory, starts_path, "short-first", short=True
        )
        assert _waiter_for_ticket(lock_directory, ticket=1, label="short-first") is not None
        assert _read_stderr_line(short_worker).startswith("WAITING elapsed=")

        legacy = _spawn_legacy_scheduler_worker(
            lock_directory, starts_path, "general-second"
        )
        assert _waiter_for_ticket(lock_directory, ticket=2, label="general-second") is not None
        assert _read_stderr_line(legacy).startswith("WAITING legacy")

        os.close(blocker)
        blocker_open = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not starts_path.exists():
            time.sleep(0.005)
        assert starts_path.read_text(encoding="utf-8").splitlines() == ["general-second"]

        os.close(short_blocker)
        short_blocker_open = False
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            starts = starts_path.read_text(encoding="utf-8").splitlines()
            if len(starts) == 2:
                break
            time.sleep(0.005)
        assert starts_path.read_text(encoding="utf-8").splitlines() == [
            "general-second",
            "short-first",
        ]
        _write_line(legacy)
        _write_line(short_worker)
        assert legacy.wait(timeout=5) == 0
        assert short_worker.wait(timeout=5) == 0
    finally:
        if blocker_open:
            os.close(blocker)
        if short_blocker_open:
            os.close(short_blocker)
        for process in (legacy, short_worker):
            if process is not None and process.poll() is None:
                if process.stdin is not None:
                    process.stdin.write("go\n")
                    process.stdin.flush()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=2)


def test_active_waiters_ignores_dequeue_between_scan_and_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_directory = tmp_path / "locks"
    lock_directory.mkdir()
    waiter_path = lock_directory / "wait-general-00000000000000000001-99999-abcdef123456.lock"
    waiter_path.write_text("{}", encoding="utf-8")
    module = _load_module()
    original_open = os.open

    def dequeue_before_open(
        path: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if Path(path) == waiter_path:
            waiter_path.unlink()
        if dir_fd is None:
            return original_open(path, flags, mode)
        return original_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(module.os, "open", dequeue_before_open)

    assert module._active_waiters(lock_directory, Path()) == []


def test_declared_time_limit_kills_the_owned_process_group(tmp_path: Path) -> None:
    heartbeat = tmp_path / "child-heartbeat"
    child_code = (
        "import signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "open(sys.argv[1], 'w').write('ready\\n')\n"
        "while True:\n"
        "    open(sys.argv[1], 'a').write('x')\n"
        "    time.sleep(.01)\n"
    )
    child_arguments = [sys.executable, "-B", "-c", child_code, str(heartbeat)]
    parent_code = (
        "import os, subprocess, sys, time\n"
        f"child = subprocess.Popen({child_arguments!r})\n"
        f"ready = {str(heartbeat)!r}\n"
        "deadline = time.monotonic() + 5\n"
        "while not os.path.exists(ready) and time.monotonic() < deadline:\n"
        "    time.sleep(.01)\n"
        "print('CHILD ' + str(child.pid), flush=True)\n"
        "time.sleep(30)\n"
    )
    environment = _environment(tmp_path / "locks", capacity=1)
    environment["MSA_HEAVY_SLOT_TEST_TIME_LIMIT_SECONDS"] = "1.0"
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(TOOL),
            "run",
            "--label",
            "timed-command",
            "--max-minutes",
            "1",
            "--",
            sys.executable,
            "-B",
            "-c",
            parent_code,
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == 124
    assert "TIME_LIMIT" in result.stderr
    before = heartbeat.read_text(encoding="utf-8")
    time.sleep(0.05)
    assert heartbeat.read_text(encoding="utf-8") == before


def test_resumable_yields_after_three_consecutive_low_resource_readings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    readings = iter(
        [
            module.MemoryStatus(5),
            module.MemoryStatus(5),
            module.MemoryStatus(reason="unavailable"),
            module.MemoryStatus(5),
            module.MemoryStatus(5),
            module.MemoryStatus(5),
        ]
    )
    calls = 0

    def read_memory() -> Any:
        nonlocal calls
        calls += 1
        return next(readings)

    monkeypatch.setattr(module, "read_memory_status", read_memory)
    stderr_path = tmp_path / "stderr"
    with (
        open(os.devnull, encoding="utf-8") as stdin,
        open(os.devnull, "w", encoding="utf-8") as stdout,
        stderr_path.open("w", encoding="utf-8") as stderr,
    ):
        monkeypatch.setattr(
            module, "sys", SimpleNamespace(stdin=stdin, stdout=stdout, stderr=stderr)
        )
        result = module._run_supervised(
            [sys.executable, "-B", "-c", "import time; time.sleep(30)"],
            None,
            label="synthetic-resumable",
            max_minutes=None,
            resumable=True,
            min_free_gib=None,
            min_free_memory_percent=20,
        )
    stderr = stderr_path.read_text(encoding="utf-8")
    assert result == 75
    assert calls == 6
    assert "WAITING_RESOURCES" in stderr


# Starts one descendant, records both pids, then waits; "stubborn" ones ignore SIGTERM.
PROCESS_TREE = (
    "import os, signal, subprocess, sys, time\n"
    "path, stubborn = sys.argv[1], sys.argv[2] == 'stubborn'\n"
    "if stubborn: signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'])\n"
    "with open(path + '.tmp', 'w') as output: output.write(f'{os.getpid()} {child.pid}')\n"
    "os.replace(path + '.tmp', path)\n"
    "time.sleep(60)\n"
)


def _running(pid: int) -> bool:
    state = subprocess.run(
        ["ps", "-p", str(pid), "-o", "state="], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def _start_supervised(lock_directory: Path, label: str, command: list[str]) -> Any:
    # --max-minutes takes the supervised path that every production command takes;
    # without it the testing seam replaces this process by the command instead.
    return subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(TOOL),
            "run",
            "--label",
            label,
            "--max-minutes",
            "1",
            "--",
            *command,
        ],
        env=_environment(lock_directory, capacity=1),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _wait_until(condition: Callable[[], bool], seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition was not reached in time"
        time.sleep(0.02)


@pytest.mark.parametrize("mode", ["normal", "stubborn"])
@pytest.mark.parametrize(
    ("stop", "expected"),
    [(signal.SIGTERM, 128 + signal.SIGTERM), (signal.SIGINT, -signal.SIGINT)],
)
def test_stopping_the_slot_tool_ends_the_command_and_its_descendants(
    tmp_path: Path, stop: signal.Signals, expected: int, mode: str
) -> None:
    lock_directory = tmp_path / "locks"
    pids_path = tmp_path / "pids"
    slot = _start_supervised(
        lock_directory,
        "stopped",
        [sys.executable, "-B", "-c", PROCESS_TREE, str(pids_path), mode],
    )
    pids: list[int] = []
    try:
        _wait_until(pids_path.exists)
        pids = [int(value) for value in pids_path.read_text(encoding="utf-8").split()]
        assert all(_running(pid) for pid in pids)
        os.kill(slot.pid, stop)
        assert slot.wait(timeout=15) == expected
        _wait_until(lambda: not any(_running(pid) for pid in pids), seconds=2)
    finally:
        for pid in [slot.pid, *pids]:
            with suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        slot.wait(timeout=5)

    following = _run_cli(
        lock_directory,
        "following",
        [sys.executable, "-B", "-c", "print('NEXT_STARTED')"],
        capacity=1,
    )
    assert following.returncode == 0, following.stderr
    assert following.stdout == "NEXT_STARTED\n"


def test_command_ended_by_an_outside_signal_is_still_reported_as_that_signal(
    tmp_path: Path,
) -> None:
    slot = _start_supervised(
        tmp_path / "locks",
        "outside-signal",
        [sys.executable, "-B", "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"],
    )
    assert slot.wait(timeout=15) == -signal.SIGTERM


def test_descendants_get_time_to_clean_up_after_the_direct_command_exits(tmp_path: Path) -> None:
    module = _load_module()
    ready, cleaned = tmp_path / "ready", tmp_path / "cleaned"
    descendant = (
        "import signal, sys, time\n"
        "def stop(*_):\n"
        "    time.sleep(0.3); open(sys.argv[2], 'w').close(); raise SystemExit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "open(sys.argv[1], 'w').close()\n"
        "time.sleep(60)\n"
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            "import subprocess, sys, time; subprocess.Popen(sys.argv[1:]); time.sleep(60)",
            sys.executable,
            "-B",
            "-c",
            descendant,
            str(ready),
            str(cleaned),
        ],
        start_new_session=True,
    )
    try:
        _wait_until(ready.exists)
        module._terminate_group(process, 10.0)
    finally:
        with suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
    assert process.returncode == -signal.SIGTERM
    assert cleaned.exists()


def test_sigkill_releases_slot_while_detached_child_keeps_running(tmp_path: Path) -> None:
    lock_directory = tmp_path / "locks"
    child_code = "import time; time.sleep(30)"
    holder_code = (
        "import subprocess, sys\n"
        f"child = subprocess.Popen([sys.executable, '-B', '-c', {child_code!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
        "start_new_session=True)\n"
        "print(f'CHILD_PID={child.pid}', flush=True)\n"
        "sys.stdin.readline()\n"
    )
    holder = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(TOOL),
            "run",
            "--label",
            "sigkill-holder",
            "--",
            sys.executable,
            "-B",
            "-c",
            holder_code,
        ],
        env=_environment(lock_directory, capacity=1),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    child_pid = -1
    try:
        line = _read_line(holder)
        child_pid = int(line.removeprefix("CHILD_PID="))
        holder.kill()
        assert holder.wait(timeout=5) == -signal.SIGKILL

        next_result = _run_cli(
            lock_directory,
            "next-after-sigkill",
            [sys.executable, "-B", "-c", "print('NEXT_STARTED')"],
            capacity=1,
            timeout=5,
        )
        assert next_result.returncode == 0, next_result.stderr
        assert next_result.stdout == "NEXT_STARTED\n"
        os.kill(child_pid, 0)
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()
        if child_pid > 0:
            with suppress(ProcessLookupError):
                os.kill(child_pid, signal.SIGKILL)


@pytest.mark.parametrize("exit_code", [0, 1, 2, 4])
def test_exit_code_and_stdout_stderr_are_forwarded_exactly(
    tmp_path: Path, exit_code: int
) -> None:
    result = _run_cli(
        tmp_path / "locks",
        f"exit-{exit_code}",
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import sys; print('stdout-only'); "
                f"print('stderr-only', file=sys.stderr); sys.exit({exit_code})"
            ),
        ],
    )

    assert result.returncode == exit_code
    assert result.stdout == "stdout-only\n"
    assert result.stderr == "stderr-only\n"


def test_sigint_is_preserved_as_the_same_signal(tmp_path: Path) -> None:
    result = _run_cli(
        tmp_path / "locks",
        "sigint",
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import os, signal, sys; print('before-int'); sys.stdout.flush(); "
                "signal.signal(signal.SIGINT, signal.SIG_DFL); os.kill(os.getpid(), signal.SIGINT)"
            ),
        ],
    )

    assert result.returncode == -signal.SIGINT
    assert result.stdout == "before-int\n"
    assert result.stderr == ""


def test_nested_run_inherits_slot_without_queueing_again(tmp_path: Path) -> None:
    lock_directory = tmp_path / "locks"
    nested = [
        sys.executable,
        "-B",
        str(TOOL),
        "run",
        "--label",
        "nested",
        "--",
        sys.executable,
        "-B",
        "-c",
        "print('NESTED_STARTED')",
    ]
    outer_code = (
        "import subprocess, sys\n"
        f"result = subprocess.run({nested!r}, capture_output=True, text=True, check=False)\n"
        "print(result.stdout, end='')\n"
        "print(result.stderr, end='', file=sys.stderr)\n"
        "raise SystemExit(result.returncode)\n"
    )

    result = _run_cli(
        lock_directory,
        "outer",
        [sys.executable, "-B", "-c", outer_code],
        capacity=1,
        timeout=5,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "NESTED_STARTED\n"
    assert "WAITING" not in result.stdout


def test_status_reports_active_owner_and_fifo_waiter(tmp_path: Path) -> None:
    lock_directory = tmp_path / "locks"
    environment = _environment(lock_directory, capacity=1)
    owner = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(TOOL),
            "run",
            "--label",
            "status-owner",
            "--",
            sys.executable,
            "-B",
            "-c",
            "import sys; print('OWNER_READY', flush=True); sys.stdin.readline()",
        ],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    waiter: subprocess.Popen[str] | None = None
    try:
        assert _read_line(owner) == "OWNER_READY"
        waiter = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(TOOL),
                "run",
                "--label",
                "status-waiter",
                "--",
                sys.executable,
                "-B",
                "-c",
                "print('WAITER_COMMAND_RAN')",
            ],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        assert _read_stderr_line(waiter).startswith("WAITING elapsed=")

        status = subprocess.run(
            [sys.executable, "-B", str(TOOL), "status"],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert status.returncode == 0
        assert "ACTIVE slot=1 label=status-owner" in status.stdout
        assert "WAITING lane=general ticket=" in status.stdout
        assert "label=status-waiter" in status.stdout

        _write_line(owner)
        assert owner.wait(timeout=5) == 0
        waiter_stdout, waiter_stderr = waiter.communicate(timeout=5)
        assert waiter.returncode == 0, waiter_stderr
        assert "WAITER_COMMAND_RAN" in waiter_stdout
        assert "WAITING elapsed=" in waiter_stderr
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait()
        if waiter is not None and waiter.poll() is None:
            waiter.kill()
            waiter.wait()


@pytest.mark.parametrize(
    ("stdout", "returncode", "expected"),
    [
        ("STATE=MERGED\n", 0, "已合併"),
        ("STATE=INTERRUPTED\n", 0, "沒有人在做"),
        ("STATE=IN_PROGRESS\n", 0, "進行中"),
        ("STATE=UNKNOWN\n", 2, "不明"),
        ("STATE=IN_PROGRESS\nCONTINUED=old-task -> new-task\n", 0, "進行中 (已被接續)"),
    ],
)
def test_task_status_classifies_task_lifecycle(
    monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int, expected: str
) -> None:
    module = _load_module()

    def fake_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(stdout=stdout, returncode=returncode)

    monkeypatch.setattr(
        module.subprocess,
        "run",
        fake_run,
    )

    result = module._classify_task("sample-task", 1000.0)

    assert result[1] == expected


def test_task_status_reports_ended_chat_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_module()

    def fake_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            stdout=(
                "STATE=INTERRUPTED\n"
                "EVIDENCE=files_idle_minutes=90 chat=ended chat_idle_minutes=17\n"
            ),
            returncode=0,
        )

    monkeypatch.setattr(
        module.subprocess,
        "run",
        fake_run,
    )

    assert module._classify_task("sample-task", 1000.0) == (1000.0, "沒有人在做", 17)


def test_stop_command_requires_matching_live_pid_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load_module()
    record = {
        "task_id": "sample-task",
        "name": "job-one",
        "label": "com.msa.heavyjob.sample-task.job-one",
        "pid": 123,
        "pid_start": "verified-start",
        "state": "running",
    }
    def verified_start(_pid: int) -> str:
        return "verified-start"

    def reused_start(_pid: int) -> str:
        return "reused-pid"

    monkeypatch.setattr(module, "_process_start", verified_start)

    command = module._safe_stop_command(record, tmp_path)
    assert command is not None
    assert "--task-id sample-task --name job-one" in command
    monkeypatch.setattr(module, "_process_start", reused_start)
    assert module._safe_stop_command(record, tmp_path) is None
    monkeypatch.setattr(module, "_process_start", verified_start)
    assert module._safe_stop_command({**record, "pid_start": None}, tmp_path) is None
    assert module._safe_stop_command({**record, "state": "succeeded"}, tmp_path) is None


def test_ambiguous_task_label_does_not_choose_a_job_to_stop(tmp_path: Path) -> None:
    module = _load_module()
    jobs = tmp_path / "heavy-jobs" / "same-task"
    jobs.mkdir(parents=True)
    for name in ("one", "two"):
        (jobs / name).mkdir()
        (jobs / name / "job.json").write_text(
            json.dumps({"task_id": "same-task", "name": name, "state": "running"}),
            encoding="utf-8",
        )

    assert module._jobs_by_label(tmp_path / "heavy-jobs", ["same-task"]) == {}


def test_same_task_stop_command_resolves_to_pid_parent_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load_module()
    root = tmp_path / "heavy-jobs"
    for name, pid in (("first", 100), ("second", 200)):
        path = root / "same-task" / name
        path.mkdir(parents=True)
        (path / "job.json").write_text(
            json.dumps(
                {
                    "task_id": "same-task",
                    "name": name,
                    "label": f"com.msa.heavyjob.same-task.{name}",
                    "pid": pid,
                    "state": "running",
                }
            ),
            encoding="utf-8",
        )
    def parent(pid: int) -> int | None:
        return {300: 200}.get(pid)

    monkeypatch.setattr(module, "_process_parent", parent)

    job = module._job_for_process(root, "same-task", 300)

    assert job is not None and job["name"] == "second"


def test_read_only_lock_directory_falls_back_to_command_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    wait_for_slot = cast(Callable[..., Any], module.wait_for_slot)

    def deny_open(_path: Path) -> int:
        raise PermissionError("synthetic read-only lock directory")

    monkeypatch.setattr(module, "_open_lock_file", deny_open)
    output: list[str] = []
    lease = wait_for_slot(
        "read-only-fallback",
        directory=tmp_path / "readonly-locks",
        emit=output.append,
    )

    assert lease is None
    assert len(output) == 1
    assert "synthetic read-only lock directory" in output[0]
    assert "running without a slot" in output[0]

    invalid_lock_path = tmp_path / "not-a-directory"
    invalid_lock_path.write_text("synthetic blocker", encoding="utf-8")
    command = subprocess.run(
        [
            sys.executable,
            "-B",
            str(TOOL),
            "run",
            "--label",
            "fallback-command",
            "--",
            sys.executable,
            "-B",
            "-c",
            "print('FALLBACK_RAN')",
        ],
        env=_environment(invalid_lock_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert command.returncode == 0
    assert "running without a slot" in command.stderr
    assert command.stdout.endswith("FALLBACK_RAN\n")


def test_slot_polling_does_not_acquire_queue_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    lock_directory = tmp_path / "locks"
    lock_directory.mkdir()
    waiter_path = lock_directory / "wait-general-00000000000000000001-12345-abcdef123456.lock"
    waiter_path.touch()
    waiter_descriptor = os.open(waiter_path, os.O_RDWR)
    lease: Any | None = None

    def allocate_ticket(
        _directory: Path, _label: str, *, short: bool
    ) -> tuple[int, int, Path]:
        assert not short
        return 1, waiter_descriptor, waiter_path

    def reject_guard(_directory: Path, _name: str) -> int:
        raise AssertionError("slot polling must not wait for queue.guard")

    def remove_waiter(_directory: Path, path: Path, descriptor: int) -> None:
        os.close(descriptor)
        path.unlink(missing_ok=True)

    monkeypatch.setattr(module, "_allocate_ticket", allocate_ticket)
    monkeypatch.setattr(module, "_locked_descriptor", reject_guard)
    monkeypatch.setattr(module, "_remove_waiter", remove_waiter)
    try:
        lease = module.wait_for_slot(
            "poll-without-queue-guard",
            directory=lock_directory,
            capacity=1,
            respect_power=False,
            respect_memory=False,
        )
        assert lease is not None
        assert lease.lane == "general"
    finally:
        if lease is not None:
            lease.close()
        with suppress(OSError):
            os.close(waiter_descriptor)
        waiter_path.unlink(missing_ok=True)


def test_injected_clock_times_out_with_wait_reports_and_runs_unqueued(
    tmp_path: Path,
) -> None:
    lock_directory = tmp_path / "locks"
    owner = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(TOOL),
            "run",
            "--label",
            "current-owner",
            "--",
            sys.executable,
            "-B",
            "-c",
            "import sys; print('OWNER_READY', flush=True); sys.stdin.readline()",
        ],
        env=_environment(lock_directory, capacity=1),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    try:
        assert _read_line(owner) == "OWNER_READY"
        module = _load_module()
        wait_for_slot = cast(Callable[..., Any], module.wait_for_slot)
        now = [0.0]
        output: list[str] = []

        def injected_sleep(seconds: float) -> None:
            now[0] += seconds

        lease = wait_for_slot(
            "timed-out-waiter",
            directory=lock_directory,
            capacity=1,
            wait_seconds=60,
            report_seconds=30,
            poll_seconds=30,
            clock=lambda: now[0],
            sleeper=injected_sleep,
            emit=output.append,
        )
        assert lease is None
        assert any("elapsed=30s" in line for line in output)
        assert any("label=current-owner" in line for line in output)
        assert output[-1].startswith("WARNING: heavy-slot wait exceeded 60s")

        timeout_environment = _environment(lock_directory, capacity=1)
        timeout_environment["MSA_HEAVY_SLOT_WAIT_SECONDS"] = "0.02"
        timeout_result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(TOOL),
                "run",
                "--label",
                "cli-timeout",
                "--",
                sys.executable,
                "-B",
                "-c",
                "print('TIMEOUT_COMMAND_RAN')",
            ],
            env=timeout_environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert timeout_result.returncode == 0
        assert "wait exceeded 0.02s" in timeout_result.stderr
        assert timeout_result.stdout.endswith("TIMEOUT_COMMAND_RAN\n")
    finally:
        if owner.poll() is None:
            _write_line(owner)
            owner.wait(timeout=5)


def test_default_entry_wait_does_not_run_unqueued_after_thirty_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    wait_for_slot = cast(Callable[..., Any], module.wait_for_slot)
    available = [False]
    now = [0.0]
    output: list[str] = []

    def injected_try_lock(_descriptor: int) -> bool:
        return available[0]

    def injected_sleep(seconds: float) -> None:
        now[0] += seconds
        if now[0] >= 30 * 60 + 60:
            available[0] = True

    monkeypatch.setattr(module, "_try_lock", injected_try_lock)
    lease = wait_for_slot(
        "wait-beyond-thirty-minutes",
        directory=tmp_path / "locks",
        capacity=1,
        wait_seconds=None,
        report_seconds=5 * 60,
        poll_seconds=60,
        clock=lambda: now[0],
        sleeper=injected_sleep,
        emit=output.append,
    )

    assert lease is not None
    assert now[0] >= 30 * 60
    assert not any("running without a slot" in line for line in output)
    lease.close()


def test_pmset_parser_handles_battery_ac_missing_battery_and_bad_output() -> None:
    from lottolab.interfaces.cli import power_status

    parse_output = power_status.parse_pmset_battery_output
    assert (
        parse_output("Now drawing from 'Battery Power'\n-InternalBattery-0 39%; present: true")
        == power_status.PowerStatus(True, 39)
    )
    assert (
        parse_output("Now drawing from 'Battery Power'\n-InternalBattery-0 40%; present: true")
        == power_status.PowerStatus(True, 40)
    )
    assert (
        parse_output("Now drawing from 'AC Power'\n-InternalBattery-0 1%; present: true")
        == power_status.PowerStatus()
    )
    assert (
        parse_output("Now drawing from 'Battery Power'\n-InternalBattery-0 1%; present: false")
        == power_status.PowerStatus()
    )
    assert parse_output("pmset unavailable") == power_status.PowerStatus()


def test_power_reader_is_bounded_and_fails_open_on_unavailable_state() -> None:
    from lottolab.interfaces.cli import power_status

    read_power_status = power_status.read_power_status
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def battery_runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command,
            0,
            "Now drawing from 'Battery Power'\n-InternalBattery-0 39%; present: true",
            "",
        )

    status = read_power_status(platform="darwin", environment={}, runner=battery_runner)
    assert status == power_status.PowerStatus(True, 39)
    assert calls[0][0] == ["pmset", "-g", "batt"]
    assert calls[0][1]["timeout"] == 2

    def timed_out(_command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(["pmset", "-g", "batt"], 2)

    assert (
        read_power_status(platform="darwin", environment={}, runner=timed_out)
        == power_status.PowerStatus()
    )
    assert (
        read_power_status(platform="linux", environment={}, runner=battery_runner)
        == power_status.PowerStatus()
    )
    assert (
        read_power_status(platform="darwin", environment={"CI": "true"}, runner=battery_runner)
        == power_status.PowerStatus()
    )


def test_power_wait_polls_once_per_minute_and_starts_after_ac_within_sixty_seconds() -> None:
    from lottolab.interfaces.cli import power_status

    wait_for_power = power_status.wait_until_power_available
    now = [0.0]
    reads = [0]
    output: list[str] = []

    def reader() -> Any:
        reads[0] += 1
        if reads[0] <= 2:
            return power_status.PowerStatus(True, 39)
        return power_status.PowerStatus()

    def sleeper(seconds: float) -> None:
        now[0] += seconds

    status = wait_for_power(
        reader,
        sleeper=sleeper,
        clock=lambda: now[0],
        emit=output.append,
        poll_seconds=60,
    )

    assert status == power_status.PowerStatus()
    assert reads[0] == 3
    assert now[0] == 120
    assert len(output) == 1
    assert "battery=39%" in output[0]


def test_power_wait_reports_every_five_minutes_and_forty_percent_runs() -> None:
    from lottolab.interfaces.cli import power_status

    wait_for_power = power_status.wait_until_power_available
    now = [0.0]
    reads = [0]
    output: list[str] = []

    def plugged_at_six_minutes() -> Any:
        reads[0] += 1
        return (
            power_status.PowerStatus(True, 39)
            if reads[0] <= 6
            else power_status.PowerStatus()
        )

    def sleeper(seconds: float) -> None:
        now[0] += seconds

    wait_for_power(
        plugged_at_six_minutes,
        sleeper=sleeper,
        clock=lambda: now[0],
        emit=output.append,
        poll_seconds=60,
    )
    assert len(output) == 2
    assert "elapsed=300s" in output[1]
    assert wait_for_power(
        lambda: power_status.PowerStatus(True, 40),
        sleeper=lambda _seconds: pytest.fail("40% battery must not wait"),
        clock=lambda: 0.0,
        emit=output.append,
    ) == power_status.PowerStatus(True, 40)
    assert wait_for_power(
        lambda: power_status.PowerStatus(False, 1),
        sleeper=lambda _seconds: pytest.fail("AC power must not wait at 1%"),
        clock=lambda: 0.0,
        emit=output.append,
    ) == power_status.PowerStatus(False, 1)


def test_owner_confirmation_warning_is_stderr_only_below_forty_percent(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from lottolab.interfaces.cli import power_status

    assert power_status.warn_before_owner_confirmation(
        status_reader=lambda: power_status.PowerStatus(True, 39)
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "POWER_REMINDER battery=39%; connect power before confirming this operation\n"
    )

    assert not power_status.warn_before_owner_confirmation(
        status_reader=lambda: power_status.PowerStatus(True, 40)
    )
    assert capsys.readouterr().err == ""
