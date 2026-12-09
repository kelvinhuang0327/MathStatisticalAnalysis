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
SCHEDULER_DATABASE = Path.home() / "Library/Application Support/LottoLab/lottolab.db"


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


def _periods(start: str, end: str) -> list[str]:
    if not start.isdigit() or not end.isdigit():
        raise ValueError("periods must contain only digits")
    first = int(start)
    last = int(end)
    if first > last:
        raise ValueError("start period must be less than or equal to end period")
    if last - first > 100_000:
        raise ValueError("period range may not exceed 100001 values")
    width = max(len(start), len(end))
    return [str(value).zfill(width) for value in range(first, last + 1)]


def _numbers(draw: Draw | None) -> str:
    if draw is None:
        return "MISSING"
    main = "null" if draw.main_numbers is None else json.dumps(draw.main_numbers)
    special = "null" if draw.special_numbers is None else json.dumps(draw.special_numbers)
    return f"date={draw.draw_date} main={main} special={special}"


def _latest(draws: dict[tuple[str, str], Draw], game: str) -> tuple[str, Draw] | None:
    candidates = [
        (number, draw)
        for (draw_game, number), draw in draws.items()
        if draw_game == game and number.isdigit()
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda item: int(item[0]))


def _print_totals(
    label: str,
    draws: dict[tuple[str, str], Draw],
    totals: dict[str, int],
) -> None:
    print(f"TOTALS database={label}")
    for game in GAMES:
        latest = _latest(draws, game)
        if latest is None:
            print(f"  game={game} count={totals.get(game, 0)} latest_period=none latest_date=none")
        else:
            number, draw = latest
            print(
                f"  game={game} count={totals.get(game, 0)} "
                f"latest_period={number} latest_date={draw.draw_date}"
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
) -> None:
    if game not in GAMES:
        raise ValueError(f"unknown lottery type {game!r}; choose one of {', '.join(GAMES)}")
    periods = _periods(start, end)
    project_draws, project_totals = _read_database(project_database)
    scheduler_draws, scheduler_totals = _read_database(scheduler_database)

    print(f"PROJECT_DATABASE {project_database}")
    _print_totals("project", project_draws, project_totals)
    print(f"SCHEDULER_DATABASE {scheduler_database}")
    _print_totals("scheduler", scheduler_draws, scheduler_totals)

    first = int(start)
    last = int(end)
    project_range_count = sum(
        1
        for (draw_game, number) in project_draws
        if draw_game == game and number.isdigit() and first <= int(number) <= last
    )
    print(
        f"RANGE game={game} start={start} end={end} "
        f"project_draw_count={project_range_count} expected_periods={len(periods)}"
    )
    for number in periods:
        key = (game, number)
        project_draw = project_draws.get(key)
        scheduler_draw = scheduler_draws.get(key)
        if project_draw is None:
            status = "TARGET_MISSING"
        elif scheduler_draw is None:
            status = "SCHEDULER_MISSING"
        elif project_draw.main_numbers is None or project_draw.special_numbers is None:
            status = "TARGET_NUMBERS_MISSING"
        elif scheduler_draw.main_numbers is None or scheduler_draw.special_numbers is None:
            status = "SCHEDULER_NUMBERS_MISSING"
        else:
            status = "MATCH" if project_draw == scheduler_draw else "MISMATCH"
        print(
            f"PERIOD {number} status={status} "
            f"project=[{_numbers(project_draw)}] scheduler=[{_numbers(scheduler_draw)}]"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("game", choices=GAMES)
    parser.add_argument("start_period")
    parser.add_argument("end_period")
    parser.add_argument(
        "--project-db",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "databases" / "lottolab.db",
        help="project lottolab.db (defaults to this checkout)",
    )
    parser.add_argument(
        "--scheduler-db",
        type=Path,
        default=SCHEDULER_DATABASE,
        help="read-only scheduled draw database",
    )
    args = parser.parse_args()
    try:
        check_draws(
            args.project_db,
            args.scheduler_db,
            args.game,
            args.start_period,
            args.end_period,
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
