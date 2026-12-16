"""Settle the weekly purchase list's pre-draw forward records against drawn numbers.

``weekly_purchase_plan.forward_records`` writes one ``OUTCOME_UNAVAILABLE`` record
per purchased draw before the draw. Once the draw is in a draw database copy,
``settle_record`` turns it into a ``SCORED`` record with the same key: the same
fields, plus the winning numbers and each ticket's official prize result
(any prize, 普獎 included). The forward scoreboard and the weekly report keep the
``SCORED`` record over the pre-draw one. Nothing here reads a clock or writes a file.

A record is refused when its hash does not match, when it is not a weekly-plan
pre-draw record, or when its ``recorded_at`` is not before 20:00 Taipei time on
its draw date. A draw whose number or date disagrees with the record is refused.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final, cast

from lottolab.application.weekly_purchase_plan import (
    FORECAST_STREAM_ID,
    RECORD_STATUS,
    STRATEGY_ID,
    require_pre_draw,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import evaluate_historical_lottery_prize

SCORED: Final = "SCORED"
PROJECTED_NUMBER_MISMATCH: Final = "PROJECTED_NUMBER_MISMATCH"
SCHEDULE_PROJECTED: Final = "SCHEDULE_PROJECTED"
_MAIN_COUNT: Final = {
    LotteryType.BIG_LOTTO: 6,
    LotteryType.DAILY_539: 5,
    LotteryType.POWER_LOTTO: 6,
}


class SettlementInputError(ValueError):
    """A pre-draw record or a draw does not match the settlement contract."""


@dataclass(frozen=True, slots=True)
class DrawnNumbers:
    lottery_type: LotteryType
    draw_number: str
    draw_date: date
    main_numbers: tuple[int, ...]
    special_number: int | None


def _canonical_json(value: object) -> str:
    try:
        return json.dumps(
            json.loads(json.dumps(value, allow_nan=False)),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as error:
        raise SettlementInputError("record contains a non-JSON value") from error


def record_sha256(record: Mapping[str, object]) -> str:
    """SHA-256 of the canonical record without its own ``settlement_sha256``."""
    unsigned = {key: value for key, value in record.items() if key != "settlement_sha256"}
    return hashlib.sha256(_canonical_json(unsigned).encode("utf-8")).hexdigest()


def _object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SettlementInputError(f"{field} must be a JSON object")
    return cast(dict[str, object], value)


def _text(value: object, field: str) -> str:
    if type(value) is not str or not value:
        raise SettlementInputError(f"{field} must be a non-empty string")
    return value


def _numbers(value: object, field: str) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise SettlementInputError(f"{field} must be a list of integers")
    items = cast(list[object], value)
    if any(type(item) is not int for item in items):
        raise SettlementInputError(f"{field} must be a list of integers")
    return tuple(cast(list[int], items))


@dataclass(frozen=True, slots=True)
class PreDrawRecord:
    record: dict[str, object]
    lottery_type: LotteryType
    target_draw_number: str
    target_draw_date: date
    recorded_at: datetime
    numbering_basis: str | None = None


def read_pre_draw_record(value: object, source: str = "record") -> PreDrawRecord:
    """Validate one weekly-plan pre-draw record, including its pre-draw record time."""
    record = _object(value, source)
    stored = _text(record.get("settlement_sha256"), f"{source}.settlement_sha256")
    if stored != record_sha256(record):
        raise SettlementInputError(f"{source}: settlement hash mismatch")
    if record.get("status") != RECORD_STATUS:
        raise SettlementInputError(f"{source}: only {RECORD_STATUS} pre-draw records settle")
    key = _object(record.get("key"), f"{source}.key")
    try:
        lottery = LotteryType(_text(key.get("lottery_type"), "key.lottery_type"))
    except ValueError as error:
        raise SettlementInputError(f"{source}: unsupported lottery_type") from error
    number = _text(key.get("target_draw_number"), "key.target_draw_number")
    if not number.isascii() or not number.isdecimal():
        raise SettlementInputError(f"{source}: key.target_draw_number must be digits")
    stream = _text(key.get("forecast_stream_id"), "key.forecast_stream_id")
    if not stream.startswith(f"{FORECAST_STREAM_ID}_"):
        raise SettlementInputError(f"{source}: not a weekly purchase list record")
    try:
        target_date = date.fromisoformat(_text(record.get("target_draw_date"), "target_draw_date"))
        recorded_at = datetime.fromisoformat(_text(record.get("recorded_at"), "recorded_at"))
    except ValueError as error:
        raise SettlementInputError(
            f"{source}: target_draw_date or recorded_at is invalid"
        ) from error
    try:
        require_pre_draw(recorded_at, target_date)
    except ValueError as error:
        raise SettlementInputError(f"{source}: {error}") from error
    numbering_basis_value = record.get("numbering_basis")
    numbering_basis: str | None = None
    if numbering_basis_value is not None:
        if numbering_basis_value != SCHEDULE_PROJECTED:
            raise SettlementInputError(f"{source}: unsupported numbering_basis")
        start = _object(record.get("numbering_projection_start"), "numbering_projection_start")
        start_number = _text(start.get("draw_number"), "numbering_projection_start.draw_number")
        if not start_number.isascii() or not start_number.isdecimal():
            raise SettlementInputError(
                f"{source}: numbering_projection_start.draw_number must be digits"
            )
        try:
            start_date_text = _text(start.get("draw_date"), "numbering_projection_start.draw_date")
            start_date = date.fromisoformat(start_date_text)
        except ValueError as error:
            raise SettlementInputError(
                f"{source}: numbering_projection_start.draw_date is invalid"
            ) from error
        if start_date.isoformat() != start_date_text or start_date >= target_date:
            raise SettlementInputError(
                f"{source}: numbering_projection_start must precede target_draw_date"
            )
        numbering_basis = SCHEDULE_PROJECTED
    tickets = record.get("archived_tickets")
    if not isinstance(tickets, list) or not tickets:
        raise SettlementInputError(f"{source}: archived_tickets must not be empty")
    if record.get("ticket_count") != len(cast(list[object], tickets)):
        raise SettlementInputError(f"{source}: ticket_count does not match archived_tickets")
    for raw in cast(list[object], tickets):
        if _object(raw, "archived ticket").get("strategy_id") != STRATEGY_ID:
            raise SettlementInputError(f"{source}: ticket is not from {STRATEGY_ID}")
    return PreDrawRecord(record, lottery, number, target_date, recorded_at, numbering_basis)


def _check_draw(pre: PreDrawRecord, draw: DrawnNumbers) -> None:
    if draw.lottery_type is not pre.lottery_type or draw.draw_number != pre.target_draw_number:
        raise SettlementInputError("draw identity does not match the record key")
    if draw.draw_date != pre.target_draw_date:
        raise SettlementInputError(
            f"{pre.lottery_type.value} {pre.target_draw_number} was drawn on {draw.draw_date}, "
            f"the record targets {pre.target_draw_date}"
        )
    if len(draw.main_numbers) != _MAIN_COUNT[draw.lottery_type]:
        raise SettlementInputError("draw has the wrong count of main numbers")
    needs_special = draw.lottery_type is not LotteryType.DAILY_539
    if (draw.special_number is not None) != needs_special:
        raise SettlementInputError("draw special number does not fit its lottery")


def mark_projected_number_mismatch(
    pre: PreDrawRecord, actual_draws: tuple[DrawnNumbers, ...]
) -> dict[str, object]:
    """Keep a projected record as an explicit, unscored mismatch with official identities."""
    if pre.numbering_basis != SCHEDULE_PROJECTED:
        raise SettlementInputError("only schedule-projected records can be marked as mismatched")
    unique = {
        (draw.draw_number, draw.draw_date): draw
        for draw in actual_draws
        if draw.lottery_type is pre.lottery_type
    }
    if not unique:
        raise SettlementInputError("a projected-number mismatch needs an official draw")
    observed = [
        {"draw_number": number, "draw_date": drawn_date.isoformat()}
        for (number, drawn_date), _draw in sorted(
            unique.items(), key=lambda entry: (entry[0][1], int(entry[0][0]))
        )
    ]
    expected = f"{pre.target_draw_number} on {pre.target_draw_date.isoformat()}"
    actual = "; ".join(f"{item['draw_number']} on {item['draw_date']}" for item in observed)
    record = {key: value for key, value in pre.record.items() if key != "settlement_sha256"}
    record |= {
        "status": PROJECTED_NUMBER_MISMATCH,
        "draw_date": None,
        "any_prize": None,
        "tickets": [],
        "actual_draws": observed,
        "mismatch_reason": (
            f"no official draw has both projected number/date {expected}; observed {actual}"
        ),
    }
    record["settlement_sha256"] = record_sha256(record)
    return record


def settle_record(pre: PreDrawRecord, draw: DrawnNumbers) -> dict[str, object]:
    """The ``SCORED`` record for ``pre`` and its drawn numbers, with a fresh hash."""
    _check_draw(pre, draw)
    settled: list[dict[str, object]] = []
    for raw in cast(list[object], pre.record["archived_tickets"]):
        ticket = _object(raw, "archived ticket")
        main = _numbers(ticket.get("main_numbers"), "ticket.main_numbers")
        special = ticket.get("special_number")
        if special is not None and type(special) is not int:
            raise SettlementInputError("ticket.special_number must be an integer")
        if (special is not None) != (pre.lottery_type is LotteryType.POWER_LOTTO):
            raise SettlementInputError("only Power Lotto tickets carry a special number")
        if len(main) != _MAIN_COUNT[pre.lottery_type]:
            raise SettlementInputError("ticket has the wrong count of main numbers")
        result = evaluate_historical_lottery_prize(
            lottery_type=pre.lottery_type,
            target_draw_id=pre.target_draw_number,
            predicted_main_numbers=main,
            predicted_special_number=special,
            winning_main_numbers=draw.main_numbers,
            winning_special_number=draw.special_number,
        )
        settled.append(
            ticket
            | {
                "main_hits": result.zone1_hits,
                "special_number_hit": result.zone2_hit,
                "prize_tier": result.prize_tier,
                "any_prize": result.is_winner,
            }
        )
    record = {key: value for key, value in pre.record.items() if key != "settlement_sha256"}
    record |= {
        "status": SCORED,
        "draw_date": draw.draw_date.isoformat(),
        "winning_main_numbers": list(draw.main_numbers),
        "winning_special_number": draw.special_number,
        "any_prize": any(cast(bool, ticket["any_prize"]) for ticket in settled),
        "tickets": settled,
    }
    record["settlement_sha256"] = record_sha256(record)
    return record


__all__ = [
    "PROJECTED_NUMBER_MISMATCH",
    "SCHEDULE_PROJECTED",
    "SCORED",
    "DrawnNumbers",
    "PreDrawRecord",
    "SettlementInputError",
    "mark_projected_number_mismatch",
    "read_pre_draw_record",
    "record_sha256",
    "settle_record",
]
