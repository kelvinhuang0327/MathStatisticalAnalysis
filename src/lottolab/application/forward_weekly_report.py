"""Read-only weekly report of forward-tracking win rates against the sample-size table.

Input records are live-forecast settlement records (``LiveForecastSettlement.to_dict``,
as written by ``tools/msa_forward_settle.py --json`` and read by the forward
scoreboard): JSON files holding one record or a list of records, or JSONL files with
one record per line. Every record's ``settlement_sha256`` is checked.

Per ISO week of the draw date, for each lottery and ticket count K (``ticket_count``),
the report gives the cumulative any-prize win rate (a draw is a win when at least one
ticket wins any official prize, for Big Lotto including 普獎), the theoretical
probability, the gap between them, and how many more evaluated draws the exact
one-sided binomial test in ``docs/research/forward-power-sample-size-r1.json`` needs
to detect a +1 or +2 percentage-point gain.

The theoretical probability is the mean exact probability of the evaluated forecasts:
each record's own ``exact_portfolio_probability`` when present, otherwise the exact
probability of the record's own tickets (``tickets`` or ``archived_tickets``), otherwise
the sample-size table's best-known-layout probability p0 for that lottery and K. The
remaining-draw counts come from the table, whose sample sizes assume the
best-known-layout p0; when a forecast's own probability differs they are a guide only.
Each week row also gives that week's own (non-cumulative) win rate, theoretical
probability and gap.

Each (lottery, target draw, forecast stream) counts once, using its highest version, and
each (lottery, target draw, K) may come from one forecast stream only; pick one with
``forecast_stream_id`` when several streams cover the same draw and K.
Records with status ``OUTCOME_UNAVAILABLE`` or ``PROJECTED_NUMBER_MISMATCH`` are counted as
missing, never as evaluated.
Forward results are descriptive only; nothing here tests or declares an effect.
Nothing is written anywhere: the report goes to the caller as a dictionary or text.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Final, cast

from lottolab.application.replay_official_ranking import (
    exact_daily_539_portfolio_probability,
    exact_portfolio_probability,
    exact_power_lotto_portfolio_probability,
)

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
SAMPLE_SIZE_PATH: Final = REPO_ROOT / "docs/research/forward-power-sample-size-r1.json"
SAMPLE_SIZE_TASK_ID: Final = "C3_FORWARD_POWER_SAMPLE_SIZE_R1"
LOTTERIES: Final = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
TABLE_TICKET_COUNTS: Final = tuple(range(1, 11))
GAINS_PP: Final = (1, 2)
NO_DATA: Final = "尚無資料"
STATUS_NOTE: Final = "前瞻期僅作描述統計，不單獨宣稱顯著。"  # noqa: RUF001
_HEX_DIGITS: Final = frozenset("0123456789abcdef")
_STATUSES: Final = frozenset(
    {"SCORED", "OUTCOME_UNAVAILABLE", "PROJECTED_NUMBER_MISMATCH"}
)
_STATUS_RANK: Final = {
    "OUTCOME_UNAVAILABLE": 0,
    "PROJECTED_NUMBER_MISMATCH": 1,
    "SCORED": 2,
}

CellKey = tuple[str, int]


class ForwardReportError(ValueError):
    """An input record or the sample-size table does not match the read-only contract."""


@dataclass(frozen=True, slots=True)
class GainRequirement:
    gain_pp: int
    n_exact: int
    n_exact_stable: int


@dataclass(frozen=True, slots=True)
class TableRow:
    p0: Fraction
    gains: tuple[GainRequirement, ...]


@dataclass(frozen=True, slots=True)
class ForwardObservation:
    lottery_type: str
    ticket_count: int
    target_draw_number: str
    forecast_stream_id: str
    version: int
    draw_date: date
    scored: bool
    won: bool
    exact_probability: Fraction | None
    exact_probability_source: str | None = None
    status: str = "SCORED"
    missing_reason: str | None = None


# ---------------------------------------------------------------------------
# Sample-size table
# ---------------------------------------------------------------------------


def _canonical_sha256(value: object) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _as_object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ForwardReportError(f"{field} must be a JSON object")
    return cast(dict[str, object], value)


def _as_list(value: object, field: str) -> list[object]:
    if not isinstance(value, list):
        raise ForwardReportError(f"{field} must be a JSON list")
    return cast(list[object], value)


def _as_int(value: object, field: str) -> int:
    if type(value) is not int:
        raise ForwardReportError(f"{field} must be an integer")
    return value


def _as_text(value: object, field: str) -> str:
    if type(value) is not str or not value:
        raise ForwardReportError(f"{field} must be a non-empty string")
    return value


def parse_sample_size_table(document: object) -> dict[CellKey, TableRow]:
    """Rows of the merged sample-size result, keyed by (lottery, K); hash-checked."""
    root = _as_object(document, "sample-size result")
    payload = _as_object(root.get("payload"), "sample-size payload")
    if root.get("payload_sha256") != _canonical_sha256(payload):
        raise ForwardReportError("sample-size payload_sha256 does not match its payload")
    if payload.get("task_id") != SAMPLE_SIZE_TASK_ID:
        raise ForwardReportError("sample-size result has an unexpected task_id")
    lotteries = _as_object(payload.get("lotteries"), "sample-size lotteries")
    table: dict[CellKey, TableRow] = {}
    for lottery, rows_value in lotteries.items():
        for raw_row in _as_list(rows_value, f"lotteries.{lottery}"):
            row = _as_object(raw_row, f"lotteries.{lottery}[]")
            ticket_count = _as_int(row.get("ticket_count"), "ticket_count")
            p0 = Fraction(_as_text(row.get("p0"), "p0"))
            gains: list[GainRequirement] = []
            for raw_gain in _as_list(row.get("gains"), "gains"):
                gain = _as_object(raw_gain, "gains[]")
                gains.append(
                    GainRequirement(
                        gain_pp=_as_int(gain.get("gain_pp"), "gain_pp"),
                        n_exact=_as_int(gain.get("n_exact"), "n_exact"),
                        n_exact_stable=_as_int(gain.get("n_exact_stable"), "n_exact_stable"),
                    )
                )
            table[(lottery, ticket_count)] = TableRow(p0=p0, gains=tuple(gains))
    return table


def load_sample_size_table(path: Path = SAMPLE_SIZE_PATH) -> dict[CellKey, TableRow]:
    try:
        document: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ForwardReportError(f"cannot read sample-size table {path}") from error
    return parse_sample_size_table(document)


# ---------------------------------------------------------------------------
# Settlement records
# ---------------------------------------------------------------------------


def _canonical_record_json(value: object) -> str:
    try:
        serializable = json.loads(json.dumps(value, allow_nan=False))
        return json.dumps(
            serializable, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError) as error:
        raise ForwardReportError("record contains a non-JSON value") from error


def settlement_sha256(record: dict[str, object]) -> str:
    """The settlement hash: SHA-256 of the canonical record without its own hash field."""
    unsigned = {key: value for key, value in record.items() if key != "settlement_sha256"}
    return hashlib.sha256(_canonical_record_json(unsigned).encode("utf-8")).hexdigest()


def _exact_probability(value: object) -> Fraction | None:
    if value is None:
        return None
    raw = _as_object(value, "exact_portfolio_probability")
    numerator, denominator = raw.get("numerator"), raw.get("denominator")
    if type(numerator) not in {int, str} or type(denominator) not in {int, str}:
        raise ForwardReportError("exact_portfolio_probability needs numerator and denominator")
    try:
        probability = Fraction(int(str(numerator)), int(str(denominator)))
    except (ValueError, ZeroDivisionError) as error:
        raise ForwardReportError("exact_portfolio_probability is not a fraction") from error
    if not 0 <= probability <= 1:
        raise ForwardReportError("exact_portfolio_probability must lie in [0, 1]")
    return probability


def _iso_date(value: object, field: str) -> date:
    text = _as_text(value, field)
    try:
        parsed = date.fromisoformat(text)
    except ValueError as error:
        raise ForwardReportError(f"{field} is not an ISO date") from error
    if parsed.isoformat() != text:
        raise ForwardReportError(f"{field} must use YYYY-MM-DD format")
    return parsed


def _ticket_rows(record: dict[str, object]) -> list[dict[str, object]]:
    for field in ("tickets", "archived_tickets"):
        value = record.get(field)
        if isinstance(value, list) and value:
            return [_as_object(item, f"{field}[]") for item in cast(list[object], value)]
    return []


def _ticket_numbers(ticket: dict[str, object]) -> tuple[int, ...]:
    value = ticket.get("main_numbers", ticket.get("numbers"))
    if not isinstance(value, list):
        raise ForwardReportError("ticket.main_numbers must be a list")
    numbers = cast(list[object], value)
    if any(type(number) is not int for number in numbers):
        raise ForwardReportError("ticket.main_numbers must contain integers")
    return tuple(cast(list[int], numbers))


def _zone2(ticket: dict[str, object]) -> int | None:
    zone = ticket.get(
        "special_number", ticket.get("predicted_special_number", ticket.get("zone2_number"))
    )
    return zone if type(zone) is int else None


def ticket_probability(record: dict[str, object], lottery_type: str) -> Fraction | None:
    """Exact any-prize probability of the record's own tickets, or ``None`` without tickets."""
    tickets = _ticket_rows(record)
    if not tickets:
        return None
    portfolio = [(_ticket_numbers(ticket), _zone2(ticket)) for ticket in tickets]
    try:
        if lottery_type == "BIG_LOTTO":
            return exact_portfolio_probability(tuple(numbers for numbers, _ in portfolio))
        if lottery_type == "DAILY_539":
            return exact_daily_539_portfolio_probability(tuple(numbers for numbers, _ in portfolio))
        power: list[tuple[tuple[int, ...], int]] = []
        for numbers, zone in portfolio:
            if zone is None:
                raise ForwardReportError("Power Lotto ticket requires a zone 2 number")
            power.append((numbers, zone))
        return exact_power_lotto_portfolio_probability(tuple(power))
    except ForwardReportError:
        raise
    except (ValueError, ZeroDivisionError) as error:
        raise ForwardReportError(
            f"could not calculate exact probability for {lottery_type}"
        ) from error


def observation_from_record(record_value: object, source: str) -> ForwardObservation:
    """Validate one settlement record and reduce it to what the report needs."""
    record = _as_object(record_value, source)
    stored_hash = _as_text(record.get("settlement_sha256"), f"{source}.settlement_sha256")
    if len(stored_hash) != 64 or not set(stored_hash) <= _HEX_DIGITS:
        raise ForwardReportError(f"{source}.settlement_sha256 must be a lowercase SHA-256")
    if stored_hash != settlement_sha256(record):
        raise ForwardReportError(f"{source}: settlement hash mismatch")
    key = _as_object(record.get("key"), f"{source}.key")
    lottery_type = _as_text(key.get("lottery_type"), "key.lottery_type")
    if lottery_type not in LOTTERIES:
        raise ForwardReportError(f"{source}: unsupported lottery_type {lottery_type!r}")
    target = _as_text(key.get("target_draw_number"), "key.target_draw_number")
    if not target.isascii() or not target.isdecimal():
        raise ForwardReportError(f"{source}: key.target_draw_number must be decimal digits")
    stream_id = _as_text(key.get("forecast_stream_id"), "key.forecast_stream_id")
    version = _as_int(key.get("version"), "key.version")
    if version < 1:
        raise ForwardReportError(f"{source}: key.version must be positive")
    status = _as_text(record.get("status"), "status")
    if status not in _STATUSES:
        raise ForwardReportError(f"{source}: unsupported status {status!r}")
    ticket_count = _as_int(record.get("ticket_count"), "ticket_count")
    if ticket_count < 1:
        raise ForwardReportError(f"{source}: ticket_count must be positive")
    scored = status == "SCORED"
    target_date = _iso_date(record.get("target_draw_date"), "target_draw_date")
    probability: Fraction | None = None
    probability_source: str | None = None
    missing_reason: str | None = None
    if scored:
        won_value = record.get("any_prize")
        if type(won_value) is not bool:
            raise ForwardReportError(f"{source}: SCORED record needs a boolean any_prize")
        won = won_value
        if _iso_date(record.get("draw_date"), "draw_date") != target_date:
            raise ForwardReportError(f"{source}: draw_date does not match target_draw_date")
        probability = _exact_probability(record.get("exact_portfolio_probability"))
        if probability is not None:
            probability_source = "record_exact"
        else:
            probability = ticket_probability(record, lottery_type)
            probability_source = None if probability is None else "record_tickets"
    elif status == "PROJECTED_NUMBER_MISMATCH":
        if record.get("numbering_basis") != "SCHEDULE_PROJECTED":
            raise ForwardReportError(
                f"{source}: projected mismatch has no schedule numbering basis"
            )
        if record.get("any_prize") is not None or record.get("draw_date") is not None:
            raise ForwardReportError(
                f"{source}: projected mismatch must not contain a scored result"
            )
        actual_draws = _as_list(record.get("actual_draws"), "actual_draws")
        if not actual_draws:
            raise ForwardReportError(f"{source}: projected mismatch needs actual_draws")
        for raw_actual in actual_draws:
            actual = _as_object(raw_actual, "actual_draws[]")
            actual_number = _as_text(actual.get("draw_number"), "actual_draws[].draw_number")
            if not actual_number.isascii() or not actual_number.isdecimal():
                raise ForwardReportError(f"{source}: actual draw number must be decimal digits")
            actual_date = _iso_date(actual.get("draw_date"), "actual_draws[].draw_date")
            if (actual_number, actual_date) == (target, target_date):
                raise ForwardReportError(f"{source}: projected mismatch contains an exact draw")
        missing_reason = _as_text(record.get("mismatch_reason"), "mismatch_reason")
        won = False
        probability = _exact_probability(record.get("exact_portfolio_probability"))
        probability_source = None if probability is None else "record_exact"
    else:
        if record.get("any_prize") is not None or record.get("draw_date") is not None:
            raise ForwardReportError(
                f"{source}: OUTCOME_UNAVAILABLE record must not contain a scored result"
            )
        won = False
        probability = _exact_probability(record.get("exact_portfolio_probability"))
        probability_source = None if probability is None else "record_exact"
    return ForwardObservation(
        lottery_type=lottery_type,
        ticket_count=ticket_count,
        target_draw_number=target,
        forecast_stream_id=stream_id,
        version=version,
        draw_date=target_date,
        status=status,
        scored=scored,
        won=won,
        exact_probability=probability,
        exact_probability_source=probability_source,
        missing_reason=missing_reason,
    )


def _document_observations(document: object, source: str) -> list[ForwardObservation]:
    if isinstance(document, list):
        items = cast(list[object], document)
        return [observation_from_record(item, f"{source}[{i}]") for i, item in enumerate(items)]
    return [observation_from_record(document, source)]


def _read_file(path: Path) -> list[ForwardObservation]:
    try:
        contents = path.read_text(encoding="utf-8")
    except OSError as error:
        raise ForwardReportError(f"cannot read {path}") from error
    if path.suffix.lower() != ".jsonl":
        try:
            return _document_observations(json.loads(contents), str(path))
        except json.JSONDecodeError as error:
            raise ForwardReportError(f"invalid JSON in {path}") from error
    observations: list[ForwardObservation] = []
    for line_number, line in enumerate(contents.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            document: object = json.loads(line)
        except json.JSONDecodeError as error:
            raise ForwardReportError(f"invalid JSON in {path} at line {line_number}") from error
        observations.extend(_document_observations(document, f"{path}:{line_number}"))
    return observations


def load_observations(log_dir: Path) -> list[ForwardObservation]:
    """Read every ``*.json``/``*.jsonl`` file under ``log_dir``; a missing dir is empty."""
    if not log_dir.exists():
        return []
    if not log_dir.is_dir():
        raise ForwardReportError("--log-dir must point to a directory")
    files = sorted(
        path
        for path in log_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in {".json", ".jsonl"}
    )
    observations: list[ForwardObservation] = []
    for path in files:
        observations.extend(_read_file(path))
    return observations


def latest_versions(
    observations: Iterable[ForwardObservation],
    forecast_stream_id: str | None = None,
) -> tuple[list[ForwardObservation], int]:
    """Keep the highest version per (lottery, target draw, stream); count the rest.

    With ``forecast_stream_id`` only that stream is kept. Two streams may not both
    cover one (lottery, target draw, K): each draw counts at most once per cell.
    """
    by_identity: dict[tuple[str, str, str, int], ForwardObservation] = {}
    for item in observations:
        if forecast_stream_id is not None and item.forecast_stream_id != forecast_stream_id:
            continue
        identity = (
            item.lottery_type,
            item.target_draw_number,
            item.forecast_stream_id,
            item.version,
        )
        previous = by_identity.get(identity)
        if previous is None or previous == item:
            by_identity[identity] = item
        elif _STATUS_RANK[item.status] != _STATUS_RANK[previous.status]:
            by_identity[identity] = (
                previous
                if _STATUS_RANK[previous.status] > _STATUS_RANK[item.status]
                else item
            )
        else:
            lottery, target, stream, version = identity
            raise ForwardReportError(
                f"conflicting settlements for {lottery}/{target}/{stream}/v{version}"
            )
    latest: dict[tuple[str, str, str], ForwardObservation] = {}
    for item in by_identity.values():
        stream_key = (item.lottery_type, item.target_draw_number, item.forecast_stream_id)
        current = latest.get(stream_key)
        if current is None or item.version > current.version:
            latest[stream_key] = item
    by_cell: dict[tuple[str, str, int], str] = {}
    for item in latest.values():
        cell = (item.lottery_type, item.target_draw_number, item.ticket_count)
        other = by_cell.setdefault(cell, item.forecast_stream_id)
        if other != item.forecast_stream_id:
            raise ForwardReportError(
                f"forecast streams {other!r} and {item.forecast_stream_id!r} both cover "
                f"{cell[0]}/{cell[1]} K={cell[2]}; select one with --forecast-stream-id"
            )
    kept = sorted(
        latest.values(),
        key=lambda o: (
            o.draw_date,
            o.lottery_type,
            int(o.target_draw_number),
            o.forecast_stream_id,
        ),
    )
    return kept, len(by_identity) - len(kept)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def iso_week(day: date) -> tuple[str, date, date]:
    year, week, weekday = day.isocalendar()
    start = day - timedelta(days=weekday - 1)
    return f"{year}-W{week:02d}", start, start + timedelta(days=6)


def _rate(value: Fraction | None) -> float | None:
    return None if value is None else round(float(value), 6)


def _fraction_text(value: Fraction | None) -> str | None:
    return None if value is None else f"{value.numerator}/{value.denominator}"


def _theoretical(
    evaluated: Sequence[ForwardObservation], row: TableRow | None
) -> tuple[Fraction | None, str | None]:
    """Mean exact probability of the evaluated draws and where it came from."""
    probabilities: list[Fraction] = []
    sources: set[str] = set()
    for item in evaluated:
        if item.exact_probability is not None:
            probabilities.append(item.exact_probability)
            sources.add(item.exact_probability_source or "record_exact")
        elif row is not None:
            probabilities.append(row.p0)
            sources.add("sample_size_table")
    if not evaluated or len(probabilities) != len(evaluated):
        return None, None
    source = next(iter(sources)) if len(sources) == 1 else "mixed"
    return sum(probabilities, Fraction(0)) / len(evaluated), source


def _remaining(row: TableRow | None, evaluated_draws: int) -> list[dict[str, object]]:
    remaining: list[dict[str, object]] = []
    for gain_pp in GAINS_PP:
        requirement = (
            next((g for g in row.gains if g.gain_pp == gain_pp), None) if row is not None else None
        )
        remaining.append(
            {
                "gain_pp": gain_pp,
                "n_required": None if requirement is None else requirement.n_exact,
                "n_required_stable": None if requirement is None else requirement.n_exact_stable,
                "remaining_draws": (
                    None if requirement is None else max(0, requirement.n_exact - evaluated_draws)
                ),
                "remaining_draws_stable": (
                    None
                    if requirement is None
                    else max(0, requirement.n_exact_stable - evaluated_draws)
                ),
            }
        )
    return remaining


def cell_stats(
    lottery_type: str,
    ticket_count: int,
    cumulative: Sequence[ForwardObservation],
    week: Sequence[ForwardObservation],
    table: dict[CellKey, TableRow],
) -> dict[str, object]:
    """Statistics for one (lottery, K) cell through the end of one week."""
    row = table.get((lottery_type, ticket_count))
    base: dict[str, object] = {
        "lottery_type": lottery_type,
        "ticket_count": ticket_count,
        "table_p0": _rate(row.p0) if row is not None else None,
    }
    if not cumulative:
        return base | {"status": "NO_DATA", "display": NO_DATA, "remaining": _remaining(row, 0)}
    evaluated = [o for o in cumulative if o.scored]
    wins = sum(o.won for o in evaluated)
    week_evaluated = [o for o in week if o.scored]
    week_wins = sum(o.won for o in week_evaluated)
    theoretical, theoretical_source = _theoretical(evaluated, row)
    observed = Fraction(wins, len(evaluated)) if evaluated else None
    gap = observed - theoretical if observed is not None and theoretical is not None else None
    week_theoretical, _ = _theoretical(week_evaluated, row)
    week_observed = Fraction(week_wins, len(week_evaluated)) if week_evaluated else None
    week_gap = (
        week_observed - week_theoretical
        if week_observed is not None and week_theoretical is not None
        else None
    )
    result = base | {
        "status": "OK" if evaluated else "ONLY_MISSING",
        "display": None if evaluated else NO_DATA,
        "settled_draws": len(cumulative),
        "evaluated_draws": len(evaluated),
        "wins": wins,
        "missing_draws": len(cumulative) - len(evaluated),
        "week_evaluated_draws": len(week_evaluated),
        "week_wins": week_wins,
        "week_missing_draws": len(week) - len(week_evaluated),
        "week_observed_rate": _rate(week_observed),
        "week_observed_rate_exact": _fraction_text(week_observed),
        "week_theoretical_rate": _rate(week_theoretical),
        "week_theoretical_rate_exact": _fraction_text(week_theoretical),
        "week_gap": _rate(week_gap),
        "week_gap_exact": _fraction_text(week_gap),
        "observed_rate": _rate(observed),
        "observed_rate_exact": _fraction_text(observed),
        "theoretical_rate": _rate(theoretical),
        "theoretical_rate_exact": _fraction_text(theoretical),
        "theoretical_source": theoretical_source,
        "gap": _rate(gap),
        "gap_exact": _fraction_text(gap),
        "remaining": _remaining(row, len(evaluated)),
    }
    missing_reasons = [
        {
            "target_draw_number": item.target_draw_number,
            "draw_date": item.draw_date.isoformat(),
            "status": item.status,
            "reason": item.missing_reason,
        }
        for item in cumulative
        if item.missing_reason is not None
    ]
    week_missing_reasons = [
        {
            "target_draw_number": item.target_draw_number,
            "draw_date": item.draw_date.isoformat(),
            "status": item.status,
            "reason": item.missing_reason,
        }
        for item in week
        if item.missing_reason is not None
    ]
    if missing_reasons:
        result["missing_reasons"] = missing_reasons
    if week_missing_reasons:
        result["week_missing_reasons"] = week_missing_reasons
    return result


def build_report(
    observations: Iterable[ForwardObservation],
    table: dict[CellKey, TableRow],
    *,
    forecast_stream_id: str | None = None,
    input_source: str = "settlement_logs",
    pre_draw_verified: bool = False,
) -> dict[str, object]:
    """Weekly cumulative rows and an all-cells summary through the last week.

    ``input_source`` and ``pre_draw_verified`` only describe where the observations
    came from (see ``tools/forward_weekly_report_sources.py``).
    """
    kept, superseded = latest_versions(observations, forecast_stream_id)
    weeks: dict[str, tuple[date, date]] = {}
    for item in kept:
        label, start, end = iso_week(item.draw_date)
        weeks[label] = (start, end)
    seen_counts = {item.ticket_count for item in kept}
    all_counts = sorted(set(TABLE_TICKET_COUNTS) | seen_counts)
    week_rows: list[dict[str, object]] = []
    for label, (start, end) in sorted(weeks.items(), key=lambda entry: entry[1][0]):
        through = [o for o in kept if o.draw_date <= end]
        rows: list[dict[str, object]] = []
        for lottery in LOTTERIES:
            lottery_items = [o for o in through if o.lottery_type == lottery]
            if not lottery_items:
                no_data: dict[str, object] = {"lottery_type": lottery, "ticket_count": None}
                rows.append(no_data | {"status": "NO_DATA", "display": NO_DATA})
                continue
            for count in sorted({o.ticket_count for o in lottery_items}):
                cumulative = [o for o in lottery_items if o.ticket_count == count]
                in_week = [o for o in cumulative if start <= o.draw_date <= end]
                rows.append(cell_stats(lottery, count, cumulative, in_week, table))
        week_rows.append(
            {"week": label, "start": start.isoformat(), "end": end.isoformat(), "rows": rows}
        )
    last_week = cast(str, week_rows[-1]["week"]) if week_rows else None
    summary: list[dict[str, object]] = []
    for lottery in LOTTERIES:
        for count in all_counts:
            cumulative = [o for o in kept if o.lottery_type == lottery and o.ticket_count == count]
            in_week = [o for o in cumulative if iso_week(o.draw_date)[0] == last_week]
            summary.append(cell_stats(lottery, count, cumulative, in_week, table))
    return {
        "report": "FORWARD_WEEKLY_WIN_RATE",
        "event": "ANY_OFFICIAL_PRIZE_AT_LEAST_ONE_TICKET",
        "sample_size_source": "docs/research/forward-power-sample-size-r1.json",
        "status": "DESCRIPTIVE_ONLY" if kept else "NO_RECORDS",
        "input_source": input_source,
        "pre_draw_verified": pre_draw_verified,
        "forecast_stream_id": forecast_stream_id,
        "records_used": len(kept),
        "superseded_versions": superseded,
        "through_week": last_week,
        "weeks": week_rows,
        "summary": summary,
        "status_note": STATUS_NOTE,
    }


def _pct(value: object) -> str:
    return "n/a" if value is None else f"{cast(float, value) * 100:.2f}%"


def _signed_pp(value: object) -> str:
    return "n/a" if value is None else f"{cast(float, value) * 100:+.2f}pp"


def _gain_text(row: dict[str, object], gain_pp: int, field: str) -> str:
    entries = cast(list[dict[str, object]], row.get("remaining", []))
    if row["ticket_count"] is None or not entries:
        return ""
    for entry in entries:
        if entry["gain_pp"] == gain_pp:
            value = entry[field]
            return "表外" if value is None else str(value)
    return "表外"


def _markdown_row(row: dict[str, object], *, weekly: bool) -> str:
    lottery = str(row["lottery_type"])
    count = "—" if row["ticket_count"] is None else str(row["ticket_count"])
    remaining = [_gain_text(row, 1, "remaining_draws"), _gain_text(row, 2, "remaining_draws")]
    required = [_gain_text(row, 1, "n_required"), _gain_text(row, 2, "n_required")]
    if row["status"] == "NO_DATA" or row["status"] == "ONLY_MISSING":
        note = NO_DATA
        if row["status"] == "ONLY_MISSING":
            note = f"{NO_DATA}（缺漏 {row['missing_draws']}）"  # noqa: RUF001
        cells = [lottery, count, note, ""] + [""] * (4 if weekly else 3) + remaining
        cells += [""] * 3 if weekly else required
        return "| " + " | ".join(cells) + " |"
    cells = [lottery, count, f"{row['wins']}/{row['evaluated_draws']}", str(row["missing_draws"])]
    if weekly:
        cells.append(f"{row['week_wins']}/{row['week_evaluated_draws']}")
    cells += [
        _pct(row["observed_rate"]),
        _pct(row["theoretical_rate"]),
        _signed_pp(row["gap"]),
        *remaining,
    ]
    if weekly:
        cells += [
            _pct(row["week_observed_rate"]),
            _pct(row["week_theoretical_rate"]),
            _signed_pp(row["week_gap"]),
        ]
    else:
        cells += required
    return "| " + " | ".join(cells) + " |"


def render_markdown(report: dict[str, object]) -> str:
    stream = report.get("forecast_stream_id")
    lines = [
        "# 前瞻追蹤週報（中獎率 vs 理論機率）",  # noqa: RUF001
        "",
        f"- 狀態：{report['status']}；使用紀錄 {report['records_used']} 筆，"  # noqa: RUF001
        f"被新版本取代 {report['superseded_versions']} 筆",
        f"- 來源：{report.get('input_source', 'settlement_logs')}；"  # noqa: RUF001
        f"開獎前提交已核對：{'是' if report.get('pre_draw_verified') else '否'}；"  # noqa: RUF001
        f"預測串流：{'全部' if stream is None else stream}",  # noqa: RUF001
        "- 中獎：至少一張中任一獎（大樂透含普獎）；勝率與差值為截至該週累計，"  # noqa: RUF001
        "「本週」欄只算該週。",
        "- 尚需期數：依 forward-power-sample-size-r1 精確二項檢定（α=0.05、檢定力 80%）"  # noqa: RUF001
        "的 n_exact 扣除累計評估期數。",
        f"- {report['status_note']}",
        "",
    ]
    header = "| 彩種 | K | 累計中獎/評估 | 缺漏 |"
    tail = " 中獎率 | 理論機率 | 差值 | 尚需期數 +1pp | 尚需期數 +2pp |"
    weeks = cast(list[dict[str, object]], report["weeks"])
    for week in weeks:
        lines += [
            f"## {week['week']}（{week['start']} ~ {week['end']}）",  # noqa: RUF001
            "",
            header + " 本週中獎/評估 |" + tail + " 本週中獎率 | 本週理論機率 | 本週差值 |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|",
        ]
        for row in cast(list[dict[str, object]], week["rows"]):
            lines.append(_markdown_row(row, weekly=True))
        for row in cast(list[dict[str, object]], week["rows"]):
            reasons = cast(list[dict[str, object]], row.get("week_missing_reasons", []))
            for reason in reasons:
                lines.append(
                    f"- 缺漏原因：{row['lottery_type']} {reason['target_draw_number']} "  # noqa: RUF001
                    f"（{reason['draw_date']}）{reason['status']}：{reason['reason']}"  # noqa: RUF001
                )
        lines.append("")
    through = report["through_week"] or NO_DATA
    lines += [
        f"## 總覽（截至 {through}）",  # noqa: RUF001
        "",
        header + tail + " n_exact +1pp | n_exact +2pp |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in cast(list[dict[str, object]], report["summary"]):
        lines.append(_markdown_row(row, weekly=False))
    return "\n".join(lines) + "\n"


def render_json(report: dict[str, object]) -> str:
    return json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
