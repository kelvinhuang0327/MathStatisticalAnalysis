#!/usr/bin/env python3
"""MCS and PBO for every strategy against random tickets (tasks T15, T16).

Reads a replay backfill database the same way as ``msa_spa_stepm.py`` (pass a
copy of the official database; it is opened read-only), aligns every
strategy's per-period result against the exact random-ticket probability, then
reports:

* the model confidence set (needs the ``arch`` research package; skipped with
  ``--no-mcs``), with random tickets as one of the candidates;
* the probability of backtest overfitting (CSCV), i.e. how often the strategy
  that led in one half of the history fell to the bottom half in the other.

Usage:
    msa_mcs_pbo.py --database COPY.db [--lottery BIG_LOTTO|DAILY_539]
        [--blocks 16] [--reps 1000] [--seed N] [--no-mcs] [--out RESULT.json] [--table]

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

from lottolab.application.mcs_pbo import (
    DEFAULT_BLOCKS,
    DEFAULT_MCS_REPS,
    RANDOM_TICKETS,
    McsResult,
    PboResult,
    run_mcs,
    run_pbo,
)
from lottolab.application.spa_stepm import DEFAULT_SEED, AlignedLosses, align
from tools.msa_spa_stepm import LOTTERIES, collect, open_read_only, refuse_protected_output


def result_json(
    lottery: str,
    aligned: AlignedLosses,
    mcs: McsResult | None,
    pbo: PboResult,
    skipped: Sequence[tuple[str, str]],
) -> dict[str, object]:
    payload: dict[str, object] = {
        "lottery_type": lottery,
        "benchmark": "independent random tickets, same count (exact probability)",
        "periods": len(aligned.draw_ids),
        "strategies": len(aligned.names),
        "first_draw_id": aligned.draw_ids[0],
        "last_draw_id": aligned.draw_ids[-1],
        "pbo": {
            "blocks": pbo.blocks,
            "splits": pbo.splits,
            "probability_of_backtest_overfitting": pbo.pbo,
            "leader_loses_to_random_share": pbo.leader_loses_to_random,
            "leader_mean_oos_gain_pp": pbo.leader_mean_oos_gain_pp,
            "median_mean_oos_gain_pp": pbo.median_mean_oos_gain_pp,
            "leader_counts": pbo.leader_counts,
        },
        "mcs": None,
        "skipped": [{"strategy": name, "reason": reason} for name, reason in skipped],
    }
    if mcs is not None:
        payload["mcs"] = {
            "size": mcs.size,
            "reps": mcs.reps,
            "included": list(mcs.included),
            "included_count": len(mcs.included),
            "random_tickets_included": mcs.random_tickets_included,
            "pvalues": dict(sorted(mcs.pvalues.items(), key=lambda item: -item[1])),
        }
    return payload


def format_table(lottery: str, mcs: McsResult | None, pbo: PboResult, skipped: int) -> str:
    lines = [
        f"{lottery} MCS/PBO 對隨機票:策略 {pbo.strategies},共同期數 {pbo.periods},略過 {skipped}",
        f"PBO(CSCV {pbo.blocks} 段,{pbo.splits} 種切法):{pbo.pbo:.3f}"
        "(0.5 左右表示挑過去最好的策略等於亂挑)",
        f"樣本內第一名在樣本外輸給隨機票的比例:{pbo.leader_loses_to_random:.3f}",
        f"樣本內第一名的樣本外平均增益 {pbo.leader_mean_oos_gain_pp:+.3f} 百分點,"
        f"中位數策略 {pbo.median_mean_oos_gain_pp:+.3f} 百分點",
    ]
    if mcs is None:
        lines.append("MCS:未執行")
    else:
        verdict = "隨機票仍在最佳集合內" if mcs.random_tickets_included else "隨機票被排除"
        members = [name for name in mcs.included if name != RANDOM_TICKETS]
        lines.append(
            f"MCS({1 - mcs.size:.0%} 信賴):{len(mcs.included)} 個成員,{verdict};"
            f"策略成員前 10 個:{', '.join(members[:10]) or '無'}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MCS and PBO against random tickets")
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--lottery", choices=LOTTERIES, default="BIG_LOTTO")
    parser.add_argument("--blocks", type=int, default=DEFAULT_BLOCKS)
    parser.add_argument("--reps", type=int, default=DEFAULT_MCS_REPS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--no-mcs", action="store_true")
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
        aligned = align(series)
        skipped.extend(aligned.skipped)
        if not aligned.names:
            raise ValueError("no strategy has enough shared draws")
        pbo = run_pbo(aligned, blocks=cast(int, args.blocks))
        mcs = (
            None
            if args.no_mcs
            else run_mcs(aligned, reps=cast(int, args.reps), seed=cast(int, args.seed))
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    payload = result_json(lottery, aligned, mcs, pbo, skipped)
    if out is not None:
        out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.table:
        print(format_table(lottery, mcs, pbo, len(skipped)))
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
