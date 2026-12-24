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
_BOUNDARY_FILE = Path(__file__).resolve().parents[1] / "config/holdout_boundaries.json"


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
    safe = sorted(allowed)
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


def _eligible_draw_ids(values: list[str], reserved: set[str], start_draw: str) -> list[str]:
    """Keep reserved IDs out of the draw loader's input."""
    return sorted(number for number in values if number >= start_draw and number not in reserved)


def _validate_pre_draw_prediction(document: dict[str, object]) -> tuple[tuple[int, ...], ...]:
    """Validate cutoff and ticket faces before a prediction can be scored."""
    created_value = document.get("prediction_created_at")
    draw_date_value = document.get("draw_date")
    if type(created_value) is not str or not created_value:
        raise ValueError("缺少預測時間")
    if type(draw_date_value) is not str or not draw_date_value:
        raise ValueError("缺少開獎日期")
    created = datetime.fromisoformat(created_value)
    if created.tzinfo is None:
        raise ValueError("預測時間缺少時區")
    cutoff = datetime.combine(date.fromisoformat(draw_date_value), time(20), _TZ)
    if created >= cutoff:
        raise ValueError("晚於或等於台北時間 20:00 截止")
    if document.get("prediction_temporal_class") != "PRE_DRAW":
        raise ValueError("非 PRE_DRAW")
    tickets_value = document.get("tickets")
    if not isinstance(tickets_value, list) or not tickets_value:
        raise ValueError("沒有票")
    numbers_list: list[tuple[int, ...]] = []
    tickets: list[dict[str, object]] = []
    for raw_ticket in cast(list[object], tickets_value):
        if not isinstance(raw_ticket, dict):
            raise ValueError("票資料格式錯誤")
        ticket = cast(dict[str, object], raw_ticket)
        tickets.append(ticket)
        numbers_list.append(_ticket_numbers(ticket.get("predicted_numbers")))
    numbers = tuple(numbers_list)
    if len(set(numbers)) != len(numbers):
        raise ValueError("票面重複")
    return numbers


def _ticket_numbers(value: object) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise ValueError("invalid six-number ticket")
    raw_numbers = cast(list[object], value)
    if len(raw_numbers) != 6:
        raise ValueError("invalid six-number ticket")
    numbers: list[int] = []
    for raw_number in raw_numbers:
        if type(raw_number) is not int or not 1 <= raw_number <= 49:
            raise ValueError("invalid six-number ticket")
        numbers.append(raw_number)
    if len(set(numbers)) != 6:
        raise ValueError("invalid six-number ticket")
    return tuple(numbers)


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
    boundary_value: object = json.loads(_BOUNDARY_FILE.read_text(encoding="utf-8"))
    boundary = cast(dict[str, object], cast(dict[str, object], boundary_value)["BIG_LOTTO"])
    reserved = set(cast(list[str], boundary["holdout_draw_ids"])) | set(
        cast(list[str], boundary["deferred_selection_draw_ids"])
    )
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
        by_stream: dict[str, list[tuple[datetime, Path, dict[str, object]]]] = {}
        for path in files:
            try:
                raw: object = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    raise ValueError("預測內容不是物件")
                d = cast(dict[str, object], raw)
                stream_value = d.get("strategy_id")
                if type(stream_value) is not str or not stream_value:
                    raise ValueError("缺少策略識別碼")
                stream = stream_value
                _validate_pre_draw_prediction(d)
                created_at = datetime.fromisoformat(cast(str, d["prediction_created_at"]))
                by_stream.setdefault(stream, []).append((created_at, path, d))
            except Exception as exc:
                excluded.append({"draw": number, "file": str(path), "reason": str(exc)})
        for stream, versions in sorted(by_stream.items()):
            versions.sort(key=lambda item: (item[0], str(item[1])))
            if len(versions) > 1:
                for _, duplicate_path, _ in versions[1:]:
                    excluded.append({"draw": number, "stream": stream,
                                     "file": str(duplicate_path),
                                     "reason": "multiple valid predictions; earliest selected"})
            if number not in draws:
                missing.append({"draw": number, "stream": stream, "reason": "沒有開獎資料"})
                continue
            d = versions[0][2]
            stream_ids.add(stream)
            ts: list[dict[str, object]] = [
                {
                    "strategy_id": stream,
                    "strategy_version": str(d.get("strategy_version", "")),
                    "main_numbers": list(_ticket_numbers(t["predicted_numbers"])),
                }
                    for t in cast(list[dict[str, object]], d["tickets"])
            ]
            probability = exact_portfolio_probability(
                tuple(_ticket_numbers(t["main_numbers"]) for t in ts)
            )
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
            p = cast(dict[str, object], json.loads(pf.read_text(encoding="utf-8")))
            if number in draws:
                for k in (5, 10, 20):
                    raw_tickets = cast(list[dict[str, object]], p[f"k{k}"])
                    ts: list[dict[str, object]] = [
                        {
                            "strategy_id": f"sealed_geometry_k{k}",
                            "strategy_version": "5.0.0",
                            "main_numbers": list(_ticket_numbers(t["predicted_numbers"])),
                        }
                        for t in raw_tickets
                    ]
                    computed = exact_portfolio_probability(
                        tuple(_ticket_numbers(t["main_numbers"]) for t in ts)
                    )
                    provenance = cast(dict[str, object], p["geometry_provenance"])
                    details = cast(dict[str, object], provenance[f"k{k}"])
                    recorded = Fraction(str(details["official_any_prize_probability"]))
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
    report: dict[str, object] = {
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
