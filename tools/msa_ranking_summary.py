#!/usr/bin/env python3
"""Precompute or reuse one official ranking read summary."""

from __future__ import annotations

import argparse
import os
import resource
import sys
import time
from pathlib import Path

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    build_selection_bound_projection,
    load_selection_ends,
)
from lottolab.infrastructure.persistence.project_database_paths import project_database_environment
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.infrastructure.persistence.replay_official_ranking_summary import (
    SUMMARY_DIRECTORY_ENV,
    SUMMARY_DISABLED_ENV,
    SummaryMetrics,
    collect_summary_metrics,
)

_LOTTERIES = ("BIG_LOTTO", "POWER_LOTTO", "DAILY_539")
_WINDOWS = ("FULL", "RECENT_750", "RECENT_300", "RECENT_50")


def _database_path(raw: str | None) -> Path:
    if raw:
        return Path(raw).expanduser().resolve(strict=True)
    configured = project_database_environment(os.environ).get("LOTTOLAB_REPLAY_BACKFILL_DB")
    if not configured:
        raise ValueError("LOTTOLAB_REPLAY_BACKFILL_DB is not configured")
    return Path(configured).expanduser().resolve(strict=True)


def _print_report(
    report: SummaryMetrics, *, cells: int, cpu_seconds: float, peak_mib: float
) -> None:
    print(f"{report.lottery_type}/{report.window}")
    print(f"recomputed_versions={report.recomputed_versions}")
    print(f"reused_versions={report.reused_versions}")
    print(f"cache_hit={str(report.cache_hit).lower()}")
    print(f"read_seconds={report.read_seconds:.3f}")
    print(f"fingerprint_seconds={report.fingerprint_seconds:.3f}")
    print(f"total_seconds={report.total_seconds:.3f}")
    print(f"cpu_seconds={cpu_seconds:.3f}")
    print(f"cells={cells}")
    print(f"summary_bytes={report.cache_bytes}")
    print(f"peak_rss_mib={peak_mib:.1f}")
    print(f"maximum_target_draw_id={report.maximum_target_draw_id or 'none'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="read-only replay database; defaults to project configuration")
    parser.add_argument("--lottery", required=True, choices=_LOTTERIES)
    parser.add_argument("--window", required=True, choices=_WINDOWS)
    parser.add_argument("--summary-dir", help="summary folder inside project .task-data/_scratch")
    parser.add_argument("--disable-summary", action="store_true")
    parser.add_argument(
        "--experiment",
        action="store_true",
        help="limit the read to the configured selection end",
    )
    args = parser.parse_args(argv)

    if args.summary_dir:
        os.environ[SUMMARY_DIRECTORY_ENV] = args.summary_dir
    if args.disable_summary:
        os.environ[SUMMARY_DISABLED_ENV] = "1"
    try:
        database = _database_path(args.db)
        selection_projection = None
        read_mode = DrawReadMode.STANDARD
        if args.experiment:
            selection_end = load_selection_ends().get(args.lottery)
            if selection_end is None:
                raise ValueError(f"selection end is not configured for lottery: {args.lottery}")
            selection_projection = build_selection_bound_projection(
                lottery_type=args.lottery,
                selection_end_draw_id=selection_end,
            )
            read_mode = DrawReadMode.EXPERIMENT
        store = SQLiteBackfillStore(database, read_only=True, ranking_read_mode=read_mode)
        start = time.perf_counter()
        cpu_start = time.process_time()
        cells = 0
        snapshot_context = (
            store.official_ranking_snapshot(args.lottery, args.window)
            if selection_projection is None
            else store.official_ranking_snapshot(
                args.lottery,
                args.window,
                selection_projection=selection_projection,
            )
        )
        with (
            collect_summary_metrics() as scope,
            snapshot_context as (
                _targets,
                cell_rows,
                _lineage,
            ),
        ):
            for _cell in cell_rows:
                cells += 1
        cpu_seconds = time.process_time() - cpu_start
        elapsed = time.perf_counter() - start
        if not scope.reports:
            raise RuntimeError("ranking summary integration did not report metrics")
        report = scope.reports[-1]
        report.total_seconds = max(report.total_seconds, elapsed)
        # macOS reports ru_maxrss in bytes; the project's runtime is macOS-only.
        peak_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
        _print_report(report, cells=cells, cpu_seconds=cpu_seconds, peak_mib=peak_mib)
        return 0
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"ranking summary failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
