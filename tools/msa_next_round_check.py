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
import subprocess
import sys
import unicodedata
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any, cast

ROOT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
PYTHON = ROOT / ".venv/bin/python"
ALLOWED = {"code", "goal", "branch", "pr", "continue_of", "paths", "need_gib"}
TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate field: {key}")
        result[key] = value
    return result


def _normalized(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKC", value).casefold()).strip("-")


def _environment() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_")
        and key not in {"MSA_RUN_GUARD_ROOT", "MSA_SPACE_LEASE_ROOT", "PYTHONPATH", "PYTHONHOME"}
    }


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
        jobs.append(job)
    return jobs


def check_batch(jobs: list[dict[str, Any]], guard: str) -> list[dict[str, Any]]:
    counts = {
        key: Counter(_normalized(str(j[key])) for j in jobs if j.get(key) is not None)
        for key in ("code", "goal", "branch", "pr")
    }
    paths = Counter(p for j in jobs for p in set(j.get("paths", [])))
    result: list[dict[str, Any]] = []
    heavy = sum(j.get("need_gib", 0) >= 1 for j in jobs)
    env = _environment()
    for job in jobs:
        conflicts = [
            k
            for k, c in counts.items()
            if job.get(k) is not None and c[_normalized(str(job[k]))] > 1
        ]
        conflicts.extend(f"path:{p}" for p in job.get("paths", []) if paths[p] > 1)
        argv = [str(PYTHON), "-IB", "-", job["code"], "--goal", job["goal"]]
        for key, option in (
            ("branch", "--branch"),
            ("pr", "--pr"),
            ("continue_of", "--continue-of"),
        ):
            if key in job:
                argv.extend((option, str(job[key])))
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
            "guard_output": (guard_run.stdout + guard_run.stderr).strip(),
            "conflicts": conflicts,
            "space": None,
        }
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
        if need >= 1:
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
            space_lines = run.stdout.splitlines()
            header = re.compile(
                r"PREVIEW snapshot=INSTANTANEOUS_NOT_RESERVED code="
                + re.escape(job["code"])
                + r" available_bytes=(?:\d+|OVERFLOW) reserved_bytes=(?:\d+|OVERFLOW)"
                + r" requested_bytes=(?:\d+|OVERFLOW) remaining_bytes=(?:\d+|OVERFLOW)"
                + r" insufficient_bytes=(?:\d+|OVERFLOW) active_count=\d+ max_heavy=\d+"
                + r" reason=([A-Z_]+)"
            )
            match = header.fullmatch(space_lines[0]) if space_lines else None
            valid_space = (
                not run.stderr
                and match is not None
                and all(
                    re.fullmatch(
                        r"MANUAL_CONFIRMATION_REQUIRED \S+ state=(?:PID_GONE|EXPIRED)", line
                    )
                    for line in space_lines[1:]
                )
            )
            reason = match.group(1) if valid_space and match else None
            if status == "DUPLICATE_RUN":
                pass
            elif run.returncode == 4 and reason == "MAX_PARALLEL":
                status = "MAX_PARALLEL"
            elif run.returncode == 4 and reason == "INSUFFICIENT_SPACE":
                status = "INSUFFICIENT_SPACE"
            elif run.returncode == 4 and reason == "INSUFFICIENT_SPACE_AND_MAX_PARALLEL":
                status = reason
            elif run.returncode != 0 or reason != "AVAILABLE":
                status = "UNKNOWN"
        if conflicts and status == "READY":
            status = "BATCH_CONFLICT"
        elif heavy > 1 and need >= 1 and status == "READY":
            status = "RECHECK_BATCH_CAPACITY"
        entry["status"] = status
        result.append(entry)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("input", help="JSON batch file or - for stdin")
    args = parser.parse_args()
    try:
        data = (
            sys.stdin.read() if args.input == "-" else Path(args.input).read_text(encoding="utf-8")
        )
        jobs = validate(json.loads(data, object_pairs_hook=_pairs))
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
        print(
            json.dumps(
                {"notice": "INSTANTANEOUS_NOT_RESERVED", "jobs": check_batch(jobs, guard)},
                ensure_ascii=False,
                indent=2,
            )
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
