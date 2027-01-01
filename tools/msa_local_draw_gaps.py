#!/usr/bin/env python3
"""Preview possible internal gaps in a selection-bounded local Big Lotto source.

Use a scratch draw source produced by tools/msa_replay_source.py. Consecutive
period numbers are only local clues: this does not check official records,
year edges, the latest draw, or any period after the selection boundary.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.holdout.read_guard import guard_draw_read
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataError,
    LocalDataPaths,
    SchemaMigrationError,
    open_database,
    verify_schema_read_only,
)
from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root
from lottolab.infrastructure.persistence.repositories import SQLiteDrawRepository

_LOTTERY = "BIG_LOTTO"
_ENTRY_POINT = "tools/msa_local_draw_gaps.py"
_MAX_SEQUENCE = 1000


class GapPreviewError(ValueError):
    """The local source or requested preview cannot be verified safely."""


@dataclass(frozen=True, slots=True)
class Gap:
    first: str
    last: str
    count: int


@dataclass(frozen=True, slots=True)
class GapPreview:
    lottery_type: str
    year: int
    selection_end_draw_id: int
    source_count: int
    first_observed: str | None
    last_observed: str | None
    possible_missing_count: int
    total_gap_ranges: int
    displayed_gap_ranges: tuple[Gap, ...]
    truncated: bool
    searched_sequence_ceiling: int
    completeness: str = "NOT_VERIFIED"
    comparison_basis: str = "LOCAL_PERIOD_SEQUENCE_ONLY"
    source_provenance: str = "NOT_VERIFIED"


def _scratch_root() -> Path:
    return canonical_project_root() / ".task-data" / "_scratch"


def _source_path(source: Path) -> Path:
    if not source.is_absolute() or ".." in source.parts or source.name != "lottolab.db":
        raise GapPreviewError("source must be an absolute scratch path ending in lottolab.db")
    root = _scratch_root().resolve(strict=True)
    resolved = source.resolve(strict=True)
    if not resolved.is_relative_to(root) or resolved == root:
        raise GapPreviewError("source must be under the project scratch directory")
    if source.is_symlink() or not resolved.is_file():
        raise GapPreviewError("source must be a regular non-symlink database")
    return source


def preview_rows(
    rows: Sequence[tuple[str, str]], *, year: int, upper_bound: int, limit: int,
    searched_sequence_ceiling: int = _MAX_SEQUENCE,
) -> GapPreview:
    if not 2004 <= year <= 9998 or not 1 <= limit <= 200:
        raise GapPreviewError("year or range limit is invalid")
    previous_number: int | None = None
    previous_date: date | None = None
    previous_width: int | None = None
    first: str | None = None
    last: str | None = None
    missing = 0
    range_count = 0
    shown: list[Gap] = []
    for draw_id, draw_date in rows:
        if not draw_id.isascii() or not draw_id.isdigit() or len(draw_id) not in (8, 9):
            raise GapPreviewError("source contains an invalid period identity")
        number = int(draw_id)
        try:
            observed_date = date.fromisoformat(draw_date)
        except ValueError as exc:
            raise GapPreviewError("source contains an invalid draw date") from exc
        if (
            observed_date.isoformat() != draw_date
            or observed_date.year != year
            or number // 1_000_000 != year - 1911
            or number % 1_000_000 == 0
            or number > upper_bound
            or (previous_number is not None and number <= previous_number)
            or (previous_date is not None and observed_date < previous_date)
            or (previous_width is not None and len(draw_id) != previous_width)
        ):
            raise GapPreviewError("source period identities or dates are inconsistent")
        if previous_number is not None and number > previous_number + 1:
            start = previous_number + 1
            end = number - 1
            count = end - start + 1
            missing += count
            range_count += 1
            if len(shown) < limit:
                shown.append(
                    Gap(str(start).zfill(len(draw_id)), str(end).zfill(len(draw_id)), count)
                )
        if first is None:
            first = draw_id
        last = draw_id
        previous_number = number
        previous_date = observed_date
        previous_width = len(draw_id)
    return GapPreview(
        lottery_type=_LOTTERY,
        year=year,
        selection_end_draw_id=upper_bound,
        source_count=len(rows),
        first_observed=first,
        last_observed=last,
        possible_missing_count=missing,
        total_gap_ranges=range_count,
        displayed_gap_ranges=tuple(shown),
        truncated=range_count > len(shown),
        searched_sequence_ceiling=searched_sequence_ceiling,
    )


def preview(source: Path, *, year: int, limit: int = 20) -> GapPreview:
    if not 2004 <= year <= 9998 or not 1 <= limit <= 200:
        raise GapPreviewError("year or range limit is invalid")
    database = _source_path(source)
    upper = draw_upper_bound(_LOTTERY, DrawReadMode.EXPERIMENT)
    if upper is None:
        raise GapPreviewError("experiment selection boundary is unavailable")
    paths = LocalDataPaths(database.parent, database)
    if not verify_schema_read_only(paths):
        raise GapPreviewError("source database schema is unavailable")
    roc_year = year - 1911
    selection_year, selection_sequence = divmod(upper, 1_000_000)
    ceiling = (
        0
        if roc_year > selection_year
        else min(_MAX_SEQUENCE, selection_sequence) if roc_year == selection_year else _MAX_SEQUENCE
    )
    with open_database(paths, read_only=True) as connection:
        connection.execute("BEGIN")
        reader = SQLiteDrawRepository(connection, mode=DrawReadMode.EXPERIMENT)
        identities: list[tuple[str, str]] = []
        for sequence in range(1, ceiling + 1):
            number = str(roc_year * 1_000_000 + sequence)
            spellings = (number,) if len(number) == 9 else (number, number.zfill(9))
            for draw_id in spellings:
                try:
                    record = reader.find(LotteryType.BIG_LOTTO, draw_id)
                except RuntimeError as exc:
                    raise GapPreviewError("source draw record is invalid or unavailable") from exc
                if record is not None:
                    identities.append((record.draw_number, record.draw_date.isoformat()))
    if draw_upper_bound(_LOTTERY, DrawReadMode.EXPERIMENT) != upper:
        raise GapPreviewError("experiment selection boundary changed during the preview")
    guard_draw_read(_LOTTERY, [draw_id for draw_id, _ in identities], entry_point=_ENTRY_POINT)
    try:
        identities.sort(key=lambda item: int(item[0]))
    except ValueError as exc:
        raise GapPreviewError("source contains an invalid period identity") from exc
    return preview_rows(
        identities, year=year, upper_bound=upper, limit=limit,
        searched_sequence_ceiling=ceiling,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-database", required=True, type=Path)
    parser.add_argument("--year", required=True, type=int)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = preview(args.source_database, year=args.year, limit=args.limit)
    except (ValueError, LocalDataError, SchemaMigrationError, sqlite3.Error, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(asdict(result), ensure_ascii=False))
    else:
        print(
            f"大樂透 {result.year}: 可見來源 {result.source_count} 期; "
            f"挑選期終點 {result.selection_end_draw_id}"
        )
        print("以下僅為同年度已觀察期號之間的可能缺口, 尚未核對官方資料。")
        print("年度兩端、最新資料與挑選期以後均未知; 沒有列出缺口不代表資料完整。")
        print("來源由使用者指定, 工具未驗證其來源身分或時效。")
        print(f"本次最多檢查該年度第 {result.searched_sequence_ceiling} 期。")
        if not result.source_count:
            print("此年度沒有可見期號, 完整性未知。")
        else:
            print(
                f"觀察區間 {result.first_observed}-{result.last_observed}; "
                f"可能缺口 {result.possible_missing_count} 期 / {result.total_gap_ranges} 段。"
            )
        for gap in result.displayed_gap_ranges:
            print(f"{gap.first}-{gap.last}: {gap.count} 期")
        if result.truncated:
            print(f"僅顯示前 {len(result.displayed_gap_ranges)} / {result.total_gap_ranges} 段。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
