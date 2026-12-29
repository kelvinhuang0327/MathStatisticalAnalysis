#!/usr/bin/env python3
"""Warm the official ranking cache with the same composition as the local app."""

from __future__ import annotations

import fcntl
import os
import re
import resource
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any, cast

from fastapi.testclient import TestClient
from httpx import Response

from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
    project_database_environment,
)
from lottolab.interfaces.api.local_app import create_local_app

_WINDOWS = ("FULL", "RECENT_750", "RECENT_300", "RECENT_50")
_LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
_IMPORT_COMMANDS = ("tools/msa_import_queue.py run", "tools/msa_merge.py --execute")
_MAX_UNCACHED_EXPECTATION_SECONDS = 900


def _active_import(project_root: Path) -> bool:
    """Check the formal write lease and active import processes without opening a DB."""
    lock_dir = project_root / "data" / "databases" / "locks"
    if any(lock_dir.glob("*.lease.json")):
        return True
    result = subprocess.run(
        ["ps", "-axo", "command="], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(
            "cannot verify formal database import processes: " f"{result.stderr.strip()}"
        )
    return any(
        marker in line
        for line in result.stdout.splitlines()
        if "msa_ranking_warm_cache.py" not in line
        for marker in _IMPORT_COMMANDS
    )


def _available_bytes(project_root: Path) -> int:
    stats = os.statvfs(project_root)
    return stats.f_bavail * stats.f_frsize


def _exact_expectation_preflight(project_root: Path, allow_slow: bool) -> bool:
    """Report the official cache planner's missing-key estimate before expensive ranking work."""
    configured = project_database_environment(os.environ)
    database_value = configured.get("LOTTOLAB_REPLAY_BACKFILL_DB")
    if not database_value:
        print("ERROR official replay database is not configured", file=sys.stderr, flush=True)
        return False
    database = Path(database_value).resolve()
    main_root = database.parents[2]
    planner = main_root / "tools" / "msa_build_exact_expectation_cache.py"
    arguments = [
        sys.executable,
        "-B",
        str(planner),
        "--db",
        str(database),
        "--max-draw-id",
        "115000011",
        "--output",
        str(main_root / ".task-data" / "_scratch" / "official-ranking-warm-plan.sqlite3"),
        "--list-missing",
    ]
    exact_cache = configured.get("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB")
    if exact_cache:
        arguments.extend(("--seed-cache", exact_cache))
    result = subprocess.run(arguments, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        print(
            f"ERROR exact expectation preflight failed exit={result.returncode}: "
            f"{result.stderr.strip() or result.stdout.strip()}",
            file=sys.stderr,
            flush=True,
        )
        return False
    missing_match = re.search(r"尚需計算鍵數:\s*(\d+)", result.stdout)
    estimate_match = re.search(r"剩餘估計秒數:\s*([0-9.]+)", result.stdout)
    if missing_match is None or estimate_match is None:
        print(
            "ERROR exact expectation preflight did not report missing keys and estimate",
            file=sys.stderr,
        )
        return False
    missing = int(missing_match.group(1))
    estimated_seconds = float(estimate_match.group(1))
    print(
        f"EXACT_EXPECTATION_PREFLIGHT missing={missing} "
        f"estimated_seconds={estimated_seconds:.1f}",
        flush=True,
    )
    if missing and estimated_seconds > _MAX_UNCACHED_EXPECTATION_SECONDS and not allow_slow:
        print(
            "SKIP exact_expectation_cache_gap_exceeds_15_minutes "
            "rerun_with=--allow-slow-expectations",
            flush=True,
        )
        return False
    return True


def _warm_pages(
    project_root: Path,
    *,
    app_factory: Callable[[], Any] = create_local_app,
    active_import: Callable[[Path], bool] = _active_import,
    available_bytes: Callable[[Path], int] = _available_bytes,
    preflight: Callable[[Path, bool], bool] = _exact_expectation_preflight,
    allow_slow_expectations: bool = False,
) -> int:
    free_bytes = available_bytes(project_root)
    if free_bytes < 3 * 1024**3:
        print(f"SKIP available_gib={free_bytes / 1024**3:.3f} below=3", flush=True)
        return 0
    if active_import(project_root):
        print("SKIP active_formal_database_import=true", flush=True)
        return 0

    environment = project_database_environment(os.environ)
    with ExitStack() as stack:
        for key, value in environment.items():
            if key.startswith("LOTTOLAB_") and key.endswith("_DB"):
                stack.enter_context(_set_environment(key, value))
        # The cache directory is the same one used by the official ranking route.
        cache_dir = project_root / ".task-data" / "_scratch" / "official-ranking-result-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        lock_path = cache_dir / ".warm.lock"
        lock = stack.enter_context(lock_path.open("a", encoding="utf-8"))
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("SKIP another_ranking_warm_is_running=true", flush=True)
            return 0
        if active_import(project_root):
            print("SKIP active_formal_database_import=true", flush=True)
            return 0
        if not preflight(project_root, allow_slow_expectations):
            return 0

        app = app_factory()
        failures = 0
        with TestClient(app) as client:
            for lottery in _LOTTERIES:
                for window in _WINDOWS:
                    if active_import(project_root):
                        print("STOP active_formal_database_import_started=true", flush=True)
                        return 1 if failures else 0
                    started = time.monotonic()
                    input_blocks_before = resource.getrusage(resource.RUSAGE_SELF).ru_inblock
                    try:
                        response = cast(
                            Response,
                            cast(Any, client).get(
                                "/api/v1/replay-backfill/official-ranking",
                                params={"lottery_type": lottery, "window": window},
                            ),
                        )
                        elapsed = time.monotonic() - started
                        input_blocks = resource.getrusage(resource.RUSAGE_SELF).ru_inblock
                        input_blocks -= input_blocks_before
                        input_bytes_estimate = input_blocks * 512
                        if response.status_code != 200:
                            failures += 1
                            print(
                                f"FAIL {lottery} {window} status={response.status_code} "
                                f"seconds={elapsed:.3f} input_blocks={input_blocks} "
                                f"input_bytes_est={input_bytes_estimate} "
                                f"body={response.text[:500]}",
                                file=sys.stderr,
                                flush=True,
                            )
                        else:
                            print(
                                f"WARMED {lottery} {window} seconds={elapsed:.3f} "
                                f"input_blocks={input_blocks} "
                                f"input_bytes_est={input_bytes_estimate}",
                                flush=True,
                            )
                    except Exception as error:
                        failures += 1
                        elapsed = time.monotonic() - started
                        input_blocks = resource.getrusage(resource.RUSAGE_SELF).ru_inblock
                        input_blocks -= input_blocks_before
                        print(
                            f"FAIL {lottery} {window} error={type(error).__name__}: {error} "
                            f"seconds={elapsed:.3f} input_blocks={input_blocks} "
                            f"input_bytes_est={input_blocks * 512}",
                            file=sys.stderr,
                            flush=True,
                        )
                    if active_import(project_root):
                        print("STOP active_formal_database_import_started=true", flush=True)
                        return 1 if failures else 0
        return 1 if failures else 0


class _set_environment:
    def __init__(self, key: str, value: str) -> None:
        self.key = key
        self.value = value
        self.previous: str | None = None

    def __enter__(self) -> None:
        self.previous = os.environ.get(self.key)
        os.environ[self.key] = self.value

    def __exit__(self, *_: object) -> None:
        if self.previous is None:
            os.environ.pop(self.key, None)
        else:
            os.environ[self.key] = self.previous


def main() -> int:
    project_root = canonical_project_root()
    allow_slow_expectations = "--allow-slow-expectations" in sys.argv[1:]
    if allow_slow_expectations:
        sys.argv.remove("--allow-slow-expectations")
    try:
        return _warm_pages(project_root, allow_slow_expectations=allow_slow_expectations)
    except Exception as error:
        print(f"ERROR {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
