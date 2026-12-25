"""Fail-open memory status used by local heavy-work entry points (read-only)."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

LOW_MEMORY_PERCENT = 20
CRITICAL_MEMORY_PERCENT = 10

_SYSCTL_NAME = b"kern.memorystatus_level"
_UNIT_BYTES = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


@dataclass(frozen=True)
class MemoryStatus:
    """Available memory as a percentage of physical memory.

    ``percentage`` is ``None`` when the gate must not apply. A non-empty
    ``reason`` says why the value could not be read.
    """

    percentage: int | None = None
    reason: str | None = None

    @property
    def is_low(self) -> bool:
        return self.percentage is not None and self.percentage < LOW_MEMORY_PERCENT

    @property
    def is_critical(self) -> bool:
        return self.percentage is not None and self.percentage < CRITICAL_MEMORY_PERCENT


@dataclass(frozen=True)
class ProgramMemory:
    """Footprint (compressed memory included) summed per program name."""

    name: str
    megabytes: int


def _read_memorystatus_level() -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    value = ctypes.c_int()
    size = ctypes.c_size_t(ctypes.sizeof(value))
    result = libc.sysctlbyname(
        _SYSCTL_NAME, ctypes.byref(value), ctypes.byref(size), None, ctypes.c_size_t(0)
    )
    if result != 0:
        raise OSError(ctypes.get_errno(), "sysctlbyname kern.memorystatus_level failed")
    return value.value


def _testing_status(environment: Mapping[str, str]) -> MemoryStatus:
    """Synthetic readings for tests; no value means ample memory."""

    value = environment.get("MSA_HEAVY_SLOT_TEST_MEMORY_PERCENT")
    file_name = environment.get("MSA_HEAVY_SLOT_TEST_MEMORY_FILE")
    if file_name:
        try:
            value = Path(file_name).read_text(encoding="utf-8").strip()
        except OSError:
            value = "unavailable"
    if value is None:
        return MemoryStatus()
    try:
        return MemoryStatus(percentage=int(value))
    except ValueError:
        return MemoryStatus(reason="synthetic reading unavailable")


def read_memory_status(
    *,
    platform: str | None = None,
    environment: Mapping[str, str] | None = None,
    reader: Callable[[], int] | None = None,
) -> MemoryStatus:
    """Read ``kern.memorystatus_level`` in-process and fail open when unavailable.

    A supplied reader is an explicit test seam. Ordinary pytest and CI calls do
    not read host memory state.
    """

    selected_environment = os.environ if environment is None else environment
    selected_platform = sys.platform if platform is None else platform
    if selected_environment.get("MSA_HEAVY_SLOT_TESTING") == "1" and reader is None:
        return _testing_status(selected_environment)
    if selected_environment.get("CI", "").strip().casefold() not in ("", "0", "false", "no", "off"):
        return MemoryStatus(reason="running in CI")
    if selected_platform != "darwin":
        return MemoryStatus(reason=f"unsupported platform {selected_platform}")
    if reader is None and (
        "PYTEST_CURRENT_TEST" in selected_environment or "pytest" in sys.modules
    ):
        return MemoryStatus(reason="running under pytest")

    selected_reader = _read_memorystatus_level if reader is None else reader
    try:
        value = selected_reader()
    except (OSError, AttributeError, ValueError) as exc:
        return MemoryStatus(reason=str(exc) or type(exc).__name__)
    if not 0 <= value <= 100:
        return MemoryStatus(reason=f"value out of range: {value}")
    return MemoryStatus(percentage=value)


def parse_top_memory(output: str) -> list[tuple[int, int]]:
    """Parse ``top -l 1 -stats pid,mem`` rows into ``(pid, bytes)``."""

    rows: list[tuple[int, int]] = []
    in_table = False
    for line in output.splitlines():
        fields = line.split()
        if fields[:2] == ["PID", "MEM"]:
            in_table = True
            continue
        if not in_table or len(fields) < 2:
            continue
        size = re.fullmatch(r"(\d+(?:\.\d+)?)([BKMGT])[+-]?", fields[1])
        if fields[0].isdigit() and size is not None:
            rows.append((int(fields[0]), int(float(size[1]) * _UNIT_BYTES[size[2]])))
    return rows


def _process_names(pids: list[int]) -> dict[int, str]:
    """Return executable names only (never arguments)."""

    names: dict[int, str] = {}
    try:
        library = ctypes.CDLL("/usr/lib/libproc.dylib")
        buffer = ctypes.create_string_buffer(256)
        for pid in pids:
            if library.proc_name(pid, buffer, ctypes.sizeof(buffer)) > 0:
                names[pid] = buffer.value.decode("utf-8", errors="replace")
    except (OSError, AttributeError):
        pass
    if len(names) == len(pids):
        return names
    # proc_name is empty for other users' processes; ucomm has the executable name.
    try:
        result = subprocess.run(
            ["/bin/ps", "-axo", "pid=,ucomm="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return names
    for line in result.stdout.splitlines():
        pid_text, _, name = line.strip().partition(" ")
        if pid_text.isdigit() and name.strip():
            names.setdefault(int(pid_text), name.strip())
    return names


def read_top_programs(
    limit: int = 10,
    *,
    environment: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    name_reader: Callable[[list[int]], dict[int, str]] = _process_names,
) -> list[ProgramMemory]:
    """Return the largest programs by footprint, or ``[]`` when unavailable."""

    selected_environment = os.environ if environment is None else environment
    if runner is None and (
        selected_environment.get("MSA_HEAVY_SLOT_TESTING") == "1"
        or "PYTEST_CURRENT_TEST" in selected_environment
        or "pytest" in sys.modules
    ):
        return []
    command_runner = subprocess.run if runner is None else runner
    try:
        result = command_runner(
            ["/usr/bin/top", "-l", "1", "-o", "mem", "-stats", "pid,mem"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, TimeoutError):
        return []
    if result.returncode != 0:
        return []
    rows = parse_top_memory(result.stdout)
    names = name_reader([pid for pid, _ in rows])
    totals: dict[str, int] = {}
    for pid, size in rows:
        name = names.get(pid, "unknown")
        totals[name] = totals.get(name, 0) + size
    largest = sorted(totals.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return [ProgramMemory(name, size // 1024**2) for name, size in largest]
