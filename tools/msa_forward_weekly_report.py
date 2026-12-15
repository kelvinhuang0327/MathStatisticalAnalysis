#!/usr/bin/env python3
"""Print a read-only weekly forward-tracking win-rate report.

Input, one of:
  --log-dir DIR                              settlement JSON/JSONL files
                                             (``msa_forward_settle.py --json``), as is
  --log-dir DIR --research-db R --draw-db D  the same files, each checked against its
                                             immutable forecast version (committed before
                                             the draw cutoff) and the readable draws
  --research-db R --draw-db D                settle the immutable forecast versions
  --db FILE                                  same, with forecasts and draws in one file

For each ISO week, lottery and ticket count K it prints the cumulative and the week's own
any-prize win rate, the theoretical probability, the gap, and how many more draws the
merged sample-size table needs to detect a +1 or +2 percentage-point gain. The report goes
to stdout only; no file or database is written. ``tools/msa_weekly_forward_report.py`` is a
deprecated alias of this command.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.application.forward_weekly_report import (
    SAMPLE_SIZE_PATH,
    ForwardObservation,
    ForwardReportError,
    build_report,
    load_observations,
    load_sample_size_table,
    render_json,
    render_markdown,
)
from tools.forward_weekly_report_sources import (
    read_database_observations,
    read_logged_observations,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--log-dir", type=Path, help="directory of settlement JSON/JSONL files")
    parser.add_argument(
        "--db", type=Path, help="read-only SQLite DB with draws and immutable forecast versions"
    )
    parser.add_argument(
        "--research-db", type=Path, help="read-only immutable forecast-version database"
    )
    parser.add_argument("--draw-db", type=Path, help="read-only official draw database")
    parser.add_argument(
        "--sample-size-json",
        "--power-results",
        dest="sample_size_json",
        type=Path,
        default=SAMPLE_SIZE_PATH,
        help="sample-size result (default: docs/research/forward-power-sample-size-r1.json)",
    )
    parser.add_argument(
        "--forecast-stream-id",
        help="keep one forecast stream (needed when streams share a lottery/draw/K)",
    )
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    return parser


def _path(value: object) -> Path | None:
    return value if isinstance(value, Path) else None


def _observations(
    parser: argparse.ArgumentParser, args: argparse.Namespace
) -> tuple[list[ForwardObservation], str, bool]:
    """The observations, their input source and whether they were checked as pre-draw."""
    log_dir, db = _path(args.log_dir), _path(args.db)
    research_db, draw_db = _path(args.research_db), _path(args.draw_db)
    if db is not None and (research_db is not None or draw_db is not None or log_dir is not None):
        parser.error("--db cannot be combined with --log-dir, --research-db or --draw-db")
    if (research_db is None) != (draw_db is None):
        parser.error("--research-db and --draw-db must be provided together")
    if db is not None:
        return read_database_observations(db), "database", True
    if research_db is not None and draw_db is not None:
        if log_dir is not None:
            logged = read_logged_observations(log_dir, research_db, draw_db)
            return logged, "settlement_logs_verified", True
        return read_database_observations(research_db, draw_db), "database", True
    if log_dir is None:
        parser.error("provide --log-dir, --db, or --research-db with --draw-db")
    return load_observations(log_dir), "settlement_logs", False


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        observations, input_source, verified = _observations(parser, args)
        report = build_report(
            observations,
            load_sample_size_table(args.sample_size_json),
            forecast_stream_id=args.forecast_stream_id,
            input_source=input_source,
            pre_draw_verified=verified,
        )
    except ForwardReportError as error:
        print(f"forward weekly report error: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(render_json(report) if args.format == "json" else render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
