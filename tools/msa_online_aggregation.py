#!/usr/bin/env python3
"""Walk-forward Hedge aggregation of strategies against random tickets (task T20).

Reads a replay backfill database the same way as ``msa_spa_stepm.py`` (pass a
copy of the official database; it is opened read-only), groups strategies by
ticket count and, for each count, follows Hedge weights learnt from earlier
draws only. Reports the aggregate's gain over random tickets next to the best
single strategy in hindsight.

With ``--structural`` (plan task T21) it runs Hedge twice on the same draws,
over the originals and over their structural ("_layout") variants, and reports
both gains, their paired difference and each run's exact gain; the target is
that the structural run's exact gain is at least the original run's.

Usage:
    msa_online_aggregation.py --database COPY.db [--lottery BIG_LOTTO|DAILY_539]
        [--structural] [--out RESULT.json] [--table]

Exit code 0 on success (with ``--structural``: 0 when every ticket count meets
the target, 1 when one does not), 2 when the input is unusable.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.application.online_aggregation import AggregationResult, by_ticket_count
from lottolab.application.structural_aggregation import (
    Period,
    StrategyPeriods,
    StructuralAggregationResult,
    compare_by_ticket_count,
)
from tools.msa_spa_stepm import (
    CELLS_SQL,
    LOTTERIES,
    MAX_TICKETS,
    TICKETS_SQL,
    StrategyRun,
    collect,
    open_read_only,
    refuse_protected_output,
    strategy_runs,
)


def _numbers(raw: object, label: str) -> tuple[int, ...]:
    parsed: object = json.loads(str(raw)) if raw is not None else []
    if not isinstance(parsed, list) or any(
        type(number) is not int for number in cast(list[object], parsed)
    ):
        raise ValueError(f"{label} must be a JSON array of integers")
    return tuple(cast(list[int], parsed))


def strategy_periods(
    connection: sqlite3.Connection, lottery: str, run: StrategyRun
) -> StrategyPeriods | str:
    """The strategy's tickets per draw at its usual ticket count, or why it is left out."""
    raw: list[Period] = []
    for cell_identity, draw_id, main_raw, special_raw in connection.execute(
        CELLS_SQL, (run.run_id, lottery, run.strategy_id, run.strategy_version)
    ):
        tickets = tuple(
            _numbers(ticket_raw, "ticket main_numbers_json")
            for (ticket_raw,) in connection.execute(TICKETS_SQL, (cell_identity,))
        )
        if not tickets:
            continue
        specials = _numbers(special_raw, "actual_special_numbers_json")
        special = specials[0] if lottery == "BIG_LOTTO" and len(specials) == 1 else None
        raw.append(
            Period(str(draw_id), tickets, _numbers(main_raw, "actual_main_numbers_json"), special)
        )
    counts = Counter(len(period.tickets) for period in raw)
    if not counts:
        return "沒有含票的完整期"
    ticket_count = max(counts.items(), key=lambda item: (item[1], -item[0]))[0]
    if not 1 <= ticket_count <= MAX_TICKETS:
        return f"{ticket_count} 注,不在 1 到 {MAX_TICKETS} 注"
    periods = tuple(
        Period(p.draw_id, p.tickets[:ticket_count], p.winning_main, p.winning_special)
        for p in raw
        if len(p.tickets) >= ticket_count
    )
    return StrategyPeriods(f"{run.strategy_id}@{run.strategy_version}", ticket_count, periods)


def collect_periods(
    connection: sqlite3.Connection, lottery: str
) -> tuple[list[StrategyPeriods], list[tuple[str, str]]]:
    items: list[StrategyPeriods] = []
    skipped: list[tuple[str, str]] = []
    for run in strategy_runs(connection, lottery):
        item = strategy_periods(connection, lottery, run)
        if isinstance(item, str):
            skipped.append((f"{run.strategy_id}@{run.strategy_version}", item))
        else:
            items.append(item)
    return items, skipped


def structural_json(
    lottery: str,
    results: Sequence[StructuralAggregationResult],
    skipped: Sequence[tuple[str, str]],
) -> dict[str, object]:
    return {
        "lottery_type": lottery,
        "benchmark": "independent random tickets, same count (exact probability)",
        "target": "structural Hedge exact gain >= original Hedge exact gain",
        "all_ok": all(r.structural_ok for r in results),
        "groups": [
            {
                "ticket_count": r.ticket_count,
                "strategies": r.strategies,
                "periods": r.periods,
                "learning_rate": r.original.learning_rate,
                "original_hedge_mean_gain_pp": r.original.hedge_mean_gain_pp,
                "structural_hedge_mean_gain_pp": r.structural.hedge_mean_gain_pp,
                "paired_gain_pp": r.paired_gain_pp,
                "paired_t_stat": r.paired_t_stat,
                "original_exact_gain_pp": r.original.exact_gain_pp,
                "structural_exact_gain_pp": r.structural.exact_gain_pp,
                "exact_difference_pp": r.exact_difference_pp,
                "structural_ok": r.structural_ok,
                "structural_final_top_weights": [
                    {"strategy": n, "weight": w} for n, w in r.structural.final_top
                ],
            }
            for r in results
        ],
        "skipped": [{"strategy": name, "reason": reason} for name, reason in skipped],
    }


def format_structural_table(
    lottery: str, results: Sequence[StructuralAggregationResult], skipped: int
) -> str:
    lines = [
        f"{lottery} Hedge 聚合:原始 vs 結構化布局(只用開獎前資料),略過 {skipped} 個策略",
        "注數 | 策略數 | 期數 | 原始實際增益 | 結構化實際增益 | 配對差(t) | "
        "原始精確增益 | 結構化精確增益 | 達標",
        "--- | --- | --- | --- | --- | --- | --- | --- | ---",
    ]
    lines.extend(
        f"{r.ticket_count} | {r.strategies} | {r.periods} | "
        f"{r.original.hedge_mean_gain_pp:+.3f} | {r.structural.hedge_mean_gain_pp:+.3f} | "
        f"{r.paired_gain_pp:+.3f} ({r.paired_t_stat:+.2f}) | "
        f"{r.original.exact_gain_pp or 0.0:+.4f} | {r.structural.exact_gain_pp or 0.0:+.4f} | "
        f"{'是' if r.structural_ok else '否'}"
        for r in results
    )
    return "\n".join(lines)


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
    parser.add_argument("--structural", action="store_true")
    args = parser.parse_args(argv)
    lottery = cast(str, args.lottery)
    out = cast(Path | None, args.out)
    if args.structural:
        return _main_structural(lottery, cast(Path, args.database), out, bool(args.table))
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


def _main_structural(lottery: str, database: Path, out: Path | None, table: bool) -> int:
    try:
        if out is not None:
            refuse_protected_output(out)
        with open_read_only(database) as connection:
            items, skipped = collect_periods(connection, lottery)
        results, more = compare_by_ticket_count(lottery, items)
        skipped.extend(more)
        if not results:
            raise ValueError("no ticket count has two strategies with shared draws")
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    payload = structural_json(lottery, results, skipped)
    if out is not None:
        out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if table:
        print(format_structural_table(lottery, results, len(skipped)))
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0 if all(r.structural_ok for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
