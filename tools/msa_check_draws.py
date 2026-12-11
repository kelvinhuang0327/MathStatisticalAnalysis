#!/usr/bin/env python3
"""Read-only comparison of project and scheduled lottery draw databases."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import cast

GAMES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")


@dataclass(frozen=True)
class Draw:
    draw_date: str
    main_numbers: tuple[int, ...] | None
    special_numbers: tuple[int, ...] | None


def _number_list(raw: str | None, *, field: str, key: tuple[str, str]) -> tuple[int, ...] | None:
    if raw is None:
        return None
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid {field} JSON for {key}: {exc}") from exc
    if parsed is None:
        return None
    if not isinstance(parsed, list):
        raise ValueError(f"{field} must be a JSON array of integers for {key}")
    raw_numbers = cast(list[object], parsed)
    if any(type(number) is not int for number in raw_numbers):
        raise ValueError(f"{field} must be a JSON array of integers for {key}")
    numbers = cast(list[int], raw_numbers)
    return tuple(sorted(numbers)) if field == "main_numbers_json" else tuple(numbers)


def _read_database(path: Path) -> tuple[dict[tuple[str, str], Draw], dict[str, int]]:
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        connection.execute("PRAGMA query_only = ON")
        rows = connection.execute(
            "SELECT lottery_type, draw_number, draw_date, main_numbers_json, "
            "special_numbers_json FROM draws"
        ).fetchall()

    draws: dict[tuple[str, str], Draw] = {}
    totals: dict[str, int] = {}
    for raw_game, raw_number, raw_date, raw_main, raw_special in rows:
        game = str(raw_game)
        number = str(raw_number)
        key = (game, number)
        draw = Draw(
            str(raw_date),
            _number_list(raw_main, field="main_numbers_json", key=key),
            _number_list(raw_special, field="special_numbers_json", key=key),
        )
        previous = draws.get(key)
        if previous is not None:
            detail = "conflicting" if previous != draw else "duplicate"
            raise ValueError(f"{detail} draw identity in {path}: {game} {number}")
        draws[key] = draw
        totals[game] = totals.get(game, 0) + 1
    return draws, totals


def _period_sort_key(period: str) -> tuple[int, int, str]:
    if period.isdigit():
        return (0, int(period), period)
    return (1, 0, period)


def _max_period(draws: dict[tuple[str, str], Draw], game: str) -> str | None:
    periods = [number for draw_game, number in draws if draw_game == game and number.isdigit()]
    return max(periods, key=_period_sort_key) if periods else None


def _max_draw_date(draws: dict[tuple[str, str], Draw], game: str) -> str | None:
    dates = [draw.draw_date for (draw_game, _), draw in draws.items() if draw_game == game]
    return max(dates) if dates else None


def _periods(draws: dict[tuple[str, str], Draw], game: str) -> set[str]:
    return {number for draw_game, number in draws if draw_game == game}


def compare_databases(
    project_database: Path,
    scheduler_database: Path,
) -> dict[str, object]:
    """Return a structured, three-lottery comparison of the two databases."""

    project_draws, project_totals = _read_database(project_database)
    scheduler_draws, scheduler_totals = _read_database(scheduler_database)
    games: list[dict[str, object]] = []
    total_differences = 0

    for game in GAMES:
        project_periods = _periods(project_draws, game)
        scheduler_periods = _periods(scheduler_draws, game)
        project_only = sorted(project_periods - scheduler_periods, key=_period_sort_key)
        scheduler_only = sorted(scheduler_periods - project_periods, key=_period_sort_key)
        common = project_periods & scheduler_periods
        mismatched = sorted(
            (
                number
                for number in common
                if project_draws[(game, number)] != scheduler_draws[(game, number)]
                or project_draws[(game, number)].main_numbers is None
                or project_draws[(game, number)].special_numbers is None
                or scheduler_draws[(game, number)].main_numbers is None
                or scheduler_draws[(game, number)].special_numbers is None
            ),
            key=_period_sort_key,
        )
        difference_count = len(project_only) + len(scheduler_only) + len(mismatched)
        total_differences += difference_count
        games.append(
            {
                "game": game,
                "project_periods": project_totals.get(game, 0),
                "project_max_draw_date": _max_draw_date(project_draws, game),
                "project_max_period": _max_period(project_draws, game),
                "scheduler_periods": scheduler_totals.get(game, 0),
                "scheduler_max_draw_date": _max_draw_date(scheduler_draws, game),
                "scheduler_max_period": _max_period(scheduler_draws, game),
                "project_only_periods": project_only,
                "scheduler_only_periods": scheduler_only,
                "mismatched_periods": mismatched,
                "difference_count": difference_count,
                "status": "MATCH" if difference_count == 0 else "DIFFERENCES_FOUND",
            }
        )

    return {
        "schema_version": 1,
        "status": "MATCH" if total_differences == 0 else "DIFFERENCES_FOUND",
        "project_database": str(project_database),
        "scheduler_database": str(scheduler_database),
        "difference_count": total_differences,
        "games": games,
    }


def _latest(draws: dict[tuple[str, str], Draw], game: str) -> tuple[str, Draw] | None:
    periods = [
        (number, draw)
        for (draw_game, number), draw in draws.items()
        if draw_game == game and number.isdigit()
    ]
    return max(periods, key=lambda item: _period_sort_key(item[0])) if periods else None


def _numbers(draw: Draw | None) -> str:
    if draw is None:
        return "MISSING"
    main = "null" if draw.main_numbers is None else json.dumps(draw.main_numbers)
    special = "null" if draw.special_numbers is None else json.dumps(draw.special_numbers)
    return f"date={draw.draw_date} main={main} special={special}"


def _print_totals(
    label: str,
    draws: dict[tuple[str, str], Draw],
    totals: dict[str, int],
) -> None:
    print(f"TOTALS database={label}")
    for game in GAMES:
        latest = _latest(draws, game)
        if latest is None:
            print(
                f"  game={game} count={totals.get(game, 0)} latest_period=none "
                f"latest_date=none max_draw_date={_max_draw_date(draws, game) or 'none'}"
            )
        else:
            number, draw = latest
            print(
                f"  game={game} count={totals.get(game, 0)} latest_period={number} "
                f"latest_date={draw.draw_date} max_draw_date={_max_draw_date(draws, game)}"
            )
    for game in sorted(set(totals) - set(GAMES)):
        latest = _latest(draws, game)
        if latest is None:
            print(f"  game={game} count={totals[game]} latest_period=none latest_date=none")
        else:
            number, draw = latest
            print(
                f"  game={game} count={totals[game]} "
                f"latest_period={number} latest_date={draw.draw_date}"
            )


def check_draws(
    project_database: Path,
    scheduler_database: Path,
    game: str,
    start: str,
    end: str,
) -> int:
    """Retain the legacy period-range report while failing on any mismatch."""

    if game not in GAMES:
        raise ValueError(f"unknown lottery type {game!r}; choose one of {', '.join(GAMES)}")
    if not start.isdigit() or not end.isdigit():
        raise ValueError("periods must contain only digits")
    first = int(start)
    last = int(end)
    if first > last:
        raise ValueError("start period must be less than or equal to end period")
    if last - first > 100_000:
        raise ValueError("period range may not exceed 100001 values")
    width = max(len(start), len(end))
    period_numbers = [str(value).zfill(width) for value in range(first, last + 1)]
    project_draws, project_totals = _read_database(project_database)
    scheduler_draws, scheduler_totals = _read_database(scheduler_database)

    print(f"PROJECT_DATABASE {project_database}")
    _print_totals("project", project_draws, project_totals)
    print(f"SCHEDULER_DATABASE {scheduler_database}")
    _print_totals("scheduler", scheduler_draws, scheduler_totals)

    project_range_count = sum(
        1
        for (draw_game, number) in project_draws
        if draw_game == game and number.isdigit() and first <= int(number) <= last
    )
    print(
        f"RANGE game={game} start={start} end={end} "
        f"project_draw_count={project_range_count} expected_periods={len(period_numbers)}"
    )
    has_differences = False
    for number in period_numbers:
        key = (game, number)
        project_draw = project_draws.get(key)
        scheduler_draw = scheduler_draws.get(key)
        if project_draw is None:
            status = "TARGET_MISSING"
        elif scheduler_draw is None:
            status = "SCHEDULER_MISSING"
        elif (
            project_draw.main_numbers is None
            or project_draw.special_numbers is None
            or scheduler_draw.main_numbers is None
            or scheduler_draw.special_numbers is None
        ):
            status = "NUMBERS_MISSING"
        else:
            status = "MATCH" if project_draw == scheduler_draw else "MISMATCH"
        if status != "MATCH":
            has_differences = True
        print(
            f"PERIOD {number} status={status} "
            f"project=[{_numbers(project_draw)}] scheduler=[{_numbers(scheduler_draw)}]"
        )
    return 1 if has_differences else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game", nargs="?", choices=GAMES)
    parser.add_argument("start_period", nargs="?")
    parser.add_argument("end_period", nargs="?")
    parser.add_argument(
        "--project-db",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "databases" / "lottolab.db",
        help="project lottolab.db (defaults to this checkout)",
    )
    parser.add_argument(
        "--scheduler-db",
        type=Path,
        default=None,
        help="read-only scheduled draw database",
    )
    args = parser.parse_args()
    if args.scheduler_db is None:
        args.scheduler_db = Path.home() / "Library/Application Support/LottoLab/lottolab.db"

    try:
        if args.game is None:
            if args.start_period is not None or args.end_period is not None:
                parser.error("provide a game before start_period and end_period")
            summary = compare_databases(args.project_db, args.scheduler_db)
            print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
            return 0 if summary["status"] == "MATCH" else 1
        if args.start_period is None or args.end_period is None:
            parser.error("the legacy range mode requires game, start_period, and end_period")
        return check_draws(
            args.project_db,
            args.scheduler_db,
            args.game,
            args.start_period,
            args.end_period,
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
