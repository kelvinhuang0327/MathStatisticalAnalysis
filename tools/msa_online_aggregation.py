#!/usr/bin/env python3
"""Walk-forward Hedge aggregation of strategies against random tickets (task T20).

Reads a replay backfill database the same way as ``msa_spa_stepm.py`` (pass a
copy of the official database; it is opened read-only), groups strategies by
ticket count and, for each count, follows Hedge weights learnt from earlier
draws only. Reports the aggregate's gain over random tickets next to the best
single strategy in hindsight.

Usage:
    msa_online_aggregation.py --database COPY.db [--lottery BIG_LOTTO|DAILY_539]
        [--out RESULT.json] [--table]

Exit code 0 on success, 2 when the input is unusable.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.application.online_aggregation import AggregationResult, by_ticket_count
from tools.msa_spa_stepm import LOTTERIES, collect, open_read_only, refuse_protected_output


def result_json(
    lottery: str, results: Sequence[AggregationResult], skipped: Sequence[tuple[str, str]]
) -> dict[str, object]:
    return {
        "lottery_type": lottery,
        "benchmark": "independent random tickets, same count (exact probability)",
        "groups": [
            {
                "ticket_count": r.ticket_count,
                "strategies": r.strategies,
                "periods": r.periods,
                "learning_rate": r.learning_rate,
                "hedge_mean_gain_pp": r.hedge_mean_gain_pp,
                "hedge_t_stat": r.hedge_t_stat,
                "leader_mean_gain_pp": r.leader_mean_gain_pp,
                "best_strategy_in_hindsight": r.best_strategy,
                "best_mean_gain_pp": r.best_mean_gain_pp,
                "regret_pp": r.regret_pp,
                "final_top_weights": [{"strategy": n, "weight": w} for n, w in r.final_top],
            }
            for r in results
        ],
        "skipped": [{"strategy": name, "reason": reason} for name, reason in skipped],
    }


def format_table(lottery: str, results: Sequence[AggregationResult], skipped: int) -> str:
    lines = [
        f"{lottery} Hedge 線上聚合(只用開獎前資料)對隨機票,略過 {skipped} 個策略",
        "注數 | 策略數 | 期數 | Hedge 增益(百分點) | t 值 | 跟隨領先者 | 事後最佳 | 落後最佳",
        "--- | --- | --- | --- | --- | --- | --- | ---",
    ]
    lines.extend(
        f"{r.ticket_count} | {r.strategies} | {r.periods} | {r.hedge_mean_gain_pp:+.3f} | "
        f"{r.hedge_t_stat:+.2f} | {r.leader_mean_gain_pp:+.3f} | "
        f"{r.best_strategy} {r.best_mean_gain_pp:+.3f} | {r.regret_pp:.3f}"
        for r in results
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Walk-forward Hedge aggregation")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--lottery", choices=LOTTERIES, default="BIG_LOTTO")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--table", action="store_true")
    args = parser.parse_args(argv)
    lottery = cast(str, args.lottery)
    out = cast(Path | None, args.out)
    try:
        if out is not None:
            refuse_protected_output(out)
        with open_read_only(cast(Path, args.database)) as connection:
            series, skipped = collect(connection, lottery)
        results, more = by_ticket_count(series)
        skipped.extend(more)
        if not results:
            raise ValueError("no ticket count has two strategies with shared draws")
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    payload = result_json(lottery, results, skipped)
    if out is not None:
        out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.table:
        print(format_table(lottery, results, len(skipped)))
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
