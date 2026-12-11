#!/usr/bin/env python3
"""Per-number chi-square uniformity of Big Lotto and 539 draws (plan task N9).

Reads the draws of a lottolab database (pass a copy of the official database;
it is opened read-only) and tests whether each number comes up equally often:
over the whole history, over equal segments and per calendar year. It reports
each test's p-value, whether the segment and year p-values look uniform
(Kolmogorov-Smirnov), the Holm-adjusted smallest p-value and a verdict.

Usage:
    msa_number_uniformity.py --db COPY.db [--lottery BIG_LOTTO|DAILY_539 ...]
        [--segments 10] [--out RESULT.json] [--table]

Exit code 0 when every lottery looks uniform, 1 when any deviates, 2 when the
input is unusable. ``--out`` never writes under data/ or Application Support.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.application.number_uniformity import (
    POOLS,
    SIGNIFICANCE,
    GroupSummary,
    Pool,
    UniformityReport,
    UniformityTest,
    uniformity_report,
)


class InputError(ValueError):
    pass


def refuse_protected_output(path: Path) -> None:
    resolved = path.expanduser().resolve()
    if (
        "data" in resolved.parts
        or "Application Support" in resolved.parts
        or resolved.suffix != ".json"
    ):
        raise InputError("--out must be a .json file outside data/ and Application Support")


def load_history(database: Path, lottery: str) -> list[tuple[date, tuple[int, ...]]]:
    from lottolab.application.holdout.promotion import DrawReadMode
    from lottolab.domain.draws import LotteryType
    from lottolab.infrastructure.persistence.replay_backfill_store import load_draw_snapshot

    draws = load_draw_snapshot(database, LotteryType(lottery), mode=DrawReadMode.STANDARD)
    return [(draw.draw_date, draw.main_numbers) for draw in draws]


def _test_json(test: UniformityTest) -> dict[str, object]:
    return {
        "label": test.label,
        "draws": test.draws,
        "statistic": round(test.statistic, 4),
        "degrees_of_freedom": test.degrees,
        "p_value": test.p_value,
        "most_frequent": {"number": test.most_frequent[0], "count": test.most_frequent[1]},
        "least_frequent": {"number": test.least_frequent[0], "count": test.least_frequent[1]},
    }


def _group_json(group: GroupSummary) -> dict[str, object]:
    return {
        "tests": [_test_json(test) for test in group.tests],
        "ks_statistic": round(group.ks_statistic, 4),
        "ks_p_value": group.ks_p_value,
        "below_significance": group.below_significance,
        "expected_below": round(group.expected_below, 2),
        "holm_min_p": group.holm_min_p,
        "deviates": group.deviates,
    }


def report_json(report: UniformityReport) -> dict[str, object]:
    return {
        "lottery_type": report.lottery_type,
        "first_date": report.first_date.isoformat(),
        "last_date": report.last_date.isoformat(),
        "full": _test_json(report.full) | {"deviates": report.full.deviates},
        "segments": _group_json(report.segments),
        "years": _group_json(report.years),
        "deviates": report.deviates,
    }


def format_table(report: UniformityReport) -> str:
    full = report.full
    verdict = "偏離均勻" if report.deviates else "沒有偏離均勻的證據"
    lines = [
        f"{report.lottery_type} 每號碼卡方({report.first_date} 至 {report.last_date}):{verdict}",
        f"全期 {full.draws} 期:卡方 {full.statistic:.2f}(自由度 {full.degrees}),"
        f"p = {full.p_value:.4f};最多 {full.most_frequent[0]} 號 {full.most_frequent[1]} 次,"
        f"最少 {full.least_frequent[0]} 號 {full.least_frequent[1]} 次",
    ]
    for group in (report.segments, report.years):
        lines.append(
            f"{group.name} {len(group.tests)} 組:"
            f"p < {SIGNIFICANCE} 有 {group.below_significance} 組"
            f"(隨機預期約 {group.expected_below:.1f}),p 值分布 KS p = {group.ks_p_value:.4f},"
            f"最小 p 經 Holm 校正 {group.holm_min_p:.4f}"
        )
        lines.append("組別 | 期數 | 卡方 | p 值")
        lines.append("--- | --- | --- | ---")
        lines.extend(
            f"{test.label} | {test.draws} | {test.statistic:.2f} | {test.p_value:.4f}"
            for test in group.tests
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Per-number chi-square uniformity")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--lottery", action="append", choices=sorted(POOLS))
    parser.add_argument("--segments", type=int, default=10)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--table", action="store_true")
    args = parser.parse_args(argv)
    lotteries = cast(list[str] | None, args.lottery) or ["BIG_LOTTO", "DAILY_539"]
    out = cast(Path | None, args.out)
    reports: list[UniformityReport] = []
    try:
        if out is not None:
            refuse_protected_output(out)
        database = cast(Path, args.db).expanduser().resolve(strict=True)
        for lottery in lotteries:
            pool: Pool = POOLS[lottery]
            reports.append(
                uniformity_report(
                    pool, load_history(database, lottery), segments=cast(int, args.segments)
                )
            )
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    payload = {"significance": SIGNIFICANCE, "reports": [report_json(r) for r in reports]}
    if out is not None:
        out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.table:
        print("\n\n".join(format_table(report) for report in reports))
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 1 if any(report.deviates for report in reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
