#!/usr/bin/env python3
"""Report official draw gaps in the live replay input and sealed result sources.

The sealed result stores are run-bound historical evidence, not draw feeds.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

GAMES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")


@dataclass(frozen=True)
class Draw:
    date: str
    main: tuple[int, ...]
    special: tuple[int, ...]


def _decode(date: str, main: str, special: str) -> Draw | None:
    a: Any = json.loads(main)
    b: Any = json.loads(special)
    if a is None or b is None:
        return None
    if not isinstance(a, list) or not isinstance(b, list):
        raise ValueError("invalid draw numbers")
    first = cast(list[object], a)
    second = cast(list[object], b)
    if any(type(n) is not int for n in first + second):
        raise ValueError("invalid draw numbers")
    return Draw(date, tuple(sorted(cast(list[int], first))), tuple(cast(list[int], second)))


def _read(path: Path, query: str) -> tuple[dict[tuple[str, str], Draw], int]:
    records: dict[tuple[str, str], Draw] = {}
    unknown = 0
    with sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True) as conn:
        conn.execute("BEGIN")
        for game, number, date, main, special in conn.execute(query):
            key = (game, number)
            draw = _decode(date, main, special)
            if draw is None:
                unknown += 1
                continue
            if key in records and records[key] != draw:
                raise ValueError(f"conflicting records in {path}: {key}: {records[key]} != {draw}")
            records[key] = draw
    return records, unknown


def _project_root() -> Path:
    repo = Path(__file__).resolve().parents[1]
    common = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=repo, text=True,
    ).strip()
    return Path(common).resolve().parent


def compare(source: dict[tuple[str, str], Draw], target: dict[tuple[str, str], Draw],
            games: tuple[str, ...]) -> tuple[list[tuple[tuple[str, str], Draw]], list[str]]:
    missing: list[tuple[tuple[str, str], Draw]] = []
    conflicts: list[str] = []
    for key, draw in sorted(source.items()):
        if key[0] not in games:
            continue
        old = target.get(key)
        if old is None:
            missing.append((key, draw))
        elif old != draw:
            conflicts.append(f"{key[0]} {key[1]} official={draw} target={old}")
    return missing, conflicts


def report(source_path: Path, directory: Path) -> bool:
    source, _ = _read(source_path, "SELECT lottery_type,draw_number,draw_date,"
                     "main_numbers_json,special_numbers_json FROM draws")
    config = json.loads((directory / "database-locations.json").read_text())
    bindings = config["read_databases"]
    sources = [
        ("draw input (new backfills)", directory / "lottolab.db", GAMES,
         "SELECT lottery_type,draw_number,draw_date,main_numbers_json,"
         "special_numbers_json FROM draws"),
        ("backfill results (sealed)", directory / bindings["LOTTOLAB_REPLAY_BACKFILL_DB"], GAMES,
         "SELECT lottery_type,target_draw_id,target_draw_date,actual_main_numbers_json,"
         "actual_special_numbers_json FROM replay_backfill_targets"),
        ("T539 historical results (sealed)", directory / bindings["LOTTOLAB_T539_HISTORICAL_DB"],
         ("DAILY_539",),
         "SELECT lottery_type,draw_id,draw_date,main_numbers_json,'[]' FROM source_draws"),
        ("P638 replay results (sealed)", directory / bindings["LOTTOLAB_P638_CURRENT_REPLAY_DB"],
         ("POWER_LOTTO",),
         "SELECT 'POWER_LOTTO',draw_number,draw_date,main_numbers_json,json_array(second_number) "
         "FROM draws"),
    ]
    all_conflicts: list[str] = []
    for label, path, games, query in sources:
        target, unknown = _read(path, query)
        missing, conflicts = compare(source, target, games)
        print(f"SOURCE {label}: {path}")
        if unknown:
            print(f"  records without draw numbers: {unknown}")
        for game in games:
            rows = [(key, draw) for key, draw in missing if key[0] == game]
            print(f"  {game}: {len(rows)} missing")
            for (_, number), draw in rows:
                print(f"    {number} {draw.date} main={list(draw.main)} "
                      f"special={list(draw.special)}")
        all_conflicts.extend(f"{path}: {item}" for item in conflicts)
    for conflict in all_conflicts:
        print(f"CONFLICT {conflict}", file=sys.stderr)
    return not all_conflicts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="append after terminal confirmation")
    args = parser.parse_args()
    if args.execute and (not sys.stdin.isatty() or not sys.stdout.isatty()):
        print("ERROR: --execute requires an interactive terminal", file=sys.stderr)
        return 1
    try:
        root = _project_root()
        ok = report(Path.home() / "Library/Application Support/LottoLab/lottolab.db",
                    root / "data/databases")
        if not ok:
            return 1
        if args.execute:
            print("ERROR: live draw input is a preserved read-only snapshot; "
                  "write support is not enabled", file=sys.stderr)
            return 1
        return 0
    except (OSError, ValueError, sqlite3.Error, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
