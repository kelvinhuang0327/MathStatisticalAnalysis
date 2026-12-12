#!/usr/bin/env python3
"""Record the next Big Lotto structural forecast from a read-only draw copy."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]
    import msa_forward_structural_log
else:
    from . import msa_forward_structural_log

from lottolab.domain.historical_replay import ReplayDraw
from lottolab.infrastructure.persistence.project_database_paths import (
    project_database_directory,
)

TAIPEI = ZoneInfo("Asia/Taipei")
DRAW_WEEKDAYS = frozenset({1, 4})  # Tuesday, Friday
DRAW_CUTOFF = time(20, 0)
DRAW_ID_PATTERN = re.compile(r"(?P<year>\d{2,4})(?P<sequence>\d{6})\Z")


class InputError(ValueError):
    """Raised when the database, schedule, or execution time is unsafe."""


DrawLoader = Callable[[Path], tuple[ReplayDraw, ...]]
RecordRunner = Callable[[Sequence[str]], None]


def refuse_formal_database(database: Path, formal_database_directory: Path) -> None:
    """Require the draw source to be a copy outside the formal data directory."""
    resolved_database = database.resolve()
    formal_directory = formal_database_directory.resolve()
    if resolved_database.is_relative_to(formal_directory):
        raise InputError("--db must point to a read-only copy outside data/databases/")


def next_scheduled_date(
    latest_draw_date: date, closed_dates: Iterable[date] = ()
) -> date:
    """Return the next Tuesday or Friday, skipping explicitly closed dates."""
    closed = frozenset(closed_dates)
    candidate = latest_draw_date + timedelta(days=1)
    while candidate.weekday() not in DRAW_WEEKDAYS or candidate in closed:
        candidate += timedelta(days=1)
    return candidate


def next_draw_id(latest_draw_id: str, latest_draw_date: date, target_date: date) -> str:
    """Advance the six-digit period sequence, resetting at the ROC year boundary."""
    match = DRAW_ID_PATTERN.fullmatch(latest_draw_id)
    if match is None:
        raise InputError(f"invalid Big Lotto draw id: {latest_draw_id!r}")

    year_text = match.group("year")
    latest_roc_year = int(year_text)
    expected_roc_year = latest_draw_date.year - 1911
    if latest_roc_year != expected_roc_year:
        raise InputError("latest draw id year does not match its draw date")

    target_roc_year = target_date.year - 1911
    if target_roc_year != latest_roc_year:
        width = max(len(year_text), len(str(target_roc_year)))
        return f"{target_roc_year:0{width}d}000001"

    sequence = int(match.group("sequence"))
    if sequence >= 999_999:
        raise InputError("latest draw sequence cannot be advanced within this year")
    return f"{year_text}{sequence + 1:06d}"


def _taipei_now(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise InputError("clock must return a timezone-aware datetime")
    return now.astimezone(TAIPEI)


def target_for_next_draw(
    draws: Sequence[ReplayDraw],
    *,
    closed_dates: Iterable[date],
    now: datetime,
) -> tuple[str, date]:
    """Derive the next period and reject runs that cannot be written pre-draw."""
    if not draws:
        raise InputError("the draw database has no Big Lotto history")
    try:
        latest = max(draws, key=lambda draw: (draw.draw_date, int(draw.draw_number)))
    except ValueError as error:
        raise InputError("latest Big Lotto draw id is not numeric") from error

    local_now = _taipei_now(now)
    if latest.draw_date > local_now.date():
        raise InputError("the latest database draw is later than the current Taipei date")

    target_date = next_scheduled_date(latest.draw_date, closed_dates)
    if local_now.date() > target_date:
        raise InputError(f"target draw date {target_date.isoformat()} has passed")
    if local_now.date() == target_date and local_now.timetz().replace(tzinfo=None) >= DRAW_CUTOFF:
        raise InputError("refusing to write at or after 20:00 Taipei time on the draw date")

    target_id = next_draw_id(latest.draw_number, latest.draw_date, target_date)
    return target_id, target_date


def record_command(database: Path, log: Path, draw_id: str, draw_date: date) -> list[str]:
    """Build the explicit structural-log record command, including --write."""
    script = Path(msa_forward_structural_log.__file__).resolve()
    return [
        sys.executable,
        str(script),
        "record",
        "--db",
        str(database),
        "--log",
        str(log),
        "--target-draw-id",
        draw_id,
        "--target-draw-date",
        draw_date.isoformat(),
        "--write",
    ]


def run_record(command: Sequence[str]) -> None:
    subprocess.run(command, check=True)


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD") from error


def main(
    argv: Sequence[str] | None = None,
    *,
    now: datetime | None = None,
    draw_loader: DrawLoader | None = None,
    record_runner: RecordRunner = run_record,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="read-only draw database copy")
    parser.add_argument("--log", type=Path, required=True, help="Owner-selected .jsonl record file")
    parser.add_argument(
        "--closed-date",
        action="append",
        type=_parse_date,
        default=[],
        help="officially closed draw date (repeat for multiple dates)",
    )
    args = parser.parse_args(argv)

    try:
        refuse_formal_database(args.db, project_database_directory())
        msa_forward_structural_log.refuse_protected_log(args.log, args.db)
        loader = msa_forward_structural_log.load_draws if draw_loader is None else draw_loader
        draws = loader(args.db)
        observed_now = datetime.now(TAIPEI) if now is None else now
        target_id, target_date = target_for_next_draw(
            draws,
            closed_dates=args.closed_date,
            now=observed_now,
        )
        print(f"目標期 {target_id}({target_date.isoformat()})")
        record_runner(record_command(args.db, args.log, target_id, target_date))
    except (InputError, msa_forward_structural_log.InputError, OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as error:
        print(f"error: structural log record exited with {error.returncode}", file=sys.stderr)
        return error.returncode or 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
