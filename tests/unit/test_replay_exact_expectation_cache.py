# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportPrivateUsage=false
from __future__ import annotations

import json
import random
import sqlite3
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest
from tools import msa_build_exact_expectation_cache as builder

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.replay_official_ranking import (
    configure_exact_expectation_cache,
    exact_portfolio_probability,
    open_exact_expectation_cache_read_only,
    portfolio_geometry_key,
    portfolio_geometry_key_json,
)


def _write_source_database(
    database: Path, portfolios: list[tuple[tuple[int, ...], ...]]
) -> None:
    with sqlite3.connect(database) as connection:
        connection.executescript(
            "CREATE TABLE replay_backfill_cells("
            "cell_identity TEXT PRIMARY KEY,lottery_type TEXT NOT NULL,"
            "execution_status TEXT NOT NULL);"
            "CREATE TABLE replay_backfill_tickets("
            "cell_identity TEXT NOT NULL,ticket_position INTEGER NOT NULL,"
            "main_numbers_json TEXT NOT NULL,PRIMARY KEY(cell_identity,ticket_position));"
        )
        for index, tickets in enumerate(portfolios):
            cell_identity = f"cell-{index:04d}"
            connection.execute(
                "INSERT INTO replay_backfill_cells VALUES (?,?,?)",
                (cell_identity, "BIG_LOTTO", "COMPLETE"),
            )
            for position, ticket in enumerate(tickets, start=1):
                connection.execute(
                    "INSERT INTO replay_backfill_tickets VALUES (?,?,?)",
                    (cell_identity, position, json.dumps(ticket)),
                )
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES ('ignored-daily','DAILY_539','COMPLETE')"
        )
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES ('ignored-failed','BIG_LOTTO','FAILED')"
        )


def _write_cache(database: Path, rows: list[tuple[int, str, str, str]]) -> None:
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE exact_any_prize_expectation ("
            "ticket_count INTEGER NOT NULL,geometry_key TEXT NOT NULL,"
            "numerator TEXT NOT NULL,denominator TEXT NOT NULL,"
            "PRIMARY KEY(ticket_count,geometry_key)) WITHOUT ROWID"
        )
        connection.executemany("INSERT INTO exact_any_prize_expectation VALUES (?,?,?,?)", rows)


def _install_fast_probability(monkeypatch: pytest.MonkeyPatch) -> None:
    def evaluate(tickets: object, **_kwargs: object) -> object:
        ticket_count = len(tickets)  # type: ignore[arg-type]
        value = Fraction(7729, 249711) if ticket_count == 1 else Fraction(1, 3)
        return SimpleNamespace(official_any_prize=value)

    monkeypatch.setattr(ranking, "ranking_draws", lambda: object())
    monkeypatch.setattr(ranking, "evaluate_portfolio", evaluate)
    configure_exact_expectation_cache(None)
    ranking._geometry_probability.cache_clear()


def _scratch_paths(root: Path) -> tuple[Path, Path]:
    scratch = root / ".task-data" / "_scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch, scratch / "output.sqlite3"


def test_missing_geometry_cache_key_falls_back_to_exact_calculation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    sentinel_key = portfolio_geometry_key(((1, 2, 3, 4, 5, 6),))
    two_ticket_key = portfolio_geometry_key(
        ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10))
    )
    cache_path = tmp_path / "one-ticket-only.sqlite3"
    _write_cache(
        cache_path,
        [(1, portfolio_geometry_key_json(sentinel_key), "7729", "249711")],
    )
    configure_exact_expectation_cache(cache_path)
    ranking._geometry_probability.cache_clear()
    try:
        assert exact_portfolio_probability(
            ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10))
        ) == Fraction(1, 3)
        assert ranking._geometry_probability(two_ticket_key, 2) == Fraction(1, 3)
    finally:
        configure_exact_expectation_cache(None)
        ranking._geometry_probability.cache_clear()


def test_cache_connection_is_read_only_and_sets_query_only(tmp_path: Path) -> None:
    key = portfolio_geometry_key(((1, 2, 3, 4, 5, 6),))
    database = tmp_path / "readonly.sqlite3"
    _write_cache(database, [(1, portfolio_geometry_key_json(key), "7729", "249711")])

    connection = open_exact_expectation_cache_read_only(database)
    try:
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM exact_any_prize_expectation")
    finally:
        connection.close()


def test_builder_preview_counts_cells_keys_and_copies_seed_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    root = tmp_path
    _, output = _scratch_paths(root)
    source = root / "source.sqlite3"
    seed = root / "seed.sqlite3"
    one_ticket = ((1, 2, 3, 4, 5, 6),)
    two_tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10))
    _write_source_database(source, [one_ticket, one_ticket, two_tickets])
    one_key = portfolio_geometry_key(one_ticket)
    _write_cache(
        seed,
        [(1, portfolio_geometry_key_json(one_key), "7729", "249711")],
    )

    plan = builder.prepare_plan(source, output, seed_cache=seed, project_root=root)

    assert plan.grid_count == 3
    assert len(plan.geometries) == 2
    assert plan.seed_key_count == 1
    assert plan.output_key_count == 0
    assert len(plan.missing_keys) == 1
    assert plan.seed_sample_count == 1
    assert plan.measured_key_count == 1
    assert not output.exists()

    assert builder.execute_plan(plan) == 2
    written = builder._read_cache_rows(output)
    assert written[(1, portfolio_geometry_key_json(one_key))] == ("7729", "249711")
    assert len(written) == 2


def test_builder_resumes_from_the_last_committed_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    root = tmp_path
    _, output = _scratch_paths(root)
    source = root / "many.sqlite3"
    rng = random.Random(20261210)
    geometries: dict[str, tuple[tuple[int, ...], ...]] = {}
    while len(geometries) < 105:
        tickets = tuple(
            tuple(sorted(rng.sample(range(1, 50), 6))) for _ in range(3)
        )
        text = portfolio_geometry_key_json(portfolio_geometry_key(tickets))
        geometries.setdefault(text, tickets)
    portfolios = list(geometries.values())
    _write_source_database(source, portfolios)
    plan = builder.prepare_plan(source, output, project_root=root)
    assert len(plan.geometries) == 105

    calls = 0

    def stop_after_one_batch(tickets: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls > 100:
            raise RuntimeError("simulated interruption")
        return SimpleNamespace(official_any_prize=Fraction(1, 3))

    monkeypatch.setattr(ranking, "evaluate_portfolio", stop_after_one_batch)
    ranking._geometry_probability.cache_clear()
    with pytest.raises(RuntimeError, match="simulated interruption"):
        builder.execute_plan(plan)
    assert len(builder._read_cache_rows(output)) == 100

    _install_fast_probability(monkeypatch)
    resumed = builder.prepare_plan(source, output, project_root=root)
    assert resumed.output_key_count == 100
    assert len(resumed.missing_keys) == 5
    resumed_calls = 0

    def count_resumed_calculations(tickets: object, **_kwargs: object) -> object:
        nonlocal resumed_calls
        resumed_calls += 1
        return SimpleNamespace(official_any_prize=Fraction(1, 3))

    monkeypatch.setattr(ranking, "evaluate_portfolio", count_resumed_calculations)
    ranking._geometry_probability.cache_clear()
    assert builder.execute_plan(resumed) == 5
    assert resumed_calls == 5
    completed = builder._read_cache_rows(output)
    assert len(completed) == 105
    assert set(completed.values()) == {("1", "3")}


def test_builder_rejects_output_inside_project_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    source = tmp_path / "source.sqlite3"
    _write_source_database(source, [((1, 2, 3, 4, 5, 6),)])
    data = tmp_path / "data"
    data.mkdir()

    with pytest.raises(ValueError, match="data/"):
        builder.prepare_plan(
            source, data / "forbidden.sqlite3", project_root=tmp_path
        )


def test_builder_rejects_a_seed_cache_with_a_sampled_wrong_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    root = tmp_path
    _, output = _scratch_paths(root)
    source = root / "source.sqlite3"
    two_tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10))
    _write_source_database(source, [two_tickets])
    key = portfolio_geometry_key(two_tickets)
    seed = root / "wrong-seed.sqlite3"
    _write_cache(seed, [(2, portfolio_geometry_key_json(key), "1", "2")])

    with pytest.raises(ValueError, match="seed cache verification failed"):
        builder.prepare_plan(source, output, seed_cache=seed, project_root=root)
    assert not output.exists()


def test_ranked_prize_cache_from_before_the_any_prize_switch_is_rejected(
    tmp_path: Path,
) -> None:
    database = tmp_path / "ranked-prize.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE exact_expectation ("
            "ticket_count INTEGER NOT NULL,geometry_key TEXT NOT NULL,"
            "numerator TEXT NOT NULL,denominator TEXT NOT NULL,"
            "PRIMARY KEY(ticket_count,geometry_key)) WITHOUT ROWID"
        )
    with pytest.raises(ValueError, match="exact_any_prize_expectation"):
        open_exact_expectation_cache_read_only(database)


def test_one_ticket_sentinel_is_the_any_prize_probability(tmp_path: Path) -> None:
    key = portfolio_geometry_key(((1, 2, 3, 4, 5, 6),))
    database = tmp_path / "ranked-values.sqlite3"
    _write_cache(database, [(1, portfolio_geometry_key_json(key), "3629", "249711")])
    with pytest.raises(ValueError, match="sentinel"):
        open_exact_expectation_cache_read_only(database)
