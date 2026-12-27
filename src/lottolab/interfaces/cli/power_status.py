"""Read local power state for CLI work scheduling."""

from __future__ import annotations

import builtins
import os
import re
import subprocess
import sys
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass


@dataclass(frozen=True)
class PowerStatus:
    """The parsed power source and battery percentage, when available."""

    on_battery: bool = False
    percentage: int | None = None

    @property
    def is_low_battery(self) -> bool:
        return self.on_battery and self.percentage is not None and self.percentage < 40


def parse_pmset_battery_output(output: str) -> PowerStatus:
    """Parse ``pmset -g batt`` output; unknown or absent battery means normal power."""

    source = re.search(r"Now drawing from ['\"]([^'\"]+)['\"]", output, re.IGNORECASE)
    if source is None or source.group(1).casefold() != "battery power":
        return PowerStatus()

    for line in output.splitlines():
        if "internalbattery" not in line.casefold():
            continue
        present = re.search(r"\bpresent:\s*(true|false)\b", line, re.IGNORECASE)
        if present is not None and present.group(1).casefold() == "false":
            return PowerStatus()
        percentage = re.search(r"\b(\d{1,3})%", line)
        if percentage is not None:
            value = int(percentage.group(1))
            if 0 <= value <= 100:
                return PowerStatus(on_battery=True, percentage=value)
    return PowerStatus()


def read_power_status(
    *,
    platform: str | None = None,
    environment: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> PowerStatus:
    """Read power state with a two-second bound and fail open when unavailable.

    A supplied runner is an explicit test seam. Ordinary pytest and CI calls do
    not invoke ``pmset`` or read host power state.
    """

    selected_environment = os.environ if environment is None else environment
    selected_platform = sys.platform if platform is None else platform
    if selected_environment.get("CI", "").strip().casefold() not in ("", "0", "false", "no", "off"):
        return PowerStatus()
    if selected_platform != "darwin":
        return PowerStatus()
    if runner is None and (
        "PYTEST_CURRENT_TEST" in selected_environment or "pytest" in sys.modules
    ):
        return PowerStatus()
    if selected_environment.get("MSA_HEAVY_SLOT_TESTING") == "1":
        value = selected_environment.get("MSA_HEAVY_SLOT_TEST_POWER_STATE", "ac").casefold()
        match = re.fullmatch(r"battery:(\d{1,3})", value)
        if match is not None:
            percentage = int(match.group(1))
            return PowerStatus(True, percentage) if percentage <= 100 else PowerStatus()
        return PowerStatus()

    command_runner = subprocess.run if runner is None else runner
    try:
        result = command_runner(
            ["pmset", "-g", "batt"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, TimeoutError):
        return PowerStatus()
    if result.returncode != 0:
        return PowerStatus()
    return parse_pmset_battery_output(result.stdout)


def wait_until_power_available(
    status_reader: Callable[[], PowerStatus],
    *,
    sleeper: Callable[[float], None],
    clock: Callable[[], float],
    emit: Callable[[str], None],
    poll_seconds: float = 60,
    report_seconds: float = 300,
) -> PowerStatus:
    """Wait for AC power, reading at most once per poll interval."""

    if poll_seconds <= 0 or report_seconds <= 0:
        raise ValueError("power wait intervals must be positive")
    status = status_reader()
    if not status.is_low_battery:
        return status

    started = clock()
    next_report = report_seconds
    emit(
        f"POWER_WAIT battery={status.percentage}%; waiting for AC power before new heavy work"
    )
    while status.is_low_battery:
        elapsed = max(0.0, clock() - started)
        if elapsed >= next_report:
            emit(
                f"POWER_WAIT battery={status.percentage}%; waiting for AC power "
                f"(elapsed={elapsed:.0f}s)"
            )
            next_report += report_seconds
        sleeper(poll_seconds)
        status = status_reader()
    return status


def warn_before_owner_confirmation(
    *, status_reader: Callable[[], PowerStatus] = read_power_status
) -> bool:
    """Print the one-line low-battery reminder before an Owner confirmation."""

    status = status_reader()
    if not status.is_low_battery:
        return False
    print(
        f"POWER_REMINDER battery={status.percentage}%; connect power before confirming "
        "this operation",
        file=sys.stderr,
        flush=True,
    )
    return True


@contextmanager
def owner_confirmation_power_reminder() -> Generator[None]:
    """Check power immediately before each interactive built-in input prompt."""

    original_input = builtins.input

    def guarded_input(prompt: str = "") -> str:
        warn_before_owner_confirmation()
        return original_input(prompt)

    builtins.input = guarded_input
    try:
        yield
    finally:
        builtins.input = original_input
