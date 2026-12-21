"""Emit bounded, privacy-safe per-file pytest duration evidence for CI shards."""

from __future__ import annotations

import json
import math
import os
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, cast

_PHASES = ("setup", "call", "teardown")
_TOP_FILES = 10
_PREFIX = "MSA_BACKEND_TEST_DURATION_JSON="


@dataclass(frozen=True)
class TimingEvent:
    """One report timing; node IDs are held only in memory and never emitted."""

    node_id: str
    phase: str
    seconds: object


def _repo_test_path(node_id: str) -> str | None:
    raw_path = node_id.split("::", maxsplit=1)[0].replace("\\", "/")
    if (
        raw_path.startswith("/")
        or not raw_path.startswith("tests/")
        or not raw_path.endswith(".py")
    ):
        return None
    if any(part in {"", ".", ".."} for part in raw_path.split("/")):
        return None
    return raw_path


def build_summary(
    events: list[TimingEvent], *, shard: str, exit_code: int, limit: int = _TOP_FILES
) -> dict[str, Any]:
    """Aggregate only measured report durations and mark any incomplete run."""
    nodes: dict[str, dict[str, object]] = defaultdict(dict)
    node_paths: dict[str, str | None] = {}
    invalid_report_count = 0
    for event in events:
        path = _repo_test_path(event.node_id)
        node_paths[event.node_id] = path
        if event.phase not in _PHASES or event.phase in nodes[event.node_id]:
            invalid_report_count += 1
            continue
        value = event.seconds
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            invalid_report_count += 1
            continue
        seconds = float(value)
        if not math.isfinite(seconds) or seconds < 0:
            invalid_report_count += 1
            continue
        nodes[event.node_id][event.phase] = seconds

    file_rows: dict[str, dict[str, float | int]] = {}
    missing_phase_count = 0
    unknown_file_report_count = 0
    for node_id, phase_values in nodes.items():
        path = node_paths[node_id]
        if path is None:
            unknown_file_report_count += 1
            continue
        row = file_rows.setdefault(
            path,
            {
                "setup_seconds": 0.0,
                "call_seconds": 0.0,
                "teardown_seconds": 0.0,
                "setup_count": 0,
                "call_count": 0,
                "teardown_count": 0,
                "missing_phase_count": 0,
                "report_count": 0,
            },
        )
        row["report_count"] = int(row["report_count"]) + 1
        for phase in _PHASES:
            if phase not in phase_values:
                missing_phase_count += 1
                row["missing_phase_count"] = int(row["missing_phase_count"]) + 1
                continue
            key = f"{phase}_seconds"
            row[key] = float(row[key]) + cast(float, phase_values[phase])
            count_key = f"{phase}_count"
            row[count_key] = int(row[count_key]) + 1

    rows: list[dict[str, object]] = []
    for path, raw_row in file_rows.items():
        observed_phase_count = sum(int(raw_row[f"{phase}_count"]) for phase in _PHASES)
        observed_total = (
            sum(float(raw_row[f"{phase}_seconds"]) for phase in _PHASES)
            if observed_phase_count
            else None
        )
        rows.append(
            {
                "test_file": path,
                "setup_seconds_observed": (
                    cast(float, raw_row["setup_seconds"]) if raw_row["setup_count"] else None
                ),
                "call_seconds_observed": (
                    cast(float, raw_row["call_seconds"]) if raw_row["call_count"] else None
                ),
                "teardown_seconds_observed": (
                    cast(float, raw_row["teardown_seconds"]) if raw_row["teardown_count"] else None
                ),
                "setup_report_count": raw_row["setup_count"],
                "call_report_count": raw_row["call_count"],
                "teardown_report_count": raw_row["teardown_count"],
                "observed_total_seconds": observed_total,
                "report_count": raw_row["report_count"],
                "missing_phase_count": raw_row["missing_phase_count"],
                "complete": raw_row["missing_phase_count"] == 0,
            }
        )
    rows.sort(
        key=lambda row: (
            -float(cast(float | None, row["observed_total_seconds"]) or 0),
            str(row["test_file"]),
        )
    )
    safe_limit = max(0, min(int(limit), _TOP_FILES))
    top = rows[:safe_limit]
    other_values = [
        cast(float, row["observed_total_seconds"])
        for row in rows[safe_limit:]
        if row["observed_total_seconds"] is not None
    ]
    observed_values = [
        cast(float, row["observed_total_seconds"])
        for row in rows
        if row["observed_total_seconds"] is not None
    ]
    other_total = sum(other_values) if other_values else None
    observed_total = sum(observed_values) if observed_values else None
    complete = (
        bool(events)
        and exit_code == 0
        and missing_phase_count == 0
        and invalid_report_count == 0
        and unknown_file_report_count == 0
    )
    return {
        "schema_version": 1,
        "shard": shard if shard in {f"shard-{n}" for n in range(1, 6)} else "unknown",
        "source": "pytest_runtest_logreport",
        "pytest_exit_code": exit_code,
        "complete": complete,
        "node_count": len(nodes),
        "file_count": len(rows),
        "top_limit": safe_limit,
        "files": top,
        "other_observed_total_seconds": other_total,
        "observed_total_seconds": observed_total,
        "missing_phase_count": missing_phase_count,
        "invalid_report_count": invalid_report_count,
        "unknown_file_report_count": unknown_file_report_count,
    }


class BackendTestDurations:
    """Collect pytest reports and print a compact one-line shard summary."""

    def __init__(self) -> None:
        self.events: list[TimingEvent] = []

    def pytest_runtest_logreport(self, report: Any) -> None:
        self.events.append(TimingEvent(report.nodeid, report.when, report.duration))

    def pytest_terminal_summary(self, terminalreporter: Any, exitstatus: int, config: Any) -> None:
        del terminalreporter, config
        shard = os.environ.get("MSA_BACKEND_TEST_SHARD", "unknown")
        payload = build_summary(self.events, shard=shard, exit_code=int(exitstatus))
        print(
            _PREFIX + json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        )


def pytest_configure(config: Any) -> None:
    config.pluginmanager.register(BackendTestDurations(), "msa-backend-test-durations")
