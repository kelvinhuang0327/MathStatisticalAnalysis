#!/usr/bin/env python3
"""Sequentially precompute all official ranking result cache combinations."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

from fastapi.testclient import TestClient
from httpx import Response

from lottolab.infrastructure.persistence.project_database_paths import (
    project_database_environment,
    require_project_database_write_ready,
)
from lottolab.interfaces.api.replay_backfill import create_app

_WINDOWS = ("FULL", "RECENT_750", "RECENT_300", "RECENT_50")
_LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")


def _active_lease(project_root: Path) -> bool:
    tool = project_root / "tools" / "msa_space_lease.py"
    result = subprocess.run(
        [sys.executable, "-B", str(tool), "list"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"cannot verify formal database leases: {result.stderr.strip()}")
    return any(line.startswith("ACTIVE ") for line in result.stdout.splitlines())


def main() -> int:
    project_root = Path(__file__).resolve().parents[1]
    available = os.statvfs(project_root).f_bavail * os.statvfs(project_root).f_frsize
    if available < 3 * 1024**3:
        print(f"SKIP available_gib={available / 1024**3:.3f} below=3")
        return 0
    if _active_lease(project_root):
        print("SKIP active_formal_database_lease=true")
        return 0
    environment = project_database_environment(os.environ)
    database = environment.get("LOTTOLAB_REPLAY_BACKFILL_DB")
    if not database:
        print("ERROR official replay database is not configured", file=sys.stderr)
        return 2
    require_project_database_write_ready(Path(database).resolve())
    app = create_app()
    with TestClient(app) as client:
        for lottery in _LOTTERIES:
            for window in _WINDOWS:
                response = cast(
                    Response,
                    cast(Any, client).get(
                        "/api/v1/replay-backfill/official-ranking",
                        params={"lottery_type": lottery, "window": window},
                    ),
                )
                if response.status_code != 200:
                    print(f"FAIL {lottery} {window} status={response.status_code}", file=sys.stderr)
                    return 1
                print(f"WARMED {lottery} {window}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
