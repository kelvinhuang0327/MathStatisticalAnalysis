#!/usr/bin/env python3
"""Anytime-valid monitoring of Big Lotto and 539 draw fairness (task T18).

Reads the draws of a lottolab database (pass a copy of the official database;
it is opened read-only, as in ``msa_number_uniformity.py``) and runs the
betting e-process of :mod:`lottolab.application.draw_fairness_eprocess`: a
bettor who backs the numbers that came up more often. If the draws are fair,
the chance that its wealth ever reaches 20 is at most 5%, however often it is
checked.

Usage:
    msa_draw_fairness.py --db COPY.db [--lottery BIG_LOTTO|DAILY_539 ...]
        [--alpha 0.05] [--out RESULT.json] [--table]

Exit code 0 when no lottery raises the alarm, 1 when any does, 2 when the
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

from lottolab.application.draw_fairness_eprocess import DEFAULT_ALPHA, FairnessReport, monitor
from lottolab.application.number_uniformity import POOLS
from tools import msa_number_uniformity as uniformity

InputError = uniformity.InputError
refuse_protected_output = uniformity.refuse_protected_output


def load_history(database: Path, lottery: str) -> list[tuple[date, tuple[int, ...]]]:
    return uniformity.load_history(database, lottery)


def report_json(lottery: str, report: FairnessReport) -> dict[str, object]:
    return {
        "lottery_type": lottery,
        "draws": report.draws,
        "first_date": report.first_date.isoformat(),
        "last_date": report.last_date.isoformat(),
        "alpha": report.alpha,
        "threshold": report.threshold,
        "final_e": report.final_e,
        "max_e": report.max_e,
        "max_at": report.max_at.isoformat(),
        "alarm": report.alarm,
        "first_alarm": None if report.first_alarm is None else report.first_alarm.isoformat(),
        "bettors": [
            {"bettor": label, "final_e": final, "max_e": best}
            for label, final, best in report.bettors
        ],
        "year_end_e": {str(year): value for year, value in report.year_end},
    }


def format_table(lottery: str, report: FairnessReport) -> str:
    verdict = (
        f"警報:{report.first_alarm} 起 e 值達 {report.threshold:g}"
        if report.alarm
        else f"沒有警報(e 值從未達 {report.threshold:g})"
    )
    lines = [
        f"{lottery} 開獎公平性序貫監看({report.first_date} 至 {report.last_date},"
        f"{report.draws} 期):{verdict}",
        f"目前 e 值 {report.final_e:.3f},歷來最高 {report.max_e:.3f}({report.max_at})",
        "下注者 | 目前 e 值 | 最高 e 值",
        "--- | --- | ---",
    ]
    lines.extend(f"{label} | {final:.3f} | {best:.3f}" for label, final, best in report.bettors)
    lines.append("年底 e 值:" + ",".join(f"{year} {value:.3f}" for year, value in report.year_end))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sequential draw fairness e-process")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--lottery", action="append", choices=sorted(POOLS))
    parser.add_argument("--alpha", type=float, default=DEFAULT_ALPHA)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--table", action="store_true")
    args = parser.parse_args(argv)
    lotteries = cast(list[str] | None, args.lottery) or ["BIG_LOTTO", "DAILY_539"]
    out = cast(Path | None, args.out)
    results: list[tuple[str, FairnessReport]] = []
    try:
        if out is not None:
            refuse_protected_output(out)
        database = cast(Path, args.db).expanduser().resolve(strict=True)
        for lottery in lotteries:
            pool = POOLS[lottery]
            history = load_history(database, lottery)
            results.append(
                (
                    lottery,
                    monitor(history, pool.size, pool.drawn, alpha=cast(float, args.alpha)),
                )
            )
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    payload = {"reports": [report_json(lottery, report) for lottery, report in results]}
    if out is not None:
        out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.table:
        print("\n\n".join(format_table(lottery, report) for lottery, report in results))
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 1 if any(report.alarm for _, report in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
