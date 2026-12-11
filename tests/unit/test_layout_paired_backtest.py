"""Paired backtest of original tickets against the best-known layout (plan task A4)."""

from __future__ import annotations

import json
import random
import sqlite3
from fractions import Fraction
from itertools import combinations, islice
from pathlib import Path

import pytest
from tools import msa_paired_layout_backtest as cli

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    OFFICIAL_RANKED_PRIZE,
    exact_win_probability,
)
from lottolab.application.layout_paired_backtest import (
    PairedPeriod,
    mcnemar_exact_p_value,
    paired_layout_backtest,
    portfolio_wins,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SCHEMA_SQL

CLUSTERED = (
    (1, 2, 3, 4, 5, 6),
    (1, 2, 3, 4, 5, 7),
    (1, 2, 3, 4, 6, 7),
    (1, 2, 3, 5, 6, 7),
    (1, 2, 4, 5, 6, 7),
)


def _periods(count: int, seed: int) -> list[PairedPeriod]:
    generator = random.Random(seed)
    periods: list[PairedPeriod] = []
    for index in range(count):
        drawn = generator.sample(range(1, 50), 7)
        periods.append(
            PairedPeriod(str(index), CLUSTERED, tuple(sorted(drawn[:6])), drawn[6])
        )
    return periods


def test_mcnemar_exact_values() -> None:
    assert mcnemar_exact_p_value(0, 0) == 1.0
    assert mcnemar_exact_p_value(0, 5) == pytest.approx(2 / 32)
    assert mcnemar_exact_p_value(3, 3) == 1.0
    with pytest.raises(ValueError):
        mcnemar_exact_p_value(-1, 2)


def test_general_prize_counts_only_for_any_prize() -> None:
    ticket = ((1, 2, 3, 10, 11, 12),)
    main, special = (1, 2, 3, 40, 41, 42), 49  # three main numbers, no special: 普獎
    assert not portfolio_wins(ticket, main, special, OFFICIAL_RANKED_PRIZE)
    assert portfolio_wins(ticket, main, special, OFFICIAL_ANY_PRIZE)
    assert portfolio_wins(ticket, main, 10, OFFICIAL_RANKED_PRIZE)  # 2 + special: 柒獎


def test_clustered_tickets_gain_exact_probability_when_remapped() -> None:
    periods = _periods(60, seed=5)
    for definition in (OFFICIAL_RANKED_PRIZE, OFFICIAL_ANY_PRIZE):
        result = paired_layout_backtest(periods, definition)
        assert result.periods == 60
        assert result.best_known_source == "disjoint"
        per_period = exact_win_probability(CLUSTERED, definition)
        assert result.original_expected == per_period * 60
        assert result.expected_gain_per_period > Fraction(0)
        assert result.original_won == result.both_won + result.only_original_won
        assert 0.0 <= result.p_value <= 1.0


def test_rejects_mixed_or_unsupported_ticket_counts() -> None:
    period = _periods(1, seed=1)[0]
    shorter = PairedPeriod("x", CLUSTERED[:4], period.winning_main, period.winning_special)
    with pytest.raises(ValueError, match="same ticket count"):
        paired_layout_backtest([period, shorter])
    with pytest.raises(ValueError, match="at least one"):
        paired_layout_backtest([])
    fifty_five = tuple(islice(combinations(range(1, 50), 6), 55))
    with pytest.raises(ValueError, match="no known layout"):
        paired_layout_backtest([PairedPeriod("y", fifty_five, (1, 2, 3, 4, 5, 6), 7)])


def _database(path: Path, periods: list[PairedPeriod]) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id, manifest_json, expected_cells) "
            "VALUES ('run-1', '{}', ?)",
            (len(periods),),
        )
        for index, period in enumerate(periods):
            cell = f"cell-{index}"
            date = f"2026-01-{index + 1:02d}"
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES ('run-1','BIG_LOTTO',?,?,?,?,'src')",
                (
                    period.target_draw_id,
                    date,
                    json.dumps(list(period.winning_main)),
                    json.dumps([period.winning_special]),
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_cells(cell_identity, lottery_type, strategy_id, "
                "strategy_version, execution_version, dataset_identity, target_draw_id, "
                "target_draw_date, execution_status, result_identity, payload_json) "
                "VALUES (?, 'BIG_LOTTO', 'demo', 'v1', 'e1', 'd1', ?, ?, 'COMPLETE', 'r', '{}')",
                (cell, period.target_draw_id, date),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells VALUES ('run-1', ?)", (cell,)
            )
            for position, ticket in enumerate(period.tickets):
                connection.execute(
                    "INSERT INTO replay_backfill_tickets(cell_identity, ticket_position, "
                    "main_numbers_json, special_numbers_json) VALUES (?, ?, ?, '[]')",
                    (cell, position, json.dumps(list(ticket))),
                )


def test_cli_reads_a_database_copy_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    periods = _periods(12, seed=9)
    database = tmp_path / "copy.db"
    _database(database, periods)
    before = database.read_bytes()

    assert cli.main(["--database", str(database), "--strategy-id", "demo", "--tickets", "5"]) == 0
    payload = json.loads(capsys.readouterr().out)
    expected = paired_layout_backtest(periods)
    assert payload["run_id"] == "run-1"
    assert payload["periods"] == 12
    assert payload["original_won"] == expected.original_won
    assert payload["remapped_won"] == expected.remapped_won
    assert database.read_bytes() == before

    argv = ["--database", str(database), "--strategy-id", "demo", "--tickets", "4", "--table"]
    assert cli.main(argv) == 0
    assert "McNemar" in capsys.readouterr().out
    argv = ["--database", str(database), "--strategy-id", "demo", "--tickets", "6"]
    assert cli.main(argv) == 2
    assert "enough tickets" in capsys.readouterr().err
    assert cli.main(["--database", str(tmp_path / "none.db"), "--strategy-id", "x",
                     "--tickets", "5"]) == 2
