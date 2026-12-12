#!/usr/bin/env python3
"""Read-only multiple-comparison report on the packaged Big Lotto strategy records.

Tests every strategy's any-prize win rate (普獎 included) against independent
random tickets and against the best-known layout with the same ticket count,
then adjusts for the number of tests (Holm and Benjamini-Hochberg).

Usage:
    msa_multiple_comparison_report.py [--window FULL] [--alpha 0.05] [--top 5] [--table]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import cast

from lottolab.application.biglotto_multi_ticket_records import B649HistoryWindow
from lottolab.application.win_rate_multiple_comparison import (
    BASELINES,
    BaselineSummary,
    ComparisonResult,
    collect_win_rates,
    compare_against_baseline,
    summarize,
)
from lottolab.infrastructure.biglotto_multi_ticket_record_reader import (
    PackagedB649MultiTicketRecordReader,
)

BASELINE_LABELS = {
    "random": "同注數隨機獨立選號",
    "best_known_layout": "同注數最佳已知版面",
}


def _result_json(result: ComparisonResult) -> dict[str, object]:
    entry = result.entry
    return {
        "strategy_id": entry.strategy_id,
        "method_family": entry.method_family,
        "ticket_count": entry.ticket_count,
        "successes": entry.successes,
        "trials": entry.trials,
        "rate_percent": round(entry.rate * 100, 4),
        "baseline_percent": round(float(result.baseline_probability) * 100, 4),
        "gain_percentage_points": round(result.gain * 100, 4),
        "p_value": result.p_value,
        "holm_p_value": result.holm_p_value,
        "bh_q_value": result.bh_q_value,
    }


def summary_json(summary: BaselineSummary) -> dict[str, object]:
    return {
        "baseline": summary.baseline,
        "tests": summary.tests,
        "raw_significant": summary.raw_significant,
        "expected_false_positives": round(summary.expected_false_positives, 2),
        "holm_significant": summary.holm_significant,
        "bh_significant": summary.bh_significant,
        "best": [_result_json(item) for item in summary.best],
    }


def format_table(window: str, alpha: float, summaries: Sequence[BaselineSummary]) -> str:
    lines = [f"視窗: {window}, 顯著水準: {alpha}"]
    for summary in summaries:
        lines.append("")
        lines.append(f"對照 {BASELINE_LABELS[summary.baseline]}: 共 {summary.tests} 項檢定")
        lines.append(
            f"  未校正顯著: {summary.raw_significant} 項 "
            f"(純靠運氣預期約 {summary.expected_false_positives:.1f} 項)"
        )
        lines.append(
            f"  Holm 校正後: {summary.holm_significant} 項, "
            f"Benjamini-Hochberg 校正後: {summary.bh_significant} 項"
        )
        for item in summary.best:
            entry = item.entry
            lines.append(
                f"  {entry.strategy_id} K{entry.ticket_count}: "
                f"{entry.rate * 100:.2f}% 對 {float(item.baseline_probability) * 100:.2f}%, "
                f"p={item.p_value:.3g}, Holm={item.holm_p_value:.3g}, BH={item.bh_q_value:.3g}"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Multiple-comparison report on strategy records")
    parser.add_argument(
        "--window", default="FULL", choices=[window.value for window in B649HistoryWindow]
    )
    parser.add_argument("--alpha", type=float, default=0.05)
    parser.add_argument("--top", type=int, default=5)
    parser.add_argument("--table", action="store_true", help="print a readable summary")
    args = parser.parse_args(argv)
    alpha = cast(float, args.alpha)
    if not 0 < alpha < 1:
        print("error: --alpha must be between 0 and 1", file=sys.stderr)
        return 2

    window = B649HistoryWindow(cast(str, args.window))
    entries = collect_win_rates(PackagedB649MultiTicketRecordReader().read(), window)
    summaries = [
        summary
        for baseline in BASELINES
        if (
            summary := summarize(
                compare_against_baseline(entries, baseline), alpha=alpha, top=cast(int, args.top)
            )
        )
        is not None
    ]
    if args.table:
        print(format_table(window.value, alpha, summaries))
    else:
        payload = {
            "window": window.value,
            "alpha": alpha,
            "summaries": [summary_json(summary) for summary in summaries],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
