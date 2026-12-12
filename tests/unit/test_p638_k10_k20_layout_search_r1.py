from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from unittest.mock import Mock

import pytest

from lottolab.application.holdout import promotion
from lottolab.application.other_lottery_searched_layouts_r1 import SEARCHED_POWER_LAYOUTS
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.research import p638_k10_k20_layout_search_r1 as layout
from lottolab.research.p638_k10_k20_layout_search_r1 import (
    HistoricalDraw,
    backtest_layout,
    exact_binomial_p_values,
    is_balanced_zone2,
    layout_probability_parts,
    pr594_crosscheck,
    relabel_tickets,
    search_power_layouts,
)

type DrawRow = tuple[object, str, str]


@pytest.fixture
def selection_end(monkeypatch: pytest.MonkeyPatch) -> int:
    end = 100_000_002
    boundaries = {
        "POWER_LOTTO": {
            "selection_end": str(end),
            "holdout_draw_ids": [str(end + i) for i in range(1, 101)],
            "deferred_selection_draw_ids": [str(end + 101)],
        }
    }
    monkeypatch.setattr(promotion, "load_boundaries", lambda: boundaries)
    return end


def _row(issue: object, main: str = "[1,2,3,4,5,6]", zone2: str = "[7]") -> DrawRow:
    return issue, main, zone2


def _database(path: Path, rows: list[DrawRow]) -> None:
    with closing(sqlite3.connect(path)) as connection, connection:
        # No affinity on draw_number so integer, real and blob inputs stay non-text.
        connection.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number, draw_date TEXT, "
            "main_numbers_json TEXT, special_numbers_json TEXT)"
        )
        connection.executemany(
            "INSERT INTO draws VALUES ('POWER_LOTTO', ?, '2011-01-01', ?, ?)", rows
        )
        connection.execute(
            "INSERT INTO draws VALUES ('DAILY_539', '99000001', '2011-01-01', 'bad', 'bad')"
        )


def test_selection_end_inclusive_and_numeric_across_years(
    tmp_path: Path, selection_end: int
) -> None:
    db = tmp_path / "selection.sqlite"
    rows = [_row(str(selection_end)), _row("99000096"), _row("100000001")]
    rows.extend(_row(str(selection_end + offset)) for offset in (1, 100, 101, 102))
    _database(db, rows)
    before = db.read_bytes()
    draws = layout.load_power_draws(db)
    assert [draw.draw_number for draw in draws] == ["99000096", "100000001", str(selection_end)]
    assert db.read_bytes() == before


def test_only_eligible_draws_reach_sqlite_projection(
    tmp_path: Path, selection_end: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "projection.sqlite"
    invalid = (
        None, "", "1234567", "0000000001", "099000001", "00000000", "99000000",
        "-99000001", "+99000001", " 99000001", "99000001 ", "99000\t01", "9900001x",
        "99000001x", "99.00001", "99e00001", "\uff19" * 8, "99000001\x00x",
        "99000001\x00", b"99000001", 99000001, 99000001.0,
    )
    forbidden = (*invalid, str(selection_end + 1), str(selection_end + 101))
    bad_rows = [_row(n, "bad-main", "bad-zone2") for n in forbidden]
    _database(db, [_row(str(selection_end)), *bad_rows])
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("ALTER TABLE draws RENAME TO raw_draws")
        connection.execute(
            "CREATE VIEW draws AS SELECT lottery_type, draw_number, draw_date, "
            "probe(draw_number, main_numbers_json) AS main_numbers_json, "
            "probe(draw_number, special_numbers_json) AS special_numbers_json FROM raw_draws"
        )
    projected: list[object] = []
    connect = sqlite3.connect

    def probe(issue: object, value: str) -> str:
        projected.append(issue)
        return value

    def open_probe(database: str, *, uri: bool) -> sqlite3.Connection:
        assert uri and database == f"{db.resolve().as_uri()}?mode=ro&immutable=1"
        connection = connect(database, uri=uri)
        connection.create_function("probe", 2, probe)
        return connection

    monkeypatch.setattr(sqlite3, "connect", open_probe)
    assert len(layout.load_power_draws(db)) == 1
    assert projected == [str(selection_end), str(selection_end)]


def test_unbounded_experiment_stops_before_opening_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = Mock(return_value=None)
    monkeypatch.setattr(layout, "draw_upper_bound", limit)
    with pytest.raises(ValueError, match="experiment draw limit required"):
        layout.load_power_draws(tmp_path / "absent.sqlite")
    limit.assert_called_once_with("POWER_LOTTO", promotion.DrawReadMode.EXPERIMENT)


def test_missing_selection_end_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boundaries: dict[str, dict[str, object]] = {"POWER_LOTTO": {}}
    monkeypatch.setattr(promotion, "load_boundaries", lambda: boundaries)
    with pytest.raises(ValueError, match="no selection end is configured"):
        layout.load_power_draws(tmp_path / "absent.sqlite")


@pytest.mark.parametrize(
    ("rows", "error"),
    [
        ([_row("100000003")], "insufficient POWER_LOTTO"),
        ([_row("100000001")], "expected 98"),
        ([_row("100000001")] * 2, "duplicates"),
        ([_row(str(99_000_001 + i)) for i in range(99) if i != 5], "missing draw IDs"),
        (
            [_row(str(n)) for n in range(99_000_001, 99_000_098)] + [_row("100000002")],
            "missing draw IDs",
        ),
        ([_row("100000002", main="[1,2,3,4,5,5]")], "main-zone"),
        ([_row("100000002", main="[1,2,3,4,5,39]")], "main-zone"),
        ([_row("100000002", zone2="[9]")], "zone-2"),
        ([_row("100000002", zone2="[1,2]")], "zone-2"),
    ],
)
@pytest.mark.usefixtures("selection_end")
def test_ineligible_history_stops_before_search_and_report(
    tmp_path: Path,
    rows: list[DrawRow],
    error: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db, output = tmp_path / "history.sqlite", tmp_path / "result.json"
    _database(db, rows)
    search = Mock(return_value=())
    monkeypatch.setattr(layout, "search_power_layouts", search)
    assert layout.main(["--database", str(db), "--output", str(output)]) == 1
    search.assert_not_called()
    assert error in capsys.readouterr().err
    assert not output.exists()


def test_fixed_seed_report_unchanged_by_excluded_draws(
    tmp_path: Path, selection_end: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exercise the full 98-period report contract with only a tiny K=10 search.
    monkeypatch.setattr(layout, "K_VALUES", (10,))
    issues = [*range(99_000_001, 99_000_097), selection_end - 1, selection_end]
    rows = [_row(str(n), "[1,2,3,4,5,6]" if n % 2 else "[1,2,3,4,5,7]") for n in issues]
    future = [str(selection_end + offset) for offset in (1, 100, 101, 102)]
    variants = [[], [_row(n) for n in future], [_row(n, "bad-main", "bad-zone2") for n in future]]
    reports: list[object] = []
    for index, extra in enumerate(variants):
        db, output = tmp_path / f"{index}.sqlite", tmp_path / f"{index}.json"
        _database(db, rows + extra)
        args = [
            "--database",
            str(db),
            "--output",
            str(output),
            "--seed",
            "20261211",
            "--max-evaluations-per-k",
            "4",
            "--extension-candidates",
            "8",
        ]
        assert layout.main(args) == 0
        report = json.loads(output.read_text(encoding="utf-8"))
        assert report["dataset_summary"]["evaluation_periods"] == len(rows)
        assert report["dataset_summary"]["missing_draws_by_id_span"] == 0
        result = report["results"][0]
        assert len(result["tickets"]) == 10
        assert result["backtest"]["success_periods"] == 49
        assert result["backtest"]["evaluation_periods"] == len(rows)
        assert result["search"]["draw_data_used_for_selection"] is False
        reports.append(report)
    assert reports[0] == reports[1] == reports[2]


def test_probability_decomposition_matches_existing_exact_calculator() -> None:
    tickets = (
        ((1, 2, 3, 4, 5, 6), 1),
        ((1, 7, 8, 9, 10, 11), 1),
        ((12, 13, 14, 15, 16, 17), 8),
    )

    parts = layout_probability_parts(tickets)

    assert parts.total == exact_power_success(tickets)
    assert parts.main_zone_only + parts.zone2_increment == parts.total
    assert parts.main_zone_only > 0
    assert parts.zone2_increment > 0


def test_seeded_search_is_reproducible_balanced_and_monotonic() -> None:
    first = search_power_layouts(
        seed=20261211,
        max_evaluations_per_k=4,
        extension_candidates=8,
    )
    second = search_power_layouts(
        seed=20261211,
        max_evaluations_per_k=4,
        extension_candidates=8,
    )

    assert first == second
    assert tuple(result.ticket_count for result in first) == tuple(range(10, 21))
    previous = SEARCHED_POWER_LAYOUTS[9][1]
    for result in first:
        assert len(result.tickets) == result.ticket_count
        assert is_balanced_zone2(result.tickets)
        assert result.probability > previous
        parts = layout_probability_parts(result.tickets)
        assert parts.total == result.probability
        p_single = exact_power_success((result.tickets[0],))
        p_iid = 1 - (1 - p_single) ** result.ticket_count
        assert result.probability > p_iid
        previous = result.probability


def test_number_relabeling_preserves_exact_probability_decomposition() -> None:
    tickets = SEARCHED_POWER_LAYOUTS[8][0]

    assert layout_probability_parts(relabel_tickets(tickets)) == layout_probability_parts(
        tickets
    )


def test_pr594_k8_k9_exact_crosscheck_matches_stored_calculator() -> None:
    crosscheck = pr594_crosscheck()

    for ticket_count in (8, 9):
        tickets, stored_probability = SEARCHED_POWER_LAYOUTS[ticket_count]
        assert exact_power_success(tickets) == stored_probability
        assert crosscheck[str(ticket_count)]["p_layout"]["exact"] == (
            f"{stored_probability.numerator}/{stored_probability.denominator}"
        )
        assert crosscheck[str(ticket_count)]["gap_to_upper_bound"]["decimal"] > 0


def test_exact_binomial_tail_and_two_sided_values() -> None:
    values = exact_binomial_p_values(1, 1, Fraction(1, 2))

    assert values["one_sided_greater_or_equal"] == Fraction(1, 2)
    assert values["one_sided_less_or_equal"] == 1
    assert values["two_sided_probability_ordering"] == 1


def test_backtest_uses_official_evaluator_for_each_fixed_layout() -> None:
    tickets = (((1, 2, 3, 4, 5, 6), 8),)
    draws = (
        HistoricalDraw("1", "2026-01-01", (1, 2, 3, 4, 5, 6), 8),
        HistoricalDraw("2", "2026-01-02", (7, 8, 9, 10, 11, 12), 1),
    )

    result = backtest_layout(tickets, draws, Fraction(1, 2))

    assert result["success_periods"] == 1
    assert result["evaluation_periods"] == 2
    assert result["actual_success_rate"]["exact"] == "1/2"
    assert result["prediction_gain"]["exact"] == "0/1"
