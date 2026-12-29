"""Memory gate of the heavy-slot queue; every reading here is synthetic."""

from __future__ import annotations

import importlib.util
import json
import os
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, cast

import pytest

from lottolab.interfaces.cli import memory_status
from lottolab.interfaces.cli.memory_status import DiskSwapStatus, MemoryStatus, ProgramMemory

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "msa_heavy_slot.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("msa_heavy_slot_memory_tested", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _environment(tmp_path: Path, memory_file: Path, *, wait_seconds: str = "") -> dict[str, str]:
    (tmp_path / "guard").mkdir(exist_ok=True)
    environment = os.environ.copy()
    for key in (
        "CI",
        "PYTEST_CURRENT_TEST",
        "MSA_HEAVY_SLOT_HELD",
        "MSA_HEAVY_SLOT_ATTEMPTED",
        "MSA_HEAVY_SLOT_WAIT_SECONDS",
    ):
        environment.pop(key, None)
    environment.update(
        {
            "MSA_HEAVY_SLOT_DIR": str(tmp_path / "locks"),
            "MSA_HEAVY_SLOT_COUNT": "1",
            "MSA_HEAVY_SLOT_POLL_SECONDS": "0.01",
            "MSA_HEAVY_SLOT_REPORT_SECONDS": "600",
            "MSA_HEAVY_SLOT_GUARD_ROOT": str(tmp_path / "guard"),
            "MSA_HEAVY_SLOT_TESTING": "1",
            "MSA_HEAVY_SLOT_TEST_POWER_STATE": "ac",
            "MSA_HEAVY_SLOT_TEST_MEMORY_FILE": str(memory_file),
            "MSA_HEAVY_SLOT_TEST_MEMORY_POLL_SECONDS": "0.05",
        }
    )
    if wait_seconds:
        environment["MSA_HEAVY_SLOT_WAIT_SECONDS"] = wait_seconds
    return environment


def _set_memory(memory_file: Path, value: str) -> None:
    temporary = memory_file.with_suffix(".tmp")
    temporary.write_text(value, encoding="utf-8")
    temporary.replace(memory_file)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.on_sleep: Callable[[float], None] = lambda _now: None

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.on_sleep(self.now)


@contextmanager
def _busy_slot(
    directory: Path, number: int = 1, lane: str = "general"
) -> Generator[Callable[[], None]]:
    """Hold a slot from another process, as running heavy work would."""

    directory.mkdir(parents=True, exist_ok=True)
    slot_name = f"short-slot-{number}.lock" if lane == "short" else f"slot-{number}.lock"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            "import fcntl, json, os, sys\n"
            "d = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o666)\n"
            "fcntl.lockf(d, fcntl.LOCK_EX)\n"
            f"state = {{'label': 'running-work', 'pid': os.getpid(), 'lane': {lane!r}}}\n"
            "os.write(d, json.dumps(state).encode())\n"
            "print('HELD', flush=True)\n"
            "sys.stdin.readline()\n",
            str(directory / slot_name),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "HELD\n"
        def release() -> None:
            if holder.stdin is not None:
                holder.stdin.write("release\n")
                holder.stdin.flush()
            holder.wait(timeout=5)
        yield release
    finally:
        holder.kill()
        holder.wait()


def _events(directory: Path) -> list[dict[str, Any]]:
    path = directory / "memory-events.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _no_leftovers(directory: Path) -> None:
    assert list(directory.glob("wait-*.lock")) == []


def _acquire(
    module: Any,
    directory: Path,
    clock: _Clock,
    reader: Callable[[], MemoryStatus],
    output: list[str],
    **overrides: Any,
) -> Any:
    arguments: dict[str, Any] = {
        "directory": directory,
        "capacity": 3,
        "wait_seconds": None,
        "report_seconds": 10**9,
        "poll_seconds": 1,
        "respect_memory": True,
        "memory_reader": reader,
        "disk_swap_reader": lambda: DiskSwapStatus(10 * 1024**3, 0, 2 * 1024**3, 1024**3),
        "program_reader": lambda: [
            ProgramMemory(f"program-{index}", 100 - index) for index in range(12)
        ],
        "memory_limit_seconds": 100,
        "clock": clock,
        "sleeper": clock.sleep,
        "emit": output.append,
    }
    arguments.update(overrides)
    return module.wait_for_slot("memory-waiter", **arguments)


def test_ample_memory_runs_silently_without_an_event(tmp_path: Path) -> None:
    module = _load_module()
    output: list[str] = []
    with _busy_slot(tmp_path):
        clock = _Clock()
        lease = _acquire(module, tmp_path, clock, lambda: MemoryStatus(25), output)
    assert lease is not None and lease.slot_number == 2
    lease.close()
    assert (clock.now, output, _events(tmp_path)) == (0.0, [], [])


def test_swap_reader_parses_values_and_fails_open_on_corrupt_values(tmp_path: Path) -> None:
    assert memory_status.parse_swapusage(
        "vm.swapusage: total = 8.00G used = 7.00G free = 1.00G"
    ) == (8 * 1024**3, 7 * 1024**3)
    assert memory_status.parse_swapusage("vm.swapusage: total = 1G used = 2G free = 0G") is None
    good = memory_status.read_disk_swap_status(
        tmp_path, reserved_bytes=2, platform="darwin", swap_reader=lambda: (10, 6)
    )
    assert good.effective_free_bytes == good.free_bytes - 2  # type: ignore[operator]
    broken = memory_status.read_disk_swap_status(
        tmp_path, platform="darwin", swap_reader=lambda: (1, 2)
    )
    assert broken.reason and broken.swap_used_bytes is None

    def failed_swap_reading() -> tuple[int, int]:
        raise OSError("synthetic sysctl failure")

    failed = memory_status.read_disk_swap_status(
        tmp_path, platform="darwin", swap_reader=failed_swap_reading
    )
    assert failed.reason and failed.effective_free_bytes is not None


def test_swapusage_binary_struct_parser_uses_real_xsw_layout() -> None:
    raw = struct.pack("@QQQII", 10 * 1024**3, 3 * 1024**3, 7 * 1024**3, 4096, 1)
    parser_name = "parse_swapusage_bytes"
    parser = cast(Callable[[bytes], tuple[int, int]], getattr(memory_status, parser_name))
    assert parser(raw) == (10 * 1024**3, 7 * 1024**3)
    with pytest.raises(ValueError, match="size"):
        parser(raw[:-1])


def test_low_memory_with_idle_queue_grants_one_and_records_it(tmp_path: Path) -> None:
    module = _load_module()
    output: list[str] = []
    clock = _Clock()
    lease = _acquire(module, tmp_path, clock, lambda: MemoryStatus(15), output)
    assert lease is not None and clock.now == 0.0 and output == []
    lease.close()
    (event,) = _events(tmp_path)
    assert (event["event"], event["available_percent"], event["active"]) == ("granted", 15, [])
    assert [item["name"] for item in event["programs"]] == [f"program-{i}" for i in range(10)]
    assert set(event["programs"][0]) == {"name", "mb"}


@pytest.mark.parametrize(("percentage", "busy"), [(15, True), (5, True), (5, False)])
def test_low_memory_holds_new_work_until_the_limit(
    tmp_path: Path, percentage: int, busy: bool
) -> None:
    module = _load_module()
    output: list[str] = []
    clock = _Clock()
    context = _busy_slot(tmp_path) if busy else nullcontext()
    with context, pytest.raises(module.MemoryWaitExceeded):
        _acquire(
            module,
            tmp_path,
            clock,
            lambda: MemoryStatus(percentage),
            output,
            wait_seconds=1,
        )
    assert clock.now >= 100
    _no_leftovers(tmp_path)
    assert not any("running without a slot" in line for line in output)
    assert output[0].startswith(f"MEMORY_WAIT available={percentage}%")
    assert "program-4" in output[0] and "program-5" not in output[0]
    assert [event["event"] for event in _events(tmp_path)] == ["waiting", "gave_up"]
    assert _events(tmp_path)[0]["active"] == (["running-work"] if busy else [])


def test_low_memory_counts_busy_short_slot_before_granting_work(tmp_path: Path) -> None:
    module = _load_module()
    output: list[str] = []
    clock = _Clock()
    with _busy_slot(tmp_path, lane="short"), pytest.raises(module.MemoryWaitExceeded):
        _acquire(
            module,
            tmp_path,
            clock,
            lambda: MemoryStatus(15),
            output,
            wait_seconds=1,
        )
    assert clock.now >= 100
    assert _events(tmp_path)[0]["active"] == ["running-work"]


def test_unreadable_memory_keeps_current_behaviour_with_one_note(tmp_path: Path) -> None:
    module = _load_module()
    output: list[str] = []
    with _busy_slot(tmp_path):
        clock = _Clock()
        lease = _acquire(
            module, tmp_path, clock, lambda: MemoryStatus(reason="synthetic failure"), output
        )
    assert lease is not None and lease.slot_number == 2
    lease.close()
    assert output == ["MEMORY_GATE unavailable: synthetic failure; continuing without it"]


def test_recovered_memory_grants_the_slot_and_reads_every_five_seconds(tmp_path: Path) -> None:
    module = _load_module()
    output: list[str] = []
    clock = _Clock()
    read_times: list[float] = []

    def reader() -> MemoryStatus:
        read_times.append(clock.now)
        return MemoryStatus(5 if clock.now < 12 else 25)

    lease = _acquire(module, tmp_path, clock, reader, output, wait_seconds=1, poll_seconds=0.5)
    assert lease is not None
    lease.close()
    assert read_times == [0.0, 5.0, 10.0, 15.0]
    assert clock.now == 15.0
    assert not any("running without a slot" in line for line in output)
    _no_leftovers(tmp_path)


def test_report_and_event_repeat_every_five_minutes(tmp_path: Path) -> None:
    module = _load_module()
    output: list[str] = []
    clock = _Clock()
    lease = _acquire(
        module,
        tmp_path,
        clock,
        lambda: MemoryStatus(5 if clock.now < 700 else 25),
        output,
        memory_limit_seconds=None,
    )
    assert lease is not None
    lease.close()
    assert [line.split("elapsed=")[1].split("s")[0] for line in output] == ["0", "300", "600"]
    assert [event["event"] for event in _events(tmp_path)] == ["waiting"] * 3


def test_event_log_keeps_the_newer_half(tmp_path: Path) -> None:
    module = _load_module()
    path = tmp_path / "memory-events.jsonl"
    path.write_text(
        "".join(json.dumps({"old": i, "pad": "x" * 1000}) + "\n" for i in range(1100)),
        encoding="utf-8",
    )
    module.record_memory_event(
        tmp_path, event="waiting", percentage=5, active=[], programs=[], emit=print
    )
    events = _events(tmp_path)
    assert path.stat().st_size <= 1024 * 1024
    assert events[0]["old"] > 400 and events[-1]["event"] == "waiting"
    assert events[-2]["old"] == 1099


def test_disk_pressure_gate_holds_general_and_short_work_but_grants_when_idle(
    tmp_path: Path,
) -> None:
    module = _load_module()
    def pressure() -> DiskSwapStatus:
        return DiskSwapStatus(int(3.9 * 1024**3), int(0.2 * 1024**3), 8 * 1024**3, 7 * 1024**3)
    for lane in ("general", "short"):
        output: list[str] = []
        clock = _Clock()
        directory = tmp_path / lane
        with _busy_slot(directory), pytest.raises(module.DiskPressureWaitExceeded):
            _acquire(
                module, directory, clock, lambda: MemoryStatus(80), output,
                disk_swap_reader=pressure, short=lane == "short",
                memory_limit_seconds=3, poll_seconds=1,
            )
        assert any(line.startswith("DISK_SWAP_WAIT") for line in output)
        assert any(event["event"] == "disk_swap_waiting" for event in _events(directory))

    idle: list[str] = []
    lease = _acquire(module, tmp_path / "idle", _Clock(), lambda: MemoryStatus(80), idle,
                     disk_swap_reader=pressure)
    assert lease is not None
    lease.close()


def test_disk_pressure_clears_with_hysteresis_and_allows_waiter(tmp_path: Path) -> None:
    module = _load_module()
    clock = _Clock()
    values = [
        DiskSwapStatus(3 * 1024**3, 0, 8 * 1024**3, 7 * 1024**3),
        DiskSwapStatus(6 * 1024**3, 0, 8 * 1024**3, 7 * 1024**3),
        DiskSwapStatus(6 * 1024**3, 0, 8 * 1024**3, 7 * 1024**3),
    ]
    reads = 0

    def reader() -> DiskSwapStatus:
        nonlocal reads
        result = values[min(reads, len(values) - 1)]
        reads += 1
        return result

    output: list[str] = []
    with _busy_slot(tmp_path) as release:
        def release_at(deadline: float) -> None:
            if deadline >= 6:
                release()
        clock.on_sleep = release_at
        lease = _acquire(module, tmp_path, clock, lambda: MemoryStatus(80), output,
                         disk_swap_reader=reader, poll_seconds=1, memory_poll_seconds=2)
    assert lease is not None
    lease.close()
    assert reads >= 2
    assert any("threshold<4.0GiB" in line for line in output)


def test_incident_replay_selected_floor_holds_at_3_9_and_recovers_at_6_gib(tmp_path: Path) -> None:
    module = _load_module()
    assert module.DISK_PRESSURE_CANDIDATE_GIB == (2.0, 3.0, 4.0)
    assert module.SWAP_GROWTH_CANDIDATE_GIB == (0.25, 0.5, 1.0)
    observed = (8.4, 6.0, 3.9)
    assert [free < floor for floor in module.DISK_PRESSURE_CANDIDATE_GIB for free in observed] == [
        False, False, False, False, False, False, False, False, True
    ]
    historical_memory_percent = (44, 33, 33)
    assert all(percent >= 20 for percent in historical_memory_percent)
    output: list[str] = []
    clock = _Clock()
    state = [DiskSwapStatus(int(3.9 * 1024**3), 0, 8 * 1024**3, 7 * 1024**3)]
    with _busy_slot(tmp_path) as release:
        def reader() -> DiskSwapStatus:
            return state[0]
        def recover(deadline: float) -> None:
            if deadline >= 3:
                state[0] = DiskSwapStatus(6 * 1024**3, 0, 8 * 1024**3, 7 * 1024**3)
                release()
        clock.on_sleep = recover
        lease = _acquire(module, tmp_path, clock, lambda: MemoryStatus(80), output,
                         disk_swap_reader=reader, poll_seconds=1, memory_poll_seconds=1)
    assert lease is not None and clock.now >= 3
    lease.close()
    assert any(line.startswith("DISK_SWAP_WAIT") for line in output)


def test_pressure_hysteresis_avoids_switching_near_entry_floor() -> None:
    module = _load_module()
    active = False
    switches = 0
    for index in range(50):
        free = (3.95 if index % 2 == 0 else 4.05) * 1024**3
        next_active = module.disk_pressure_active(active, int(free), 0)
        switches += next_active != active
        active = next_active
    assert switches == 1
    assert active


def test_swap_growth_can_trigger_pressure_and_own_reservation_is_excluded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    assert module.disk_pressure_active(False, 8 * 1024**3, int(0.6 * 1024**3))

    from datetime import datetime, timedelta

    active = (datetime.now().astimezone() + timedelta(hours=1)).isoformat()
    created = (datetime.now().astimezone() - timedelta(minutes=1)).isoformat()

    def fake_leases(_root: Path) -> list[dict[str, object]]:
        return [
            {
                "code": "own", "need_gib": 3.0, "pid": os.getpid(),
                "created_at": created, "expires_at": active,
            },
            {
                "code": "batch-import", "need_gib": 2.25, "pid": os.getpid(),
                "created_at": created, "expires_at": active,
            },
        ]

    def fake_states(
        leases: list[dict[str, object]], _now: object, _root: Path
    ) -> list[tuple[object, object]]:
        return [
            (leases[0], module.msa_space_lease.LeaseParticipation(True, "PID_ALIVE", "ACTIVE")),
            (leases[1], module.msa_space_lease.LeaseParticipation(True, "PID_ALIVE", "ACTIVE")),
        ]

    monkeypatch.setattr(
        module.msa_space_lease,
        "_read_leases",
        cast(Callable[[Path], list[dict[str, object]]], fake_leases),
    )
    monkeypatch.setattr(module.msa_space_lease, "_lease_states", fake_states)
    seen: list[int] = []

    def fake_disk_reader(_path: Path, *, reserved_bytes: int) -> DiskSwapStatus:
        seen.append(reserved_bytes)
        return DiskSwapStatus(10 * 1024**3, reserved_bytes, 8 * 1024**3, 2 * 1024**3)

    monkeypatch.setattr(
        module, "read_disk_swap_status",
        cast(Callable[..., DiskSwapStatus], fake_disk_reader),
    )
    result = module.read_queue_disk_swap_status(own_reservation_code="own")
    assert result.reserved_bytes == 2_415_919_104
    assert seen == [2_415_919_104]


def test_reservation_snapshot_drops_expired_and_gone_leases_without_mtime_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_module()
    lease_root = tmp_path / "leases"
    lease_root.mkdir()
    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(lease_root))
    created = "2026-12-29T10:00:00+08:00"
    expires = "2026-12-30T10:00:00+08:00"
    leases: list[dict[str, object]] = [
        {"code": "mine", "need_gib": 3.0, "pid": 1, "created_at": created, "expires_at": expires},
        {"code": "live", "need_gib": 2.0, "pid": 2, "created_at": created, "expires_at": expires},
        {
            "code": "expired", "need_gib": 50.0, "pid": 3,
            "created_at": created, "expires_at": expires,
        },
        {"code": "gone", "need_gib": 10.0, "pid": 4, "created_at": created, "expires_at": expires},
    ]
    phases = ["before-expiry", "after-expiry"]

    def fake_states(
        current: list[dict[str, object]], _now: object, _root: Path
    ) -> list[tuple[object, object]]:
        phase = phases.pop(0)
        counted = {"mine", "live"} if phase == "before-expiry" else {"mine"}
        return [
            (
                lease,
                module.msa_space_lease.LeaseParticipation(
                    lease["code"] in counted,
                    "PID_ALIVE" if lease["code"] in counted else "EXPIRED_OR_GONE",
                    "ACTIVE" if lease["code"] in counted else "IGNORED",
                ),
            )
            for lease in current
        ]

    def fake_leases(_root: Path) -> list[dict[str, object]]:
        return leases

    def fake_disk_reader(_path: Path, *, reserved_bytes: int) -> DiskSwapStatus:
        return DiskSwapStatus(20 * 1024**3, reserved_bytes, 8, 4)

    monkeypatch.setattr(
        module.msa_space_lease, "_read_leases", cast(Any, fake_leases)
    )
    monkeypatch.setattr(module.msa_space_lease, "_lease_states", fake_states)
    monkeypatch.setattr(module, "read_disk_swap_status", fake_disk_reader)
    root_mtime = lease_root.stat().st_mtime_ns

    before = module.read_queue_disk_swap_status(own_reservation_code="mine")
    after = module.read_queue_disk_swap_status(own_reservation_code="mine")

    assert lease_root.stat().st_mtime_ns == root_mtime
    assert before.reserved_bytes == 2 * 1024**3
    assert after.reserved_bytes == 0
    assert before.reason is after.reason is None


def test_active_import_state_is_only_added_when_its_lease_is_missing(tmp_path: Path) -> None:
    module = _load_module()
    runs = tmp_path / "runs" / ("a" * 32)
    runs.mkdir(parents=True)
    state = {
        "run_id": "a" * 32,
        "phase": "WAITING_SPACE",
        "pid": os.getpid(),
        "space_wait": {"required_bytes": 1234},
    }
    (runs / "state.json").write_text(json.dumps(state), encoding="utf-8")
    queue_root = tmp_path
    assert module._active_import_unleased_bytes(queue_root, set()) == 1234
    assert module._active_import_unleased_bytes(
        queue_root, {f"msa-import-queue-{os.getpid()}"}
    ) == 0


@pytest.mark.parametrize("wait_forever", [False, True])
def test_cli_exit_75_at_the_limit_only_without_wait_forever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait_forever: bool
) -> None:
    module = _load_module()
    ran: list[list[str]] = []
    memory = ["5"]

    def reader() -> MemoryStatus:
        return MemoryStatus(int(memory[0]))

    for key in (
        "CI",
        "MSA_HEAVY_SLOT_HELD",
        "MSA_HEAVY_SLOT_ATTEMPTED",
        "MSA_HEAVY_SLOT_TESTING",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MSA_HEAVY_SLOT_TESTING", "1")
    monkeypatch.setenv("MSA_HEAVY_SLOT_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("MSA_HEAVY_SLOT_GUARD_ROOT", str(tmp_path / "guard"))
    monkeypatch.setenv("MSA_HEAVY_SLOT_WAIT_SECONDS", "0.01")
    monkeypatch.setenv("MSA_HEAVY_SLOT_POLL_SECONDS", "0.01")
    monkeypatch.setattr(module, "DEFAULT_MEMORY_LIMIT_SECONDS", 0.2)
    monkeypatch.setattr(module, "_memory_poll_seconds", lambda: 0.01)
    monkeypatch.setattr(module, "read_memory_status", reader)

    def record_exec(command: list[str], *, slot_held: bool) -> None:
        ran.append(list(command))

    monkeypatch.setattr(module, "_exec_command", record_exec)
    real_sleep = time.sleep
    started = time.monotonic()

    def sleeper(seconds: float) -> None:
        if time.monotonic() - started > 0.6:
            memory[0] = "25"
        real_sleep(seconds)

    original = module.wait_for_slot

    def wait_with_sleeper(label: str, **arguments: Any) -> Any:
        return original(label, sleeper=sleeper, **arguments)

    monkeypatch.setattr(module, "wait_for_slot", wait_with_sleeper)
    rc = module.main(["run", "--label", "limit", *(["--wait-forever"] * wait_forever), "--", "x"])

    if wait_forever:
        assert (rc, ran) == (0, [["x"]])
        assert time.monotonic() - started > 0.6
    else:
        assert (rc, ran) == (75, [])
    _no_leftovers(tmp_path / "locks")


def _spawn(tmp_path: Path, memory_file: Path, label: str, **options: str) -> subprocess.Popen[str]:
    order = tmp_path / "order.txt"
    return subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(TOOL),
            "run",
            "--label",
            label,
            "--",
            sys.executable,
            "-B",
            "-c",
            f"with open({str(order)!r}, 'a') as f: f.write({label!r} + '\\n')",
        ],
        env=_environment(tmp_path, memory_file, **options),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_until_held(process: subprocess.Popen[str]) -> None:
    assert process.stderr is not None
    line = process.stderr.readline()
    assert line.startswith("MEMORY_WAIT "), line


def test_cli_low_memory_outlasts_the_ordinary_timeout(tmp_path: Path) -> None:
    memory_file = tmp_path / "memory"
    _set_memory(memory_file, "5")
    process = _spawn(tmp_path, memory_file, "held", wait_seconds="1")
    try:
        _wait_until_held(process)
        time.sleep(2.0)
        assert process.poll() is None, "low memory let the ordinary timeout run the command"
        assert not (tmp_path / "order.txt").exists()
        _set_memory(memory_file, "25")
        _, stderr = process.communicate(timeout=20)
        assert process.returncode == 0, stderr
        assert "running without a slot" not in stderr
        assert (tmp_path / "order.txt").read_text() == "held\n"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_cli_fifo_order_survives_low_memory_and_a_killed_waiter(tmp_path: Path) -> None:
    memory_file = tmp_path / "memory"
    _set_memory(memory_file, "5")
    processes: list[subprocess.Popen[str]] = []
    try:
        for label in ("doomed", "first", "second", "third"):
            processes.append(_spawn(tmp_path, memory_file, label))
            _wait_until_held(processes[-1])
        processes[0].kill()
        processes[0].wait()
        assert not (tmp_path / "order.txt").exists()
        _set_memory(memory_file, "25")
        for process in processes[1:]:
            _, stderr = process.communicate(timeout=20)
            assert process.returncode == 0, stderr
        assert (tmp_path / "order.txt").read_text().split() == ["first", "second", "third"]
        _no_leftovers(tmp_path / "locks")
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_memory_reader_fails_open_and_needs_no_subprocess() -> None:
    read = memory_status.read_memory_status
    assert read(platform="darwin", environment={}, reader=lambda: 33) == MemoryStatus(33)
    assert read(platform="linux", environment={}, reader=lambda: 33).percentage is None
    assert read(platform="darwin", environment={"CI": "1"}, reader=lambda: 33).reason

    def broken() -> int:
        raise OSError("synthetic sysctl failure")

    assert read(platform="darwin", environment={}, reader=broken) == MemoryStatus(
        reason="synthetic sysctl failure"
    )
    assert read(platform="darwin", environment={}, reader=lambda: 101).percentage is None


def test_top_programs_are_summed_by_name_with_compressed_footprint() -> None:
    output = (
        "Processes: 3 total\nPhysMem: 15G used\n\nPID    MEM  \n"
        "10     2G+\n11     512M\n12     1536M-\n13     900K\n"
    )
    assert memory_status.parse_top_memory("no table") == []

    def runner(command: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        assert command[:3] == ["/usr/bin/top", "-l", "1"]
        return subprocess.CompletedProcess(command, 0, output, "")

    programs = memory_status.read_top_programs(
        2,
        environment={},
        runner=runner,
        name_reader=lambda _pids: {10: "Python", 11: "Python", 12: "codex", 13: "tiny"},
    )
    assert programs == [ProgramMemory("Python", 2560), ProgramMemory("codex", 1536)]

    def failing(command: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(command, 10)

    assert memory_status.read_top_programs(environment={}, runner=failing) == []


def test_busy_probe_never_unlocks_the_granted_slot(tmp_path: Path) -> None:
    module = _load_module()
    clock = _Clock()
    lease = _acquire(module, tmp_path, clock, lambda: MemoryStatus(15), [])
    assert lease is not None
    probe = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import fcntl, os, sys\n"
            "d = os.open(sys.argv[1], os.O_RDWR)\n"
            "fcntl.lockf(d, fcntl.LOCK_EX | fcntl.LOCK_NB)\n",
            str(tmp_path / f"slot-{lease.slot_number}.lock"),
        ],
        capture_output=True,
        check=False,
    )
    lease.close()
    assert probe.returncode != 0
