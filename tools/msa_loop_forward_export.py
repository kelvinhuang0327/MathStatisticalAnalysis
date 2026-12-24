#!/usr/bin/env python3
"""Export read-only operational forecasts as forward-scoreboard settlement records."""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import date, datetime, time
from fractions import Fraction
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from lottolab.application.replay_official_ranking import exact_portfolio_probability
from lottolab.application.weekly_plan_settlement import record_sha256
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import evaluate_historical_lottery_prize

_TZ = ZoneInfo("Asia/Taipei")


def _canonical(value: object) -> str:
    return json.dumps(
        json.loads(json.dumps(value, allow_nan=False)),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _load_draws(database: Path, allowed: set[str]) -> dict[str, dict[str, object]]:
    """Read only eligible forward draws; reserved identifiers never reach SQL."""
    result: dict[str, dict[str, object]] = {}
    safe = sorted(number for number in allowed if number not in _RESERVED)
    if not safe:
        return result
    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
    try:
        connection.execute("PRAGMA query_only=ON")
        marks = ",".join("?" for _ in safe)
        rows = connection.execute(
            "SELECT draw_number, draw_date, main_numbers_json, special_numbers_json "
            f"FROM draws WHERE lottery_type='BIG_LOTTO' AND draw_number IN ({marks})",
            safe,
        )
        for number, draw_date, main, special in rows:
            special_values = json.loads(special) if isinstance(special, str) else list(special)
            result[str(number)] = {
                "draw_date": str(draw_date),
                "main": json.loads(main) if isinstance(main, str) else list(main),
                "special": special_values[0] if special_values else None,
            }
    finally:
        connection.close()
    return result


_RESERVED: set[str] = set()


def _eligible_draw_ids(values: list[str], reserved: set[str], start_draw: str) -> list[str]:
    """Keep reserved IDs out of the draw loader's input."""
    return sorted(number for number in values if number >= start_draw and number not in reserved)


def _validate_pre_draw_prediction(document: dict[str, object]) -> tuple[tuple[int, ...], ...]:
    """Validate cutoff and ticket faces before a prediction can be scored."""
    created = datetime.fromisoformat(str(document["prediction_created_at"]))
    cutoff = datetime.combine(date.fromisoformat(str(document["draw_date"])), time(20), _TZ)
    if created >= cutoff:
        raise ValueError("晚於或等於台北時間 20:00 截止")
    if document.get("prediction_temporal_class") != "PRE_DRAW":
        raise ValueError("非 PRE_DRAW")
    tickets = document.get("tickets")
    if not isinstance(tickets, list) or not tickets:
        raise ValueError("沒有票")
    numbers = tuple(
        _ticket_numbers(t.get("predicted_numbers")) for t in tickets if isinstance(t, dict)
    )
    if len(numbers) != len(tickets):
        raise ValueError("票資料格式錯誤")
    if len(set(numbers)) != len(numbers):
        raise ValueError("票面重複")
    return numbers


def _ticket_numbers(value: object) -> tuple[int, ...]:
    if (
        not isinstance(value, list)
        or len(value) != 6
        or any(type(x) is not int or not 1 <= x <= 49 for x in value)
        or len(set(value)) != 6
    ):
        raise ValueError("invalid six-number ticket")
    return tuple(value)


def _scored_record(
    number: str,
    draw: dict[str, object],
    key_id: str,
    version: int,
    tickets: list[dict[str, object]],
    exact: Fraction,
) -> dict[str, object]:
    settled: list[dict[str, object]] = []
    main_draw = tuple(cast(list[int], draw["main"]))
    for ticket in tickets:
        numbers = _ticket_numbers(ticket["main_numbers"])
        outcome = evaluate_historical_lottery_prize(
            lottery_type=LotteryType.BIG_LOTTO,
            target_draw_id=number,
            predicted_main_numbers=numbers,
            predicted_special_number=None,
            winning_main_numbers=main_draw,
            winning_special_number=cast(int | None, draw["special"]),
        )
        settled.append(ticket | {"any_prize": outcome.is_winner})
    rec: dict[str, object] = {
        "key": {
            "lottery_type": "BIG_LOTTO",
            "target_draw_number": number,
            "forecast_stream_id": key_id,
            "version": version,
        },
        "status": "SCORED",
        "draw_date": draw["draw_date"],
        "tickets": settled,
        "any_prize": any(cast(bool, t["any_prize"]) for t in settled),
        "exact_portfolio_probability": f"{exact.numerator}/{exact.denominator}",
        "archived_tickets": tickets,
    }
    rec["settlement_sha256"] = record_sha256(rec)
    return rec


def export(loop_root: Path, draw_db: Path, output: Path, start_draw: str) -> dict[str, object]:
    # Read the scheduler config as part of the source contract, even when metadata is advisory.
    json.loads((loop_root / "config.json").read_text(encoding="utf-8"))
    boundary = json.loads(
        (Path(__file__).resolve().parents[1] / "config/holdout_boundaries.json").read_text(
            encoding="utf-8"
        )
    )["BIG_LOTTO"]
    reserved = set(boundary["holdout_draw_ids"]) | set(boundary["deferred_selection_draw_ids"])
    available = [p.name for p in (loop_root / "predictions").iterdir() if p.is_dir()]
    candidates = _eligible_draw_ids(available, reserved, start_draw)
    # Check the boundary before loading any outcome rows.
    draws = _load_draws(draw_db, set(candidates))
    records: list[dict[str, object]] = []
    excluded: list[dict[str, str]] = []
    missing: list[dict[str, str]] = []
    stream_ids: set[str] = set()
    for number in candidates:
        folder = loop_root / "predictions" / number
        files = sorted(folder.rglob("*.json"))
        by_stream: dict[str, list[tuple[Path, dict[str, object]]]] = {}
        for path in files:
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                stream = str(d["strategy_id"])
                _validate_pre_draw_prediction(d)
                by_stream.setdefault(stream, []).append((path, d))
            except Exception as exc:
                excluded.append({"draw": number, "file": str(path), "reason": str(exc)})
        for stream, versions in sorted(by_stream.items()):
            if len(versions) > 1:
                excluded.append({"draw": number, "stream": stream, "reason": "同期多份預測"})
                continue
            if number not in draws:
                missing.append({"draw": number, "stream": stream, "reason": "沒有開獎資料"})
                continue
            d = versions[0][1]
            stream_ids.add(stream)
            ts = [
                {
                    "strategy_id": stream,
                    "strategy_version": str(d.get("strategy_version", "")),
                    "main_numbers": list(_ticket_numbers(t["predicted_numbers"])),
                }
                for t in d["tickets"]
            ]
            probability = exact_portfolio_probability(tuple(tuple(t["main_numbers"]) for t in ts))
            records.append(_scored_record(number, draws[number], stream, 1, ts, probability))
        if not files:
            missing.append({"draw": number, "stream": "*", "reason": "整期缺預測"})
        pf = (
            loop_root
            / "forecasts"
            / number
            / "B649_SEALED_GEOMETRY_PORTFOLIO"
            / "5.0.0"
            / "final_portfolio_payload.json"
        )
        if pf.exists():
            p = json.loads(pf.read_text(encoding="utf-8"))
            if number in draws:
                for k in (5, 10, 20):
                    ts = [
                        {
                            "strategy_id": f"sealed_geometry_k{k}",
                            "strategy_version": "5.0.0",
                            "main_numbers": list(_ticket_numbers(t["predicted_numbers"])),
                        }
                        for t in p[f"k{k}"]
                    ]
                    computed = exact_portfolio_probability(
                        tuple(tuple(t["main_numbers"]) for t in ts)
                    )
                    recorded = Fraction(
                        str(p["geometry_provenance"][f"k{k}"]["official_any_prize_probability"])
                    )
                    if computed != recorded:
                        raise ValueError(
                            f"{number} k{k} probability mismatch: {computed} != {recorded}"
                        )
                    stream = f"sealed_geometry_k{k}"
                    stream_ids.add(stream)
                    records.append(_scored_record(number, draws[number], stream, 1, ts, computed))
            else:
                missing.append(
                    {
                        "draw": number,
                        "stream": "sealed_geometry_k5/k10/k20",
                        "reason": "沒有開獎資料",
                    }
                )
        else:
            excluded.append({"draw": number, "reason": "缺 sealed geometry payload"})
    output.mkdir(parents=True, exist_ok=True)
    (output / "records").mkdir(exist_ok=True)
    (output / "records" / "forecasts.jsonl").write_text(
        "".join(_canonical(r) + "\n" for r in records), encoding="utf-8"
    )
    report = {
        "start_draw": start_draw,
        "reserved_excluded_without_draw_read": sorted(reserved),
        "records": len(records),
        "missing": missing,
        "excluded": excluded,
        "streams": sorted(stream_ids),
        "status_note": "前瞻期僅作描述統計，不單獨宣稱顯著。",  # noqa: RUF001
    }
    (output / "manifest.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loop-root", type=Path, required=True)
    parser.add_argument("--draw-db", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start-draw", default="115000113")
    args = parser.parse_args()
    print(
        json.dumps(
            export(args.loop_root, args.draw_db, args.output, args.start_draw),
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
