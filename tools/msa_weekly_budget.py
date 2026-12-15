#!/usr/bin/env python3
"""Optimize weekly any-prize probability and optionally replay the fixed schedules."""

# ruff: noqa: RUF001 (Traditional Chinese punctuation)
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.application.weekly_budget import BIG, DAILY, GAMES, POWER, WeeklyPlan, optimize
from lottolab.research.weekly_budget_backtest import History, Replay, load_history, replay, wilson95

_NAMES = {BIG: "大樂透", DAILY: "今彩539", POWER: "威力彩"}
_DAYS = "一二三四五六日"
_PRIZES = "稅前期望獎金估計，539 按票面未計均分上限，大樂透與威力彩按長期獎金率 56% 與 55%。"


@dataclass(frozen=True)
class Row:
    name: str
    plan: WeeklyPlan
    gap: Fraction
    full: Replay | None
    paired: Replay | None


def compare(budget: int, history: History | None = None) -> list[Row]:
    plans = [optimize(budget), *(optimize(budget, only=g) for g in GAMES)]
    paired = replay(plans, history) if history and plans[0].purchases else None
    rows: list[Row] = []
    for index, plan in enumerate(plans):
        game = GAMES[index - 1] if index else None
        full = replay([plan], history)[0] if history and plan.purchases else None
        rows.append(
            Row(
                game.lottery.value if game else "optimal",
                plan,
                plans[0].probability - plan.probability,
                full,
                paired[index] if paired else None,
            )
        )
    return rows


def _observed(result: Replay, expected: Fraction) -> dict[str, object]:
    lo, hi = wilson95(result.successes, result.weeks)
    return {
        "first_monday": result.first_monday.isoformat(),
        "last_monday": result.last_monday.isoformat(),
        "missing_weeks": len(result.missing_mondays),
        "missing_mondays": [day.isoformat() for day in result.missing_mondays],
        "successes": result.successes,
        "weeks": result.weeks,
        "observed": float(result.rate),
        "observed_minus_theory_pp": float(100 * (result.rate - expected)),
        "wilson95": [lo, hi],
        "includes_theory": lo <= expected <= hi,
    }


def _json_row(row: Row, best: Row) -> dict[str, object]:
    plan = row.plan
    schedule = {(b.game, b.weekday): b.k for b in plan.purchases}
    data: dict[str, object] = {
        "budget_twd": plan.budget,
        "spent_twd": plan.spent,
        "remaining_twd": plan.budget - plan.spent,
        "tickets_per_draw": {
            g.lottery.value: [schedule.get((g, day), 0) for day in g.weekdays] for g in GAMES
        },
        "probability_exact": str(plan.probability),
        "probability": float(plan.probability),
        "optimal_minus_plan_pp": float(100 * row.gap),
        "random_probability": float(plan.random_probability),
        "structure_gain_pp": float(100 * (plan.probability - plan.random_probability)),
        "estimated_gross_prize_twd": float(plan.expected_prize),
    }
    if row.full:
        data["available_history"] = _observed(row.full, plan.probability)
    if row.paired and best.paired:
        data["common_weeks"] = _observed(row.paired, plan.probability)
        data["observed_optimal_minus_plan_pp"] = float(100 * (best.paired.rate - row.paired.rate))
    return data


def _text(rows: list[Row]) -> str:
    lines = [f"每週預算 NT${rows[0].plan.budget:,}　至少一次中獎（含普獎）；依目錄票組最佳化"]
    best = rows[0]
    for title, row in zip(["最佳", *("只買" + _NAMES[g] for g in GAMES)], rows, strict=True):
        plan = row.plan
        if row is not best and plan == best.plan:
            lines.append(f"{title}　配置與最佳相同，差 0.0000 pp")
            continue
        bets = "、".join(f"{_NAMES[b.game]}週{_DAYS[b.weekday]} {b.k} 注" for b in plan.purchases)
        gap = "" if row is best else f"最佳減此方案 {float(row.gap) * 100:+.4f} pp　"
        lines.append(
            f"{title}　{bets or '不買'}　{float(plan.probability):.4%}　"
            f"{gap}餘 {plan.budget - plan.spent} 元　"
            f"估計獎金 {float(plan.expected_prize):.2f} 元"
        )
        lines.append(
            f"  隨機基準 {float(plan.random_probability):.4%}　"
            f"結構增益 {float(plan.probability - plan.random_probability) * 100:+.4f} pp"
        )
        for scope, result in (("可讀全期", row.full), ("共同週", row.paired)):
            if result is None:
                continue
            lo, hi = wilson95(result.successes, result.weeks)
            verdict = "區間內" if lo <= plan.probability <= hi else "區間外"
            lines.append(
                f"  {scope}（週一）{result.first_monday} 至 {result.last_monday}　"
                f"{result.successes}/{result.weeks} 週，缺 {len(result.missing_mondays)} 週　"
                f"實測 {float(result.rate):.4%}　"
                f"實測減理論 {float(result.rate - plan.probability) * 100:+.4f} pp　"
                f"95% Wilson [{lo:.4%}, {hi:.4%}] 理論值在{verdict}"
            )
        if row is not best and best.paired and row.paired:
            diff = best.paired.rate - row.paired.rate
            lines.append(f"  共同週實測差（最佳減此方案）{float(diff) * 100:+.4f} pp")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--budget",
        type=int,
        nargs="+",
        default=[100, 300, 500, 1000],
        help="weekly spending limits in whole TWD",
    )
    parser.add_argument("--database", type=Path, help="replay on a read-only draw DB snapshot")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        history = load_history(args.database) if args.database else None
        reports = [compare(budget, history) for budget in args.budget]
    except (ValueError, sqlite3.Error, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(
            json.dumps(
                {
                    "event": "at least one prize including general, current rules",
                    "read_mode": "experiment" if history else None,
                    "visible_draws": {
                        g.lottery.value: {
                            "first": min(draws).isoformat(),
                            "last": max(draws).isoformat(),
                            "count": len(draws),
                        }
                        for g, draws in (history or {}).items()
                    },
                    "iso_weekdays": {g.lottery.value: [d + 1 for d in g.weekdays] for g in GAMES},
                    "prize_assumptions": _PRIZES,
                    "results": [
                        {row.name: _json_row(row, rows[0]) for row in rows} for rows in reports
                    ],
                },
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
        )
    else:
        print("例行開獎日　大樂透二、五　今彩539 一至六　威力彩一、四")
        if history:
            print("挑選期回測按現行獎級，僅計預排開獎日，缺任一所需期即略過該週。")
        print("\n\n".join(_text(rows) for rows in reports))
        print(_PRIZES)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
