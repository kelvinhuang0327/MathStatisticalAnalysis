"""Validate and stage missing draws from TaiwanLotteryDrawProvider only."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Protocol, cast
from zoneinfo import ZoneInfo

from lottolab.application.draw_automation import ProviderDrawRecord, ProviderFetchResult
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.imports.csv_draws import normalized_draw_record_hash
from lottolab.infrastructure.taiwan_lottery_draw_provider import (
    MAX_PAGE_SIZE,
    PROVIDER_ID,
    TaiwanLotteryDrawProvider,
)

BASELINE_SIZE = 30
MIN_REQUEST_INTERVAL_SECONDS = 1.0
DAILY_AND_POWER_START = date(2026, 8, 21)
BIG_LOTTO_START = date(2026, 11, 3)
LOTTERY_ORDER = (
    LotteryType.DAILY_539,
    LotteryType.POWER_LOTTO,
    LotteryType.BIG_LOTTO,
)


@dataclass(frozen=True, slots=True)
class LotteryRules:
    main_pool_size: int
    main_count: int
    special_pool_size: int
    special_count: int
    draw_weekdays: frozenset[int]


LOTTERY_RULES: dict[LotteryType, LotteryRules] = {
    LotteryType.DAILY_539: LotteryRules(39, 5, 0, 0, frozenset({0, 1, 2, 3, 4, 5})),
    LotteryType.POWER_LOTTO: LotteryRules(38, 6, 8, 1, frozenset({0, 3})),
    LotteryType.BIG_LOTTO: LotteryRules(49, 6, 49, 1, frozenset({1, 4})),
}

GAP_STARTS: dict[LotteryType, date] = {
    LotteryType.DAILY_539: DAILY_AND_POWER_START,
    LotteryType.POWER_LOTTO: DAILY_AND_POWER_START,
    LotteryType.BIG_LOTTO: BIG_LOTTO_START,
}

# Values copied from PR #511's read-only comparison and independently checked
# against TaiwanLotteryDrawProvider before staging.
PR511_BIG_LOTTO: dict[str, tuple[date, tuple[int, ...], tuple[int, ...]]] = {
    "115000102": (date(2026, 11, 3), (2, 23, 24, 25, 29, 39), (31,)),
    "115000103": (date(2026, 11, 6), (5, 9, 26, 32, 41, 48), (23,)),
    "115000104": (date(2026, 11, 10), (11, 23, 30, 32, 40, 41), (28,)),
    "115000105": (date(2026, 11, 13), (7, 8, 13, 15, 25, 46), (43,)),
    "115000106": (date(2026, 11, 17), (3, 14, 15, 23, 43, 48), (18,)),
    "115000107": (date(2026, 11, 20), (1, 2, 4, 12, 16, 38), (44,)),
    "115000108": (date(2026, 11, 24), (10, 11, 23, 24, 33, 42), (40,)),
    "115000109": (date(2026, 11, 27), (11, 20, 27, 32, 37, 47), (30,)),
    "115000110": (date(2026, 12, 1), (8, 27, 32, 35, 40, 42), (26,)),
    "115000111": (date(2026, 12, 4), (13, 18, 27, 28, 35, 42), (44,)),
    "115000112": (date(2026, 12, 8), (7, 12, 13, 40, 44, 45), (33,)),
}

EXPECTED_DRAW_COLUMNS = (
    "id",
    "lottery_type",
    "draw_number",
    "draw_date",
    "main_numbers_json",
    "special_numbers_json",
    "normalized_record_hash",
    "source_name",
    "source_reference",
    "ingestion_run_id",
    "created_at",
    "updated_at",
)


@dataclass(frozen=True, slots=True)
class Draw:
    lottery_type: LotteryType
    draw_number: str
    draw_date: date
    main_numbers: tuple[int, ...]
    special_numbers: tuple[int, ...]
    source_reference: str | None = None

    @classmethod
    def from_provider(cls, record: ProviderDrawRecord) -> Draw:
        return cls(
            lottery_type=record.lottery_type,
            draw_number=record.draw_number,
            draw_date=record.draw_date,
            main_numbers=record.main_numbers,
            special_numbers=record.special_numbers,
            source_reference=record.source_reference,
        )

    def comparison_value(self) -> tuple[str, date, tuple[int, ...], tuple[int, ...]]:
        return (self.draw_number, self.draw_date, self.main_numbers, self.special_numbers)

    def json_value(self) -> dict[str, object]:
        return {
            "draw_number": self.draw_number,
            "draw_date": self.draw_date.isoformat(),
            "main_numbers": list(self.main_numbers),
            "special_numbers": list(self.special_numbers),
        }


@dataclass(frozen=True, slots=True)
class DatabaseSnapshot:
    known_last_30: dict[LotteryType, tuple[Draw, ...]]
    baseline_json: dict[tuple[LotteryType, str], tuple[str, str]]
    existing_gap_draw_numbers: dict[LotteryType, frozenset[str]]
    source_sha256: str
    journal_mode: str
    draws_create_sql: str
    ingestion_runs_create_sql: str
    draws_columns: tuple[str, ...]
    existing_gap_draw_records: dict[LotteryType, dict[str, Draw]] = field(
        default_factory=lambda: cast(dict[LotteryType, dict[str, Draw]], {})
    )


class DrawProvider(Protocol):
    def fetch_draws(
        self,
        *,
        lottery_type: LotteryType,
        date_from: date,
        date_to: date,
    ) -> ProviderFetchResult: ...


class StageValidationError(RuntimeError):
    def __init__(self, phase: str, anomalies: list[dict[str, object]]) -> None:
        self.phase = phase
        self.anomalies = anomalies
        details = json.dumps(anomalies, ensure_ascii=False, sort_keys=True)
        super().__init__(f"{phase} validation failed: {details}")


@dataclass(frozen=True, slots=True)
class StagePlan:
    records_by_lottery: dict[LotteryType, tuple[Draw, ...]]
    checks_by_lottery: dict[LotteryType, dict[str, object]]
    requested_date_ranges: dict[LotteryType, tuple[date, date] | None]
    baseline_counts: dict[LotteryType, int]
    request_count: int
    provider_version: str


def _read_database_hash_in_transaction(
    connection: sqlite3.Connection, database_path: Path
) -> str:
    connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
    digest = hashlib.sha256()
    with database_path.open("rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def hash_readonly_database(database_path: Path) -> str:
    """Hash a rollback-journal DB from a read-only SQLite transaction."""

    database_uri = f"{database_path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True, isolation_level=None)
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        digest = _read_database_hash_in_transaction(connection, database_path)
        connection.execute("COMMIT")
        return digest
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


def _json_int_tuple(raw_value: object, column: str) -> tuple[int, ...]:
    if not isinstance(raw_value, str):
        raise ValueError(f"{column} must contain JSON text")
    decoded: object = json.loads(raw_value)
    if not isinstance(decoded, list):
        raise ValueError(f"{column} must be a JSON list of integers")
    values: list[int] = []
    for item in cast(list[object], decoded):
        if type(item) is not int:
            raise ValueError(f"{column} must be a JSON list of integers")
        values.append(item)
    return tuple(values)


def _database_draw(row: sqlite3.Row) -> Draw:
    lottery_type = LotteryType(str(row["lottery_type"]))
    return Draw(
        lottery_type=lottery_type,
        draw_number=str(row["draw_number"]),
        draw_date=date.fromisoformat(str(row["draw_date"])),
        main_numbers=_json_int_tuple(row["main_numbers_json"], "main_numbers_json"),
        special_numbers=_json_int_tuple(
            row["special_numbers_json"], "special_numbers_json"
        ),
    )


def load_database_snapshot(database_path: Path) -> DatabaseSnapshot:
    """Read known draws with SQLite mode=ro and capture the starting file hash."""

    resolved_path = database_path.resolve()
    if resolved_path.name != "lottolab.db":
        raise ValueError("source database must be the official lottolab.db file")
    database_uri = f"{resolved_path.as_uri()}?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        source_sha256 = _read_database_hash_in_transaction(connection, resolved_path)
        journal_mode_row = connection.execute("PRAGMA journal_mode").fetchone()
        journal_mode = str(journal_mode_row[0]).lower() if journal_mode_row else "unknown"
        if journal_mode != "delete":
            raise ValueError(f"expected rollback-journal database, found {journal_mode}")

        schema_rows = connection.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND name IN ('draws', 'ingestion_runs')"
        ).fetchall()
        schema_sql = {str(row["name"]): row["sql"] for row in schema_rows}
        draws_create_sql = schema_sql.get("draws")
        ingestion_runs_create_sql = schema_sql.get("ingestion_runs")
        if not isinstance(draws_create_sql, str) or not isinstance(
            ingestion_runs_create_sql, str
        ):
            raise ValueError("source DB is missing the draws or ingestion_runs table")

        columns = tuple(
            str(row["name"]) for row in connection.execute("PRAGMA table_info(draws)")
        )
        if columns != EXPECTED_DRAW_COLUMNS:
            raise ValueError(f"unexpected draws table columns: {columns!r}")

        known_last_30: dict[LotteryType, tuple[Draw, ...]] = {}
        baseline_json: dict[tuple[LotteryType, str], tuple[str, str]] = {}
        existing_gap_draw_numbers: dict[LotteryType, frozenset[str]] = {}
        existing_gap_draw_records: dict[LotteryType, dict[str, Draw]] = {}
        for lottery_type in LOTTERY_ORDER:
            rows = connection.execute(
                "SELECT lottery_type, draw_number, draw_date, main_numbers_json, "
                "special_numbers_json FROM draws WHERE lottery_type = ? "
                "ORDER BY draw_date DESC, CAST(draw_number AS INTEGER) DESC LIMIT ?",
                (lottery_type.value, BASELINE_SIZE),
            ).fetchall()
            if len(rows) != BASELINE_SIZE:
                raise ValueError(
                    f"{lottery_type.value} has {len(rows)} known rows; "
                    f"expected {BASELINE_SIZE} for baseline validation"
                )
            known_last_30[lottery_type] = tuple(
                reversed(tuple(_database_draw(row) for row in rows))
            )
            for row in rows:
                baseline_json[(lottery_type, str(row["draw_number"]))] = (
                    str(row["main_numbers_json"]), str(row["special_numbers_json"])
                )

            gap_start = GAP_STARTS[lottery_type].isoformat()
            gap_rows = connection.execute(
                "SELECT lottery_type, draw_number, draw_date, main_numbers_json, "
                "special_numbers_json FROM draws "
                "WHERE lottery_type = ? AND draw_date >= ?",
                (lottery_type.value, gap_start),
            ).fetchall()
            existing_records = {
                str(row["draw_number"]): _database_draw(row) for row in gap_rows
            }
            existing_gap_draw_records[lottery_type] = existing_records
            existing_gap_draw_numbers[lottery_type] = frozenset(existing_records)

        connection.execute("COMMIT")
        return DatabaseSnapshot(
            known_last_30=known_last_30,
            baseline_json=baseline_json,
            existing_gap_draw_numbers=existing_gap_draw_numbers,
            source_sha256=source_sha256,
            journal_mode=journal_mode,
            draws_create_sql=draws_create_sql,
            ingestion_runs_create_sql=ingestion_runs_create_sql,
            draws_columns=columns,
            existing_gap_draw_records=existing_gap_draw_records,
        )
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()


class _ThrottledProvider:
    def __init__(
        self,
        provider: DrawProvider,
        *,
        sleep_fn: Callable[[float], None],
        monotonic_fn: Callable[[], float],
    ) -> None:
        self._provider = provider
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._last_completed_at: float | None = None
        self._provider_version: str | None = None
        self.request_count = 0

    def fetch(
        self, *, lottery_type: LotteryType, date_from: date, date_to: date
    ) -> ProviderFetchResult:
        if self._last_completed_at is not None:
            elapsed = self._monotonic() - self._last_completed_at
            wait_seconds = MIN_REQUEST_INTERVAL_SECONDS - elapsed
            if wait_seconds > 0:
                self._sleep(wait_seconds)
        result = self._provider.fetch_draws(
            lottery_type=lottery_type,
            date_from=date_from,
            date_to=date_to,
        )
        self._last_completed_at = self._monotonic()
        self.request_count += 1
        if result.provider_id != PROVIDER_ID:
            raise ValueError(
                f"only {PROVIDER_ID} is allowed, received {result.provider_id}"
            )
        if self._provider_version is None:
            self._provider_version = result.provider_version
        elif self._provider_version != result.provider_version:
            raise ValueError("provider version changed during one staging run")
        return result


def _provider_draws(
    response: ProviderFetchResult, lottery_type: LotteryType
) -> tuple[Draw, ...]:
    records = tuple(
        sorted(
            (Draw.from_provider(record) for record in response.records),
            key=lambda record: (record.draw_date, record.draw_number),
        )
    )
    if any(record.lottery_type is not lottery_type for record in records):
        raise ValueError(f"provider returned the wrong lottery type for {lottery_type.value}")
    return records


def _baseline_mismatches(
    lottery_type: LotteryType,
    expected: tuple[Draw, ...],
    observed: tuple[Draw, ...],
) -> list[dict[str, object]]:
    anomalies: list[dict[str, object]] = []
    if len(observed) != BASELINE_SIZE:
        anomalies.append(
            {
                "lottery": lottery_type.value,
                "kind": "baseline_count_mismatch",
                "expected": BASELINE_SIZE,
                "observed": len(observed),
            }
        )

    observed_counts = Counter(record.draw_number for record in observed)
    duplicate_numbers = sorted(
        draw_number for draw_number, count in observed_counts.items() if count > 1
    )
    for draw_number in duplicate_numbers:
        anomalies.append(
            {
                "lottery": lottery_type.value,
                "kind": "baseline_duplicate_draw_number",
                "draw_number": draw_number,
                "count": observed_counts[draw_number],
            }
        )

    expected_by_number = {record.draw_number: record for record in expected}
    observed_by_number = {record.draw_number: record for record in observed}
    for draw_number in sorted(expected_by_number.keys() - observed_by_number.keys()):
        anomalies.append(
            {
                "lottery": lottery_type.value,
                "kind": "baseline_missing_draw",
                "expected": expected_by_number[draw_number].json_value(),
            }
        )
    for draw_number in sorted(observed_by_number.keys() - expected_by_number.keys()):
        anomalies.append(
            {
                "lottery": lottery_type.value,
                "kind": "baseline_unexpected_draw",
                "observed": observed_by_number[draw_number].json_value(),
            }
        )
    for draw_number in sorted(expected_by_number.keys() & observed_by_number.keys()):
        expected_record = expected_by_number[draw_number]
        observed_record = observed_by_number[draw_number]
        if expected_record.comparison_value() != observed_record.comparison_value():
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "baseline_draw_mismatch",
                    "draw_number": draw_number,
                    "expected": expected_record.json_value(),
                    "observed": observed_record.json_value(),
                }
            )
    return anomalies


def _next_draw_number(
    draw_number: str,
    *,
    previous_draw_date: date | None = None,
    next_draw_date: date | None = None,
) -> str | None:
    match = re.fullmatch(r"(?P<year>\d{2,4})(?P<sequence>\d{6})", draw_number)
    if match is None:
        return None
    year_text = match.group("year")
    year = int(year_text)
    sequence = int(match.group("sequence"))
    if (
        previous_draw_date is not None
        and next_draw_date is not None
        and previous_draw_date.year != next_draw_date.year
    ):
        next_year = next_draw_date.year - 1911
        return f"{next_year:0{max(len(year_text), len(str(next_year)))}d}000001"
    if sequence < 999_999:
        return f"{year_text}{sequence + 1:06d}"
    next_year = year + 1
    year_width = max(len(year_text), len(str(next_year)))
    return f"{next_year:0{year_width}d}000001"


def _record_number_errors(record: Draw) -> list[str]:
    rules = LOTTERY_RULES[record.lottery_type]
    errors: list[str] = []
    if len(record.main_numbers) != rules.main_count:
        errors.append("main_count")
    if any(
        type(number) is not int or not 1 <= number <= rules.main_pool_size
        for number in record.main_numbers
    ):
        errors.append("main_range")
    if len(set(record.main_numbers)) != len(record.main_numbers):
        errors.append("duplicate_main_number")
    if tuple(sorted(record.main_numbers)) != record.main_numbers:
        errors.append("main_order")
    if len(record.special_numbers) != rules.special_count:
        errors.append("special_count")
    if any(
        type(number) is not int
        or not 1 <= number <= rules.special_pool_size
        for number in record.special_numbers
    ):
        errors.append("special_range")
    if len(set(record.special_numbers)) != len(record.special_numbers):
        errors.append("duplicate_special_number")
    if (
        record.lottery_type is LotteryType.BIG_LOTTO
        and set(record.main_numbers) & set(record.special_numbers)
    ):
        errors.append("main_special_overlap")
    return errors


def validate_gap_records(
    lottery_type: LotteryType,
    records: tuple[Draw, ...],
    *,
    anchor: Draw,
    date_from: date,
    date_to: date,
    existing_database_numbers: frozenset[str],
    existing_database_draws: Mapping[str, Draw] | None = None,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    anomalies: list[dict[str, object]] = []
    sorted_records = tuple(
        sorted(records, key=lambda record: (record.draw_date, record.draw_number))
    )

    if not sorted_records:
        anomalies.append(
            {"lottery": lottery_type.value, "kind": "empty_gap_result"}
        )

    draw_number_counts = Counter(record.draw_number for record in sorted_records)
    duplicate_numbers = sorted(
        draw_number for draw_number, count in draw_number_counts.items() if count > 1
    )
    for draw_number in duplicate_numbers:
        anomalies.append(
            {
                "lottery": lottery_type.value,
                "kind": "duplicate_draw_number",
                "draw_number": draw_number,
                "count": draw_number_counts[draw_number],
            }
        )

    draw_date_counts = Counter(record.draw_date.isoformat() for record in sorted_records)
    duplicate_dates = sorted(draw_day for draw_day, count in draw_date_counts.items() if count > 1)
    for draw_day in duplicate_dates:
        anomalies.append(
            {
                "lottery": lottery_type.value,
                "kind": "duplicate_draw_date",
                "draw_date": draw_day,
                "count": draw_date_counts[draw_day],
            }
        )

    database_overlaps = sorted(set(draw_number_counts) & set(existing_database_numbers))
    matching_database_records = 0
    for draw_number in database_overlaps:
        observed = next(record for record in sorted_records if record.draw_number == draw_number)
        existing = (existing_database_draws or {}).get(draw_number)
        if existing is not None and observed.comparison_value() == existing.comparison_value():
            matching_database_records += 1
            continue
        if existing is None:
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "draw_already_present_in_database",
                    "draw_number": draw_number,
                }
            )
        else:
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "database_draw_conflict",
                    "draw_number": draw_number,
                    "database": existing.json_value(),
                    "official": observed.json_value(),
                }
            )

    number_range_errors = 0
    date_errors = 0
    for record in sorted_records:
        number_errors = _record_number_errors(record)
        if number_errors:
            number_range_errors += len(number_errors)
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "invalid_numbers",
                    "draw_number": record.draw_number,
                    "fields": number_errors,
                }
            )

        if not date_from <= record.draw_date <= date_to:
            date_errors += 1
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "draw_date_out_of_range",
                    "draw_number": record.draw_number,
                    "draw_date": record.draw_date.isoformat(),
                    "date_from": date_from.isoformat(),
                    "date_to": date_to.isoformat(),
                }
            )
        elif record.draw_date.weekday() not in LOTTERY_RULES[lottery_type].draw_weekdays:
            date_errors += 1
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "unreasonable_draw_weekday",
                    "draw_number": record.draw_number,
                    "draw_date": record.draw_date.isoformat(),
                    "weekday": record.draw_date.strftime("%A"),
                }
            )

    # Today's draw is optional until published; earlier scheduled dates are required.
    expected_dates: set[date] = set()
    day = date_from
    while day < date_to:
        if day.weekday() in LOTTERY_RULES[lottery_type].draw_weekdays:
            expected_dates.add(day)
        day += timedelta(days=1)
    actual_dates = {record.draw_date for record in sorted_records}
    for missing in sorted(expected_dates - actual_dates):
        anomalies.append(
            {"lottery": lottery_type.value, "kind": "missing_scheduled_date",
             "draw_date": missing.isoformat()}
        )

    period_errors = 0
    previous = anchor
    for record in (row for row in sorted_records if row.draw_date > anchor.draw_date):
        if record.draw_date <= previous.draw_date:
            period_errors += 1
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "draw_dates_not_increasing",
                    "previous_draw_number": previous.draw_number,
                    "draw_number": record.draw_number,
                }
            )
        expected_next = _next_draw_number(previous.draw_number)
        if expected_next is None:
            period_errors += 1
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "invalid_period_format",
                    "draw_number": previous.draw_number,
                }
            )
        elif record.draw_number != expected_next:
            period_errors += 1
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "non_continuous_period",
                    "previous_draw_number": previous.draw_number,
                    "expected_draw_number": expected_next,
                    "observed_draw_number": record.draw_number,
                }
            )
        previous = record

    big_lotto_matches: int | None = None
    if lottery_type is LotteryType.BIG_LOTTO:
        expected_numbers = set(PR511_BIG_LOTTO)
        observed_by_number = {record.draw_number: record for record in sorted_records}
        big_lotto_matches = 0
        for draw_number in sorted(expected_numbers - observed_by_number.keys()):
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "pr511_draw_missing",
                    "draw_number": draw_number,
                }
            )
        for draw_number in sorted(expected_numbers & observed_by_number.keys()):
            expected_date, expected_main, expected_special = PR511_BIG_LOTTO[draw_number]
            actual = observed_by_number[draw_number]
            if (
                actual.draw_date == expected_date
                and actual.main_numbers == expected_main
                and actual.special_numbers == expected_special
            ):
                big_lotto_matches += 1
            else:
                anomalies.append(
                    {
                        "lottery": lottery_type.value,
                        "kind": "pr511_draw_mismatch",
                        "draw_number": draw_number,
                        "expected": {
                            "draw_date": expected_date.isoformat(),
                            "main_numbers": list(expected_main),
                            "special_numbers": list(expected_special),
                        },
                        "observed": actual.json_value(),
                    }
                )

    checks: dict[str, object] = {
        "periods_continuous": period_errors == 0,
        "duplicate_draw_numbers": len(duplicate_numbers),
        "duplicate_draw_dates": len(duplicate_dates),
        "draw_dates_reasonable": date_errors == 0,
        "number_range_errors": number_range_errors,
        "database_overlaps": len(database_overlaps) - matching_database_records,
        "matching_database_records": matching_database_records,
    }
    if lottery_type is LotteryType.BIG_LOTTO:
        checks["pr511_expected_draws"] = len(PR511_BIG_LOTTO)
        checks["pr511_matched_draws"] = big_lotto_matches
    return checks, anomalies


def _history_date_ranges(start: date, end: date) -> tuple[tuple[date, date], ...]:
    """Split historical requests by calendar year so each API page stays bounded."""

    return tuple(
        (
            max(start, date(year, 1, 1)),
            min(end, date(year, 12, 31)),
        )
        for year in range(start.year, end.year + 1)
    )


def _validate_history_records(
    lottery_type: LotteryType,
    records: tuple[Draw, ...],
    *,
    date_from: date,
    date_to: date,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """Validate a bounded historical range without assuming every scheduled day ran."""

    anomalies: list[dict[str, object]] = []
    sorted_records = tuple(
        sorted(records, key=lambda record: (record.draw_date, record.draw_number))
    )
    if not sorted_records:
        return (
            {
                "periods_continuous": False,
                "duplicate_draw_numbers": 0,
                "duplicate_draw_dates": 0,
                "draw_dates_reasonable": False,
                "number_range_errors": 0,
                "database_overlaps": 0,
            },
            [{"lottery": lottery_type.value, "kind": "empty_history_result"}],
        )

    number_counts = Counter(record.draw_number for record in sorted_records)
    duplicate_numbers = sorted(number for number, count in number_counts.items() if count > 1)
    for draw_number in duplicate_numbers:
        anomalies.append(
            {
                "lottery": lottery_type.value,
                "kind": "duplicate_draw_number",
                "draw_number": draw_number,
                "count": number_counts[draw_number],
            }
        )

    date_counts = Counter(record.draw_date.isoformat() for record in sorted_records)
    duplicate_dates = sorted(day for day, count in date_counts.items() if count > 1)
    for draw_day in duplicate_dates:
        anomalies.append(
            {
                "lottery": lottery_type.value,
                "kind": "duplicate_draw_date",
                "draw_date": draw_day,
                "count": date_counts[draw_day],
            }
        )

    number_range_errors = 0
    date_errors = 0
    period_errors = 0
    previous: Draw | None = None
    for record in sorted_records:
        number_errors = _record_number_errors(record)
        if number_errors:
            number_range_errors += len(number_errors)
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "invalid_numbers",
                    "draw_number": record.draw_number,
                    "fields": number_errors,
                }
            )

        if not date_from <= record.draw_date <= date_to:
            date_errors += 1
            anomalies.append(
                {
                    "lottery": lottery_type.value,
                    "kind": "draw_date_out_of_range",
                    "draw_number": record.draw_number,
                    "draw_date": record.draw_date.isoformat(),
                }
            )
        # Historical official results include special draws outside today's
        # weekday schedule. This path retains date bounds and ordering checks.

        if previous is not None:
            if record.draw_date <= previous.draw_date:
                period_errors += 1
                anomalies.append(
                    {
                        "lottery": lottery_type.value,
                        "kind": "draw_dates_not_increasing",
                        "previous_draw_number": previous.draw_number,
                        "draw_number": record.draw_number,
                    }
                )
            expected_next = _next_draw_number(
                previous.draw_number,
                previous_draw_date=previous.draw_date,
                next_draw_date=record.draw_date,
            )
            if expected_next is None or record.draw_number != expected_next:
                period_errors += 1
                anomalies.append(
                    {
                        "lottery": lottery_type.value,
                        "kind": "non_continuous_period",
                        "previous_draw_number": previous.draw_number,
                        "expected_draw_number": expected_next,
                        "observed_draw_number": record.draw_number,
                    }
                )
        previous = record

    return (
        {
            "periods_continuous": period_errors == 0,
            "duplicate_draw_numbers": len(duplicate_numbers),
            "duplicate_draw_dates": len(duplicate_dates),
            "draw_dates_reasonable": date_errors == 0,
            "number_range_errors": number_range_errors,
            "database_overlaps": 0,
        },
        anomalies,
    )


def collect_and_validate(
    provider: DrawProvider,
    snapshot: DatabaseSnapshot,
    *,
    today: date,
    history_start_dates: Mapping[LotteryType, date] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> StagePlan:
    history_starts = dict(history_start_dates or {})
    supported_history_types = {
        LotteryType.DAILY_539,
        LotteryType.POWER_LOTTO,
    }
    unsupported_history_types = history_starts.keys() - supported_history_types
    if unsupported_history_types:
        names = sorted(lottery_type.value for lottery_type in unsupported_history_types)
        raise ValueError(f"historical start dates are unsupported for: {', '.join(names)}")

    throttled = _ThrottledProvider(
        provider,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
    )
    baseline_counts: dict[LotteryType, int] = {}
    baseline_anomalies: list[dict[str, object]] = []
    provider_version: str | None = None

    for lottery_type in LOTTERY_ORDER:
        expected = snapshot.known_last_30[lottery_type]
        expected_ordered = tuple(sorted(expected, key=lambda row: (row.draw_date, row.draw_number)))
        response = throttled.fetch(
            lottery_type=lottery_type,
            date_from=expected_ordered[0].draw_date,
            date_to=expected_ordered[-1].draw_date,
        )
        if provider_version is None:
            provider_version = response.provider_version
        observed = _provider_draws(response, lottery_type)
        baseline_counts[lottery_type] = len(observed)
        baseline_anomalies.extend(
            _baseline_mismatches(lottery_type, expected_ordered, observed)
        )
        if baseline_anomalies:
            raise StageValidationError("last-30 baseline", baseline_anomalies)

    records_by_lottery: dict[LotteryType, tuple[Draw, ...]] = {}
    checks_by_lottery: dict[LotteryType, dict[str, object]] = {}
    requested_date_ranges: dict[LotteryType, tuple[date, date] | None] = {}
    gap_anomalies: list[dict[str, object]] = []

    for lottery_type in LOTTERY_ORDER:
        history_start = history_starts.get(lottery_type)
        if history_start is not None:
            history_end = min(
                today,
                date(GAP_STARTS[lottery_type].year - 1, 12, 31),
            )
            if history_start > history_end:
                raise ValueError(
                    f"{lottery_type.value} history start must not be after "
                    f"{history_end.isoformat()}"
                )
            requested_date_ranges[lottery_type] = (history_start, history_end)
            history_records: list[Draw] = []
            history_anomalies: list[dict[str, object]] = []
            history_started = False
            for window_start, window_end in _history_date_ranges(
                history_start, history_end
            ):
                response = throttled.fetch(
                    lottery_type=lottery_type,
                    date_from=window_start,
                    date_to=window_end,
                )
                window_records = _provider_draws(response, lottery_type)
                if len(window_records) >= MAX_PAGE_SIZE:
                    history_anomalies.append(
                        {
                            "lottery": lottery_type.value,
                            "kind": "history_page_limit_reached",
                            "date_from": window_start.isoformat(),
                            "date_to": window_end.isoformat(),
                        }
                    )
                if not window_records and history_started:
                    history_anomalies.append(
                        {
                            "lottery": lottery_type.value,
                            "kind": "empty_history_window",
                            "date_from": window_start.isoformat(),
                            "date_to": window_end.isoformat(),
                        }
                    )
                if window_records:
                    history_started = True
                history_records.extend(window_records)

            if history_anomalies:
                raise StageValidationError("historical data", history_anomalies)

            records = tuple(
                sorted(history_records, key=lambda row: (row.draw_date, row.draw_number))
            )
            records_by_lottery[lottery_type] = records
            checks, anomalies = _validate_history_records(
                lottery_type,
                records,
                date_from=history_start,
                date_to=history_end,
            )
            checks_by_lottery[lottery_type] = checks
            gap_anomalies.extend(anomalies)
            continue

        if history_starts and (
            lottery_type in history_starts
            or snapshot.existing_gap_draw_numbers[lottery_type]
        ):
            records_by_lottery[lottery_type] = ()
            checks_by_lottery[lottery_type] = {
                "periods_continuous": True,
                "duplicate_draw_numbers": 0,
                "duplicate_draw_dates": 0,
                "draw_dates_reasonable": True,
                "number_range_errors": 0,
                "database_overlaps": 0,
                "current_gap_not_requested_in_history_stage": True,
            }
            if lottery_type is LotteryType.BIG_LOTTO:
                baseline_by_number = {
                    record.draw_number: record
                    for record in snapshot.known_last_30[lottery_type]
                }
                if set(PR511_BIG_LOTTO).issubset(baseline_by_number):
                    matches = 0
                    for draw_number, expected in PR511_BIG_LOTTO.items():
                        expected_date, expected_main, expected_special = expected
                        actual = baseline_by_number[draw_number]
                        if (
                            actual.draw_date == expected_date
                            and actual.main_numbers == expected_main
                            and actual.special_numbers == expected_special
                        ):
                            matches += 1
                        else:
                            gap_anomalies.append(
                                {
                                    "lottery": lottery_type.value,
                                    "kind": "pr511_draw_mismatch",
                                    "draw_number": draw_number,
                                }
                            )
                    checks_by_lottery[lottery_type]["pr511_expected_draws"] = len(
                        PR511_BIG_LOTTO
                    )
                    checks_by_lottery[lottery_type]["pr511_matched_draws"] = matches
            requested_date_ranges[lottery_type] = None
            continue

        date_from = GAP_STARTS[lottery_type]
        requested_date_ranges[lottery_type] = (date_from, today)
        if date_from > today:
            records_by_lottery[lottery_type] = ()
            checks_by_lottery[lottery_type] = {
                "periods_continuous": True,
                "duplicate_draw_numbers": 0,
                "duplicate_draw_dates": 0,
                "draw_dates_reasonable": True,
                "number_range_errors": 0,
                "database_overlaps": 0,
                "not_started_as_of_date": True,
            }
            continue

        response = throttled.fetch(
            lottery_type=lottery_type,
            date_from=date_from,
            date_to=today,
        )
        if provider_version is None:
            provider_version = response.provider_version
        elif provider_version != response.provider_version:
            raise ValueError("provider version changed during one staging run")

        records = _provider_draws(response, lottery_type)
        anchor = snapshot.known_last_30[lottery_type][-1]
        checks, anomalies = validate_gap_records(
            lottery_type,
            records,
            anchor=anchor,
            date_from=date_from,
            date_to=today,
            existing_database_numbers=snapshot.existing_gap_draw_numbers[lottery_type],
            existing_database_draws=snapshot.existing_gap_draw_records.get(lottery_type),
        )
        records_by_lottery[lottery_type] = tuple(
            record
            for record in records
            if record.draw_number not in snapshot.existing_gap_draw_numbers[lottery_type]
        )
        checks_by_lottery[lottery_type] = checks
        gap_anomalies.extend(anomalies)

    if gap_anomalies:
        raise StageValidationError("gap data", gap_anomalies)

    return StagePlan(
        records_by_lottery=records_by_lottery,
        checks_by_lottery=checks_by_lottery,
        requested_date_ranges=requested_date_ranges,
        baseline_counts=baseline_counts,
        request_count=throttled.request_count,
        provider_version=provider_version or "not-requested",
    )


def _records_digest(records: tuple[Draw, ...]) -> str:
    payload = [record.json_value() for record in records]
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _write_staged_database(
    database_path: Path,
    snapshot: DatabaseSnapshot,
    plan: StagePlan,
    *,
    today: date,
    generated_at: str,
) -> None:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with database_path.open("xb"):
        pass
    connection = sqlite3.connect(database_path)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(snapshot.ingestion_runs_create_sql)
        connection.execute(snapshot.draws_create_sql)
        created_columns = tuple(
            str(row[1]) for row in connection.execute("PRAGMA table_info(draws)")
        )
        if created_columns != snapshot.draws_columns:
            raise ValueError("staged draws table columns differ from the source schema")

        for lottery_type in LOTTERY_ORDER:
            records = tuple(
                sorted(
                    snapshot.known_last_30[lottery_type]
                    + plan.records_by_lottery[lottery_type],
                    key=lambda record: (record.draw_date, record.draw_number),
                )
            )
            run_id = f"official-draws-stage-{lottery_type.value}-{today.isoformat()}"
            record_digest = _records_digest(records)
            first_number = records[0].draw_number if records else None
            last_number = records[-1].draw_number if records else None
            connection.execute(
                "INSERT INTO ingestion_runs (id, operation_type, status, lottery_type, "
                "source_filename, source_sha256, parser_version, total_count, "
                "inserted_count, skipped_count, conflict_count, failed_count, "
                "first_draw_number, last_draw_number, started_at, completed_at, "
                "error_summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    "IMPORT",
                    "COMPLETED",
                    lottery_type.value,
                    "taiwan_lottery_official_api",
                    record_digest,
                    plan.provider_version,
                    len(records),
                    len(records),
                    0,
                    0,
                    0,
                    first_number,
                    last_number,
                    generated_at,
                    generated_at,
                    None,
                ),
            )
            for record in records:
                record_hash = normalized_draw_record_hash(
                    lottery_type=record.lottery_type,
                    draw_number=record.draw_number,
                    draw_date_value=record.draw_date,
                    main_numbers=record.main_numbers,
                    special_numbers=record.special_numbers,
                )
                main_json, special_json = snapshot.baseline_json.get(
                    (lottery_type, record.draw_number),
                    (json.dumps(record.main_numbers, separators=(",", ":")),
                     json.dumps(record.special_numbers, separators=(",", ":"))),
                )
                connection.execute(
                    "INSERT INTO draws (lottery_type, draw_number, draw_date, "
                    "main_numbers_json, special_numbers_json, normalized_record_hash, "
                    "source_name, source_reference, ingestion_run_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        record.lottery_type.value,
                        record.draw_number,
                        record.draw_date.isoformat(),
                        main_json,
                        special_json,
                        record_hash,
                        PROVIDER_ID,
                        record.source_reference,
                        run_id,
                        generated_at,
                        generated_at,
                    ),
                )
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise ValueError(f"staged database has foreign key errors: {foreign_key_errors!r}")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

def _write_summary(summary_path: Path, summary: dict[str, object]) -> None:
    with summary_path.open("x", encoding="utf-8") as output:
        output.write(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _build_summary(
    plan: StagePlan,
    *,
    today: date,
    database_path: Path,
    source_hash_start: str,
    source_hash_end: str,
    generated_at: str,
) -> dict[str, object]:
    lottery_summaries: dict[str, object] = {}
    for lottery_type in LOTTERY_ORDER:
        records = tuple(
            sorted(
                plan.records_by_lottery[lottery_type],
                key=lambda record: (record.draw_date, record.draw_number),
            )
        )
        requested_range = plan.requested_date_ranges[lottery_type]
        is_historical_range = (
            requested_range is not None
            and requested_range[0] < GAP_STARTS[lottery_type]
        )
        lottery_summaries[lottery_type.value] = {
            "fetched_count": len(records),
            "draw_number_range": (
                [records[0].draw_number, records[-1].draw_number] if records else None
            ),
            "draw_date_range": (
                [records[0].draw_date.isoformat(), records[-1].draw_date.isoformat()]
                if records and not is_historical_range
                else None
            ),
            "requested_date_range": (
                [value.isoformat() for value in requested_range]
                if requested_range is not None
                else None
            ),
            "checks": plan.checks_by_lottery[lottery_type],
            "anomalies": [],
        }

    big_checks = plan.checks_by_lottery[LotteryType.BIG_LOTTO]
    return {
        "source": "TaiwanLotteryDrawProvider",
        "provider_id": PROVIDER_ID,
        "provider_version": plan.provider_version,
        "provider_requests": plan.request_count,
        "generated_at_utc": generated_at,
        "as_of_date": today.isoformat(),
        "source_database": {
            "path": str(database_path.resolve()),
            "journal_mode": "delete",
            "sha256_start": source_hash_start,
            "sha256_end": source_hash_end,
            "unchanged": source_hash_start == source_hash_end,
            "access_mode": "ro",
        },
        "baseline_validation": {
            "required_per_lottery": BASELINE_SIZE,
            "validated_per_lottery": {
                lottery_type.value: plan.baseline_counts[lottery_type]
                for lottery_type in LOTTERY_ORDER
            },
            "mismatch_count": 0,
        },
        "lotteries": lottery_summaries,
        "big_lotto_pr511_comparison": {
            "expected_periods": len(PR511_BIG_LOTTO),
            "matched_periods": big_checks.get("pr511_matched_draws", 0),
            "period_range": ["115000102", "115000112"],
        },
        "anomalies": [],
    }


def _validate_cli_paths(database_path: Path, output_dir: Path) -> None:
    resolved_output = output_dir.resolve()
    if database_path.resolve().name != "lottolab.db":
        raise ValueError("--database must point to data/databases/lottolab.db")
    if tuple(resolved_output.parts[-3:]) != (
        ".task-data",
        "_scratch",
        "official-draws-stage",
    ):
        raise ValueError(
            "--output-dir must end with .task-data/_scratch/official-draws-stage"
        )
    if "B649" in str(resolved_output).upper():
        raise ValueError("--output-dir must not contain B649")
    if any(part.lower() == "lotterynew" for part in resolved_output.parts):
        raise ValueError("--output-dir must not contain a LotteryNew directory")


def run_staging(
    provider: DrawProvider,
    snapshot: DatabaseSnapshot,
    *,
    database_path: Path,
    output_dir: Path,
    today: date,
    history_start_dates: Mapping[LotteryType, date] | None = None,
    end_hash_reader: Callable[[Path], str] = hash_readonly_database,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> dict[str, object]:
    plan = collect_and_validate(
        provider,
        snapshot,
        today=today,
        history_start_dates=history_start_dates,
        sleep_fn=sleep_fn,
        monotonic_fn=monotonic_fn,
    )
    source_hash_end = end_hash_reader(database_path)
    if source_hash_end != snapshot.source_sha256:
        raise StageValidationError(
            "source database stability",
            [
                {
                    "kind": "source_database_sha256_changed",
                    "sha256_start": snapshot.source_sha256,
                    "sha256_end": source_hash_end,
                }
            ],
        )

    generated_at = datetime.now(UTC).isoformat(timespec="seconds")
    summary = _build_summary(
        plan,
        today=today,
        database_path=database_path,
        source_hash_start=snapshot.source_sha256,
        source_hash_end=source_hash_end,
        generated_at=generated_at,
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    staged_database_path = output_dir / "staged_draws.sqlite3"
    summary_path = output_dir / "summary.json"
    if staged_database_path.exists() or summary_path.exists():
        raise FileExistsError("staging output already exists; preserve it before rerunning")
    _write_staged_database(
        staged_database_path,
        snapshot,
        plan,
        today=today,
        generated_at=generated_at,
    )
    summary["staged_database"] = str(staged_database_path.resolve())
    summary["staged_database_sha256"] = hashlib.sha256(
        staged_database_path.read_bytes()
    ).hexdigest()
    for lottery_type in LOTTERY_ORDER:
        lotteries = cast(dict[str, object], summary["lotteries"])
        lottery_summary = cast(dict[str, object], lotteries[lottery_type.value])
        lottery_summary["staged_count"] = BASELINE_SIZE + len(plan.records_by_lottery[lottery_type])
        staged_records = tuple(
            sorted(
                snapshot.known_last_30[lottery_type]
                + plan.records_by_lottery[lottery_type],
                key=lambda record: (record.draw_date, record.draw_number),
            )
        )
        lottery_summary["staged_draw_number_range"] = [
            staged_records[0].draw_number, staged_records[-1].draw_number
        ]
    summary["summary_path"] = str(summary_path.resolve())
    _write_summary(summary_path, summary)
    return summary


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate and stage missing draws from TaiwanLotteryDrawProvider."
    )
    parser.add_argument(
        "--database",
        required=True,
        type=Path,
        help="read-only source database: data/databases/lottolab.db",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="approved scratch directory ending in .task-data/_scratch/official-draws-stage",
    )
    parser.add_argument(
        "--as-of",
        type=date.fromisoformat,
        help="optional YYYY-MM-DD date; defaults to the current Asia/Taipei date",
    )
    parser.add_argument(
        "--daily-539-start-date",
        type=date.fromisoformat,
        help=(
            "optional YYYY-MM-DD start for DAILY_539 history; fetches through "
            "the end of the calendar year before its current gap window; selected "
            "games use history mode, while other games with populated current gaps "
            "skip duplicate gap requests"
        ),
    )
    parser.add_argument(
        "--power-lotto-start-date",
        type=date.fromisoformat,
        help=(
            "optional YYYY-MM-DD start for POWER_LOTTO history; fetches through "
            "the end of the calendar year before its current gap window; selected "
            "games use history mode, while other games with populated current gaps "
            "skip duplicate gap requests"
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        _validate_cli_paths(args.database, args.output_dir)
        today = args.as_of or datetime.now(ZoneInfo("Asia/Taipei")).date()
        snapshot = load_database_snapshot(args.database)
        history_start_dates = {
            lottery_type: start_date
            for lottery_type, start_date in (
                (LotteryType.DAILY_539, args.daily_539_start_date),
                (LotteryType.POWER_LOTTO, args.power_lotto_start_date),
            )
            if start_date is not None
        }
        summary = run_staging(
            TaiwanLotteryDrawProvider(),
            snapshot,
            database_path=args.database,
            output_dir=args.output_dir,
            today=today,
            history_start_dates=history_start_dates,
        )
    except StageValidationError as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        print("No staging database was written; no alternate source was used.", file=sys.stderr)
        return 2
    except Exception as exc:
        import traceback
        traceback.print_exception(exc)
        print("No alternate source was used.", file=sys.stderr)
        return 2

    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
