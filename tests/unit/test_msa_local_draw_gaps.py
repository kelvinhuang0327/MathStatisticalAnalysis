from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import NoReturn

import pytest
from tools import msa_local_draw_gaps as gaps

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.infrastructure.persistence import repositories
from lottolab.infrastructure.persistence.draw_schema import LocalDataPaths, initialize_schema


def _database(directory: Path, rows: tuple[tuple[str, str], ...]) -> Path:
    directory.mkdir(mode=0o700, parents=True)
    database = directory / "lottolab.db"
    initialize_schema(LocalDataPaths(directory, database))
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO ingestion_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("run", "TEST", "COMPLETED", "BIG_LOTTO", "synthetic.csv", "0" * 64,
             "test", len(rows), len(rows), 0, 0, 0, None, None, "2020-01-01", "2020-01-01", None),
        )
        for draw_id, draw_date in rows:
            connection.execute(
                "INSERT INTO draws (lottery_type,draw_number,draw_date,main_numbers_json,"
                "special_numbers_json,normalized_record_hash,source_name,source_reference,"
                "ingestion_run_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("BIG_LOTTO", draw_id, draw_date, "[1,2,3,4,5,6]", "[]", "0" * 64,
                 "synthetic.csv", "row", "run", "2020-01-01T00:00:00Z",
                 "2020-01-01T00:00:00Z"),
            )
    return database


def test_internal_ranges_are_limited_and_never_claim_complete() -> None:
    rows = (
        ("109000001", "2020-01-01"),
        ("109000004", "2020-01-04"),
        ("109000006", "2020-01-06"),
    )
    result = gaps.preview_rows(rows, year=2020, upper_bound=109000006, limit=1)
    assert result.possible_missing_count == 3
    assert result.total_gap_ranges == 2
    assert result.displayed_gap_ranges == (gaps.Gap("109000002", "109000003", 2),)
    assert result.truncated is True
    assert result.completeness == "NOT_VERIFIED"
    assert result.source_provenance == "NOT_VERIFIED"


def test_gap_preserves_source_period_width() -> None:
    result = gaps.preview_rows(
        (("096000001", "2007-01-01"), ("096000003", "2007-01-03")),
        year=2007,
        upper_bound=96000003,
        limit=20,
    )
    assert result.displayed_gap_ranges == (gaps.Gap("096000002", "096000002", 1),)


def test_mixed_period_widths_are_not_guessed() -> None:
    with pytest.raises(gaps.GapPreviewError):
        gaps.preview_rows(
            (("096000001", "2007-01-01"), ("96000003", "2007-01-03")),
            year=2007,
            upper_bound=96000003,
            limit=20,
        )


@pytest.mark.parametrize(
    "rows",
    [
        (("109000001", "2021-01-01"),),
        (("109000001", "2020-01-03"), ("109000002", "2020-01-02")),
        (("109000001", "2020-01-01"), ("109000001", "2020-01-02")),
        (("0109000001", "2020-01-01"), ("109000003", "2020-01-03")),
        (("109000004", "2020-01-01"),),
    ],
)
def test_inconsistent_rows_are_rejected(rows: tuple[tuple[str, str], ...]) -> None:
    with pytest.raises(gaps.GapPreviewError):
        gaps.preview_rows(rows, year=2020, upper_bound=109000003, limit=20)


def test_sql_excludes_later_periods_and_returns_only_local_clues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _database(
        tmp_path / "selection",
        (("109000001", "2020-01-01"), ("109000003", "2020-01-03"),
         ("109000004", "2020-01-04"), ("109000002junk", "2020-01-02")),
    )
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE draws SET main_numbers_json='invalid' WHERE draw_number=?",
            ("109000002junk",),
        )
    monkeypatch.setattr(gaps, "_scratch_root", lambda: tmp_path)

    def synthetic_bound(_lottery: str, _mode: DrawReadMode) -> int:
        return 109000003

    monkeypatch.setattr(gaps, "draw_upper_bound", synthetic_bound)
    monkeypatch.setattr(repositories, "draw_upper_bound", synthetic_bound)
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    result = gaps.preview(database, year=2020)
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert result.source_count == 2
    assert result.last_observed == "109000003"
    assert result.displayed_gap_ranges == (gaps.Gap("109000002", "109000002", 1),)
    assert result.completeness == "NOT_VERIFIED"


def test_gap_across_many_exact_period_lookups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = tuple(
        (str(109000000 + period), (date(2020, 1, 1) + timedelta(days=period - 1)).isoformat())
        for period in range(1, 107)
        if period != 100
    )
    database = _database(tmp_path / "selection", rows)
    monkeypatch.setattr(gaps, "_scratch_root", lambda: tmp_path)
    result = gaps.preview(database, year=2020)
    assert result.source_count == 105
    assert result.displayed_gap_ranges == (gaps.Gap("109000100", "109000100", 1),)


def test_empty_year_is_unknown_in_json_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _database(tmp_path / "selection", ())
    monkeypatch.setattr(gaps, "_scratch_root", lambda: tmp_path)
    assert gaps.main(["--source-database", str(database), "--year", "2020", "--json"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["source_count"] == 0
    assert body["first_observed"] is None
    assert body["completeness"] == "NOT_VERIFIED"


def test_cli_labels_a_gap_as_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _database(
        tmp_path / "selection", (("109000001", "2020-01-01"), ("109000003", "2020-01-03"))
    )
    monkeypatch.setattr(gaps, "_scratch_root", lambda: tmp_path)

    def synthetic_bound(_lottery: str, _mode: DrawReadMode) -> int:
        return 109000003

    monkeypatch.setattr(gaps, "draw_upper_bound", synthetic_bound)
    monkeypatch.setattr(repositories, "draw_upper_bound", synthetic_bound)
    assert gaps.main(["--source-database", str(database), "--year", "2020"]) == 0
    output = capsys.readouterr().out
    assert "109000002-109000002" in output
    assert "尚未核對官方資料" in output
    assert "不代表資料完整" in output


def test_year_after_selection_never_looks_up_a_period(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _database(tmp_path / "selection", ())
    monkeypatch.setattr(gaps, "_scratch_root", lambda: tmp_path)

    def synthetic_bound(_lottery: str, _mode: DrawReadMode) -> int:
        return 109000003

    def forbidden_find(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("year after the boundary must not query a period")

    monkeypatch.setattr(gaps, "draw_upper_bound", synthetic_bound)
    monkeypatch.setattr(repositories.SQLiteDrawRepository, "find", forbidden_find)
    result = gaps.preview(database, year=2021)
    assert result.source_count == 0
    assert result.searched_sequence_ceiling == 0
    assert result.completeness == "NOT_VERIFIED"


def test_boundary_change_during_preview_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _database(tmp_path / "selection", ())
    monkeypatch.setattr(gaps, "_scratch_root", lambda: tmp_path)
    bounds = iter((109000002, 109000003))

    def changing_bound(_lottery: str, _mode: DrawReadMode) -> int:
        return next(bounds)

    def fixed_bound(_lottery: str, _mode: DrawReadMode) -> int:
        return 109000002

    monkeypatch.setattr(gaps, "draw_upper_bound", changing_bound)
    monkeypatch.setattr(repositories, "draw_upper_bound", fixed_bound)
    with pytest.raises(gaps.GapPreviewError, match="boundary changed"):
        gaps.preview(database, year=2020)


def test_invalid_visible_source_fails_without_reporting_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _database(tmp_path / "selection", (("109000001", "2020-01-01"),))
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE draws SET main_numbers_json='invalid'")
    monkeypatch.setattr(gaps, "_scratch_root", lambda: tmp_path)
    assert gaps.main(["--source-database", str(database), "--year", "2020"]) == 2
    captured = capsys.readouterr()
    assert "source draw record is invalid or unavailable" in captured.err
    assert captured.out == ""


def test_rejects_outside_scratch_before_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _database(tmp_path / "outside", ())
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(gaps, "_scratch_root", lambda: scratch)

    def forbidden_open(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("outside sources must not be opened")

    monkeypatch.setattr(gaps, "open_database", forbidden_open)
    with pytest.raises(gaps.GapPreviewError, match="scratch"):
        gaps.preview(source, year=2020)


def test_rejects_symlink_to_database_outside_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _database(tmp_path / "outside", ())
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    alias = scratch / "lottolab.db"
    alias.symlink_to(source)
    monkeypatch.setattr(gaps, "_scratch_root", lambda: scratch)
    with pytest.raises(gaps.GapPreviewError):
        gaps.preview(alias, year=2020)
