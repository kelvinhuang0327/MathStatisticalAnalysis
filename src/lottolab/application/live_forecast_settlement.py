"""Read-only settlement of one immutable live forecast version against a draw."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from fractions import Fraction
from pathlib import Path
from typing import cast

from lottolab.application.replay_official_ranking import exact_portfolio_probability
from lottolab.domain.draws import LotteryType
from lottolab.domain.prize_evaluation import evaluate_historical_lottery_prize

_RESEARCH_SCHEMA_VERSION = 6
_SHA256_LENGTH = 64


class ForecastSettlementError(RuntimeError):
    """A stored forecast, draw, or database did not satisfy the settlement contract."""


class ForecastVersionNotFoundError(ForecastSettlementError):
    """The exact immutable forecast version does not exist."""


class SettlementStatus(StrEnum):
    SCORED = "SCORED"
    OUTCOME_UNAVAILABLE = "OUTCOME_UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class ForecastVersionKey:
    """Stable lookup identity; it deliberately contains no current-pointer fields."""

    lottery_type: str
    target_draw_number: str
    forecast_stream_id: str
    version: int

    def __post_init__(self) -> None:
        if type(self.lottery_type) is not str or not self.lottery_type.strip():
            raise ValueError("lottery_type must not be empty")
        if (
            type(self.target_draw_number) is not str
            or not self.target_draw_number.isascii()
            or not self.target_draw_number.isdecimal()
        ):
            raise ValueError("target_draw_number must contain ASCII decimal digits")
        if type(self.forecast_stream_id) is not str or not self.forecast_stream_id.strip():
            raise ValueError("forecast_stream_id must not be empty")
        if type(self.version) is not int or self.version < 1:
            raise ValueError("version must be a positive integer")

    def to_dict(self) -> dict[str, object]:
        return {
            "lottery_type": self.lottery_type,
            "target_draw_number": self.target_draw_number,
            "forecast_stream_id": self.forecast_stream_id,
            "version": self.version,
        }


@dataclass(frozen=True, slots=True)
class SettledTicket:
    ticket_id: str
    strategy_id: str
    strategy_version: str
    position: int
    main_numbers: tuple[int, ...]
    main_hits: int
    special_number_hit: bool
    prize_tier: str | None
    any_prize: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "ticket_id": self.ticket_id,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "position": self.position,
            "main_numbers": list(self.main_numbers),
            "main_hits": self.main_hits,
            "special_number_hit": self.special_number_hit,
            "prize_tier": self.prize_tier,
            "any_prize": self.any_prize,
        }


@dataclass(frozen=True, slots=True)
class ArchivedForecastTicket:
    ticket_id: str
    strategy_id: str
    strategy_version: str
    position: int
    main_numbers: tuple[int, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "ticket_id": self.ticket_id,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "position": self.position,
            "main_numbers": list(self.main_numbers),
        }


@dataclass(frozen=True, slots=True)
class LiveForecastSettlement:
    key: ForecastVersionKey
    status: SettlementStatus
    target_draw_date: str
    run_id: str
    provenance_class: str
    original_execution_provenance_status: str
    payload_sha256: str
    source_payload_sha256: str
    provenance_envelope_sha256: str
    execution_source_identity_json: str
    forecast_snapshot_sha256: str
    draw_date: str | None
    winning_main_numbers: tuple[int, ...] | None
    winning_special_number: int | None
    ticket_count: int
    repeated_ticket_count: int
    archived_tickets: tuple[ArchivedForecastTicket, ...]
    exact_portfolio_probability: Fraction | None
    any_prize: bool | None
    tickets: tuple[SettledTicket, ...]
    settlement_sha256: str

    @property
    def execution_source_identity(self) -> dict[str, object]:
        decoded = json.loads(self.execution_source_identity_json)
        return cast(dict[str, object], _json_round_trip(decoded))

    def to_dict(self) -> dict[str, object]:
        probability = self.exact_portfolio_probability
        return {
            "key": self.key.to_dict(),
            "status": self.status.value,
            "target_draw_date": self.target_draw_date,
            "run_id": self.run_id,
            "provenance_class": self.provenance_class,
            "original_execution_provenance_status": self.original_execution_provenance_status,
            "payload_sha256": self.payload_sha256,
            "source_payload_sha256": self.source_payload_sha256,
            "provenance_envelope_sha256": self.provenance_envelope_sha256,
            "execution_source_identity": self.execution_source_identity,
            "forecast_snapshot_sha256": self.forecast_snapshot_sha256,
            "draw_date": self.draw_date,
            "winning_main_numbers": (
                None if self.winning_main_numbers is None else list(self.winning_main_numbers)
            ),
            "winning_special_number": self.winning_special_number,
            "ticket_count": self.ticket_count,
            "repeated_ticket_count": self.repeated_ticket_count,
            "archived_tickets": [ticket.to_dict() for ticket in self.archived_tickets],
            "exact_portfolio_probability": (
                None
                if probability is None
                else {
                    "numerator": str(probability.numerator),
                    "denominator": str(probability.denominator),
                }
            ),
            "any_prize": self.any_prize,
            "tickets": [ticket.to_dict() for ticket in self.tickets],
            "settlement_sha256": self.settlement_sha256,
        }


@dataclass(frozen=True, slots=True)
class ForwardSettlementSummary:
    total_scored_periods: int
    successful_periods: int
    outcome_unavailable_periods: int
    cumulative_expected_hit_count: Fraction
    repeated_ticket_count: int
    summary_sha256: str

    def to_dict(self) -> dict[str, object]:
        expected = self.cumulative_expected_hit_count
        return {
            "scope": "DESCRIPTIVE_ONLY",
            "total_scored_periods": self.total_scored_periods,
            "successful_periods": self.successful_periods,
            "outcome_unavailable_periods": self.outcome_unavailable_periods,
            "cumulative_expected_hit_count": {
                "numerator": str(expected.numerator),
                "denominator": str(expected.denominator),
            },
            "repeated_ticket_count": self.repeated_ticket_count,
            "summary_sha256": self.summary_sha256,
        }


@dataclass(frozen=True, slots=True)
class _StoredForecast:
    target_draw_date: str
    run_id: str
    provenance_class: str
    original_execution_provenance_status: str
    payload: bytes
    payload_sha256: str
    source_payload_sha256: str
    provenance_envelope_sha256: str
    execution_source_identity: dict[str, object]


@dataclass(frozen=True, slots=True)
class _DrawOutcome:
    draw_date: str
    winning_main_numbers: tuple[int, ...]
    winning_special_number: int


@dataclass(frozen=True, slots=True)
class _StoredTicket:
    ticket_id: str
    strategy_id: str
    strategy_version: str
    position: int
    main_numbers: tuple[int, ...]


@contextmanager
def _read_only_transaction(path: str | Path) -> Generator[sqlite3.Connection]:
    database = Path(path).expanduser().resolve(strict=True)
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def _json_round_trip(value: object) -> object:
    return cast(object, json.loads(json.dumps(value, allow_nan=False)))


def _canonical_json(value: object) -> str:
    serializable = _json_round_trip(value)
    return json.dumps(
        serializable,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _json_sha256(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _required_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ForecastSettlementError(f"stored {field} is missing or invalid")
    return value


def _required_sha256(value: object, field: str) -> str:
    text = _required_text(value, field)
    if (
        len(text) != _SHA256_LENGTH
        or any(character not in "0123456789abcdef" for character in text)
    ):
        raise ForecastSettlementError(f"stored {field} is not a SHA-256 digest")
    return text


def _decode_json_object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, str):
        raise ForecastSettlementError(f"stored {field} is not JSON text")
    try:
        decoded = _json_round_trip(json.loads(value))
    except (TypeError, ValueError) as exc:
        raise ForecastSettlementError(f"stored {field} is invalid JSON") from exc
    if not isinstance(decoded, dict):
        raise ForecastSettlementError(f"stored {field} must be a JSON object")
    return cast(dict[str, object], decoded)


def _read_forecast_version(
    research_db: str | Path, key: ForecastVersionKey
) -> _StoredForecast:
    try:
        with _read_only_transaction(research_db) as connection:
            schema_version = connection.execute(
                "SELECT MAX(version) FROM research_schema_migrations"
            ).fetchone()
            if schema_version is None or schema_version[0] != _RESEARCH_SCHEMA_VERSION:
                raise ForecastSettlementError("research database must use Schema v6")
            rows = connection.execute(
                """
                SELECT
                    v.version,
                    v.run_id,
                    v.lottery_type,
                    v.target_draw_number,
                    v.target_draw_date,
                    v.forecast_stream_id,
                    v.provenance_class,
                    v.original_execution_provenance_status,
                    v.payload_bytes,
                    v.payload_sha256,
                    v.source_payload_sha256,
                    v.provenance_envelope_json,
                    v.provenance_envelope_sha256,
                    v.producer_json,
                    v.source_execution_json,
                    r.producer_identity,
                    r.execution_code_version,
                    r.source_commit_oid,
                    r.started_at
                FROM research_live_forecast_versions AS v
                JOIN research_runs AS r ON r.id = v.run_id
                WHERE v.lottery_type = ?
                  AND v.target_draw_number = ?
                  AND v.forecast_stream_id = ?
                  AND v.version = ?
                """,
                (
                    key.lottery_type,
                    key.target_draw_number,
                    key.forecast_stream_id,
                    key.version,
                ),
            ).fetchall()
    except ForecastSettlementError:
        raise
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise ForecastSettlementError("could not read the Schema v6 research database") from exc

    if not rows:
        raise ForecastVersionNotFoundError(
            "no immutable forecast version matches "
            f"{key.lottery_type}/{key.target_draw_number}/{key.forecast_stream_id}/v{key.version}"
        )
    if len(rows) != 1:
        raise ForecastSettlementError("immutable forecast key matched multiple stored versions")
    row = rows[0]
    if (
        row[0] != key.version
        or row[2] != key.lottery_type
        or row[3] != key.target_draw_number
        or row[5] != key.forecast_stream_id
    ):
        raise ForecastSettlementError("stored forecast version identity does not match its key")

    payload_raw = row[8]
    if isinstance(payload_raw, memoryview):
        payload_raw = payload_raw.tobytes()
    if not isinstance(payload_raw, bytes):
        raise ForecastSettlementError("stored forecast payload is not immutable bytes")
    payload_sha256 = _required_sha256(row[9], "payload_sha256")
    source_payload_sha256 = _required_sha256(row[10], "source_payload_sha256")
    if hashlib.sha256(payload_raw).hexdigest() != payload_sha256:
        raise ForecastSettlementError("stored forecast payload hash does not match its bytes")
    if source_payload_sha256 != payload_sha256:
        raise ForecastSettlementError("stored forecast source payload hash does not match payload")

    envelope = _decode_json_object(row[11], "provenance_envelope_json")
    provenance_envelope_sha256 = _required_sha256(
        row[12], "provenance_envelope_sha256"
    )
    if _json_sha256(envelope) != provenance_envelope_sha256:
        raise ForecastSettlementError("stored provenance envelope hash does not match its content")

    producer_json = row[13]
    source_execution_json = row[14]
    producer_identity: object = None
    source_execution: object = None
    if producer_json is not None:
        producer_identity = _decode_json_object(producer_json, "producer_json")
    if source_execution_json is not None:
        source_execution = _decode_json_object(source_execution_json, "source_execution_json")
    execution_source_identity = cast(
        dict[str, object],
        _json_round_trip(
            {
                "run_id": _required_text(row[1], "run_id"),
                "producer_identity": row[15],
                "execution_code_version": row[16],
                "source_commit_oid": row[17],
                "started_at": row[18],
                "producer": producer_identity,
                "source_execution": source_execution,
            }
        ),
    )
    return _StoredForecast(
        target_draw_date=_required_text(row[4], "target_draw_date"),
        run_id=_required_text(row[1], "run_id"),
        provenance_class=_required_text(row[6], "provenance_class"),
        original_execution_provenance_status=_required_text(
            row[7], "original_execution_provenance_status"
        ),
        payload=payload_raw,
        payload_sha256=payload_sha256,
        source_payload_sha256=source_payload_sha256,
        provenance_envelope_sha256=provenance_envelope_sha256,
        execution_source_identity=execution_source_identity,
    )


def _decode_ticket_numbers(value: object, ticket_id: str) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise ForecastSettlementError(f"archived ticket {ticket_id} has no number list")
    numbers = cast(list[object], value)
    if len(numbers) != 6 or any(type(number) is not int for number in numbers):
        raise ForecastSettlementError(f"archived ticket {ticket_id} is incomplete")
    typed_numbers = cast(list[int], numbers)
    if len(set(typed_numbers)) != 6:
        raise ForecastSettlementError(f"archived ticket {ticket_id} contains duplicate numbers")
    return tuple(typed_numbers)


def _stored_tickets(payload_bytes: bytes) -> tuple[_StoredTicket, ...]:
    try:
        payload = _decode_json_object(payload_bytes.decode("utf-8"), "payload_bytes")
    except UnicodeDecodeError as exc:
        raise ForecastSettlementError("stored forecast payload is not UTF-8 JSON") from exc
    strategies_raw = payload.get("native_strategies")
    tickets: list[_StoredTicket] = []
    if isinstance(strategies_raw, list):
        for strategy_raw in cast(list[object], strategies_raw):
            if not isinstance(strategy_raw, dict):
                raise ForecastSettlementError("stored native strategy is not an object")
            strategy = cast(dict[str, object], strategy_raw)
            strategy_id = _required_text(strategy.get("strategy_id"), "strategy_id")
            strategy_version = _required_text(strategy.get("strategy_version"), "strategy_version")
            positions_raw = strategy.get("native_positions")
            if not isinstance(positions_raw, list):
                raise ForecastSettlementError(f"stored strategy {strategy_id} has no positions")
            for fallback_position, position_raw in enumerate(
                cast(list[object], positions_raw), start=1
            ):
                if not isinstance(position_raw, dict):
                    raise ForecastSettlementError("stored native position is not an object")
                position_row = cast(dict[str, object], position_raw)
                position = position_row.get("position", fallback_position)
                if type(position) is not int or position < 1:
                    raise ForecastSettlementError("stored native position is invalid")
                ticket_id = f"{strategy_id}@{strategy_version}#{position}"
                tickets.append(
                    _StoredTicket(
                        ticket_id=ticket_id,
                        strategy_id=strategy_id,
                        strategy_version=strategy_version,
                        position=position,
                        main_numbers=_decode_ticket_numbers(
                            position_row.get("numbers"), ticket_id
                        ),
                    )
                )
    elif isinstance(payload.get("buckets"), list):
        for bucket_raw in cast(list[object], payload["buckets"]):
            if not isinstance(bucket_raw, dict):
                raise ForecastSettlementError("stored forecast bucket is not an object")
            bucket = cast(dict[str, object], bucket_raw)
            if bucket.get("status") != "AVAILABLE":
                continue
            bucket_id = _required_text(bucket.get("bucket"), "bucket")
            bucket_tickets = bucket.get("tickets")
            if not isinstance(bucket_tickets, list):
                raise ForecastSettlementError(f"stored bucket {bucket_id} has no tickets")
            for position, numbers_raw in enumerate(cast(list[object], bucket_tickets), start=1):
                ticket_id = f"{bucket_id}#{position}"
                tickets.append(
                    _StoredTicket(
                        ticket_id=ticket_id,
                        strategy_id=bucket_id,
                        strategy_version="",
                        position=position,
                        main_numbers=_decode_ticket_numbers(numbers_raw, ticket_id),
                    )
                )
    if not tickets:
        raise ForecastSettlementError("immutable forecast version contains no settled tickets")
    # Retain the payload's order; it is part of the immutable version identity.
    return tuple(tickets)


def _read_draw_outcome(
    draw_db: str | Path, key: ForecastVersionKey, expected_date: str
) -> _DrawOutcome | None:
    try:
        with _read_only_transaction(draw_db) as connection:
            rows = connection.execute(
                """
                SELECT draw_number, draw_date, main_numbers_json, special_numbers_json
                FROM draws
                WHERE lottery_type = ? AND draw_number = ?
                """,
                (key.lottery_type, key.target_draw_number),
            ).fetchall()
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise ForecastSettlementError("could not read the official draw database") from exc
    if not rows:
        return None
    if len(rows) != 1:
        raise ForecastSettlementError("official draw identity is not unique")
    row = rows[0]
    draw_number = _required_text(row[0], "draw_number")
    if draw_number != key.target_draw_number:
        raise ForecastSettlementError("official draw number does not match the forecast")
    draw_date = _required_text(row[1], "draw_date")
    if draw_date != expected_date:
        raise ForecastSettlementError(
            "official draw date does not match the immutable forecast target date"
        )
    try:
        parsed_date = date.fromisoformat(draw_date)
    except ValueError as exc:
        raise ForecastSettlementError("official draw date is invalid") from exc
    if parsed_date.isoformat() != draw_date:
        raise ForecastSettlementError("official draw date must use YYYY-MM-DD")
    try:
        main_raw = json.loads(_required_text(row[2], "main_numbers_json"))
        special_raw = json.loads(_required_text(row[3], "special_numbers_json"))
    except json.JSONDecodeError as exc:
        raise ForecastSettlementError("official draw numbers are invalid JSON") from exc
    if (
        not isinstance(main_raw, list)
        or not isinstance(special_raw, list)
        or len(cast(list[object], main_raw)) != 6
        or len(cast(list[object], special_raw)) != 1
        or any(type(number) is not int for number in cast(list[object], main_raw))
        or any(type(number) is not int for number in cast(list[object], special_raw))
    ):
        raise ForecastSettlementError("official draw outcome is incomplete")
    main_numbers = cast(list[int], main_raw)
    special_numbers = cast(list[int], special_raw)
    if len(set(main_numbers)) != 6 or special_numbers[0] in main_numbers:
        raise ForecastSettlementError("official draw outcome has duplicate or overlapping numbers")
    return _DrawOutcome(draw_date, tuple(main_numbers), special_numbers[0])


def _repeat_count(tickets: tuple[_StoredTicket, ...]) -> int:
    return sum(count - 1 for count in Counter(ticket.main_numbers for ticket in tickets).values())


def _fraction_payload(value: Fraction) -> dict[str, str]:
    return {"numerator": str(value.numerator), "denominator": str(value.denominator)}


def settle_live_forecast_version(
    *,
    research_db: str | Path,
    draw_db: str | Path,
    key: ForecastVersionKey,
) -> LiveForecastSettlement:
    """Settle a frozen version; no query touches ``research_live_forecast_current_pointer``."""

    if key.lottery_type != LotteryType.BIG_LOTTO.value:
        raise ForecastSettlementError("exact portfolio settlement currently supports BIG_LOTTO")
    stored = _read_forecast_version(research_db, key)
    tickets = _stored_tickets(stored.payload)
    repeated_ticket_count = _repeat_count(tickets)
    forecast_snapshot_sha256 = _json_sha256(
        {
            "key": key.to_dict(),
            "run_id": stored.run_id,
            "payload_sha256": stored.payload_sha256,
            "source_payload_sha256": stored.source_payload_sha256,
            "provenance_envelope_sha256": stored.provenance_envelope_sha256,
            "execution_source_identity": stored.execution_source_identity,
            "tickets": [
                {
                    "ticket_id": ticket.ticket_id,
                    "strategy_id": ticket.strategy_id,
                    "strategy_version": ticket.strategy_version,
                    "position": ticket.position,
                    "main_numbers": list(ticket.main_numbers),
                }
                for ticket in tickets
            ],
        }
    )
    draw = _read_draw_outcome(draw_db, key, stored.target_draw_date)
    if draw is None:
        status = SettlementStatus.OUTCOME_UNAVAILABLE
        exact_probability = None
        any_prize = None
        ticket_results: tuple[SettledTicket, ...] = ()
        draw_date = None
        winning_main_numbers = None
        winning_special_number = None
    else:
        lottery_type = LotteryType(key.lottery_type)
        ticket_results_list: list[SettledTicket] = []
        for ticket in tickets:
            evaluation = evaluate_historical_lottery_prize(
                lottery_type=lottery_type,
                target_draw_id=key.target_draw_number,
                predicted_main_numbers=ticket.main_numbers,
                predicted_special_number=None,
                winning_main_numbers=draw.winning_main_numbers,
                winning_special_number=draw.winning_special_number,
            )
            ticket_results_list.append(
                SettledTicket(
                    ticket_id=ticket.ticket_id,
                    strategy_id=ticket.strategy_id,
                    strategy_version=ticket.strategy_version,
                    position=ticket.position,
                    main_numbers=ticket.main_numbers,
                    main_hits=evaluation.zone1_hits,
                    special_number_hit=evaluation.zone2_hit,
                    prize_tier=evaluation.prize_tier,
                    any_prize=evaluation.is_winner,
                )
            )
        ticket_results = tuple(ticket_results_list)
        exact_probability = exact_portfolio_probability(
            tuple(ticket.main_numbers for ticket in tickets)
        )
        any_prize = any(ticket.any_prize for ticket in ticket_results)
        status = SettlementStatus.SCORED
        draw_date = draw.draw_date
        winning_main_numbers = draw.winning_main_numbers
        winning_special_number = draw.winning_special_number

    unhashed_result: dict[str, object] = {
        "key": key.to_dict(),
        "status": status.value,
        "target_draw_date": stored.target_draw_date,
        "run_id": stored.run_id,
        "provenance_class": stored.provenance_class,
        "original_execution_provenance_status": stored.original_execution_provenance_status,
        "payload_sha256": stored.payload_sha256,
        "source_payload_sha256": stored.source_payload_sha256,
        "provenance_envelope_sha256": stored.provenance_envelope_sha256,
        "execution_source_identity": stored.execution_source_identity,
        "forecast_snapshot_sha256": forecast_snapshot_sha256,
        "draw_date": draw_date,
        "winning_main_numbers": (
            None if winning_main_numbers is None else list(winning_main_numbers)
        ),
        "winning_special_number": winning_special_number,
        "ticket_count": len(tickets),
        "repeated_ticket_count": repeated_ticket_count,
        "archived_tickets": [
            {
                "ticket_id": ticket.ticket_id,
                "strategy_id": ticket.strategy_id,
                "strategy_version": ticket.strategy_version,
                "position": ticket.position,
                "main_numbers": list(ticket.main_numbers),
            }
            for ticket in tickets
        ],
        "exact_portfolio_probability": (
            None if exact_probability is None else _fraction_payload(exact_probability)
        ),
        "any_prize": any_prize,
        "tickets": [ticket.to_dict() for ticket in ticket_results],
    }
    settlement_sha256 = _json_sha256(unhashed_result)
    return LiveForecastSettlement(
        key=key,
        status=status,
        target_draw_date=stored.target_draw_date,
        run_id=stored.run_id,
        provenance_class=stored.provenance_class,
        original_execution_provenance_status=stored.original_execution_provenance_status,
        payload_sha256=stored.payload_sha256,
        source_payload_sha256=stored.source_payload_sha256,
        provenance_envelope_sha256=stored.provenance_envelope_sha256,
        execution_source_identity_json=_canonical_json(stored.execution_source_identity),
        forecast_snapshot_sha256=forecast_snapshot_sha256,
        draw_date=draw_date,
        winning_main_numbers=winning_main_numbers,
        winning_special_number=winning_special_number,
        ticket_count=len(tickets),
        repeated_ticket_count=repeated_ticket_count,
        archived_tickets=tuple(
            ArchivedForecastTicket(
                ticket_id=ticket.ticket_id,
                strategy_id=ticket.strategy_id,
                strategy_version=ticket.strategy_version,
                position=ticket.position,
                main_numbers=ticket.main_numbers,
            )
            for ticket in tickets
        ),
        exact_portfolio_probability=exact_probability,
        any_prize=any_prize,
        tickets=ticket_results,
        settlement_sha256=settlement_sha256,
    )


def summarize_forward_settlements(
    settlements: tuple[LiveForecastSettlement, ...] | list[LiveForecastSettlement],
) -> ForwardSettlementSummary:
    """Aggregate forward results as descriptive counts and exact expectations only."""

    scored = [row for row in settlements if row.status is SettlementStatus.SCORED]
    unavailable = sum(row.status is SettlementStatus.OUTCOME_UNAVAILABLE for row in settlements)
    expected = sum(
        (row.exact_portfolio_probability or Fraction(0, 1) for row in scored), Fraction(0, 1)
    )
    repeated = sum(row.repeated_ticket_count for row in settlements)
    successful = sum(row.any_prize is True for row in scored)
    summary_content: dict[str, object] = {
        "scope": "DESCRIPTIVE_ONLY",
        "total_scored_periods": len(scored),
        "successful_periods": successful,
        "outcome_unavailable_periods": unavailable,
        "cumulative_expected_hit_count": _fraction_payload(expected),
        "repeated_ticket_count": repeated,
    }
    return ForwardSettlementSummary(
        total_scored_periods=len(scored),
        successful_periods=successful,
        outcome_unavailable_periods=unavailable,
        cumulative_expected_hit_count=expected,
        repeated_ticket_count=repeated,
        summary_sha256=_json_sha256(summary_content),
    )


__all__ = [
    "ArchivedForecastTicket",
    "ForecastSettlementError",
    "ForecastVersionKey",
    "ForecastVersionNotFoundError",
    "ForwardSettlementSummary",
    "LiveForecastSettlement",
    "SettledTicket",
    "SettlementStatus",
    "settle_live_forecast_version",
    "summarize_forward_settlements",
]
