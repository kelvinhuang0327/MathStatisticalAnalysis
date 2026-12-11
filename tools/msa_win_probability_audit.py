#!/usr/bin/env python3
"""Read-only exact win-probability audit of one Big Lotto portfolio.

Usage:
    msa_win_probability_audit.py --tickets "1,2,3,4,5,6;7,8,9,10,11,12"
    msa_win_probability_audit.py --json portfolio.json   # [[...], ...] or {"tickets": [...]}
    msa_win_probability_audit.py --tickets "..." --table

Prints, for the formal ranked prize (普獎 excluded) and for any prize (普獎
included): the exact probability of winning at least one prize per draw, the
independent-random baseline, the structural gain, the best-known layout with
the same ticket count, and the probability after remapping onto it.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from lottolab.application.biglotto_win_probability_audit import (
    WinProbabilityAudit,
    audit_portfolio,
    audit_to_json,
)

DEFINITION_LABELS = {
    "OFFICIAL_RANKED_PRIZE": "正式排名獎 (不含普獎)",
    "OFFICIAL_ANY_PRIZE": "任何獎 (含普獎)",
}


def parse_ticket_text(text: str) -> list[list[int]]:
    """Parse ``1,2,3,4,5,6;7,8,...`` (semicolons or newlines between tickets)."""
    tickets: list[list[int]] = []
    for chunk in text.replace("\n", ";").split(";"):
        if not chunk.strip():
            continue
        try:
            tickets.append([int(part) for part in chunk.replace(" ", ",").split(",") if part])
        except ValueError as exc:
            raise ValueError(f"ticket {chunk.strip()!r} must be comma-separated integers") from exc
    return tickets


def parse_ticket_json(raw: str) -> list[list[int]]:
    payload: object = json.loads(raw)
    if isinstance(payload, dict):
        payload = cast(dict[str, object], payload).get("tickets")
    if not isinstance(payload, list):
        raise ValueError('JSON must be a list of tickets or an object with a "tickets" list')
    tickets: list[list[int]] = []
    for item in cast(list[object], payload):
        if not isinstance(item, list):
            raise ValueError("each ticket must be a JSON array of integers")
        numbers = cast(list[object], item)
        if any(type(number) is not int for number in numbers):
            raise ValueError("each ticket must be a JSON array of integers")
        tickets.append(cast(list[int], numbers))
    return tickets


def _percent(value: float | None) -> str:
    return "—" if value is None else f"{value:.4f}%"


def format_table(audit: WinProbabilityAudit) -> str:
    payload = audit_to_json(audit)
    lines = [f"注數: {audit.ticket_count}"]
    if audit.has_duplicate_tickets:
        lines.append("注意: 有重複的注, 重複的注不會提高中獎機率。")
    for entry in cast(list[dict[str, object]], payload["definitions"]):
        label = DEFINITION_LABELS[str(entry["definition"])]
        gain = cast(float, entry["structural_gain_percent"])
        lines.append("")
        lines.append(label)
        probability = cast(float, entry["probability_percent"])
        lines.append(f"  這組號碼每期至少中一個獎: {_percent(probability)}")
        lines.append(
            f"  同注數隨機獨立選號: {_percent(cast(float, entry['random_probability_percent']))}"
            f" (結構增益 {gain:+.4f} 個百分點)"
        )
        source = entry["best_known_source"]
        if source is None:
            lines.append("  這個注數還沒有最佳已知版面。")
            continue
        lines.append(
            f"  同注數最佳已知版面 ({source}): "
            f"{_percent(cast(float | None, entry['best_known_probability_percent']))}"
            f", 差距 {cast(float, entry['gap_to_best_known_percent']):.4f} 個百分點"
        )
        lines.append(
            "  保留你的號碼偏好、改用該版面後: "
            f"{_percent(cast(float | None, entry['remapped_probability_percent']))}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--tickets", help='tickets as "1,2,3,4,5,6;7,8,9,10,11,12"')
    source.add_argument("--json", type=Path, help="JSON file with the tickets; - reads stdin")
    parser.add_argument("--table", action="store_true", help="print a readable summary")
    args = parser.parse_args(argv)

    try:
        if args.tickets is not None:
            tickets = parse_ticket_text(cast(str, args.tickets))
        else:
            path = cast(Path, args.json)
            raw = sys.stdin.read() if str(path) == "-" else path.read_text(encoding="utf-8")
            tickets = parse_ticket_json(raw)
        audit = audit_portfolio(tickets)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.table:
        print(format_table(audit))
    else:
        print(json.dumps(audit_to_json(audit), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
