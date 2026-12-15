#!/usr/bin/env python3
"""Print a read-only weekly summary of settled prospective forecast records."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction
from pathlib import Path
from typing import cast

from lottolab.application.holdout.promotion import draw_upper_bound
from lottolab.application.holdout.read_guard import HoldoutReadError, assert_no_reserved_draws
from lottolab.application.live_forecast_settlement import (
    ForecastSettlementError,
    ForecastVersionKey,
    LiveForecastSettlement,
    settle_live_forecast_version,
)
from lottolab.application.replay_official_ranking import (
    exact_daily_539_portfolio_probability,
    exact_portfolio_probability,
    exact_power_lotto_portfolio_probability,
)
from lottolab.application.structural_forward_log import draw_cutoff
from lottolab.infrastructure.persistence.research_repository import SQLiteResearchRepository

LOTTERIES: tuple[str, ...] = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
TICKET_COUNTS: tuple[int, ...] = tuple(range(1, 11))
GAINS_PP: tuple[int, ...] = (1, 2)
DEFAULT_POWER_RESULTS = Path(__file__).resolve().parents[1] / (
    "docs/research/forward-power-sample-size-r1.json"
)
STATUS_NOTE = "前瞻期只作描述統計，不單獨宣稱顯著。"  # noqa: RUF001
SampleKey = tuple[str, int, int]


class WeeklyReportInputError(ValueError):
    """A settlement log or detection-power result is malformed."""


@dataclass(frozen=True, slots=True)
class _Observation:
    lottery_type: str
    target_draw_number: str
    forecast_stream_id: str
    version: int
    target_date: date
    ticket_count: int
    status: str
    won: bool | None
    probability: Fraction | None
    settlement_sha256: str


def _object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise WeeklyReportInputError(f"{field} must be a JSON object")
    return cast(dict[str, object], value)


def _text(value: object, field: str) -> str:
    if type(value) is not str or not value:
        raise WeeklyReportInputError(f"{field} must be a non-empty string")
    return value


def _positive_int(value: object, field: str) -> int:
    if type(value) is not int or value < 1:
        raise WeeklyReportInputError(f"{field} must be a positive integer")
    return value


def _round_trip_json(value: object) -> object:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError) as error:
        raise WeeklyReportInputError("input contains a non-JSON value") from error


def _canonical_json(value: object) -> str:
    serializable = _round_trip_json(value)
    return json.dumps(
        serializable,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _fraction(value: object, field: str) -> Fraction | None:
    if value is None:
        return None
    try:
        if isinstance(value, dict):
            raw = cast(dict[str, object], value)
            numerator = raw.get("numerator")
            denominator = raw.get("denominator")
            if type(numerator) not in {int, str} or type(denominator) not in {int, str}:
                raise ValueError
            result = Fraction(int(str(numerator)), int(str(denominator)))
        elif type(value) in {int, float, str}:
            result = Fraction(str(value))
        else:
            raise ValueError
    except (TypeError, ValueError, ZeroDivisionError) as error:
        raise WeeklyReportInputError(f"{field} is not an exact probability") from error
    if not 0 <= result <= 1:
        raise WeeklyReportInputError(f"{field} is outside [0, 1]")
    return result


def _ticket_rows(record: Mapping[str, object]) -> list[dict[str, object]]:
    for field in ("tickets", "archived_tickets"):
        value = record.get(field)
        if isinstance(value, list) and value:
            return [_object(item, f"{field}[]") for item in cast(list[object], value)]
    raise WeeklyReportInputError("settled record has no tickets to calculate exact probability")


def _numbers(ticket: Mapping[str, object]) -> tuple[int, ...]:
    value = ticket.get("main_numbers", ticket.get("numbers"))
    if not isinstance(value, list):
        raise WeeklyReportInputError("ticket.main_numbers must be a list")
    numbers = cast(list[object], value)
    if any(type(number) is not int for number in numbers):
        raise WeeklyReportInputError("ticket.main_numbers must contain integers")
    return tuple(cast(list[int], numbers))


def _calculated_probability(record: Mapping[str, object], lottery_type: str) -> Fraction:
    tickets = _ticket_rows(record)
    try:
        if lottery_type == "BIG_LOTTO":
            return exact_portfolio_probability(tuple(_numbers(ticket) for ticket in tickets))
        if lottery_type == "DAILY_539":
            return exact_daily_539_portfolio_probability(
                tuple(_numbers(ticket) for ticket in tickets)
            )
        if lottery_type == "POWER_LOTTO":
            portfolio: list[tuple[tuple[int, ...], int]] = []
            for ticket in tickets:
                zone = ticket.get(
                    "special_number",
                    ticket.get("predicted_special_number", ticket.get("zone2_number")),
                )
                if type(zone) is not int:
                    raise WeeklyReportInputError("Power Lotto ticket requires a zone 2 number")
                portfolio.append((_numbers(ticket), zone))
            return exact_power_lotto_portfolio_probability(tuple(portfolio))
    except (ValueError, ZeroDivisionError) as error:
        raise WeeklyReportInputError(
            f"could not calculate exact probability for {lottery_type}"
        ) from error
    raise WeeklyReportInputError(f"unsupported lottery_type {lottery_type!r}")


def _record_identity(record: Mapping[str, object]) -> tuple[str, str, str, int]:
    key = _object(record.get("key"), "key")
    lottery_type = _text(key.get("lottery_type"), "key.lottery_type")
    if lottery_type not in LOTTERIES:
        raise WeeklyReportInputError(f"unsupported lottery_type {lottery_type!r}")
    draw_number = _text(key.get("target_draw_number"), "key.target_draw_number")
    if not draw_number.isascii() or not draw_number.isdecimal():
        raise WeeklyReportInputError("key.target_draw_number must be ASCII decimal digits")
    stream_id = _text(key.get("forecast_stream_id"), "key.forecast_stream_id")
    version_value = key.get("version")
    if type(version_value) is not int or version_value < 1:
        raise WeeklyReportInputError("key.version must be a positive integer")
    return lottery_type, draw_number, stream_id, version_value


def _parse_date(value: object, field: str) -> date:
    text = _text(value, field)
    try:
        parsed = date.fromisoformat(text)
    except ValueError as error:
        raise WeeklyReportInputError(f"{field} must be an ISO date") from error
    if parsed.isoformat() != text:
        raise WeeklyReportInputError(f"{field} must use YYYY-MM-DD format")
    return parsed


def _was_committed_before_draw(value: object, target_draw_date: object) -> bool:
    timestamp = _text(value, "committed_at")
    try:
        committed_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        cutoff = draw_cutoff(_text(target_draw_date, "target_draw_date"))
    except ValueError as error:
        raise WeeklyReportInputError("forecast commit or target date is invalid") from error
    if committed_at.tzinfo is None or committed_at.utcoffset() is None:
        raise WeeklyReportInputError("committed_at must include a timezone")
    return committed_at < cutoff


def _observation(value: object, source: str) -> _Observation:
    record = _object(value, source)
    lottery_type, draw_number, stream_id, version = _record_identity(record)
    status = _text(record.get("status"), "status")
    if status not in {"SCORED", "OUTCOME_UNAVAILABLE"}:
        raise WeeklyReportInputError(f"unsupported settlement status {status!r}")
    settlement_sha256 = _text(record.get("settlement_sha256"), "settlement_sha256")
    if len(settlement_sha256) != 64 or any(
        character not in "0123456789abcdef" for character in settlement_sha256
    ):
        raise WeeklyReportInputError("settlement_sha256 must be a lowercase SHA-256 digest")
    unsigned = dict(record)
    del unsigned["settlement_sha256"]
    expected_hash = hashlib.sha256(_canonical_json(unsigned).encode("utf-8")).hexdigest()
    if settlement_sha256 != expected_hash:
        raise WeeklyReportInputError(
            f"settlement hash mismatch for {lottery_type}/{draw_number}/v{version}"
        )

    target_date = _parse_date(record.get("target_draw_date"), "target_draw_date")
    ticket_count = _positive_int(record.get("ticket_count"), "ticket_count")
    if status == "OUTCOME_UNAVAILABLE":
        if record.get("any_prize") is not None or record.get("draw_date") is not None:
            raise WeeklyReportInputError("unavailable outcome must not contain a scored result")
        won = None
        probability = None
    else:
        draw_date = _parse_date(record.get("draw_date"), "draw_date")
        if draw_date != target_date:
            raise WeeklyReportInputError("draw_date does not match target_draw_date")
        won_value = record.get("any_prize")
        if type(won_value) is not bool:
            raise WeeklyReportInputError("scored record any_prize must be a boolean")
        probability = _fraction(
            record.get("exact_portfolio_probability"), "exact_portfolio_probability"
        )
        if probability is None:
            probability = _calculated_probability(record, lottery_type)
        won = won_value
    return _Observation(
        lottery_type=lottery_type,
        target_draw_number=draw_number,
        forecast_stream_id=stream_id,
        version=version,
        target_date=target_date,
        ticket_count=ticket_count,
        status=status,
        won=won,
        probability=probability,
        settlement_sha256=settlement_sha256,
    )


def _document_observations(document: object, source: str) -> list[_Observation]:
    if isinstance(document, list):
        values = cast(list[object], document)
        return [_observation(value, f"{source}[{index}]") for index, value in enumerate(values)]
    return [_observation(document, source)]


def read_settlements(log_dir: Path) -> tuple[_Observation, ...]:
    """Read #679 settlement JSON or JSONL files without modifying them."""
    if log_dir.exists() and not log_dir.is_dir():
        raise WeeklyReportInputError("--log-dir must point to a directory")
    if not log_dir.exists():
        return ()
    paths = sorted(
        path
        for path in log_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in {".json", ".jsonl"}
    )
    observations: list[_Observation] = []
    for path in paths:
        try:
            contents = path.read_text(encoding="utf-8")
        except OSError as error:
            raise WeeklyReportInputError(f"cannot read settlement log {path}") from error
        if path.suffix.lower() == ".jsonl":
            for line_number, line in enumerate(contents.splitlines(), start=1):
                if not line.strip():
                    continue
                try:
                    document: object = json.loads(line)
                except json.JSONDecodeError as error:
                    raise WeeklyReportInputError(
                        f"invalid JSON in {path} at line {line_number}"
                    ) from error
                observations.extend(
                    _document_observations(document, f"{path}:{line_number}")
                )
        else:
            try:
                document = json.loads(contents)
            except json.JSONDecodeError as error:
                raise WeeklyReportInputError(f"invalid JSON in {path}") from error
            observations.extend(_document_observations(document, str(path)))
    return tuple(observations)


def _latest_draw_by_lottery(draw_database: Path) -> dict[str, int]:
    connection: sqlite3.Connection | None = None
    try:
        resolved = draw_database.expanduser().resolve(strict=True)
        connection = sqlite3.connect(
            f"{resolved.as_uri()}?mode=ro", uri=True, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        latest_draw_by_lottery: dict[str, int] = {}
        for lottery_type in LOTTERIES:
            upper_bound = draw_upper_bound(lottery_type)
            if upper_bound is None:
                raise WeeklyReportInputError(
                    f"--draw-db has no draw bound for {lottery_type}"
                )
            rows = connection.execute(
                """
                SELECT lottery_type, draw_number
                FROM draws
                WHERE lottery_type = ? AND CAST(draw_number AS INTEGER) <= ?
                """,
                (lottery_type, upper_bound),
            ).fetchall()
            try:
                assert_no_reserved_draws(
                    lottery_type,
                    [row["draw_number"] for row in rows],
                    entry_point="tools/msa_weekly_forward_report.py",
                )
            except HoldoutReadError as error:
                raise WeeklyReportInputError(str(error)) from error
            for row in rows:
                lottery_value = row["lottery_type"]
                draw_value = row["draw_number"]
                if type(lottery_value) is not str or type(draw_value) is not str:
                    raise WeeklyReportInputError("draws contains an invalid lottery/draw identity")
                try:
                    draw_number = int(draw_value)
                except ValueError as error:
                    raise WeeklyReportInputError(
                        "draws contains a non-numeric draw number"
                    ) from error
                latest_draw_by_lottery[lottery_value] = max(
                    draw_number, latest_draw_by_lottery.get(lottery_value, -1)
                )
    except (sqlite3.Error, OSError) as error:
        raise WeeklyReportInputError("--draw-db must contain readable draw records") from error
    finally:
        if connection is not None:
            connection.close()
    return latest_draw_by_lottery


def read_logged_settlements(
    log_dir: Path, research_database: Path, draw_database: Path
) -> tuple[_Observation, ...]:
    """Read #679 settlement logs and verify their forecast versions were pre-draw."""
    observations = read_settlements(log_dir)
    connection: sqlite3.Connection | None = None
    try:
        research_path = research_database.expanduser().resolve(strict=True)
        connection = sqlite3.connect(
            f"{research_path.as_uri()}?mode=ro", uri=True, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        forecast_rows = connection.execute(
            """
            SELECT lottery_type, target_draw_number, forecast_stream_id, version,
                   target_draw_date, committed_at
            FROM research_live_forecast_versions
            """
        ).fetchall()
    except (sqlite3.Error, OSError) as error:
        raise WeeklyReportInputError(
            "--research-db must contain immutable forecast-version records"
        ) from error
    finally:
        if connection is not None:
            connection.close()

    forecast_metadata: dict[tuple[str, str, str, int], tuple[str, str]] = {}
    for row in forecast_rows:
        values = (
            row["lottery_type"],
            row["target_draw_number"],
            row["forecast_stream_id"],
            row["version"],
            row["target_draw_date"],
            row["committed_at"],
        )
        lottery_value, draw_value, stream_value, version_value, date_value, committed_value = values
        if (
            type(lottery_value) is not str
            or type(draw_value) is not str
            or type(stream_value) is not str
            or type(version_value) is not int
            or type(date_value) is not str
            or type(committed_value) is not str
        ):
            raise WeeklyReportInputError("research forecast metadata is malformed")
        forecast_metadata[(lottery_value, draw_value, stream_value, version_value)] = (
            date_value,
            committed_value,
        )

    latest_draw_by_lottery = _latest_draw_by_lottery(draw_database)
    verified: list[_Observation] = []
    for observation in observations:
        identity = (
            observation.lottery_type,
            observation.target_draw_number,
            observation.forecast_stream_id,
            observation.version,
        )
        metadata = forecast_metadata.get(identity)
        if metadata is None:
            raise WeeklyReportInputError(
                "settlement log does not match an immutable forecast version: "
                f"{observation.lottery_type}/{observation.target_draw_number}/v{observation.version}"
            )
        target_date, committed_at = metadata
        if target_date != observation.target_date.isoformat():
            raise WeeklyReportInputError(
                "settlement target date does not match its forecast version"
            )
        if not _was_committed_before_draw(committed_at, target_date):
            raise WeeklyReportInputError(
                "settlement log references a forecast committed after its draw cutoff"
            )
        latest_draw = latest_draw_by_lottery.get(observation.lottery_type)
        if latest_draw is None or int(observation.target_draw_number) > latest_draw:
            continue
        verified.append(observation)
    return tuple(verified)


def read_database_settlements(
    research_database: Path, draw_database: Path | None = None
) -> tuple[_Observation, ...]:
    """Settle eligible immutable versions from separate read-only databases."""
    try:
        research_path = research_database.expanduser().resolve(strict=True)
    except OSError as error:
        raise WeeklyReportInputError("--research-db must be an existing SQLite database") from error
    try:
        draw_path = (
            research_path
            if draw_database is None
            else draw_database.expanduser().resolve(strict=True)
        )
    except OSError as error:
        raise WeeklyReportInputError("--draw-db must be an existing SQLite database") from error

    latest_draw_by_lottery = _latest_draw_by_lottery(draw_path)

    connection = None
    try:
        connection = sqlite3.connect(
            f"{research_path.as_uri()}?mode=ro", uri=True, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        forecast_rows = connection.execute(
            """
            SELECT lottery_type, target_draw_number, target_draw_date,
                   forecast_stream_id, version, committed_at
            FROM research_live_forecast_versions
            ORDER BY lottery_type, target_draw_number, forecast_stream_id, version
            """
        ).fetchall()
    except (sqlite3.Error, OSError) as error:
        raise WeeklyReportInputError(
            "--research-db must contain immutable forecast-version records"
        ) from error
    finally:
        if connection is not None:
            connection.close()

    keys: list[ForecastVersionKey] = []
    for row in forecast_rows:
        lottery_value = _text(row["lottery_type"], "research forecast lottery_type")
        draw_number = _text(row["target_draw_number"], "research forecast target_draw_number")
        target_draw_date = _text(row["target_draw_date"], "research forecast target_draw_date")
        stream_id = _text(row["forecast_stream_id"], "research forecast forecast_stream_id")
        version = row["version"]
        if type(version) is not int:
            raise WeeklyReportInputError("research forecast version must be an integer")
        if not _was_committed_before_draw(row["committed_at"], target_draw_date):
            continue
        latest_draw = latest_draw_by_lottery.get(lottery_value)
        if latest_draw is None:
            continue
        try:
            if int(draw_number) > latest_draw:
                continue
        except ValueError as error:
            raise WeeklyReportInputError("forecast target draw number is not numeric") from error
        try:
            keys.append(
                ForecastVersionKey(
                    lottery_type=lottery_value,
                    target_draw_number=draw_number,
                    forecast_stream_id=stream_id,
                    version=version,
                )
            )
        except ValueError as error:
            raise WeeklyReportInputError("research forecast key is malformed") from error

    if not keys:
        return ()
    try:
        repository = SQLiteResearchRepository.for_existing_database(research_path)
    except (OSError, ValueError) as error:
        raise WeeklyReportInputError("could not open immutable forecast records") from error
    observations: list[_Observation] = []
    for key in keys:
        try:
            settlement: LiveForecastSettlement = settle_live_forecast_version(
                forecast_repository=repository,
                draw_db=draw_path,
                key=key,
            )
            observations.append(_observation(settlement.to_dict(), "--db settlement"))
        except (ForecastSettlementError, OSError, ValueError) as error:
            raise WeeklyReportInputError(
                "could not settle "
                f"{key.lottery_type}/{key.target_draw_number}/v{key.version}"
            ) from error
    return tuple(observations)


def load_detection_targets(path: Path = DEFAULT_POWER_RESULTS) -> dict[SampleKey, int]:
    """Read the exact n values published by the #706 calculation."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise WeeklyReportInputError(f"cannot read #706 sample-size results from {path}") from error
    root = _object(document, "sample-size file")
    payload = _object(root.get("payload"), "payload")
    lotteries = _object(payload.get("lotteries"), "payload.lotteries")
    targets: dict[SampleKey, int] = {}
    for lottery_type, rows_value in lotteries.items():
        if lottery_type not in LOTTERIES or not isinstance(rows_value, list):
            raise WeeklyReportInputError("#706 lottery rows are malformed")
        for row_value in cast(list[object], rows_value):
            row = _object(row_value, "lottery row")
            ticket_count = _positive_int(row.get("ticket_count"), "ticket_count")
            gains = row.get("gains")
            if not isinstance(gains, list):
                raise WeeklyReportInputError("#706 gains must be a list")
            for gain_value in cast(list[object], gains):
                gain = _object(gain_value, "gain")
                gain_pp = gain.get("gain_pp")
                if type(gain_pp) is not int or gain_pp not in GAINS_PP:
                    continue
                n_exact = _positive_int(gain.get("n_exact"), "n_exact")
                key = (lottery_type, ticket_count, gain_pp)
                if key in targets:
                    raise WeeklyReportInputError(f"duplicate #706 sample-size result for {key}")
                targets[key] = n_exact
    return targets


def _latest_versions(
    observations: Sequence[_Observation], stream_id: str | None
) -> list[_Observation]:
    latest: dict[tuple[str, str, str], _Observation] = {}
    for observation in observations:
        if stream_id is not None and observation.forecast_stream_id != stream_id:
            continue
        key = (
            observation.lottery_type,
            observation.target_draw_number,
            observation.forecast_stream_id,
        )
        previous = latest.get(key)
        if previous is None or observation.version > previous.version:
            latest[key] = observation
        elif observation.version == previous.version:
            if previous.status == "OUTCOME_UNAVAILABLE" and observation.status == "SCORED":
                latest[key] = observation
            elif previous.status == "SCORED" and observation.status == "OUTCOME_UNAVAILABLE":
                continue
            elif observation.settlement_sha256 != previous.settlement_sha256:
                raise WeeklyReportInputError(
                    "conflicting records for "
                    f"{observation.lottery_type}/{observation.target_draw_number}/"
                    f"{observation.forecast_stream_id}/v{observation.version}"
                )
    selected = list(latest.values())
    by_period: dict[tuple[str, str, int], _Observation] = {}
    for observation in selected:
        period_key = (
            observation.lottery_type,
            observation.target_draw_number,
            observation.ticket_count,
        )
        previous = by_period.get(period_key)
        if previous is not None and previous.forecast_stream_id != observation.forecast_stream_id:
            raise WeeklyReportInputError(
                "multiple forecast streams share one lottery/draw/ticket-count period; "
                "select one with --forecast-stream-id"
            )
        by_period[period_key] = observation
    return selected


def build_weekly_report(
    observations: Sequence[_Observation],
    detection_targets: Mapping[SampleKey, int],
    *,
    forecast_stream_id: str | None = None,
) -> dict[str, object]:
    """Aggregate scored periods by ISO week and retain cumulative progress."""
    selected = _latest_versions(observations, forecast_stream_id)
    all_weeks = sorted(
        {
            f"{observation.target_date.isocalendar().year}-W"
            f"{observation.target_date.isocalendar().week:02d}"
            for observation in selected
        }
    )
    records_by_week_group: dict[tuple[str, str, int], list[_Observation]] = defaultdict(list)
    for observation in selected:
        calendar = observation.target_date.isocalendar()
        week = f"{calendar.year}-W{calendar.week:02d}"
        records_by_week_group[(week, observation.lottery_type, observation.ticket_count)].append(
            observation
        )

    cumulative_periods: dict[tuple[str, int], int] = defaultdict(int)
    weeks: list[dict[str, object]] = []
    report_weeks: list[str | None] = list(all_weeks)
    if not report_weeks:
        report_weeks.append(None)
    for week in report_weeks:
        rows: list[dict[str, object]] = []
        for lottery_type in LOTTERIES:
            for ticket_count in TICKET_COUNTS:
                group_key = (lottery_type, ticket_count)
                observations_for_week = (
                    []
                    if week is None
                    else records_by_week_group.get((week, lottery_type, ticket_count), [])
                )
                scored = [item for item in observations_for_week if item.status == "SCORED"]
                unavailable = sum(
                    item.status == "OUTCOME_UNAVAILABLE" for item in observations_for_week
                )
                wins = sum(item.won is True for item in scored)
                settled_periods = len(scored)
                if settled_periods:
                    observed_rate = Fraction(wins, settled_periods)
                    expected_rate = sum(
                        (item.probability or Fraction(0) for item in scored), Fraction(0)
                    ) / settled_periods
                    gap = observed_rate - expected_rate
                else:
                    observed_rate = None
                    expected_rate = None
                    gap = None

                cumulative_periods[group_key] += settled_periods
                cumulative = cumulative_periods[group_key]
                targets = {
                    gain: detection_targets.get((lottery_type, ticket_count, gain))
                    for gain in GAINS_PP
                }
                remaining = {
                    gain: (
                        None
                        if targets[gain] is None
                        else max(cast(int, targets[gain]) - cumulative, 0)
                    )
                    for gain in GAINS_PP
                }
                if settled_periods:
                    status = "HAS_DATA"
                elif unavailable:
                    status = "OUTCOME_UNAVAILABLE"
                else:
                    status = "NO_DATA"
                rows.append(
                    {
                        "lottery_type": lottery_type,
                        "ticket_count": ticket_count,
                        "forecast_records": len(observations_for_week),
                        "outcome_unavailable_periods": unavailable,
                        "wins": wins,
                        "settled_periods": settled_periods,
                        "observed_rate": None if observed_rate is None else float(observed_rate),
                        "theoretical_probability": (
                            None if expected_rate is None else float(expected_rate)
                        ),
                        "gap": None if gap is None else float(gap),
                        "cumulative_settled_periods": cumulative,
                        "n_exact_plus_1pp": targets[1],
                        "remaining_plus_1pp": remaining[1],
                        "n_exact_plus_2pp": targets[2],
                        "remaining_plus_2pp": remaining[2],
                        "status": status,
                    }
                )
        weeks.append({"iso_week": week, "rows": rows})
    return {
        "status": "DESCRIPTIVE_ONLY",
        "forecast_stream_id": forecast_stream_id,
        "weeks": weeks,
        "status_note": STATUS_NOTE,
        "method_note": (
            "理論機率是 #679 settlement 每期精確中獎機率的平均。剩餘期數以每個彩種和注數的"
            "已結算目標期數扣除 #706 n_exact。每個目標開獎期最多計一次。"
        ),
    }


def _percentage(value: object) -> str:
    if not isinstance(value, (int, float)):
        return "尚無資料"
    return f"{value * 100:.2f}%"


def _percentage_point(value: object) -> str:
    if not isinstance(value, (int, float)):
        return "尚無資料"
    return f"{value * 100:+.2f} 個百分點"


def _target_and_remaining(target: object, remaining: object) -> str:
    if type(target) is not int or type(remaining) is not int:
        return "尚無資料"
    return f"{target:,} / {remaining:,}"


def render_markdown(report: Mapping[str, object]) -> str:
    """Render the same report payload as a Markdown table."""
    weeks_value = report.get("weeks")
    weeks = cast(list[dict[str, object]], weeks_value) if isinstance(weeks_value, list) else []
    lines = [
        "# 前瞻週報",
        "",
        f"{report.get('status_note', STATUS_NOTE)}",
        "",
        "剩餘期數欄位為「#706 n_exact / 尚差期數」。無已結算紀錄時，各率差顯示「尚無資料」。",  # noqa: RUF001
        "",
        "| ISO 週 | 彩種 | 注數 | 中獎期數 / 已結算期數 | 實際中獎率 | 理論機率 | 差距 | "
        "+1 pp 目標 / 尚差 | +2 pp 目標 / 尚差 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for week_item in weeks:
        week_value = week_item.get("iso_week")
        week_label = "尚無資料" if week_value is None else str(week_value)
        rows_value = week_item.get("rows")
        rows = cast(list[dict[str, object]], rows_value) if isinstance(rows_value, list) else []
        for row in rows:
            row_status = row.get("status")
            actual = _percentage(row.get("observed_rate"))
            theoretical = _percentage(row.get("theoretical_probability"))
            gap = _percentage_point(row.get("gap"))
            if row_status == "OUTCOME_UNAVAILABLE":
                actual = theoretical = gap = "尚無資料"
            lines.append(
                "| "
                + " | ".join(
                    (
                        week_label,
                        str(row.get("lottery_type")),
                        str(row.get("ticket_count")),
                        f"{row.get('wins')} / {row.get('settled_periods')}",
                        actual,
                        theoretical,
                        gap,
                        _target_and_remaining(
                            row.get("n_exact_plus_1pp"), row.get("remaining_plus_1pp")
                        ),
                        _target_and_remaining(
                            row.get("n_exact_plus_2pp"), row.get("remaining_plus_2pp")
                        ),
                    )
                )
                + " |"
            )
    lines.extend(("", str(report.get("method_note", "")), ""))
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-dir", type=Path, help="#679 hashed settlement JSON/JSONL directory")
    parser.add_argument(
        "--db", type=Path, help="existing SQLite DB with draws and immutable forecasts (read-only)"
    )
    parser.add_argument("--research-db", type=Path, help="read-only immutable forecast database")
    parser.add_argument("--draw-db", type=Path, help="read-only official draw database")
    parser.add_argument(
        "--format", choices=("markdown", "json"), default="markdown", help="output format"
    )
    parser.add_argument(
        "--power-results", type=Path, default=DEFAULT_POWER_RESULTS, help="#706 result JSON"
    )
    parser.add_argument(
        "--forecast-stream-id",
        help="select one stream when multiple streams cover the same lottery/draw/ticket count",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.db is None and args.research_db is None:
        parser.error("provide --db, or --log-dir with both --research-db and --draw-db")
    if args.db is not None and (args.research_db is not None or args.draw_db is not None):
        parser.error("--db cannot be combined with --research-db or --draw-db")
    if (args.research_db is None) != (args.draw_db is None):
        parser.error("--research-db and --draw-db must be provided together")
    if args.log_dir is not None and args.research_db is None:
        parser.error("--log-dir requires --research-db and --draw-db to verify pre-draw records")
    if args.log_dir is not None and args.db is not None:
        parser.error("--log-dir cannot be combined with --db")
    try:
        if args.db is not None:
            observations = read_database_settlements(args.db)
        elif args.log_dir is not None and args.research_db is not None and args.draw_db is not None:
            observations = read_logged_settlements(
                args.log_dir, args.research_db, args.draw_db
            )
        elif args.research_db is not None and args.draw_db is not None:
            observations = read_database_settlements(args.research_db, args.draw_db)
        else:
            parser.error("--research-db and --draw-db must be provided together")
        report = build_weekly_report(
            observations,
            load_detection_targets(args.power_results),
            forecast_stream_id=args.forecast_stream_id,
        )
    except (OSError, ValueError) as error:
        print(f"weekly forward report error: {error}", file=sys.stderr)
        return 2
    if args.format == "json":
        output = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
    else:
        output = render_markdown(report)
    sys.stdout.write(output + ("" if output.endswith("\n") else "\n"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
