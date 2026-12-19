#!/usr/bin/env python3
"""Read-only readiness checks for an explicitly supplied batch of MSA jobs.

Input example: [{"code":"example","goal":"example target",
"branch":"codex/example","paths":["tools/example.py"],"need_gib":0.5}]
This checks snapshots only. Each job must still claim its own guard and lease.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, cast

ROOT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
PYTHON = ROOT / ".venv/bin/python"
ALLOWED = {
    "code",
    "goal",
    "branch",
    "pr",
    "continue_of",
    "paths",
    "output_root",
    "need_gib",
    "pytest_profile",
}
TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
LEASE_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
GIB = 1024**3
BATCH_PREVIEW_CODE = "next-round-batch-space"
_PYTEST_PROFILE_BYTES = {"focused": 3 * GIB, "large_disk": 30 * GIB}
_NUMBER = r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_METRIC = r"(?:0|[1-9]\d*|OVERFLOW)"
_SIGNED_METRIC = r"(?:0|[1-9]\d*|-[1-9]\d*|OVERFLOW)"
_PREVIEW_HEADER = re.compile(
    r"PREVIEW snapshot=INSTANTANEOUS_NOT_RESERVED "
    r"code=(?P<code>[A-Za-z0-9][A-Za-z0-9_.-]*) "
    r"available_bytes=(?P<available>0|[1-9]\d*) "
    r"reserved_bytes=(?P<reserved>" + _METRIC + r") "
    r"requested_bytes=(?P<requested>" + _METRIC + r") "
    r"remaining_bytes=(?P<remaining>" + _SIGNED_METRIC + r") "
    r"insufficient_bytes=(?P<insufficient>" + _METRIC + r") "
    r"active_count=(?P<active>0|[1-9]\d*) "
    r"max_heavy=(?P<maximum>[1-9]\d*) "
    r"reason=(?P<reason>[A-Z_]+)"
)
_LEASE_USAGE = re.compile(
    r"LEASE_USAGE (?P<code>[A-Za-z0-9][A-Za-z0-9_.-]*) "
    rf"need_gib=(?P<need>{_NUMBER}) "
    r"used_bytes=(?P<used_bytes>0|[1-9]\d*) "
    r"used_gib=(?P<used_gib>\d+\.\d{3})(?P<overrun> OVERRUN)?"
    r"(?: FALLBACK_FILES=(?P<fallback_files>0|[1-9]\d*))?"
)
_MANUAL_CONFIRMATION = re.compile(
    r"MANUAL_CONFIRMATION_REQUIRED (?P<code>[A-Za-z0-9][A-Za-z0-9_.-]*) "
    r"state=(?P<state>PID_GONE|EXPIRED)"
)


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate field: {key}")
        result[key] = value
    return result


def _normalized(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKC", value).casefold()).strip("-")


def _path_key(path: str) -> tuple[str, ...] | None:
    """Return a filesystem-agnostic comparison key for a repo-relative path."""
    parts = PurePosixPath(path).parts
    normalized_parts: list[str] = []
    for part in parts:
        normalized = unicodedata.normalize("NFKC", part).casefold()
        if (
            not normalized
            or "/" in normalized
            or "\\" in normalized
            or any(unicodedata.category(char) == "Cc" for char in normalized)
        ):
            return None
        normalized_parts.append(normalized)
    return tuple(normalized_parts)


def _path_overlap(left: tuple[str, ...] | None, right: tuple[str, ...] | None) -> bool:
    """Treat equal or ancestor paths as overlapping; unknown normalization fails closed."""
    if left is None or right is None:
        return True
    shared = min(len(left), len(right))
    return left[:shared] == right[:shared]


def _validate_output_root(value: Any) -> tuple[str, ...]:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("invalid output_root")
    if any(unicodedata.category(char) == "Cc" for char in value):
        raise ValueError("invalid output_root")
    pure = PurePosixPath(value)
    if pure.is_absolute() or str(pure) != value:
        raise ValueError("invalid output_root")
    parts = pure.parts
    if len(parts) < 3 or parts[:2] != (".task-data", "_scratch"):
        raise ValueError("output_root must be below .task-data/_scratch")

    normalized_parts: list[str] = []
    for part in parts:
        normalized = unicodedata.normalize("NFKC", part).casefold()
        if (
            not normalized
            or normalized in {".", ".."}
            or "/" in normalized
            or "\\" in normalized
            or any(unicodedata.category(char) == "Cc" for char in normalized)
        ):
            raise ValueError("ambiguous output_root")
        normalized_parts.append(normalized)
    if tuple(normalized_parts[:2]) != (".task-data", "_scratch"):
        raise ValueError("output_root must be below .task-data/_scratch")
    return tuple(normalized_parts)


def _environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_")
        and key not in {"MSA_RUN_GUARD_ROOT", "MSA_SPACE_LEASE_ROOT", "PYTHONPATH", "PYTHONHOME"}
    }


_QUOTED_LOCAL_PATH = re.compile(
    r"\"(/(?:\\.|[^\"\\])*)\"|"
    r"\'(/(?:\\.|[^\'\\])*)\'|"
    r"\"(~/(?:\\.|[^\"\\])*)\"|"
    r"\'(~/(?:\\.|[^\'\\])*)\'"
)
_BARE_LOCAL_PATH = re.compile(r"(?<![A-Za-z0-9._:/-])(?:/(?!/)|~/)[^\s\"'<>|),;\]}]+")


def _redact_local_paths(output: str) -> str:
    """Redact local paths in arbitrary diagnostic text without parsing its fields."""
    output = _QUOTED_LOCAL_PATH.sub("<redacted>", output)
    return _BARE_LOCAL_PATH.sub("<redacted>", output)


def _redact_preview_record(record: object) -> None:
    if not isinstance(record, dict):
        return
    fields = cast(dict[str, Any], record)
    output = fields.get("output")
    if isinstance(output, str):
        fields["output"] = _redact_local_paths(output)


def _guard_output_for_job(output: str, *, redact_paths: bool) -> str:
    """Hide local paths from profile previews while keeping the default shape."""
    if not redact_paths:
        return output
    return _redact_local_paths(output)


def validate(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("batch must be a nonempty array")
    jobs: list[dict[str, Any]] = []
    for item in cast(list[Any], raw):
        if not isinstance(item, dict):
            raise ValueError("invalid or unknown job fields")
        job = cast(dict[str, Any], item)
        if set(job) - ALLOWED:
            raise ValueError("invalid or unknown job fields")
        for field in ("code", "branch", "continue_of"):
            value = job.get(field)
            if field == "code" and value is None:
                raise ValueError("code is required")
            if value is not None and (
                not isinstance(value, str)
                or not TOKEN.fullmatch(value)
                or ".." in value
                or (field != "branch" and "/" in value)
            ):
                raise ValueError(f"invalid {field}")
        goal = job.get("goal")
        if not isinstance(goal, str) or not _normalized(goal) or goal.startswith("-"):
            raise ValueError("nonempty goal required")
        pr = job.get("pr")
        if pr is not None and (type(pr) is not int or pr < 1):
            raise ValueError("invalid PR number")
        need = job.get("need_gib", 0)
        if (
            isinstance(need, bool)
            or not isinstance(need, (int, float))
            or not math.isfinite(need)
            or need < 0
        ):
            raise ValueError("invalid need_gib")
        paths = job.get("paths", [])
        if not isinstance(paths, list):
            raise ValueError("paths must be an array")
        for path in cast(list[Any], paths):
            if not isinstance(path, str) or not path or "\\" in path or "\x00" in path:
                raise ValueError("invalid path")
            pure = PurePosixPath(path)
            if (
                path == "."
                or pure.is_absolute()
                or str(pure) != path
                or any(p in {".", ".."} for p in pure.parts)
            ):
                raise ValueError("path must be normalized and repo-relative")
        if "output_root" in job:
            _validate_output_root(job["output_root"])
        profile = job.get("pytest_profile")
        if "pytest_profile" in job and (
            not isinstance(profile, str) or profile not in _PYTEST_PROFILE_BYTES
        ):
            raise ValueError("pytest_profile must be focused or large_disk")
        jobs.append(job)
    return jobs


@dataclass(frozen=True)
class _PytestFilesystem:
    roots: tuple[str, ...]
    path: Path
    device: int
    available_bytes: int


@dataclass(frozen=True)
class _PytestDestinationSnapshot:
    filesystems: tuple[_PytestFilesystem, ...] = ()
    reservation_device: int | None = None
    reason: str | None = None
    projection_reason: str | None = None


def _pytest_destinations(worktree: str | None) -> _PytestDestinationSnapshot:
    """Resolve the wrapper's checkout and TMPDIR roots, then observe them read-only."""
    if worktree is None or not Path(worktree).is_absolute():
        return _PytestDestinationSnapshot(reason="EXISTING_WORKTREE_REQUIRED")

    try:
        checkout = Path(worktree).resolve(strict=True)
        if not checkout.is_dir():
            return _PytestDestinationSnapshot(reason="DESTINATION_NOT_DIRECTORY")

        # run_focused_pytest.sh uses ${TMPDIR:-/tmp}; its invocation is from this
        # worktree, so a relative TMPDIR is resolved against the wrapper's cwd.
        tmp_parent_value = os.environ.get("TMPDIR") or "/tmp"
        tmp_parent = Path(tmp_parent_value)
        if not tmp_parent.is_absolute():
            tmp_parent = checkout / tmp_parent
        system_temp = tmp_parent.resolve(strict=True)
        if not system_temp.is_dir():
            return _PytestDestinationSnapshot(reason="DESTINATION_NOT_DIRECTORY")

        roots = (("checkout", checkout), ("system_temp", system_temp))
        root_devices = {label: path.stat().st_dev for label, path in roots}
        by_device: dict[int, tuple[list[str], Path]] = {}
        for label, path in roots:
            device = root_devices[label]
            entry = by_device.get(device)
            if entry is None:
                root_labels: list[str] = []
                entry = (root_labels, path)
                by_device[device] = entry
            entry[0].append(label)

        reservation_device: int | None = None
        projection_reason: str | None = None
        reservation_root: Path | None = None
        try:
            reservation_root = ROOT.resolve(strict=True)
            if not reservation_root.is_dir():
                raise OSError("reservation root is not a directory")
            reservation_device = reservation_root.stat().st_dev
        except (OSError, RuntimeError, ValueError):
            projection_reason = "DESTINATION_DEVICE_MAPPING_UNKNOWN"

        available_by_device = {
            device: shutil.disk_usage(probe).free for device, (_labels, probe) in by_device.items()
        }

        post_devices = {label: path.stat().st_dev for label, path in roots}
        if post_devices != root_devices:
            return _PytestDestinationSnapshot(reason="DESTINATION_DEVICE_MAPPING_CHANGED")
        if reservation_root is not None and reservation_device is not None:
            try:
                if reservation_root.stat().st_dev != reservation_device:
                    reservation_device = None
                    projection_reason = "DESTINATION_DEVICE_MAPPING_CHANGED"
            except OSError:
                reservation_device = None
                projection_reason = "DESTINATION_DEVICE_MAPPING_UNKNOWN"

        filesystems = tuple(
            _PytestFilesystem(
                roots=tuple(labels),
                path=probe,
                device=device,
                available_bytes=available_by_device[device],
            )
            for device, (labels, probe) in by_device.items()
        )
        return _PytestDestinationSnapshot(
            filesystems=filesystems,
            reservation_device=reservation_device,
            projection_reason=projection_reason,
        )
    except (OSError, RuntimeError, ValueError):
        return _PytestDestinationSnapshot(reason="DESTINATION_OBSERVATION_FAILED")


def _pytest_capacity(profile: str, destinations: _PytestDestinationSnapshot) -> dict[str, Any]:
    """Report instantaneous capacity for the already-resolved pytest destinations."""
    required = _PYTEST_PROFILE_BYTES[profile]
    result: dict[str, Any] = {
        "profile": profile,
        "required_free_bytes": required,
        "current_status": "UNKNOWN",
        "destinations": [],
        "projected_status": "UNKNOWN",
        "projection_reason": "BATCH_SPACE_NOT_REQUESTED",
    }
    if destinations.reason is not None:
        result["projection_reason"] = destinations.reason
        return result

    public_destinations = [
        {
            "roots": list(filesystem.roots),
            "available_bytes": filesystem.available_bytes,
            "meets_threshold": filesystem.available_bytes >= required,
        }
        for filesystem in destinations.filesystems
    ]
    result["destinations"] = public_destinations
    result["current_status"] = (
        "READY"
        if all(item["meets_threshold"] for item in public_destinations)
        else "INSUFFICIENT_SPACE"
    )
    if destinations.projection_reason is not None:
        result["projection_reason"] = destinations.projection_reason
    return result


def _apply_pytest_projection(
    item: dict[str, Any],
    *,
    destinations: _PytestDestinationSnapshot,
    batch_preview: dict[str, Any] | None,
    job_preview: dict[str, Any] | None = None,
) -> None:
    """Apply the lease/batch projection only when it maps to the same filesystem."""
    capacity = item.get("pytest_capacity")
    if not isinstance(capacity, dict):
        return
    if destinations.reason is not None:
        capacity["projection_reason"] = destinations.reason
        return
    preview_record = batch_preview or job_preview
    if preview_record is None:
        return
    output = preview_record.get("output")
    if not isinstance(output, str):
        capacity["projection_reason"] = "SPACE_PREVIEW_UNAVAILABLE"
        return
    try:
        # The CLI stores already-validated preview output without its final newline.
        normalized_output = output if output.endswith("\n") else f"{output}\n"
        requested = (
            int(preview_record["requested_bytes"])
            if batch_preview is not None
            else _gib_bytes(float(item.get("need_gib", 0)))
        )
        parsed = _parse_space_preview(
            normalized_output,
            BATCH_PREVIEW_CODE if batch_preview is not None else str(item["code"]),
            requested,
        )
        if _preview_status(int(preview_record["exit"]), parsed) == "UNKNOWN":
            raise ValueError("space preview exit contradicts its metrics")
    except (KeyError, TypeError, ValueError):
        capacity["projection_reason"] = "SPACE_PREVIEW_METRICS_UNKNOWN"
        return
    if destinations.projection_reason is not None:
        capacity["projection_reason"] = destinations.projection_reason
        return
    if destinations.reservation_device is None:
        capacity["projection_reason"] = "DESTINATION_DEVICE_MAPPING_UNKNOWN"
        return
    if any(
        filesystem.device != destinations.reservation_device
        for filesystem in destinations.filesystems
    ):
        capacity["projection_reason"] = "RESERVATIONS_NOT_ATTRIBUTABLE_TO_EACH_TEST_FILESYSTEM"
        return
    remaining_token = parsed["remaining_bytes"]
    requested_token = parsed["requested_bytes"]
    if not isinstance(remaining_token, str) or not remaining_token.isdecimal():
        capacity["projection_reason"] = "SPACE_PREVIEW_METRICS_UNKNOWN"
        return
    if not isinstance(requested_token, str) or not requested_token.isdecimal():
        capacity["projection_reason"] = "SPACE_PREVIEW_METRICS_UNKNOWN"
        return
    remaining = int(remaining_token)
    requested = int(requested_token)
    projected = remaining - requested
    capacity["projected_free_bytes"] = projected
    capacity["projected_status"] = (
        "READY" if projected >= capacity["required_free_bytes"] else "INSUFFICIENT_SPACE"
    )
    capacity["projection_reason"] = (
        "BATCH_ESTIMATE_AND_ACTIVE_RESERVATIONS_SUBTRACTED"
        if batch_preview is not None
        else "JOB_ESTIMATE_AND_ACTIVE_RESERVATIONS_SUBTRACTED"
    )


def _gib_bytes(need_gib: int | float) -> int | None:
    try:
        byte_count = float(need_gib) * GIB
    except OverflowError:
        return None
    if not math.isfinite(byte_count):
        return None
    return math.ceil(byte_count)


def _parse_space_preview(
    stdout: str, code: str, requested_bytes: int | None
) -> dict[str, int | str]:
    """Parse one complete preview response and reject any inconsistent fields."""
    if not stdout or not stdout.endswith("\n") or "\r" in stdout:
        raise ValueError("truncated or malformed preview output")
    lines = stdout[:-1].split("\n")
    if not lines or any(not line for line in lines):
        raise ValueError("empty preview line")
    header = _PREVIEW_HEADER.fullmatch(lines[0])
    if header is None or header.group("code") != code:
        raise ValueError("invalid preview header")

    available = int(header.group("available"))
    reserved_token = header.group("reserved")
    requested_token = header.group("requested")
    remaining_token = header.group("remaining")
    insufficient_token = header.group("insufficient")
    reserved = None if reserved_token == "OVERFLOW" else int(reserved_token)
    requested = None if requested_token == "OVERFLOW" else int(requested_token)
    remaining = None if remaining_token == "OVERFLOW" else int(remaining_token)
    insufficient = None if insufficient_token == "OVERFLOW" else int(insufficient_token)
    active = int(header.group("active"))
    maximum = int(header.group("maximum"))
    reason = header.group("reason")

    if requested_bytes is None:
        if requested is not None:
            raise ValueError("unexpected finite requested_bytes")
    elif requested != requested_bytes:
        raise ValueError("requested_bytes does not match the request")

    expected_remaining = available - reserved if reserved is not None else None
    if remaining != expected_remaining:
        raise ValueError("remaining_bytes contradicts available and reserved bytes")
    expected_insufficient = (
        max(0, requested - remaining) if requested is not None and remaining is not None else None
    )
    if insufficient != expected_insufficient:
        raise ValueError("insufficient_bytes contradicts the preview metrics")

    if reason not in {
        "AVAILABLE",
        "MAX_PARALLEL",
        "INSUFFICIENT_SPACE",
        "INSUFFICIENT_SPACE_AND_MAX_PARALLEL",
        "DUPLICATE_NAME",
    }:
        raise ValueError("unknown preview reason")
    if (
        remaining is not None
        and remaining < 0
        and reason
        not in {
            "INSUFFICIENT_SPACE",
            "INSUFFICIENT_SPACE_AND_MAX_PARALLEL",
            "DUPLICATE_NAME",
        }
    ):
        raise ValueError("negative remaining_bytes contradicts the preview reason")

    if reason != "DUPLICATE_NAME":
        enough_space = requested is not None and remaining is not None and requested <= remaining
        has_slot = active < maximum
        expected_reason = (
            "AVAILABLE"
            if enough_space and has_slot
            else "MAX_PARALLEL"
            if enough_space
            else "INSUFFICIENT_SPACE"
            if has_slot
            else "INSUFFICIENT_SPACE_AND_MAX_PARALLEL"
        )
        if reason != expected_reason:
            raise ValueError("preview reason contradicts capacity metrics")

    seen_usage: set[str] = set()
    seen_manual: set[str] = set()
    for line in lines[1:]:
        usage = _LEASE_USAGE.fullmatch(line)
        if usage is not None:
            usage_code = usage.group("code")
            if usage_code in seen_usage:
                raise ValueError("duplicate LEASE_USAGE row")
            seen_usage.add(usage_code)
            need_gib = float(usage.group("need"))
            used_bytes = int(usage.group("used_bytes"))
            used_gib = used_bytes / GIB
            if (
                not LEASE_CODE.fullmatch(usage_code)
                or not math.isfinite(need_gib)
                or need_gib <= 0
                or f"{used_gib:.3f}" != usage.group("used_gib")
                or bool(usage.group("overrun")) != (used_gib > need_gib)
            ):
                raise ValueError("invalid or contradictory LEASE_USAGE row")
            continue

        manual = _MANUAL_CONFIRMATION.fullmatch(line)
        if manual is not None:
            manual_code = manual.group("code")
            if manual_code in seen_manual or not LEASE_CODE.fullmatch(manual_code):
                raise ValueError("invalid MANUAL_CONFIRMATION_REQUIRED row")
            seen_manual.add(manual_code)
            continue
        raise ValueError("unexpected or truncated preview line")

    return {
        "available_bytes": available,
        "reserved_bytes": reserved_token,
        "requested_bytes": requested_token,
        "remaining_bytes": remaining_token,
        "insufficient_bytes": insufficient_token,
        "active_count": active,
        "max_heavy": maximum,
        "reason": reason,
    }


def _preview_status(returncode: int, parsed: dict[str, int | str]) -> str:
    reason = parsed["reason"]
    if reason == "DUPLICATE_NAME":
        return "DUPLICATE_RUN" if returncode == 3 else "UNKNOWN"
    if returncode == 0 and reason == "AVAILABLE":
        return "READY"
    if returncode == 4 and reason in {
        "MAX_PARALLEL",
        "INSUFFICIENT_SPACE",
        "INSUFFICIENT_SPACE_AND_MAX_PARALLEL",
    }:
        return str(reason)
    return "UNKNOWN"


def check_batch(
    jobs: list[dict[str, Any]],
    guard: str,
    *,
    batch_space: bool = False,
    pytest_worktree: str | None = None,
    pytest_snapshot: _PytestDestinationSnapshot | None = None,
) -> list[dict[str, Any]]:
    counts = {
        key: Counter(_normalized(str(j[key])) for j in jobs if j.get(key) is not None)
        for key in ("code", "goal", "branch", "pr")
    }
    paths = Counter(p for j in jobs for p in set(j.get("paths", [])))
    path_keys = [{_path_key(path) for path in set(job.get("paths", []))} for job in jobs]
    output_roots = [
        _validate_output_root(job["output_root"]) if "output_root" in job else None for job in jobs
    ]
    overlap_conflicts: list[set[str]] = [set() for _ in jobs]
    for left_index in range(len(jobs)):
        for right_index in range(left_index + 1, len(jobs)):
            left_claims = [*path_keys[left_index]]
            right_claims = [*path_keys[right_index]]
            if output_roots[left_index] is not None:
                left_claims.append(output_roots[left_index])
            if output_roots[right_index] is not None:
                right_claims.append(output_roots[right_index])
            if any(
                _path_overlap(left_claim, right_claim)
                for left_claim in left_claims
                for right_claim in right_claims
            ):
                overlap_conflicts[left_index].add("path:OVERLAP")
                overlap_conflicts[right_index].add("path:OVERLAP")
    result: list[dict[str, Any]] = []
    heavy = sum(j.get("need_gib", 0) >= 1 for j in jobs)
    env = _environment()
    if pytest_snapshot is None and any("pytest_profile" in job for job in jobs):
        pytest_snapshot = _pytest_destinations(pytest_worktree)
    for index, job in enumerate(jobs):
        conflicts = [
            k
            for k, c in counts.items()
            if job.get(k) is not None and c[_normalized(str(job[k]))] > 1
        ]
        conflicts.extend(f"path:{p}" for p in job.get("paths", []) if paths[p] > 1)
        conflicts.extend(sorted(overlap_conflicts[index]))
        argv = [str(PYTHON), "-IB", "-", job["code"], "--goal", job["goal"]]
        for key, option in (
            ("branch", "--branch"),
            ("pr", "--pr"),
            ("continue_of", "--continue-of"),
        ):
            if key in job:
                argv.extend((option, str(job[key])))
        if "output_root" in job:
            argv.extend(("--output-root", str(ROOT / job["output_root"])))
        argv.append("--check-only")
        guard_run = subprocess.run(
            argv,
            input=guard,
            text=True,
            capture_output=True,
            cwd=ROOT / "tools",
            env=env,
            check=False,
        )
        entry: dict[str, Any] = {
            "code": job["code"],
            "guard_exit": guard_run.returncode,
            "guard_output": _guard_output_for_job(
                (guard_run.stdout + guard_run.stderr).strip(),
                redact_paths=pytest_snapshot is not None,
            ),
            "conflicts": conflicts,
            "space": None,
        }
        if "pytest_profile" in job:
            assert pytest_snapshot is not None
            entry["pytest_capacity"] = _pytest_capacity(job["pytest_profile"], pytest_snapshot)
        lines = guard_run.stdout.splitlines()
        guard_valid = not guard_run.stderr and all(
            line.startswith(("CHECK_ONLY=", "CONTINUING=", "SIMILAR=", "EXISTS=", "ORIGINAL_GOAL="))
            for line in lines
        )
        status = "UNKNOWN"
        check_pattern = re.compile(
            r"CHECK_ONLY="
            + re.escape(str(ROOT / ".task-data/_scratch/run-guard-"))
            + r"\d{8} \(not claimed\)"
        )
        if (
            guard_valid
            and guard_run.returncode == 0
            and all(
                line.startswith("CHECK_ONLY=")
                or (line.startswith("CONTINUING=") and len(line) > len("CONTINUING="))
                for line in lines
            )
            and sum(check_pattern.fullmatch(line) is not None for line in lines) == 1
            and sum(line.startswith("CHECK_ONLY=") for line in lines) == 1
        ):
            status = "READY"
        elif (
            guard_valid
            and guard_run.returncode == 3
            and any(line.startswith(("EXISTS=", "SIMILAR=")) for line in lines)
        ):
            status = "DUPLICATE_RUN"
        need = job.get("need_gib", 0)
        if need >= 1 and not batch_space:
            run = subprocess.run(
                [
                    str(PYTHON),
                    "-B",
                    str(ROOT / "tools/msa_space_lease.py"),
                    "preview",
                    "--code",
                    job["code"],
                    "--need-gib",
                    str(need),
                ],
                text=True,
                capture_output=True,
                cwd=ROOT,
                env=env,
                check=False,
            )
            output = (run.stdout + run.stderr).strip()
            entry["space"] = {"exit": run.returncode, "output": output}
            if status == "DUPLICATE_RUN":
                pass
            else:
                try:
                    parsed = (
                        _parse_space_preview(run.stdout, job["code"], _gib_bytes(need))
                        if not run.stderr
                        else None
                    )
                except (OverflowError, ValueError):
                    parsed = None
                if parsed is None:
                    status = "UNKNOWN"
                else:
                    preview_status = _preview_status(run.returncode, parsed)
                    if preview_status != "READY":
                        status = preview_status
        if conflicts and status == "READY":
            status = "BATCH_CONFLICT"
        elif not batch_space and heavy > 1 and need >= 1 and status == "READY":
            status = "RECHECK_BATCH_CAPACITY"
        capacity = entry.get("pytest_capacity")
        if status == "READY" and isinstance(capacity, dict) and not batch_space:
            assert pytest_snapshot is not None
            _apply_pytest_projection(
                entry,
                destinations=pytest_snapshot,
                batch_preview=None,
                job_preview=entry.get("space"),
            )
            if capacity["current_status"] == "INSUFFICIENT_SPACE":
                status = "PYTEST_INSUFFICIENT_SPACE"
            elif capacity["current_status"] != "READY":
                status = "PYTEST_CAPACITY_UNKNOWN"
            elif capacity["projected_status"] == "INSUFFICIENT_SPACE":
                status = "PYTEST_PROJECTED_SPACE_INSUFFICIENT"
            elif capacity["projected_status"] != "READY":
                status = "PYTEST_PROJECTED_CAPACITY_UNKNOWN"
        entry["status"] = status
        result.append(entry)
    return result


def check_batch_space(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    """Take one read-only aggregate capacity snapshot for an explicitly estimated batch."""
    unestimated = [job["code"] for job in jobs if "need_gib" not in job]
    if unestimated:
        return {
            "status": "UNKNOWN",
            "reason": "MISSING_ESTIMATE",
            "snapshot": None,
            "requested_bytes": None,
            "unestimated_codes": unestimated,
            "heavy_job_count": None,
            "heavy_capacity": "UNKNOWN",
            "preview": None,
        }

    estimated_bytes = [_gib_bytes(job["need_gib"]) for job in jobs]
    if any(amount is None for amount in estimated_bytes):
        return {
            "status": "UNKNOWN",
            "reason": "ESTIMATE_OVERFLOW",
            "snapshot": None,
            "requested_bytes": None,
            "unestimated_codes": [],
            "heavy_job_count": sum(job["need_gib"] >= 1 for job in jobs),
            "heavy_capacity": "UNKNOWN",
            "preview": None,
        }

    requested_bytes = sum(amount for amount in estimated_bytes if amount is not None)
    heavy_jobs = sum(job["need_gib"] >= 1 for job in jobs)
    if requested_bytes == 0:
        return {
            "status": "READY",
            "reason": "ZERO_ESTIMATE",
            "snapshot": None,
            "requested_bytes": 0,
            "unestimated_codes": [],
            "heavy_job_count": 0,
            "heavy_capacity": "WITHIN_REMAINING_SLOTS",
            "remaining_heavy_slots": None,
            "preview": None,
        }

    try:
        requested_gib = requested_bytes / GIB
        if not math.isfinite(requested_gib) or _gib_bytes(requested_gib) != requested_bytes:
            raise ValueError("aggregate estimate cannot be represented exactly by preview")
    except (OverflowError, ValueError):
        return {
            "status": "UNKNOWN",
            "reason": "ESTIMATE_OVERFLOW",
            "snapshot": None,
            "requested_bytes": requested_bytes,
            "unestimated_codes": [],
            "heavy_job_count": heavy_jobs,
            "heavy_capacity": "UNKNOWN",
            "preview": None,
        }

    run = subprocess.run(
        [
            str(PYTHON),
            "-B",
            str(ROOT / "tools/msa_space_lease.py"),
            "preview",
            "--code",
            BATCH_PREVIEW_CODE,
            "--need-gib",
            repr(requested_gib),
        ],
        text=True,
        capture_output=True,
        cwd=ROOT,
        env=_environment(),
        check=False,
    )
    output = (run.stdout + run.stderr).strip()
    preview_record = {"exit": run.returncode, "output": output}
    result: dict[str, Any] = {
        "status": "UNKNOWN",
        "reason": "INVALID_PREVIEW",
        "snapshot": "INSTANTANEOUS_NOT_RESERVED",
        "requested_bytes": requested_bytes,
        "unestimated_codes": [],
        "heavy_job_count": heavy_jobs,
        "heavy_capacity": "UNKNOWN",
        "preview": preview_record,
    }
    if run.stderr:
        return result
    try:
        parsed = _parse_space_preview(run.stdout, BATCH_PREVIEW_CODE, requested_bytes)
    except (OverflowError, ValueError):
        return result
    preview_status = _preview_status(run.returncode, parsed)
    if preview_status not in {
        "READY",
        "MAX_PARALLEL",
        "INSUFFICIENT_SPACE",
        "INSUFFICIENT_SPACE_AND_MAX_PARALLEL",
    }:
        return result

    preview_reason = str(parsed["reason"])
    active_count = int(parsed["active_count"])
    max_heavy = int(parsed["max_heavy"])
    remaining_slots = max(0, max_heavy - active_count)
    heavy_capacity = (
        "EXCEEDS_REMAINING_SLOTS" if heavy_jobs > remaining_slots else "WITHIN_REMAINING_SLOTS"
    )
    space_available = preview_reason in {"AVAILABLE", "MAX_PARALLEL"}
    slots_available = heavy_jobs <= remaining_slots
    if space_available and slots_available:
        batch_status = "READY"
    elif not space_available and not slots_available:
        batch_status = "INSUFFICIENT_SPACE_AND_MAX_PARALLEL"
    elif not space_available:
        batch_status = "INSUFFICIENT_SPACE"
    else:
        batch_status = "MAX_PARALLEL"
    result.update(
        {
            "status": batch_status,
            "reason": batch_status,
            "preview_reason": preview_reason,
            "space_capacity": "AVAILABLE" if space_available else "INSUFFICIENT_SPACE",
            "active_count": active_count,
            "max_heavy": max_heavy,
            "remaining_heavy_slots": remaining_slots,
            "heavy_capacity": heavy_capacity,
        }
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("input", help="JSON batch file or - for stdin")
    parser.add_argument("--batch-space", action="store_true")
    parser.add_argument(
        "--pytest-worktree",
        help="existing worktree directory used only to observe pytest filesystem capacity",
    )
    args = parser.parse_args()
    redact_diagnostics = False
    try:
        data = (
            sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
        )
        raw_jobs = json.loads(data, object_pairs_hook=_pairs)
        raw_job_items = cast(list[Any], raw_jobs) if isinstance(raw_jobs, list) else []
        redact_diagnostics = any(
            isinstance(item, dict) and "pytest_profile" in item for item in raw_job_items
        )
        jobs = validate(raw_jobs)
        if "MSA_RUN_GUARD_ROOT" in os.environ or "MSA_SPACE_LEASE_ROOT" in os.environ:
            raise ValueError("guard or lease root override is not allowed")
        common = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            text=True,
            capture_output=True,
            check=True,
            env=_environment(),
        ).stdout.strip()
        if common != str(ROOT / ".git"):
            raise ValueError("unexpected main Git directory")
        guard = subprocess.run(
            [
                "git",
                "-C",
                str(ROOT),
                "--no-replace-objects",
                "cat-file",
                "blob",
                "refs/remotes/origin/main:tools/msa_run_guard.py",
            ],
            text=True,
            capture_output=True,
            check=True,
            env=_environment(),
        ).stdout
        if not guard:
            raise ValueError("empty guard")
        pytest_snapshot = (
            _pytest_destinations(args.pytest_worktree)
            if any("pytest_profile" in job for job in jobs)
            else None
        )
        checked = check_batch(
            jobs,
            guard,
            batch_space=args.batch_space,
            pytest_worktree=args.pytest_worktree,
            pytest_snapshot=pytest_snapshot,
        )
        response: dict[str, Any] = {
            "notice": "INSTANTANEOUS_NOT_RESERVED",
            "jobs": checked,
        }
        if args.batch_space:
            batch = check_batch_space(jobs)
            response["batch_space"] = batch
            preview = batch.get("preview")
            batch_preview: dict[str, Any] | None = None
            if isinstance(preview, dict):
                preview_data = cast(dict[str, Any], preview)
                batch_preview = {
                    "output": preview_data.get("output"),
                    "requested_bytes": batch.get("requested_bytes"),
                    "exit": preview_data.get("exit"),
                }
            for item in checked:
                capacity = item.get("pytest_capacity")
                if not isinstance(capacity, dict):
                    continue
                assert pytest_snapshot is not None
                _apply_pytest_projection(
                    item,
                    destinations=pytest_snapshot,
                    batch_preview=batch_preview,
                )
                if item["status"] == "READY":
                    if capacity["current_status"] == "INSUFFICIENT_SPACE":
                        item["status"] = "PYTEST_INSUFFICIENT_SPACE"
                    elif capacity["current_status"] != "READY":
                        item["status"] = "PYTEST_CAPACITY_UNKNOWN"
                    elif capacity["projected_status"] == "INSUFFICIENT_SPACE":
                        item["status"] = "PYTEST_PROJECTED_SPACE_INSUFFICIENT"
                    elif capacity["projected_status"] != "READY":
                        item["status"] = "PYTEST_PROJECTED_CAPACITY_UNKNOWN"
        elif args.pytest_worktree is not None:
            for item in checked:
                capacity = item.get("pytest_capacity")
                if not isinstance(capacity, dict) or item["status"] != "READY":
                    continue
                if capacity["current_status"] == "INSUFFICIENT_SPACE":
                    item["status"] = "PYTEST_INSUFFICIENT_SPACE"
                elif capacity["current_status"] != "READY":
                    item["status"] = "PYTEST_CAPACITY_UNKNOWN"
                elif capacity["projected_status"] == "INSUFFICIENT_SPACE":
                    item["status"] = "PYTEST_PROJECTED_SPACE_INSUFFICIENT"
                elif capacity["projected_status"] != "READY":
                    item["status"] = "PYTEST_PROJECTED_CAPACITY_UNKNOWN"
        if redact_diagnostics:
            for item in checked:
                guard_output = item.get("guard_output")
                if isinstance(guard_output, str):
                    item["guard_output"] = _redact_local_paths(guard_output)
                _redact_preview_record(item.get("space"))
            batch_preview_record = response.get("batch_space")
            if isinstance(batch_preview_record, dict):
                batch_fields = cast(dict[str, Any], batch_preview_record)
                _redact_preview_record(batch_fields.get("preview"))
        print(json.dumps(response, ensure_ascii=False, indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        detail = type(exc).__name__ if redact_diagnostics else str(exc)
        print(f"ERROR: {detail}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
