#!/usr/bin/env python3
"""Freeze and evaluate the F4COV same-cost Big Lotto portfolio experiment."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from lottolab.research.biglotto_f4cov_overlap_experiment import (
    ExperimentInputError,
    configure_expectation_cache,
    evaluate_frozen,
    freeze_candidates,
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    freeze = subparsers.add_parser(
        "freeze", help="freeze candidate portfolios without draw results"
    )
    freeze.add_argument("--database", type=Path, required=True)
    freeze.add_argument("--output", type=Path, required=True)
    evaluate = subparsers.add_parser("evaluate", help="score an already frozen candidate set")
    evaluate.add_argument("--database", type=Path, required=True)
    evaluate.add_argument("--frozen", type=Path, required=True)
    evaluate.add_argument("--output", type=Path, required=True)
    evaluate.add_argument("--expectation-cache", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "freeze":
            frozen = freeze_candidates(args.database, args.output)
            candidate_rows_raw = frozen.get("candidate_rows")
            if not isinstance(candidate_rows_raw, list):
                raise ExperimentInputError("freeze did not produce a candidate row list")
            candidate_rows = cast(list[object], candidate_rows_raw)
            payload = {
                "format": frozen["format"],
                "output": str(args.output),
                "freeze_sha256": frozen["freeze_sha256"],
                "input_sha256": frozen["input_sha256"],
                "selection_end": frozen["selection_end"],
                "rows": len(candidate_rows),
                "shape_before": _compact_shapes(frozen.get("shape_before")),
                "shape_after": _compact_shapes(frozen.get("shape_after")),
            }
        else:
            configure_expectation_cache(args.expectation_cache)
            payload = evaluate_frozen(args.database, args.frozen, args.output)
    except (ExperimentInputError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


def _compact_shapes(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ExperimentInputError("shape summary is missing")
    result: dict[str, object] = {}
    for strategy_id, raw_summary in cast(dict[str, object], value).items():
        if not isinstance(raw_summary, dict):
            raise ExperimentInputError("shape summary entry is invalid")
        summary = cast(dict[str, object], raw_summary)
        blank_raw = summary.get("blank_number_periods")
        pairs_raw = summary.get("pairwise_intersection_histogram")
        if not isinstance(blank_raw, dict) or not isinstance(pairs_raw, dict):
            raise ExperimentInputError("shape summary histograms are missing")
        blank_counts = cast(dict[str, object], blank_raw)
        blank_period_total = sum(cast(int, count) for count in blank_counts.values())
        result[str(strategy_id)] = {
            "periods": summary.get("periods"),
            "blank_number_period_total": blank_period_total,
            "duplicate_paid_ticket_excess": summary.get("duplicate_paid_ticket_excess"),
            "unique_ticket_patterns_sum": summary.get("unique_ticket_patterns_sum"),
            "pairwise_intersection_histogram": cast(dict[str, object], pairs_raw),
        }
    return result


if __name__ == "__main__":
    raise SystemExit(main())
