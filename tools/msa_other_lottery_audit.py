#!/usr/bin/env python3
"""Read-only exact win-probability audit for 539 and Power Lotto portfolios.

Usage:
    msa_other_lottery_audit.py --lottery DAILY_539 --tickets "1,2,3,4,5;6,7,8,9,10"
    msa_other_lottery_audit.py --lottery POWER_LOTTO --tickets "1,2,3,4,5,6+1;7,8,9,10,11,12+2"
    msa_other_lottery_audit.py --lottery DAILY_539 --layouts [--table]

Prints the exact probability of winning at least one official prize per draw,
the independent-random baseline, the best-known layout with the same ticket
count and the probability after remapping onto it. ``--layouts`` prints the
best-known layout table instead. Nothing is read or written besides stdout.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import cast

from lottolab.application.other_lottery_win_probability_audit import (
    DAILY_539,
    LOTTERIES,
    audit_power,
    audit_t539,
    audit_to_json,
    layout_table,
    layout_table_to_json,
)

LABELS = {DAILY_539: "今彩539 (中 2 個以上)", "POWER_LOTTO": "威力彩 (任一官方獎)"}


def _numbers(text: str) -> list[int]:
    try:
        return [int(part) for part in text.split(",") if part.strip()]
    except ValueError as exc:
        raise ValueError(f"not a list of integers: {text!r}") from exc


def parse_tickets(lottery: str, text: str) -> list[list[int]] | list[tuple[list[int], int]]:
    chunks = [chunk.strip() for chunk in text.replace("\n", ";").split(";") if chunk.strip()]
    if not chunks:
        raise ValueError("no tickets given")
    if lottery == DAILY_539:
        return [_numbers(chunk) for chunk in chunks]
    power: list[tuple[list[int], int]] = []
    for chunk in chunks:
        numbers, plus, zone = chunk.partition("+")
        if not plus:
            raise ValueError(f"Power Lotto ticket needs '+zone': {chunk!r}")
        zone_numbers = _numbers(zone)
        if len(zone_numbers) != 1:
            raise ValueError(f"Power Lotto ticket needs one zone number: {chunk!r}")
        power.append((_numbers(numbers), zone_numbers[0]))
    return power


def _percent(value: object) -> str:
    return "無" if value is None else f"{value}%"


def format_audit(payload: dict[str, object]) -> str:
    return "\n".join(
        [
            f"{LABELS[str(payload['lottery'])]}, 注數: {payload['ticket_count']}",
            f"精確中獎機率: {_percent(payload['probability_percent'])}",
            f"隨機選號基準: {_percent(payload['random_probability_percent'])} "
            f"(結構增益 {payload['structural_gain_percent']} 個百分點)",
            f"最佳已知版面: {_percent(payload['best_known_probability_percent'])}, "
            f"改用後: {_percent(payload['remapped_probability_percent'])}",
        ]
    )


def format_layouts(rows: list[dict[str, object]]) -> str:
    lines = ["注數 | 最佳已知版面 | 隨機 | 結構增益(百分點) | 已證明最佳"]
    lines.extend(
        f"{row['ticket_count']} | {row['best_known_probability_percent']}% | "
        f"{row['random_probability_percent']}% | {row['structural_gain_percent']} | "
        f"{'是' if row['proven_optimal'] else '未證明'}"
        for row in rows
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="539 / Power Lotto exact audit (read-only)")
    parser.add_argument("--lottery", required=True, choices=LOTTERIES)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--tickets")
    source.add_argument("--layouts", action="store_true")
    parser.add_argument("--table", action="store_true")
    args = parser.parse_args(argv)
    lottery = cast(str, args.lottery)

    try:
        if args.layouts:
            rows = layout_table_to_json(layout_table(lottery))
            print(format_layouts(rows) if args.table else json.dumps(rows, indent=2))
            return 0
        tickets = parse_tickets(lottery, cast(str, args.tickets))
        audit = (
            audit_t539(cast(list[list[int]], tickets))
            if lottery == DAILY_539
            else audit_power(cast(list[tuple[list[int], int]], tickets))
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    payload = audit_to_json(audit)
    print(format_audit(payload) if args.table else json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
