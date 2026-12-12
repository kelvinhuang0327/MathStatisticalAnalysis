from __future__ import annotations

import sqlite3
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from typing import cast

import pytest

from lottolab.application.holdout import promotion
from lottolab.application.other_lottery_searched_layouts_r1 import (
    SEARCHED_POWER_LAYOUTS,
    SEARCHED_T539_LAYOUTS,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.domain.draws import LotteryType
from lottolab.research import other_lottery_layout_historical_backtest_r1 as layout
from lottolab.research.other_lottery_layout_historical_backtest_r1 import (
    DrawRecord,
    backtest_daily_layout,
    backtest_power_layout,
    build_report,
    exact_binomial_p_values,
    load_draws,
    open_readonly_database,
    power_match_signatures,
    summarize_dataset,
    verify_layout_catalog,
)


def _database(path: Path, rows: tuple[tuple[object, ...], ...]) -> None:
    connection = sqlite3.connect(path)
    connection.execute(
        """
        CREATE TABLE draws (
            lottery_type TEXT NOT NULL,
            draw_number TEXT,
            draw_date TEXT NOT NULL,
            main_numbers_json TEXT NOT NULL,
            special_numbers_json TEXT NOT NULL
        )
        """
    )
    connection.executemany(
        "INSERT INTO draws VALUES (?, ?, ?, ?, ?)",
        rows,
    )
    connection.commit()
    connection.close()


def _mapping(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return cast(dict[str, object], value)


def _fraction_field(value: object) -> dict[str, str | float]:
    return cast(dict[str, str | float], _mapping(value))


def _decimal(value: object) -> float:
    decimal = _fraction_field(value)["decimal"]
    assert isinstance(decimal, float)
    return decimal


def _exact_fraction(value: object) -> Fraction:
    metric = _fraction_field(value)
    numerator = metric["numerator"]
    denominator = metric["denominator"]
    assert isinstance(numerator, str)
    assert isinstance(denominator, str)
    return Fraction(int(numerator), int(denominator))


def test_pr588_expectations_and_relabeling_invariance() -> None:
    assert len(SEARCHED_T539_LAYOUTS) == 10
    assert len(SEARCHED_POWER_LAYOUTS) == 2
    assert verify_layout_catalog() == (True, True)
    assert power_match_signatures() == ((3, 4, 5, 6), (1, 2, 3, 4, 5, 6))
    assert all(
        exact_power_success(tickets) == stored
        for tickets, stored in SEARCHED_POWER_LAYOUTS.values()
    )


def test_binomial_exact_tail_and_probability_ordering_values() -> None:
    result = exact_binomial_p_values(0, 4, Fraction(1, 2))
    two_sided = _fraction_field(result["two_sided_probability_ordering"])
    upper = _fraction_field(result["one_sided_greater_or_equal"])
    lower = _fraction_field(result["one_sided_less_or_equal"])
    assert two_sided["decimal"] == 0.125
    assert upper["decimal"] == 1.0
    assert lower["decimal"] == 0.0625
    fraction_hash = two_sided["exact_fraction_sha256"]
    assert isinstance(fraction_hash, str) and len(fraction_hash) == 64


def test_daily_layout_backtest_uses_official_any_prize_evaluator() -> None:
    tickets, stored = SEARCHED_T539_LAYOUTS[8]
    draws = (
        DrawRecord("115000001", "2026-01-01", tickets[0], None),
        DrawRecord("115000002", "2026-01-02", (35, 36, 37, 38, 39), None),
    )
    result = backtest_daily_layout(8, tickets, stored, draws)
    assert result["success_periods"] == 2
    assert result["evaluation_periods"] == 2
    assert result["missing_draws"] == 0
    layout_probability = _fraction_field(result["p_layout"])
    assert layout_probability["numerator"] == str(stored.numerator)
    assert layout_probability["denominator"] == str(stored.denominator)


def test_power_layout_backtest_reports_second_zone_decomposition() -> None:
    tickets, stored = SEARCHED_POWER_LAYOUTS[8]
    draws = (
        DrawRecord("115000001", "2026-01-01", tickets[0][0], tickets[0][1]),
        DrawRecord("115000002", "2026-01-02", (33, 34, 35, 36, 37, 38), 8),
    )
    result = backtest_power_layout(8, tickets, stored, draws)
    zone2 = _mapping(result["power_zone2"])
    assert result["success_periods"] == 2
    layout_probability = _fraction_field(result["p_layout"])
    assert layout_probability["numerator"] == str(stored.numerator)
    assert zone2["selected_values"] == sorted({zone for _numbers, zone in tickets})
    assert _decimal(zone2["layout_main_zone_only_expected_probability"]) < _decimal(
        result["p_layout"]
    )
    assert _exact_fraction(zone2["layout_main_zone_only_expected_probability"]) + _exact_fraction(
        zone2["layout_zone2_increment_probability"]
    ) == _exact_fraction(result["p_layout"])
    assert _exact_fraction(zone2["structure_gain_main_zone_contribution"]) + _exact_fraction(
        zone2["structure_gain_zone2_contribution"]
    ) == _exact_fraction(result["structure_gain"])
    assert _decimal(zone2["structure_gain_main_zone_contribution"]) + _decimal(
        zone2["structure_gain_zone2_contribution"]
    ) == pytest.approx(
        _decimal(result["structure_gain"])
    )


def test_readonly_uri_and_issue_gap_summary(tmp_path: Path) -> None:
    path = tmp_path / "draws.sqlite"
    _database(
        path,
        (
            ("DAILY_539", "115000001", "2026-01-01", "[1,2,3,4,5]", "[]"),
            ("DAILY_539", "115000003", "2026-01-03", "[6,7,8,9,10]", "[]"),
            ("POWER_LOTTO", "114000001", "2025-01-01", "[1,2,3,4,5,6]", "[1]"),
        ),
    )
    before = path.read_bytes()
    connection = open_readonly_database(path)
    try:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("CREATE TABLE forbidden_write (value INTEGER)")
    finally:
        connection.close()
    loaded = load_draws(path)
    assert len(loaded[LotteryType.DAILY_539]) == 2
    assert len(loaded[LotteryType.POWER_LOTTO]) == 1
    assert summarize_dataset(LotteryType.DAILY_539, loaded[LotteryType.DAILY_539])[
        "missing_draws"
    ] == 1
    assert summarize_dataset(LotteryType.POWER_LOTTO, loaded[LotteryType.POWER_LOTTO])[
        "missing_draws"
    ] == 0
    assert path.read_bytes() == before


def test_build_report_rejects_unsupported_date_or_number_shape(tmp_path: Path) -> None:
    path = tmp_path / "bad-draws.sqlite"
    _database(
        path,
        (
            ("DAILY_539", "115000001", "not-a-date", "[1,2,3,4,5]", "[]"),
            ("POWER_LOTTO", "115000001", "2026-01-01", "[1,2,3,4,5,6]", "[1]"),
        ),
    )
    with pytest.raises(ValueError, match="Invalid isoformat string"):
        build_report(path)


@pytest.fixture
def selection(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    ends = {"DAILY_539": 100000003, "POWER_LOTTO": 100000001}
    boundaries = {
        lottery: {
            "selection_end": str(end),
            "holdout_draw_ids": [str(end + i) for i in range(1, 101)],
            "deferred_selection_draw_ids": [str(end + 101)],
        }
        for lottery, end in ends.items()
    }
    monkeypatch.setattr(promotion, "load_boundaries", lambda: boundaries)
    return ends


def _row(lottery: str, issue: object) -> tuple[object, ...]:
    if lottery == "DAILY_539":
        return lottery, issue, "2011-01-01", "[1,2,3,4,5]", "[]"
    return lottery, issue, "2011-01-01", "[1,2,3,4,5,6]", "[1]"


def test_selection_end_and_cross_year_history_are_stable(
    tmp_path: Path, selection: dict[str, int]
) -> None:
    path = tmp_path / "selection.sqlite"
    # Tie dates and reverse insertion order so only numeric issue ordering works.
    rows = (
        *(_row(lottery, end) for lottery, end in selection.items()),
        _row("DAILY_539", "100000001"),
        _row("DAILY_539", "99000300"),
        _row("POWER_LOTTO", "99000099"),
    )
    _database(path, rows)
    before = load_draws(path)
    for lottery, issues in (
        (LotteryType.DAILY_539, ["99000300", "100000001", "100000003"]),
        (LotteryType.POWER_LOTTO, ["99000099", "100000001"]),
    ):
        assert [draw.draw_number for draw in before[lottery]] == issues
    assert summarize_dataset(LotteryType.DAILY_539, before[LotteryType.DAILY_539])[
        "missing_draws"
    ] == 1

    with closing(sqlite3.connect(path)) as connection, connection:
        for lottery, end in selection.items():
            # First/last holdout, deferred gap and later rows must all be invisible.
            connection.executemany(
                "INSERT INTO draws VALUES (?, ?, ?, ?, ?)",
                [_row(lottery, end + offset) for offset in (1, 100, 101, 102)],
            )
            connection.execute(
                "INSERT INTO draws VALUES (?, ?, '2011-01-01', 'broken JSON', '[]')",
                (lottery, end + 200),
            )
    assert load_draws(path) == before


def test_out_of_scope_payload_is_never_projected_by_sqlite(
    tmp_path: Path, selection: dict[str, int]
) -> None:
    path = tmp_path / "projection.sqlite"
    _database(path, tuple(_row(lottery, end) for lottery, end in selection.items()))
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("ALTER TABLE draws RENAME TO raw_draws")
        connection.execute(
            "INSERT INTO raw_draws VALUES ('DAILY_539', '100000004', '2011-01-01', 'trap', '[]')"
        )
        # SQLite raises integer overflow if a reader projects the forbidden column,
        # even if it later skips JSON decoding in Python.
        connection.execute(
            "CREATE VIEW draws AS SELECT lottery_type, draw_number, draw_date, "
            "CASE WHEN main_numbers_json='trap' THEN abs(-9223372036854775808) "
            "ELSE main_numbers_json END AS main_numbers_json, special_numbers_json FROM raw_draws"
        )
        with pytest.raises(sqlite3.OperationalError, match="overflow"):
            connection.execute("SELECT main_numbers_json FROM draws").fetchall()
    assert len(load_draws(path)[LotteryType.DAILY_539]) == 1


def test_invalid_issues_cannot_pass_sqlite_integer_cast(
    tmp_path: Path, selection: dict[str, int]
) -> None:
    path = tmp_path / "malformed.sqlite"
    invalid = (
        None, "", "abcdefgh", "9900000x", "99000001x", "99000001\x00x", " 99000001",
        "+99000001", "-99000001", "99.00001", "99e00001", "\uff19" * 8, "9900001",
        "0000000001", "00000000", "99000000", "099000001", b"99000001",
    )
    valid = tuple(_row(lottery, end) for lottery, end in selection.items())
    _database(path, valid + tuple(_row("DAILY_539", issue) for issue in invalid))
    assert [draw.draw_number for draw in load_draws(path)[LotteryType.DAILY_539]] == [
        str(selection["DAILY_539"])
    ]


def test_only_out_of_scope_draws_means_insufficient_history(
    tmp_path: Path, selection: dict[str, int]
) -> None:
    path = tmp_path / "empty.sqlite"
    _database(path, tuple(_row(lottery, end + 1) for lottery, end in selection.items()))
    with pytest.raises(ValueError, match="no DAILY_539 history"):
        load_draws(path)


def test_missing_experiment_limit_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "unconfigured.sqlite"
    _database(path, (_row("DAILY_539", "99000001"), _row("POWER_LOTTO", "99000002")))
    monkeypatch.setattr(promotion, "load_boundaries", lambda: dict[str, object]())
    with pytest.raises(ValueError, match="experiment mode is unavailable"):
        load_draws(path)


def test_none_limit_never_falls_back_to_standard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "no-limit.sqlite"
    _database(path, (_row("DAILY_539", "99000001"), _row("POWER_LOTTO", "99000002")))

    def no_limit(lottery: str, mode: promotion.DrawReadMode) -> None:
        assert mode is promotion.DrawReadMode.EXPERIMENT

    monkeypatch.setattr(layout, "draw_upper_bound", no_limit)
    with pytest.raises(ValueError, match="experiment draw limit required"):
        load_draws(path)
