#!/usr/bin/env python3
"""Print a read-only weekly forward-tracking win-rate report.

``--log-dir`` holds settlement JSON/JSONL files (``msa_forward_settle.py --json``).
For each ISO week, lottery and ticket count K it prints the cumulative any-prize win
rate, the theoretical probability, the gap, and how many more draws the merged
sample-size table needs to detect a +1 or +2 percentage-point gain. The report goes
to stdout only; no file or database is written.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT / "src")]

from lottolab.application.forward_weekly_report import (
    SAMPLE_SIZE_PATH,
    ForwardReportError,
    build_report,
    load_observations,
    load_sample_size_table,
    render_json,
    render_markdown,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--log-dir", type=Path, required=True, help="directory of settlement JSON/JSONL files"
    )
    parser.add_argument(
        "--sample-size-json",
        type=Path,
        default=SAMPLE_SIZE_PATH,
        help="sample-size result (default: docs/research/forward-power-sample-size-r1.json)",
    )
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        table = load_sample_size_table(args.sample_size_json)
        report = build_report(load_observations(args.log_dir), table)
    except ForwardReportError as error:
        print(f"forward weekly report error: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(render_json(report) if args.format == "json" else render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
