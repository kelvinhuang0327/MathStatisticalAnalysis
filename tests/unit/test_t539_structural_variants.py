from __future__ import annotations

import json
import random
import sqlite3
from pathlib import Path

import pytest
from tools import msa_t539_layout_paired_sweep as sweep

from lottolab.application.holdout import promotion
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.application.t539_searched_layouts_r4 import current_best_t539
from lottolab.application.t539_structural_variants import (
    random_t539_probability,
    remap_onto_t539_layout,
    t539_portfolio_wins,
    t539_structural_variant,
)

_TABLES = """
CREATE TABLE replay_backfill_runs (run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL);
CREATE TABLE replay_backfill_targets (
    run_id TEXT, target_draw_id TEXT, actual_main_numbers_json TEXT,
    actual_special_numbers_json TEXT
);
CREATE TABLE replay_backfill_cells (
    cell_identity TEXT PRIMARY KEY, lottery_type TEXT, strategy_id TEXT,
    strategy_version TEXT, target_draw_id TEXT, target_draw_date TEXT, execution_status TEXT
);
CREATE TABLE replay_backfill_run_cells (run_id TEXT, cell_identity TEXT);
CREATE TABLE replay_backfill_tickets (
    cell_identity TEXT, ticket_position INTEGER, main_numbers_json TEXT
);
"""


@pytest.mark.parametrize("ticket_count", range(1, 11))
def test_variant_reaches_the_best_known_layout_and_never_loses(ticket_count: int) -> None:
    rng = random.Random(ticket_count)
    tickets = [sorted(rng.sample(range(1, 40), 5)) for _ in range(ticket_count)]
    variant = t539_structural_variant("s", tickets)
    best = current_best_t539(ticket_count)
    assert best is not None
    assert variant.structural_probability == best.probability
    assert variant.structural_probability >= variant.original_probability
    assert exact_t539_success_probability(variant.tickets) == variant.structural_probability
    assert variant.strategy_id == "s_layout"
    assert variant.random_probability == random_t539_probability(ticket_count)


def test_remap_keeps_the_most_used_numbers() -> None:
    tickets = [(1, 2, 3, 4, 5), (1, 2, 3, 4, 6)]
    remapped = remap_onto_t539_layout(tickets, ((1, 2, 3, 4, 5), (6, 7, 8, 9, 10)))
    used = {n for t in remapped for n in t}
    assert {1, 2, 3, 4} <= used and len(used) == 10


@pytest.mark.parametrize("ticket_count", [17, 20])
def test_wide_structural_variant_uses_the_current_r4_layout(ticket_count: int) -> None:
    rng = random.Random(ticket_count + 100)
    tickets = tuple(tuple(sorted(rng.sample(range(1, 40), 5))) for _ in range(ticket_count))
    current = current_best_t539(ticket_count)
    assert current is not None
    variant = t539_structural_variant("wide", tickets)
    assert variant.structural_probability == current.probability
    assert exact_t539_success_probability(variant.tickets) == current.probability


def test_a_layout_already_best_is_kept() -> None:
    tickets = ((1, 2, 3, 4, 5), (6, 7, 8, 9, 10))
    assert t539_structural_variant("s", tickets).tickets == tickets


def test_win_needs_two_matching_numbers() -> None:
    assert t539_portfolio_wins([(1, 2, 3, 4, 5)], (1, 2, 30, 31, 32))
    assert not t539_portfolio_wins([(1, 2, 3, 4, 5)], (1, 20, 30, 31, 32))


def test_invalid_tickets_are_refused() -> None:
    with pytest.raises(ValueError):
        t539_structural_variant("s", [(1, 2, 3, 4, 40)])
    with pytest.raises(ValueError):
        t539_structural_variant("s", [])


@pytest.fixture(autouse=True)
def synthetic_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        promotion, "load_boundaries", lambda: {"DAILY_539": {"selection_end": "100000003"}}
    )


def _database(path: Path, *, strategies: dict[str, int], periods: int) -> Path:
    rng = random.Random(5)
    connection = sqlite3.connect(path)
    connection.executescript(_TABLES)
    connection.execute("INSERT INTO replay_backfill_runs VALUES ('run-a', '2026-01-01')")
    for number in range(periods):
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES ('run-a', ?, ?, '[]')",
            (str(99_000_001 + number), json.dumps(sorted(rng.sample(range(1, 40), 5)))),
        )
    for strategy, ticket_count in strategies.items():
        for number in range(periods):
            cell = f"{strategy}-{number}"
            connection.execute(
                "INSERT INTO replay_backfill_cells VALUES (?, 'DAILY_539', ?, 'v1', ?, ?, "
                "'COMPLETE')",
                (cell, strategy, str(99_000_001 + number), f"2025-{number:05d}"),
            )
            connection.execute("INSERT INTO replay_backfill_run_cells VALUES ('run-a', ?)", (cell,))
            for position in range(ticket_count):
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES (?, ?, ?)",
                    (cell, position, json.dumps(sorted(rng.sample(range(1, 40), 5)))),
                )
    connection.commit()
    connection.close()
    return path


def test_sweep_scores_both_versions_and_skips_wide_portfolios(tmp_path: Path) -> None:
    db = _database(tmp_path / "copy.db", strategies={"a": 3, "b": 10, "wide": 12}, periods=60)
    with sweep.open_read_only(db) as connection:
        rows, skipped = sweep.sweep(connection)
    assert [r.strategy_id for r in rows] == ["a", "b"]
    assert [run.strategy_id for run, _ in skipped] == ["wide"]
    for row in rows:
        assert row.periods == 60
        assert row.structural_ok
        assert row.structural_expected == current_best_t539(row.ticket_count).probability  # type: ignore[union-attr]
    assert "今彩539結構版成對驗收" in sweep.format_table(rows, skipped)


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = _database(tmp_path / "copy.db", strategies={"a": 2}, periods=40)
    code = sweep.main(["--database", str(db)])
    payload = json.loads(capsys.readouterr().out)
    assert payload["definition"] == "DAILY_539_ANY_PRIZE"
    assert code in (0, 1)
    assert code == (0 if payload["rows"][0]["passed"] else 1)
    empty = _database(tmp_path / "empty.db", strategies={}, periods=0)
    assert sweep.main(["--database", str(empty)]) == 2
    assert sweep.main(["--database", str(tmp_path / "absent.db")]) == 2


def test_dominated_lists_originals_never_better_than_their_variant(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _database(tmp_path / "copy.db", strategies={"a": 3, "b": 10}, periods=40)
    with sweep.open_read_only(db) as connection:
        rows, _ = sweep.sweep(connection)
    for row in rows:
        assert row.periods_structural_lower == 0
        assert row.dominated == (row.periods_structural_higher > 0)
    assert sweep.main(["--database", str(db), "--dominated"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["strategies"] == 2
    assert {r["strategy_id"] for r in payload["dominated"]} == {
        r.strategy_id for r in rows if r.dominated
    }
    assert sweep.main(["--database", str(db), "--dominated", "--table"]) == 0
    assert capsys.readouterr().out.startswith("被自己結構版完全勝過的今彩 539 原版策略")
