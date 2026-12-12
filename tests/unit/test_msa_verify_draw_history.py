from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest
from tools import msa_verify_draw_history as verify

from lottolab.domain.draws import LotteryType

D539 = LotteryType.DAILY_539


def _official(_lottery: LotteryType, first: date, _last: date) -> list[verify.Row]:
    day = first.day + 1
    stamp = f"{first.year:04d}-{first.month:02d}-{day:02d}"
    number = f"{first.year - 1911:03d}{first.month:06d}"
    return [verify.Row(number, stamp, (1, 2, 3, 4, first.month + 4), ())]


def _database(path: Path, rows: list[tuple[str, str, list[int]]]) -> Path:
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
        "main_numbers_json TEXT, special_numbers_json TEXT)"
    )
    connection.executemany(
        "INSERT INTO draws VALUES ('DAILY_539', ?, ?, ?, '[]')",
        [(n, d, json.dumps(m)) for n, d, m in rows],
    )
    connection.execute(
        "INSERT INTO draws VALUES ('BIG_LOTTO', '1', '2007-01-02', '[1,2,3,4,5,6]', '[7]')"
    )
    connection.commit()
    connection.close()
    return path


def test_months_cover_year_boundaries() -> None:
    spans = list(verify.months("2006-11", "2007-02"))
    assert spans[0] == (date(2006, 11, 1), date(2006, 11, 30))
    assert spans[1][1] == date(2006, 12, 31)
    assert spans[-1] == (date(2007, 2, 1), date(2007, 2, 28))
    with pytest.raises(verify.InputError):
        list(verify.months("2007-02", "2007-01"))


def test_fetch_waits_between_requests() -> None:
    waits: list[float] = []
    rows = verify.fetch_official(D539, "2007-01", "2007-03", _official, waits.append)
    assert len(rows) == 3 and waits == [1.0, 1.0]


def test_consistent_history_has_equal_hashes(tmp_path: Path) -> None:
    db = _database(
        tmp_path / "copy.db",
        [
            ("096000001", "2007-01-02", [5, 4, 3, 2, 1]),
            ("096000002", "2007-02-02", [1, 2, 3, 4, 6]),
        ],
    )
    code = verify.run(
        database=db,
        out_dir=tmp_path / "out",
        lottery=D539,
        start="2007-01",
        end="2007-02",
        official_cache=None,
        fetch=_official,
    )
    assert code == 0
    report = (tmp_path / "out" / "report.md").read_text()
    assert "結果: 一致" in report and "| 2007 | 2 | 2 | 0 |" in report


def test_gaps_extras_and_differences_are_reported(tmp_path: Path) -> None:
    db = _database(
        tmp_path / "copy.db",
        [
            ("096000001", "2007-01-02", [1, 2, 3, 4, 9]),
            ("096000099", "2007-02-09", [1, 2, 3, 4, 5]),
            ("096000099", "2007-02-09", [1, 2, 3, 4, 5]),
        ],
    )
    out = tmp_path / "out"
    code = verify.run(
        database=db,
        out_dir=out,
        lottery=D539,
        start="2007-01",
        end="2007-03",
        official_cache=None,
        fetch=_official,
    )
    assert code == 1
    report = (out / "report.md").read_text()
    assert "| 缺漏(只有官方有) | 2 |" in report
    assert "| 只有資料庫有 | 1 |" in report
    assert "| 日期或號碼不符 | 1 |" in report
    assert "| 資料庫重複期號 | 1 |" in report
    missing = json.loads((out / "missing.json").read_text())
    assert [m["draw_number"] for m in missing] == ["096000002", "096000003"]

    # A rerun from the saved official rows gives the same verdict without fetching.
    def no_fetch(*_: object) -> list[verify.Row]:
        raise AssertionError("must not fetch")

    again = verify.run(
        database=db,
        out_dir=tmp_path / "again",
        lottery=D539,
        start="2007-01",
        end="2007-03",
        official_cache=out / "official.json",
        fetch=no_fetch,
    )
    assert again == 1
    assert (tmp_path / "again" / "report.md").read_text() == report


def test_output_under_data_is_refused(tmp_path: Path) -> None:
    db = _database(tmp_path / "copy.db", [])
    with pytest.raises(verify.InputError):
        verify.run(
            database=db,
            out_dir=tmp_path / "data" / "out",
            lottery=D539,
            start="2007-01",
            end="2007-01",
            official_cache=None,
            fetch=_official,
        )


def test_main_reports_errors_with_exit_code_two(tmp_path: Path) -> None:
    assert verify.main(["--db", str(tmp_path / "absent.db"), "--out-dir", str(tmp_path)]) == 2
