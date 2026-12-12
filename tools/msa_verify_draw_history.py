#!/usr/bin/env python3
"""Check a draw database's full history against the official Taiwan Lottery API (N4).

Fetches every official draw month by month (one request per second), compares
it with the draws in a read-only copy of the project database and writes a
report: official count, database count, draws only the official API has (the
gaps to fill), draws only the database has, draws whose date or numbers differ,
a per-year table, and one SHA-256 over each side's canonical rows. The two
hashes are equal exactly when the histories agree. The official rows are saved
as JSON so a rerun can pass ``--official-cache`` instead of fetching again.

Nothing is written to any database. To fill gaps, stage the missing draws and
append them with ``tools/msa_sync_draws.py`` (its ``--execute`` asks the Owner).

Usage:
    msa_verify_draw_history.py --db COPY.db --out-dir DIR
        [--lottery DAILY_539] [--start-month 2007-01] [--end-month YYYY-MM]
        [--official-cache DIR/official.json]
Exit code: 0 histories agree, 1 they differ, 2 error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import cast

if not __package__:
    _ROOT = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(_ROOT), str(_ROOT / "src")]

from lottolab.domain.draws import LotteryType

DEFAULT_START = {
    LotteryType.DAILY_539: "2007-01",
    LotteryType.BIG_LOTTO: "2004-01",
    LotteryType.POWER_LOTTO: "2008-01",
}
REQUEST_INTERVAL_SECONDS = 1.0


class InputError(ValueError):
    pass


@dataclass(frozen=True, slots=True, order=True)
class Row:
    draw_number: str
    draw_date: str
    main_numbers: tuple[int, ...]
    special_numbers: tuple[int, ...]

    def canonical(self) -> str:
        main = ",".join(map(str, self.main_numbers))
        special = ",".join(map(str, self.special_numbers))
        return f"{self.draw_number}|{self.draw_date}|{main}|{special}\n"


MonthFetcher = Callable[[LotteryType, date, date], list[Row]]


def months(start: str, end: str) -> Iterator[tuple[date, date]]:
    year, month = map(int, start.split("-"))
    last_year, last_month = map(int, end.split("-"))
    if (year, month) > (last_year, last_month):
        raise InputError("start month is after end month")
    while (year, month) <= (last_year, last_month):
        first = date(year, month, 1)
        next_first = date(year + month // 12, month % 12 + 1, 1)
        yield first, date.fromordinal(next_first.toordinal() - 1)
        year, month = next_first.year, next_first.month


def official_month(lottery: LotteryType, first: date, last: date) -> list[Row]:
    from lottolab.infrastructure.taiwan_lottery_draw_provider import TaiwanLotteryDrawProvider

    result = TaiwanLotteryDrawProvider().fetch_draws(
        lottery_type=lottery, date_from=first, date_to=last
    )
    return [
        Row(
            record.draw_number,
            record.draw_date.isoformat(),
            tuple(sorted(record.main_numbers)),
            tuple(record.special_numbers),
        )
        for record in result.records
    ]


def fetch_official(
    lottery: LotteryType,
    start: str,
    end: str,
    fetch: MonthFetcher,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Row]:
    rows: list[Row] = []
    for index, (first, last) in enumerate(months(start, end)):
        if index:
            sleep(REQUEST_INTERVAL_SECONDS)
        rows.extend(fetch(lottery, first, last))
    return rows


def _numbers(raw: object, label: str) -> tuple[int, ...]:
    parsed: object = json.loads(str(raw)) if raw is not None else []
    if parsed is None:
        parsed = []
    if not isinstance(parsed, list) or any(type(n) is not int for n in cast(list[object], parsed)):
        raise InputError(f"{label} must be a JSON array of integers")
    return tuple(cast(list[int], parsed))


def database_rows(database: Path, lottery: LotteryType) -> list[Row]:
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        connection.execute("PRAGMA query_only = ON")
        cursor = connection.execute(
            "SELECT draw_number, draw_date, main_numbers_json, special_numbers_json "
            "FROM draws WHERE lottery_type = ?",
            (lottery.value,),
        )
        return [
            Row(
                str(number),
                str(when),
                tuple(sorted(_numbers(main, "main_numbers_json"))),
                _numbers(special, "special_numbers_json"),
            )
            for number, when, main, special in cursor
        ]
    finally:
        connection.close()


def history_hash(rows: Iterable[Row]) -> str:
    digest = hashlib.sha256()
    for row in sorted(rows, key=lambda r: int(r.draw_number)):
        digest.update(row.canonical().encode())
    return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class Comparison:
    official_count: int
    database_count: int
    missing: tuple[Row, ...]
    extra: tuple[Row, ...]
    different: tuple[tuple[Row, Row], ...]
    duplicates: tuple[str, ...]
    official_hash: str
    database_hash: str

    @property
    def consistent(self) -> bool:
        return (
            not self.missing
            and not self.extra
            and not self.different
            and not self.duplicates
            and self.official_hash == self.database_hash
        )


def compare(official: Sequence[Row], database: Sequence[Row]) -> Comparison:
    official_by = {r.draw_number: r for r in official}
    database_by = {r.draw_number: r for r in database}
    if len(official_by) != len(official):
        raise InputError("the official API returned the same draw twice")
    duplicates = tuple(
        sorted(n for n, c in Counter(r.draw_number for r in database).items() if c > 1)
    )
    missing = tuple(sorted(r for n, r in official_by.items() if n not in database_by))
    extra = tuple(sorted(r for n, r in database_by.items() if n not in official_by))
    different = tuple(
        (official_by[n], database_by[n])
        for n in sorted(official_by.keys() & database_by.keys(), key=int)
        if official_by[n] != database_by[n]
    )
    return Comparison(
        official_count=len(official_by),
        database_count=len(database),
        missing=missing,
        extra=extra,
        different=different,
        duplicates=duplicates,
        official_hash=history_hash(official_by.values()),
        database_hash=history_hash(database_by.values()),
    )


def per_year(official: Sequence[Row], database: Sequence[Row]) -> list[tuple[str, int, int, int]]:
    official_years = Counter(r.draw_date[:4] for r in official)
    database_years = Counter(r.draw_date[:4] for r in database)
    database_numbers = {r.draw_number for r in database}
    missing_years = Counter(
        r.draw_date[:4] for r in official if r.draw_number not in database_numbers
    )
    return [
        (year, official_years[year], database_years[year], missing_years[year])
        for year in sorted(official_years.keys() | database_years.keys())
    ]


def _row_text(row: Row) -> str:
    special = f" 特別號 {','.join(map(str, row.special_numbers))}" if row.special_numbers else ""
    main = " ".join(f"{n:02d}" for n in row.main_numbers)
    return f"{row.draw_number}({row.draw_date}) {main}{special}"


def format_report(
    lottery: LotteryType,
    start: str,
    end: str,
    comparison: Comparison,
    years: Sequence[tuple[str, int, int, int]],
) -> str:
    verdict = "一致" if comparison.consistent else "不一致"
    lines = [
        f"# {lottery.value} 開獎歷史核對({start} 到 {end})",
        "",
        f"結果: {verdict}",
        "",
        "| 項目 | 數量 |",
        "|---|---|",
        f"| 官方期數 | {comparison.official_count} |",
        f"| 資料庫期數 | {comparison.database_count} |",
        f"| 缺漏(只有官方有) | {len(comparison.missing)} |",
        f"| 只有資料庫有 | {len(comparison.extra)} |",
        f"| 日期或號碼不符 | {len(comparison.different)} |",
        f"| 資料庫重複期號 | {len(comparison.duplicates)} |",
        "",
        f"官方雜湊: `{comparison.official_hash}`",
        f"資料庫雜湊: `{comparison.database_hash}`",
        "",
        "## 每年",
        "",
        "| 年 | 官方期數 | 資料庫期數 | 缺漏 |",
        "|---|---|---|---|",
        *(f"| {y} | {o} | {d} | {m} |" for y, o, d, m in years),
    ]
    sections: list[tuple[str, list[str]]] = [
        ("缺漏", [_row_text(r) for r in comparison.missing]),
        ("只有資料庫有", [_row_text(r) for r in comparison.extra]),
        (
            "日期或號碼不符",
            [f"官方 {_row_text(o)};資料庫 {_row_text(d)}" for o, d in comparison.different],
        ),
        ("資料庫重複期號", list(comparison.duplicates)),
    ]
    for title, items in sections:
        if items:
            lines += ["", f"## {title}", "", *(f"- {item}" for item in items)]
    return "\n".join(lines) + "\n"


def rows_json(rows: Iterable[Row]) -> list[dict[str, object]]:
    return [
        {
            "draw_number": r.draw_number,
            "draw_date": r.draw_date,
            "main_numbers": list(r.main_numbers),
            "special_numbers": list(r.special_numbers),
        }
        for r in sorted(rows, key=lambda r: int(r.draw_number))
    ]


def rows_from_json(raw: object) -> list[Row]:
    if not isinstance(raw, list):
        raise InputError("official cache must be a JSON list")
    rows: list[Row] = []
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            raise InputError("official cache rows must be objects")
        data = cast(dict[str, object], item)
        rows.append(
            Row(
                str(data["draw_number"]),
                str(data["draw_date"]),
                _numbers(json.dumps(data["main_numbers"]), "main_numbers"),
                _numbers(json.dumps(data["special_numbers"]), "special_numbers"),
            )
        )
    return rows


def run(
    *,
    database: Path,
    out_dir: Path,
    lottery: LotteryType,
    start: str,
    end: str,
    official_cache: Path | None,
    fetch: MonthFetcher,
) -> int:
    if "data" in out_dir.resolve().parts:
        raise InputError("the output directory must not be under data/")
    if official_cache is not None:
        cached = rows_from_json(json.loads(official_cache.read_text(encoding="utf-8")))
        official = [r for r in cached if start <= r.draw_date[:7] <= end]
    else:
        official = fetch_official(lottery, start, end, fetch)
    database_side = [r for r in database_rows(database, lottery) if start <= r.draw_date[:7] <= end]
    comparison = compare(official, database_side)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "official.json").write_text(
        json.dumps(rows_json(official), ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    (out_dir / "missing.json").write_text(
        json.dumps(rows_json(comparison.missing), ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    report = format_report(lottery, start, end, comparison, per_year(official, database_side))
    (out_dir / "report.md").write_text(report, encoding="utf-8")
    print(report.split("\n## 每年")[0].rstrip())
    print(f"\n報告: {out_dir / 'report.md'}")
    return 0 if comparison.consistent else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--lottery", choices=[t.value for t in DEFAULT_START], default="DAILY_539")
    parser.add_argument("--start-month")
    parser.add_argument("--end-month", default=date.today().strftime("%Y-%m"))
    parser.add_argument("--official-cache", type=Path)
    args = parser.parse_args(argv)
    lottery = LotteryType(args.lottery)
    try:
        return run(
            database=args.db,
            out_dir=args.out_dir,
            lottery=lottery,
            start=args.start_month or DEFAULT_START[lottery],
            end=args.end_month,
            official_cache=args.official_cache,
            fetch=official_month,
        )
    except (InputError, ValueError, OSError, sqlite3.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # provider errors carry their own type
        print(f"error: {type(error).__name__}: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
