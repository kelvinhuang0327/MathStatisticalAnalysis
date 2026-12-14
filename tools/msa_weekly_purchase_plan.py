#!/usr/bin/env python3
"""Weekly purchase list: the exact tickets to buy for every draw of one week.

For each weekly budget in TWD this lays the #707 optimizer's plan onto the
dates of one Monday-Sunday week and prints, per draw (date, lottery), the
catalog tickets, the chance of at least one prize (普獎 included), and the
week's chance recomposed from the draws next to the optimizer's own value.
Expected prize money is a secondary column only.

``--format record`` prints one JSON line per purchased draw in the forward
scoreboard's settlement shape (PR #679), ready to save as a pre-draw record.
It needs ``--db``, a read-only copy of the draw database, to number the draws,
and refuses draws that are already drawn or past 20:00 Taipei time. Nothing is
written; redirect stdout to keep the records.
"""

# ruff: noqa: RUF001 (Traditional Chinese punctuation)
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]
    import msa_forward_next
    import msa_forward_structural_log
else:
    from . import msa_forward_next, msa_forward_structural_log

from lottolab.application.weekly_budget import BIG, DAILY, POWER, Game
from lottolab.application.weekly_purchase_plan import (
    POWER_K9_UPPER_BOUND,
    DrawPurchase,
    WeekPurchasePlan,
    build_week_plan,
    forward_records,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.infrastructure.persistence.project_database_paths import (
    project_database_directory,
)

_NAMES = {BIG: "大樂透", DAILY: "今彩539", POWER: "威力彩"}
_DAYS = "一二三四五六日"
_STATUS = {"PROVEN_OPTIMUM": "已證明最佳", "BEST_KNOWN": "已知最佳（未證明）"}
_PRIZES = (
    "估計獎金為次要欄位：稅前，539 按票面未計均分上限，大樂透與威力彩按長期獎金率 56% 與 55%。"
)
_EVENT = "at least one prize including 普獎, current rules"

type DrawLoader = Callable[[Path, LotteryType], tuple[ReplayDraw, ...]]


class InputError(ValueError):
    pass


def _ratio(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


def _ticket_text(draw: DrawPurchase) -> list[str]:
    lines: list[str] = []
    for index, ticket in enumerate(draw.tickets, start=1):
        main = " ".join(f"{number:02d}" for number in ticket.main_numbers)
        zone = "" if ticket.special_number is None else f"　第二區 {ticket.special_number:02d}"
        lines.append(f"    {index:>2}. {main}{zone}")
    return lines


def text_report(week: WeekPurchasePlan) -> str:
    plan = week.plan
    sunday = week.week_start + timedelta(days=6)
    lines = [f"每週預算 NT${plan.budget:,}　{week.week_start} 至 {sunday}　至少一次中獎（含普獎）"]
    for draw in week.draws:
        head = f"{draw.draw_date}（{_DAYS[draw.draw_date.weekday()]}）{_NAMES[draw.game]}"
        if not draw.tickets:
            lines.append(f"  {head}　不買")
            continue
        status = _STATUS[draw.status] if draw.status else ""
        if draw.status == "BEST_KNOWN" and draw.game == POWER:
            status += f"，上界 {float(POWER_K9_UPPER_BOUND):.4%}"
        lines.append(
            f"  {head}　{len(draw.tickets)} 注 {draw.cost} 元　"
            f"本期中獎機率 {float(draw.probability):.4%}　{status}　"
            f"估計獎金 {float(draw.expected_prize):.2f} 元"
        )
        lines.extend(_ticket_text(draw))
    composed = week.week_probability
    verdict = "相等" if composed == plan.probability else "不相等"
    lines.append(
        f"  本週至少一次中獎 {float(composed):.4%}（逐期合成 {_ratio(composed)}）　"
        f"#707 理論值 {float(plan.probability):.4%}（{_ratio(plan.probability)}）　{verdict}"
    )
    lines.append(
        f"  花費 {plan.spent:,} 元　餘 {plan.budget - plan.spent:,} 元　"
        f"估計獎金 {float(plan.expected_prize):.2f} 元"
    )
    return "\n".join(lines)


def json_report(week: WeekPurchasePlan) -> dict[str, object]:
    plan = week.plan
    return {
        "budget_twd": plan.budget,
        "spent_twd": plan.spent,
        "remaining_twd": plan.budget - plan.spent,
        "week_start": week.week_start.isoformat(),
        "draws": [
            {
                "date": draw.draw_date.isoformat(),
                "iso_weekday": draw.draw_date.isoweekday(),
                "lottery_type": draw.game.lottery.value,
                "ticket_count": len(draw.tickets),
                "cost_twd": draw.cost,
                "tickets": [
                    {"main_numbers": list(t.main_numbers), "special_number": t.special_number}
                    for t in draw.tickets
                ],
                "probability_exact": _ratio(draw.probability),
                "probability": float(draw.probability),
                "layout_status": draw.status,
                "estimated_gross_prize_twd": float(draw.expected_prize),
            }
            for draw in week.draws
        ],
        "week_probability_exact": _ratio(week.week_probability),
        "week_probability": float(week.week_probability),
        "optimizer_probability_exact": _ratio(plan.probability),
        "optimizer_probability": float(plan.probability),
        "week_equals_optimizer": week.week_probability == plan.probability,
        "estimated_gross_prize_twd": float(plan.expected_prize),
    }


def draw_numbers(
    database: Path,
    weeks: Iterable[WeekPurchasePlan],
    *,
    loader: DrawLoader,
    closed_dates: Iterable[date],
    now: datetime,
) -> dict[tuple[str, date], str]:
    """Number every purchased draw by stepping forward from the copy's latest draw."""
    closed = frozenset(closed_dates)
    wanted: dict[Game, set[date]] = {}
    for week in weeks:
        for draw in week.purchases:
            wanted.setdefault(draw.game, set()).add(draw.draw_date)
    taipei_now = now.astimezone(msa_forward_next.TAIPEI)
    numbers: dict[tuple[str, date], str] = {}
    for game, days in wanted.items():
        for day in sorted(days):
            cutoff = datetime.combine(day, msa_forward_next.DRAW_CUTOFF, msa_forward_next.TAIPEI)
            if taipei_now >= cutoff:
                raise InputError(f"{game.lottery.value} {day}: past 20:00 Taipei, not pre-draw")
        draws = loader(database, game.lottery)
        if not draws:
            raise InputError(f"the draw copy has no {game.lottery.value} draws")
        latest = max(draws, key=lambda row: (row.draw_date, int(row.draw_number)))
        monday = min(days) - timedelta(days=min(days).weekday())
        if msa_forward_next.next_scheduled_date(latest.draw_date, closed, game.lottery) < monday:
            raise InputError(
                f"the draw copy misses {game.lottery.value} draws after {latest.draw_date}; "
                "update the copy first"
            )
        number, day = latest.draw_number, latest.draw_date
        while day < max(days):
            following = msa_forward_next.next_scheduled_date(day, closed, game.lottery)
            number = msa_forward_next.next_draw_id(number, day, following, game.lottery)
            day = following
            numbers[(game.lottery.value, day)] = number
        missing = sorted(d for d in days if (game.lottery.value, d) not in numbers)
        if missing:
            raise InputError(
                f"{game.lottery.value} {missing[0]} is already drawn or closed in the copy"
            )
    return numbers


def _git_head() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip() or None


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD") from error


def main(
    argv: Sequence[str] | None = None,
    *,
    now: datetime | None = None,
    draw_loader: DrawLoader | None = None,
    commit_reader: Callable[[], str | None] = _git_head,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--budget", type=int, nargs="+", default=[100, 300, 500, 1000])
    parser.add_argument(
        "--week",
        type=_parse_date,
        help="any date of the Monday-Sunday week; default: the next Monday, Taipei time",
    )
    parser.add_argument("--format", choices=("text", "json", "record"), default="text")
    parser.add_argument("--db", type=Path, help="read-only draw database copy (record format)")
    parser.add_argument(
        "--closed-date",
        action="append",
        type=_parse_date,
        default=[],
        help="officially closed draw date (record format; repeat for several)",
    )
    args = parser.parse_args(argv)
    observed = datetime.now(UTC) if now is None else now
    if observed.tzinfo is None or observed.utcoffset() is None:
        print("error: clock must be timezone-aware", file=sys.stderr)
        return 2
    today = observed.astimezone(msa_forward_next.TAIPEI).date()
    week_day: date = args.week or today + timedelta(days=(7 - today.weekday()) % 7)
    try:
        weeks = [build_week_plan(budget, week_day) for budget in args.budget]
        if args.format == "record":
            if args.db is None:
                raise InputError("--format record needs --db to number the draws")
            msa_forward_next.refuse_formal_database(args.db, project_database_directory())
            numbers = draw_numbers(
                args.db,
                weeks,
                loader=draw_loader or msa_forward_structural_log.load_draws,
                closed_dates=args.closed_date,
                now=observed,
            )
            recorded_at = observed.astimezone(UTC).isoformat()
            commit = commit_reader()
            for week in weeks:
                for record in forward_records(
                    week, numbers, recorded_at=recorded_at, source_commit=commit
                ):
                    print(json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False))
            return 0
    except (InputError, msa_forward_next.InputError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.format == "json":
        document = {
            "event": _EVENT,
            "prize_assumptions": _PRIZES,
            "results": [json_report(week) for week in weeks],
        }
        print(json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print("例行開獎日　大樂透二、五　今彩539 一至六　威力彩一、四（不含加開）")
        print("\n\n".join(text_report(week) for week in weeks))
        print(_PRIZES)
    return 0 if all(w.week_probability == w.plan.probability for w in weeks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
