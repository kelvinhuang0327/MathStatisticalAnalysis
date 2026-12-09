#!/usr/bin/env python3
"""Interactive BIG_LOTTO promotion. See docs/holdout_promotion.md."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
from datetime import date
from pathlib import Path
from typing import Any, cast

from lottolab.application.holdout.promotion import CUTOVER, check_promotion, validate_inputs

DEFAULT_LOG = Path(__file__).resolve().parents[1] / "data" / "holdout_promotion.jsonl"


def read_rows(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        value: Any = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError("JSONL rows must be objects")
        rows.append(cast(dict[str, Any], value))
    return rows


def count_checks(raw: str) -> int:
    if raw and not raw.endswith("\n"):
        raise ValueError("incomplete promotion log; manual recovery required")
    k = 0
    for line in raw.splitlines():
        record: Any = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("invalid promotion record")
        record = cast(dict[str, Any], record)
        if record.get("lottery") == "BIG_LOTTO" and record.get("holdout_id") == CUTOVER.isoformat():
            k += 1
            if record.get("k") != k or type(record.get("passed")) is not bool:
                raise ValueError("promotion log sequence invalid")
    return k


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy", required=True)
    parser.add_argument("--registration-date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--source", required=True, type=Path, help="JSON provenance object")
    parser.add_argument("--tickets", required=True, type=Path, help="100-line JSONL")
    parser.add_argument("--draws", required=True, type=Path, help="trusted 100-line outcome JSONL")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("拒絕: 需要互動終端", file=sys.stderr)
        return 2
    try:
        source: Any = json.loads(args.source.read_text(encoding="utf-8"))
        if not isinstance(source, dict):
            raise ValueError("source must be an object")
        source = cast(dict[str, Any], source)
        tickets = read_rows(args.tickets)
        draws = read_rows(args.draws)
        before = args.log.read_text(encoding="utf-8") if args.log.exists() else ""
        completed = count_checks(before)
        today = date.today()
        validate_inputs(
            args.strategy,
            args.registration_date,
            source,
            tickets,
            draws,
            today=today,
            completed_checks=completed,
        )
        print(f"策略: {args.strategy}  k: {completed + 1}  門檻: {0.05 / (completed + 1):.8f}")
        if input("輸入 y 確認晉升核對: ").strip() != "y":
            print("已取消")
            return 1
        # Open only after confirmation. All writers must use this lock and log.
        with args.log.open("a+", encoding="utf-8") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            log.seek(0)
            if count_checks(log.read()) != completed:
                raise ValueError("晉升紀錄已變更, 請重新執行並確認新的 k")
            result = check_promotion(
                args.strategy,
                args.registration_date,
                source,
                tickets,
                draws,
                today=date.today(),
                completed_checks=completed,
            )
            log.write(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")
            log.flush()
            os.fsync(log.fileno())
        print(f"{result['status']}: {result['successes']}/100, p={result['p_value']:.8g}")
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"拒絕: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
