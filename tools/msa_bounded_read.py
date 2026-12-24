#!/usr/bin/env python3
"""Fail-closed, read-only inspection for historical research output files."""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO, cast

from lottolab.application.holdout.promotion import selection_upper_bound

DRAW_NAMES = frozenset(
    {"draw", "draw_id", "draw_number", "target", "target_draw_id", "period", "period_id"}
)
LOTTERY_NAMES = frozenset({"lottery", "lottery_type", "game", "game_type"})


@dataclass(frozen=True)
class Summary:
    visible: int = 0
    hidden: int = 0
    unknown: int = 0


def _walk(value: object) -> Iterator[Mapping[str, object]]:
    if isinstance(value, Mapping):
        mapping = cast(Mapping[str, object], value)
        yield mapping
        for child in mapping.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in cast(list[object], value):
            yield from _walk(child)


def _classify(row: object, lottery: str, end: int, draw_field: str | None) -> tuple[str, str]:
    if not isinstance(row, Mapping):
        return "unknown", "資料列不是物件"
    objects = list(_walk(cast(Mapping[str, object], row)))
    lottery_values: list[object] = [
        value
        for obj in objects
        for key, value in obj.items()
        if str(key).lower() in LOTTERY_NAMES
    ]
    aliases = {lottery.upper()}
    if lottery_values and any(str(value).upper() not in aliases for value in lottery_values):
        return "unknown", "彩種欄位與 --lottery 不符"

    fields = {draw_field.lower()} if draw_field else DRAW_NAMES
    draw_values: list[object] = [
        value
        for obj in objects
        for key, value in obj.items()
        if str(key).lower() in fields
    ]
    if not draw_values:
        return "unknown", "期號欄位不存在"
    parsed: list[int] = []
    for value in draw_values:
        if isinstance(value, bool) or not re.fullmatch(r"\d+", str(value).strip()):
            return "unknown", "期號無法轉為整數"
        parsed.append(int(str(value).strip()))
    return ("hidden", "") if any(value > end for value in parsed) else ("visible", "")


def _json_rows(path: Path) -> tuple[list[object], int]:
    if path.suffix.lower() == ".json":
        try:
            parsed: object = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return [], 1
        return (cast(list[object], parsed), 0) if isinstance(parsed, list) else ([parsed], 0)
    rows: list[object] = []
    malformed = 0
    with path.open("r", encoding="utf-8") as stream:
        for line in stream:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                malformed += 1
    return rows, malformed


def _csv_rows(path: Path, delimiter: str) -> list[object]:
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        return [dict(row) for row in csv.DictReader(stream, delimiter=delimiter)]


def _sqlite_rows(path: Path, table: str | None) -> list[object]:
    uri = path.resolve(strict=True).as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        connection.execute("PRAGMA query_only = ON")
        names = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        if table is None:
            if len(names) != 1:
                raise ValueError("SQLite file must contain exactly one user table")
            table = names[0]
        if table not in names:
            raise ValueError("requested SQLite table is unavailable")
        quoted = '"' + table.replace('"', '""') + '"'
        cursor = connection.execute(f"SELECT * FROM {quoted}")
        columns = [str(item[0]) for item in cursor.description or ()]
        rows: list[object] = []
        for row in cursor:
            rows.append(dict(zip(columns, row, strict=True)))
        return rows


def _iter_paths(source: Path) -> Iterable[Path]:
    if source.is_file():
        yield source
        return
    for path in sorted(source.rglob("*")):
        if path.is_file() and path.suffix.lower() in {
            ".jsonl", ".json", ".csv", ".tsv", ".sqlite", ".sqlite3", ".db"
        }:
            yield path


def _read(path: Path, table: str | None) -> tuple[list[object], int]:
    suffix = path.suffix.lower()
    if suffix in {".jsonl", ".json"}:
        return _json_rows(path)
    if suffix == ".csv":
        return _csv_rows(path, ","), 0
    if suffix == ".tsv":
        return _csv_rows(path, "\t"), 0
    if suffix in {".sqlite", ".sqlite3", ".db"}:
        return _sqlite_rows(path, table), 0
    raise ValueError("unsupported file format")


def _render(row: object, columns: list[str] | None) -> str:
    if columns and isinstance(row, Mapping):
        mapping = cast(Mapping[str, object], row)
        row = {key: mapping.get(key) for key in columns}
    if isinstance(row, str):
        return row
    return json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)


def _safe_path(path: Path, end: int) -> str:
    def redact(match: re.Match[str]) -> str:
        return "[future-draw-hidden]" if int(match.group()) > end else match.group()

    return re.sub(r"(?<!\d)\d{9}(?!\d)", redact, str(path))


def _column_names(row: object) -> set[str]:
    return {str(key) for obj in _walk(row) for key in obj}


def inspect_file(
    path: Path, *, lottery: str, end: int, draw_field: str | None, grep: str | None,
    limit: int, columns: list[str] | None, table: str | None, output: TextIO,
) -> Summary:
    rows, malformed = _read(path, table)
    visible = hidden = 0
    unknown = malformed
    printed = 0
    unknown_reasons: dict[str, int] = {"JSON 格式錯誤": malformed} if malformed else {}
    unknown_columns: set[str] = set()
    for row in rows:
        state, reason = _classify(row, lottery, end, draw_field)
        if state == "hidden":
            hidden += 1
            continue
        if state == "unknown":
            unknown += 1
            unknown_reasons[reason] = unknown_reasons.get(reason, 0) + 1
            unknown_columns.update(_column_names(row))
            continue
        visible += 1
        if printed >= limit:
            continue
        rendered = _render(row, columns)
        if grep is None or grep in rendered:
            print(rendered, file=output)
            printed += 1
    print(
        f"{_safe_path(path, end)}: 可見 {visible} 列 | 隱藏 {hidden} 列 | 判斷不出 {unknown} 列",
        file=output,
    )
    if unknown:
        columns_text = ",".join(sorted(unknown_columns)) or "無法解析"
        reasons_text = ", ".join(
            f"{reason}={count}" for reason, count in sorted(unknown_reasons.items())
        )
        print(f"欄位名稱: {columns_text} | 原因: {reasons_text}", file=output)
    return Summary(visible, hidden, unknown)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument(
        "--lottery", required=True, choices=("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
    )
    parser.add_argument("--draw-field")
    parser.add_argument("--columns", help="comma-separated output columns")
    parser.add_argument("--grep")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--table", help="SQLite table name; otherwise auto-detect one table")
    args = parser.parse_args(argv)
    if args.limit < 0:
        parser.error("--limit must be non-negative")
    try:
        end = selection_upper_bound(args.lottery)
        paths = list(_iter_paths(args.source))
        if not paths:
            print("no supported files found", file=sys.stderr)
            return 2
        columns = args.columns.split(",") if args.columns else None
        for path in paths:
            try:
                inspect_file(path, lottery=args.lottery, end=end, draw_field=args.draw_field,
                             grep=args.grep, limit=args.limit, columns=columns, table=args.table,
                             output=sys.stdout)
            except (OSError, ValueError, sqlite3.Error, UnicodeError):
                print(
                    f"{_safe_path(path, end)}: 可見 0 列 | 隱藏 0 列 "
                    "| 判斷不出 1 列 | 無法安全讀取",
                    file=sys.stdout,
                )
        return 0
    except (OSError, ValueError) as exc:
        print(f"安全讀取失敗: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
