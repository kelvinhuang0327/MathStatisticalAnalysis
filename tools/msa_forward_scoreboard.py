#!/usr/bin/env python3
"""Print a read-only descriptive scoreboard for settled forward forecasts.

``--log-dir`` reads settlement JSON/JSONL files written by
``msa_forward_settle.py``. ``--db`` reads an existing SQLite database in
read-only mode, settles every forecast version whose target period is not
after the latest draw in that database, and keeps the results in memory.
Neither input is modified.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT / "src")]

from lottolab.application.holdout.promotion import draw_upper_bound
from lottolab.application.holdout.read_guard import HoldoutReadError, assert_no_reserved_draws
from lottolab.application.holdout.sequential_e_value import sequential_e_value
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
from lottolab.infrastructure.persistence.research_repository import SQLiteResearchRepository

STATUS_NOTE = "前瞻期僅作描述統計，不單獨宣稱顯著。"  # noqa: RUF001
LOTTERY_TYPES = frozenset({"BIG_LOTTO", "DAILY_539", "POWER_LOTTO"})
_HEX_DIGITS = frozenset("0123456789abcdef")
_GroupKey = tuple[str, str, str]
_SETTLEMENT_STATUS_RANK = {
    "OUTCOME_UNAVAILABLE": 0,
    "PROJECTED_NUMBER_MISMATCH": 1,
    "SCORED": 2,
}


class ScoreboardInputError(ValueError):
    """An input record or database does not match the read-only contract."""


@dataclass(frozen=True, slots=True)
class _Ticket:
    strategy_id: str
    strategy_version_hash: str
    main_numbers: tuple[int, ...]
    special_number: int | None
    any_prize: bool | None


@dataclass(frozen=True, slots=True)
class _Period:
    target_draw_number: str
    target_draw_date: str
    status: str
    won: bool
    exact_probability: Fraction | None


def _object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ScoreboardInputError(f"{field} must be a JSON object")
    return cast(dict[str, object], value)


def _text(value: object, field: str) -> str:
    if type(value) is not str or not value:
        raise ScoreboardInputError(f"{field} must be a non-empty string")
    return value


def _json_round_trip(value: object) -> object:
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (TypeError, ValueError) as error:
        raise ScoreboardInputError("input contains a non-JSON value") from error


def _canonical_json(value: object) -> str:
    serializable = _json_round_trip(value)
    return json.dumps(
        serializable,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _is_sha256(value: str) -> bool:
    return len(value) == 64 and all(character in _HEX_DIGITS for character in value)


def _record_identity(record: dict[str, object]) -> tuple[str, str, str, int]:
    key = _object(record.get("key"), "key")
    lottery_type = _text(key.get("lottery_type"), "key.lottery_type")
    if lottery_type not in LOTTERY_TYPES:
        raise ScoreboardInputError(f"unsupported lottery_type {lottery_type!r}")
    target_draw_number = _text(key.get("target_draw_number"), "key.target_draw_number")
    if not target_draw_number.isascii() or not target_draw_number.isdecimal():
        raise ScoreboardInputError("key.target_draw_number must be ASCII decimal digits")
    stream_id = _text(key.get("forecast_stream_id"), "key.forecast_stream_id")
    version_value = key.get("version")
    if type(version_value) is not int or version_value < 1:
        raise ScoreboardInputError("key.version must be a positive integer")
    return lottery_type, target_draw_number, stream_id, version_value


def _validate_settlement(record_value: object, source: str) -> dict[str, object]:
    record = _object(record_value, source)
    identity = _record_identity(record)
    status = _text(record.get("status"), "status")
    if status not in _SETTLEMENT_STATUS_RANK:
        raise ScoreboardInputError(f"unsupported settlement status {status!r}")
    settlement_hash = _text(record.get("settlement_sha256"), "settlement_sha256")
    if not _is_sha256(settlement_hash):
        raise ScoreboardInputError("settlement_sha256 must be a lowercase SHA-256 digest")
    unsigned = dict(record)
    del unsigned["settlement_sha256"]
    expected_hash = hashlib.sha256(_canonical_json(unsigned).encode("utf-8")).hexdigest()
    if settlement_hash != expected_hash:
        raise ScoreboardInputError(
            f"settlement hash mismatch for {identity[0]}/{identity[1]}/v{identity[3]}"
        )
    return record


def _document_records(document: object, source: str) -> list[dict[str, object]]:
    if isinstance(document, list):
        values = cast(list[object], document)
        return [
            _validate_settlement(item, f"{source}[{index}]") for index, item in enumerate(values)
        ]
    return [_validate_settlement(document, source)]


def _read_log_file(path: Path) -> list[dict[str, object]]:
    try:
        contents = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ScoreboardInputError(f"cannot read settlement log {path}") from error
    if path.suffix.lower() == ".jsonl":
        results: list[dict[str, object]] = []
        for line_number, line in enumerate(contents.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                document: object = json.loads(line)
            except json.JSONDecodeError as error:
                raise ScoreboardInputError(
                    f"invalid JSON in {path} at line {line_number}"
                ) from error
            results.extend(_document_records(document, f"{path}:{line_number}"))
        return results
    try:
        document = json.loads(contents)
    except json.JSONDecodeError as error:
        raise ScoreboardInputError(f"invalid JSON in {path}") from error
    return _document_records(document, str(path))


def _load_log_directory(log_dir: Path) -> list[dict[str, object]]:
    if log_dir.exists() and not log_dir.is_dir():
        raise ScoreboardInputError("--log-dir must point to a directory")
    if not log_dir.exists():
        return []
    files = sorted(
        path
        for path in log_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in {".json", ".jsonl"}
    )
    records: list[dict[str, object]] = []
    for path in files:
        records.extend(_read_log_file(path))
    return records


def _read_database_keys(
    database: Path,
) -> tuple[list[ForecastVersionKey], dict[str, int]]:
    try:
        resolved = database.expanduser().resolve(strict=True)
    except OSError as error:
        raise ScoreboardInputError("--db must point to an existing SQLite database") from error
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        draw_rows: list[sqlite3.Row] = []
        for lottery_type in sorted(LOTTERY_TYPES):
            upper_bound = draw_upper_bound(lottery_type)
            if upper_bound is None:
                raise ScoreboardInputError(f"--db has no experiment draw bound for {lottery_type}")
            lottery_rows = connection.execute(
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
                    [row["draw_number"] for row in lottery_rows],
                    entry_point="tools/msa_forward_scoreboard.py",
                )
            except HoldoutReadError as error:
                raise ScoreboardInputError(str(error)) from error
            draw_rows.extend(lottery_rows)
        latest_draw_by_type: dict[str, int] = {}
        for row in draw_rows:
            lottery_value = row["lottery_type"]
            draw_value = row["draw_number"]
            if type(lottery_value) is not str or type(draw_value) is not str:
                raise ScoreboardInputError("draws contains an invalid lottery/draw identity")
            try:
                draw_number = int(draw_value)
            except ValueError as error:
                raise ScoreboardInputError("draws contains a non-numeric draw number") from error
            latest_draw_by_type[lottery_value] = max(
                draw_number, latest_draw_by_type.get(lottery_value, -1)
            )
        forecast_rows = connection.execute(
            """
            SELECT lottery_type, target_draw_number, forecast_stream_id, version
            FROM research_live_forecast_versions
            ORDER BY lottery_type, target_draw_number, forecast_stream_id, version
            """
        ).fetchall()
    except (sqlite3.Error, OSError) as error:
        raise ScoreboardInputError(
            "--db must contain readable draws and immutable forecast-version tables"
        ) from error
    finally:
        if connection is not None:
            connection.close()

    keys: list[ForecastVersionKey] = []
    for row in forecast_rows:
        lottery_type = _text(row["lottery_type"], "research_live_forecast_versions.lottery_type")
        target = _text(
            row["target_draw_number"], "research_live_forecast_versions.target_draw_number"
        )
        stream_id = _text(
            row["forecast_stream_id"], "research_live_forecast_versions.forecast_stream_id"
        )
        version = row["version"]
        if type(version) is not int:
            raise ScoreboardInputError("research forecast version must be an integer")
        latest_draw = latest_draw_by_type.get(lottery_type)
        if latest_draw is None:
            continue
        try:
            if int(target) > latest_draw:
                continue
        except ValueError as error:
            raise ScoreboardInputError("forecast target draw number is not numeric") from error
        keys.append(
            ForecastVersionKey(
                lottery_type=lottery_type,
                target_draw_number=target,
                forecast_stream_id=stream_id,
                version=version,
            )
        )
    return keys, latest_draw_by_type


def _load_database_settlements(database: Path) -> list[dict[str, object]]:
    keys, _latest_draws = _read_database_keys(database)
    if not keys:
        return []
    try:
        repository = SQLiteResearchRepository.for_existing_database(database)
    except (OSError, ValueError) as error:
        raise ScoreboardInputError("could not open the immutable forecast database") from error
    records: list[dict[str, object]] = []
    for key in keys:
        try:
            settlement: LiveForecastSettlement = settle_live_forecast_version(
                forecast_repository=repository,
                draw_db=database,
                key=key,
            )
        except (ForecastSettlementError, OSError, ValueError) as error:
            raise ScoreboardInputError(
                f"could not settle {key.lottery_type}/{key.target_draw_number}/v{key.version}"
            ) from error
        records.append(_validate_settlement(settlement.to_dict(), "--db settlement"))
    return records


def _deduplicate_settlements(
    records: list[dict[str, object]],
) -> list[dict[str, object]]:
    unique: dict[tuple[str, str, str, int], dict[str, object]] = {}
    for record in records:
        validated = _validate_settlement(record, "settlement record")
        identity = _record_identity(validated)
        previous = unique.get(identity)
        if previous is None:
            unique[identity] = validated
            continue
        if previous["settlement_sha256"] == validated["settlement_sha256"]:
            continue
        previous_rank = _SETTLEMENT_STATUS_RANK[cast(str, previous["status"])]
        validated_rank = _SETTLEMENT_STATUS_RANK[cast(str, validated["status"])]
        if previous_rank < validated_rank:
            unique[identity] = validated
            continue
        if previous_rank > validated_rank:
            continue
        raise ScoreboardInputError(
            f"conflicting settlement records for {identity[0]}/{identity[1]}/v{identity[3]}"
        )
    return list(unique.values())


def _version_hash(ticket: dict[str, object]) -> str:
    explicit = ticket.get("strategy_version_hash")
    if explicit is not None:
        value = _text(explicit, "ticket.strategy_version_hash")
        if not _is_sha256(value):
            raise ScoreboardInputError("ticket.strategy_version_hash must be a SHA-256 digest")
        return value
    version = ticket.get("strategy_version", "")
    if type(version) is not str:
        raise ScoreboardInputError("ticket.strategy_version must be a string")
    parameters = ticket.get("strategy_parameters", ticket.get("parameters"))
    version_identity = version
    if parameters is not None:
        version_identity = _canonical_json(
            {
                "strategy_version": version,
                "parameters": _json_round_trip(parameters),
            }
        )
    return hashlib.sha256(version_identity.encode("utf-8")).hexdigest()


def _number_tuple(value: object, field: str) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise ScoreboardInputError(f"{field} must be a list of integers")
    numbers = cast(list[object], value)
    if any(type(number) is not int for number in numbers):
        raise ScoreboardInputError(f"{field} must be a list of integers")
    return tuple(cast(list[int], numbers))


def _ticket(raw_value: object) -> _Ticket:
    raw = _object(raw_value, "ticket")
    strategy_id = _text(raw.get("strategy_id"), "ticket.strategy_id")
    numbers = raw.get("main_numbers", raw.get("numbers"))
    main_numbers = _number_tuple(numbers, "ticket.main_numbers")
    special_value = raw.get(
        "special_number", raw.get("predicted_special_number", raw.get("zone2_number"))
    )
    special_number: int | None
    if special_value is None:
        special_number = None
    elif type(special_value) is int:
        special_number = special_value
    else:
        raise ScoreboardInputError("ticket special number must be an integer")
    any_prize_value = raw.get("any_prize")
    if any_prize_value is not None and type(any_prize_value) is not bool:
        raise ScoreboardInputError("ticket.any_prize must be a boolean")
    return _Ticket(
        strategy_id=strategy_id,
        strategy_version_hash=_version_hash(raw),
        main_numbers=main_numbers,
        special_number=special_number,
        any_prize=any_prize_value,
    )


def _fraction(value: object, field: str) -> Fraction | None:
    if value is None:
        return None
    try:
        if isinstance(value, dict):
            raw = cast(dict[str, object], value)
            numerator, denominator = raw.get("numerator"), raw.get("denominator")
            if type(numerator) not in {int, str} or type(denominator) not in {int, str}:
                raise ValueError
            result = Fraction(int(str(numerator)), int(str(denominator)))
        elif type(value) in {int, float, str}:
            result = Fraction(str(value))
        else:
            return None
    except (ValueError, ZeroDivisionError, TypeError) as error:
        raise ScoreboardInputError(f"{field} is not an exact probability") from error
    if not 0 <= result <= 1:
        raise ScoreboardInputError(f"{field} must lie in [0, 1]")
    return result


def _exact_probability(
    lottery_type: str,
    tickets: list[_Ticket],
    record: dict[str, object],
    group_count: int,
) -> Fraction | None:
    strategy_rates = record.get("strategy_exact_expected_rates")
    if isinstance(strategy_rates, dict) and tickets:
        strategy_id = tickets[0].strategy_id
        value = cast(dict[str, object], strategy_rates).get(strategy_id)
        if value is not None:
            return _fraction(value, "strategy_exact_expected_rates")
    if group_count == 1:
        recorded_probability = _fraction(
            record.get("exact_portfolio_probability"), "exact_portfolio_probability"
        )
        if recorded_probability is not None:
            return recorded_probability
    if lottery_type == "BIG_LOTTO":
        return exact_portfolio_probability(tuple(ticket.main_numbers for ticket in tickets))
    if lottery_type == "DAILY_539":
        return exact_daily_539_portfolio_probability(
            tuple(ticket.main_numbers for ticket in tickets)
        )
    if lottery_type == "POWER_LOTTO" and all(
        ticket.special_number is not None for ticket in tickets
    ):
        return exact_power_lotto_portfolio_probability(
            tuple((ticket.main_numbers, cast(int, ticket.special_number)) for ticket in tickets)
        )
    return None


def _periods_for_record(
    record: dict[str, object],
) -> list[tuple[_GroupKey, _Period]]:
    lottery_type, target_draw_number, _stream_id, _version = _record_identity(record)
    status = cast(str, record["status"])
    draw_date_value = record.get("draw_date")
    if status != "SCORED":
        draw_date_value = record.get("target_draw_date")
    if type(draw_date_value) is not str:
        raise ScoreboardInputError("settled record has no draw date")
    ticket_field = "tickets" if status == "SCORED" else "archived_tickets"
    ticket_values = record.get(ticket_field)
    if not isinstance(ticket_values, list) or not ticket_values:
        raise ScoreboardInputError(f"{ticket_field} must contain at least one ticket")
    by_group: dict[_GroupKey, list[_Ticket]] = defaultdict(list)
    for raw_ticket in cast(list[object], ticket_values):
        ticket = _ticket(raw_ticket)
        by_group[(lottery_type, ticket.strategy_id, ticket.strategy_version_hash)].append(ticket)
    output: list[tuple[_GroupKey, _Period]] = []
    record_win = record.get("any_prize")
    if status == "SCORED" and type(record_win) is not bool:
        raise ScoreboardInputError("SCORED record any_prize must be a boolean")
    for group_key, tickets in by_group.items():
        scored = status == "SCORED"
        if scored and any(ticket.any_prize is None for ticket in tickets):
            raise ScoreboardInputError("SCORED ticket is missing any_prize")
        won = scored and any(ticket.any_prize for ticket in tickets)
        exact = _exact_probability(lottery_type, tickets, record, len(by_group)) if scored else None
        output.append(
            (
                group_key,
                _Period(
                    target_draw_number=target_draw_number,
                    target_draw_date=draw_date_value,
                    status=status,
                    won=won,
                    exact_probability=exact,
                ),
            )
        )
    return output


def _e_value(periods: list[_Period]) -> float | str | None:
    if any(period.status != "SCORED" for period in periods):
        return None
    scored = [period for period in periods if period.status == "SCORED"]
    if not scored:
        return None
    if any(
        period.exact_probability is None or not 0 < period.exact_probability < 1
        for period in scored
    ):
        return None
    probabilities = [cast(Fraction, period.exact_probability) for period in scored]
    outcomes = [period.won for period in scored]
    exact_e = sequential_e_value(probabilities, outcomes).e_value
    try:
        as_float = float(exact_e)
    except OverflowError:
        return f"{exact_e.numerator}/{exact_e.denominator}"
    return as_float if math.isfinite(as_float) else f"{exact_e.numerator}/{exact_e.denominator}"


def _score_groups(records: list[dict[str, object]]) -> dict[str, object]:
    grouped: dict[_GroupKey, dict[str, _Period]] = defaultdict(dict)
    for record in records:
        for group_key, period in _periods_for_record(record):
            previous = grouped[group_key].get(period.target_draw_number)
            if previous is not None:
                if previous != period:
                    raise ScoreboardInputError(
                        "multiple conflicting forecasts for one strategy and draw"
                    )
                continue
            grouped[group_key][period.target_draw_number] = period

    results: list[dict[str, object]] = []
    for (lottery_type, strategy_id, version_hash), by_draw in sorted(grouped.items()):
        periods = list(by_draw.values())
        periods.sort(key=lambda period: (period.target_draw_date, int(period.target_draw_number)))
        evaluated = [period for period in periods if period.status == "SCORED"]
        wins = sum(period.won for period in evaluated)
        expected = [period.exact_probability for period in evaluated]
        has_all_expectations = bool(expected) and all(value is not None for value in expected)
        mean_expected: float | None = None
        predictive_delta: float | None = None
        if has_all_expectations:
            exact_mean = sum((cast(Fraction, value) for value in expected), Fraction(0, 1)) / len(
                expected
            )
            mean_expected = float(exact_mean)
            predictive_delta = wins / len(evaluated) - mean_expected
        observed_rate = wins / len(evaluated) if evaluated else None
        results.append(
            {
                "lottery_type": lottery_type,
                "strategy_id": strategy_id,
                "strategy_version_hash": version_hash,
                "settled_draws": len(periods),
                "evaluated_draws": len(evaluated),
                "wins": wins,
                "missing_draws": sum(period.status != "SCORED" for period in periods),
                "observed_rate": observed_rate,
                "mean_exact_expected_rate": mean_expected,
                "predictive_delta": predictive_delta,
                "shadow_e_value": _e_value(periods),
                "status_note": STATUS_NOTE,
            }
        )
    evaluated_total = sum(cast(int, group["evaluated_draws"]) for group in results)
    status = "DESCRIPTIVE_ONLY" if records else "NO_SETTLED_RECORDS"
    return {
        "status": status,
        "evaluated_draws": evaluated_total,
        "groups": results,
        "status_note": STATUS_NOTE,
    }


def _text_report(result: dict[str, object]) -> str:
    lines = [
        f"status: {result['status']}",
        f"evaluated_draws: {result['evaluated_draws']}",
    ]
    groups = cast(list[dict[str, object]], result["groups"])
    if groups:
        lines.append(
            "lottery_type | strategy_id | strategy_version_hash | wins/evaluated | "
            "missing | observed | exact_expected | predictive_delta | shadow_e_value"
        )
        for group in groups:
            observed = group["observed_rate"]
            expected = group["mean_exact_expected_rate"]
            delta = group["predictive_delta"]
            lines.append(
                f"{group['lottery_type']} | {group['strategy_id']} | "
                f"{group['strategy_version_hash']} | {group['wins']}/{group['evaluated_draws']} | "
                f"{group['missing_draws']} | {observed if observed is not None else 'n/a'} | "
                f"{expected if expected is not None else 'n/a'} | "
                f"{delta if delta is not None else 'n/a'} | {group['shadow_e_value']}"
            )
    lines.append(STATUS_NOTE)
    return "\n".join(lines) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-dir", type=Path, help="directory of settlement JSON or JSONL files")
    parser.add_argument(
        "--db",
        type=Path,
        help="existing SQLite DB containing draws and immutable forecast versions (read-only)",
    )
    parser.add_argument("--format", choices=("json", "text"), default="json")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.log_dir is None and args.db is None:
        parser.error("at least one of --log-dir or --db is required")
    try:
        records: list[dict[str, object]] = []
        if args.log_dir is not None:
            records.extend(_load_log_directory(args.log_dir))
        if args.db is not None:
            records.extend(_load_database_settlements(args.db))
        result = _score_groups(_deduplicate_settlements(records))
    except (
        ForecastSettlementError,
        ScoreboardInputError,
        OSError,
        sqlite3.Error,
        ValueError,
    ) as error:
        print(f"scoreboard error: {error}", file=sys.stderr)
        return 2
    if args.format == "text":
        sys.stdout.write(_text_report(result))
    else:
        sys.stdout.write(
            json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
