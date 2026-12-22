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
    BigLottoExpectations,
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


SINGLE = BigLottoExpectations(Fraction(4654, 249711), Fraction(7729, 249711))
MULTIPLE = BigLottoExpectations(Fraction(1, 4), Fraction(1, 3))


def _write_cache(database: Path, rows: list[tuple[int, str, BigLottoExpectations]]) -> None:
    with sqlite3.connect(database) as connection:
        connection.execute(builder.EXACT_EXPECTATION_SCHEMA)
        for count, key, pair in rows:
            connection.execute(
                "INSERT INTO exact_any_prize_expectation VALUES (?,?,?,?,?)",
                (count, key, *pair.cache_values(count, key)),
            )


def _install_fast_probability(monkeypatch: pytest.MonkeyPatch) -> None:
    def evaluate(tickets: object, **_kwargs: object) -> object:
        ticket_count = len(tickets)  # type: ignore[arg-type]
        pair = SINGLE if ticket_count == 1 else MULTIPLE
        return SimpleNamespace(m3_plus=pair.rule_o, official_any_prize=pair.current)

    monkeypatch.setattr(ranking, "ranking_draws", lambda: object())
    monkeypatch.setattr(ranking, "evaluate_portfolio", evaluate)
    # These cache tests exercise the established evaluator fallback explicitly.
    monkeypatch.setattr(ranking, "GEOMETRY_CLASS_COMPOSITION_MAX", 0)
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
        [(1, portfolio_geometry_key_json(sentinel_key), SINGLE)],
    )
    configure_exact_expectation_cache(cache_path)
    ranking._geometry_probability.cache_clear()
    try:
        assert exact_portfolio_probability(
            ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10))
        ) == Fraction(1, 3)
        assert ranking._geometry_probability(two_ticket_key, 2) == MULTIPLE
    finally:
        configure_exact_expectation_cache(None)
        ranking._geometry_probability.cache_clear()


def test_cache_connection_is_read_only_and_sets_query_only(tmp_path: Path) -> None:
    key = portfolio_geometry_key(((1, 2, 3, 4, 5, 6),))
    database = tmp_path / "readonly.sqlite3"
    _write_cache(database, [(1, portfolio_geometry_key_json(key), SINGLE)])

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
        [(1, portfolio_geometry_key_json(one_key), SINGLE)],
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
    assert written[(1, portfolio_geometry_key_json(one_key))] == SINGLE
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
    serialize = BigLottoExpectations.cache_values

    def stop_after_one_batch(
        pair: BigLottoExpectations, count: int, geometry: str
    ) -> tuple[str, str, str]:
        nonlocal calls
        calls += 1
        if calls > 100:
            raise RuntimeError("simulated interruption")
        return serialize(pair, count, geometry)

    with monkeypatch.context() as patch:
        patch.setattr(BigLottoExpectations, "cache_values", stop_after_one_batch)
        with pytest.raises(RuntimeError, match="simulated interruption"):
            builder.execute_plan(plan)
    assert len(builder._read_cache_rows(output)) == 100

    _install_fast_probability(monkeypatch)
    resumed = builder.prepare_plan(source, output, project_root=root)
    assert resumed.output_key_count == 100
    assert len(resumed.missing_keys) == 5
    assert resumed.measured_key_count == 5

    def unexpected_enumeration(*_args: object, **_kwargs: object) -> None:
        pytest.fail("resume should reuse all five measured pairs")

    monkeypatch.setattr(ranking, "evaluate_portfolio", unexpected_enumeration)
    assert builder.execute_plan(resumed) == 5
    completed = builder._read_cache_rows(output)
    assert len(completed) == 105
    assert set(completed.values()) == {MULTIPLE}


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
    wrong = BigLottoExpectations(Fraction(1, 5), MULTIPLE.current)
    _write_cache(seed, [(2, portfolio_geometry_key_json(key), wrong)])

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
    wrong = BigLottoExpectations(Fraction(1, 100), Fraction(3629, 249711))
    _write_cache(database, [(1, portfolio_geometry_key_json(key), wrong)])
    with pytest.raises(ValueError, match="sentinel"):
        open_exact_expectation_cache_read_only(database)


@pytest.mark.parametrize("old_first", [False, True])
def test_cache_hit_miss_and_cross_era_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_first: bool
) -> None:
    monkeypatch.delenv(ranking.EXACT_EXPECTATION_CACHE_DB_ENV, raising=False)
    _, output = _scratch_paths(tmp_path)
    source = tmp_path / "source.sqlite3"
    tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10))
    _write_source_database(source, [tickets])
    plan = builder.prepare_plan(source, output, project_root=tmp_path)
    assert builder.execute_plan(plan) == 1
    configure_exact_expectation_cache(None)
    ranking._geometry_probability.cache_clear()
    try:
        first = exact_portfolio_probability(tickets, rule_o=old_first)

        def forbidden(*_args: object, **_kwargs: object) -> None:
            pytest.fail("the other era and the persistent cache hit must not re-enumerate")

        monkeypatch.setattr(ranking, "evaluate_portfolio", forbidden)
        second = exact_portfolio_probability(tickets, rule_o=not old_first)
        assert first != second
        assert (first < second) is old_first
        configure_exact_expectation_cache(output)
        assert exact_portfolio_probability(tickets, rule_o=not old_first) == second
        assert exact_portfolio_probability(tickets, rule_o=old_first) == first
    finally:
        configure_exact_expectation_cache(None)
        ranking._geometry_probability.cache_clear()


def test_current_only_cache_is_never_reused_or_upgraded_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    _, legacy = _scratch_paths(tmp_path)
    source = tmp_path / "source.sqlite3"
    tickets = ((1, 2, 3, 4, 5, 6),)
    _write_source_database(source, [tickets])
    with sqlite3.connect(legacy) as connection:
        connection.execute(
            "CREATE TABLE exact_any_prize_expectation ("
            "ticket_count INTEGER NOT NULL,geometry_key TEXT NOT NULL,"
            "numerator TEXT NOT NULL,denominator TEXT NOT NULL,"
            "PRIMARY KEY(ticket_count,geometry_key)) WITHOUT ROWID"
        )
        connection.execute(
            "INSERT INTO exact_any_prize_expectation VALUES (1,'[[0,43],[1,6]]','7729','249711')"
        )
    before = legacy.read_bytes()
    with pytest.raises(ValueError, match="incompatible schema"):
        builder.prepare_plan(source, legacy, project_root=tmp_path)
    with pytest.raises(ValueError, match="incompatible schema"):
        builder.prepare_plan(
            source, legacy.with_name("new.db"), seed_cache=legacy, project_root=tmp_path
        )
    try:
        configure_exact_expectation_cache(legacy)
        assert exact_portfolio_probability(tickets, rule_o=True) == SINGLE.rule_o
        assert exact_portfolio_probability(tickets) == SINGLE.current
    finally:
        configure_exact_expectation_cache(None)
    assert legacy.read_bytes() == before


@pytest.mark.parametrize("bad", ["", "1/5", "1/0", "-1/2", "2", "nan", "1e5000"])
def test_corrupt_era_rejects_entire_pair_and_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    _install_fast_probability(monkeypatch)
    db = tmp_path / "corrupt.sqlite3"
    tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10))
    key = portfolio_geometry_key_json(portfolio_geometry_key(tickets))
    _write_cache(db, [(2, key, BigLottoExpectations(Fraction(1, 4), Fraction(1, 2)))])
    with sqlite3.connect(db) as connection:
        connection.execute("UPDATE exact_any_prize_expectation SET rule_o=?", (bad,))
    with pytest.raises((ValueError, ZeroDivisionError)):
        builder._read_cache_rows(db)
    try:
        configure_exact_expectation_cache(db)
        assert exact_portfolio_probability(tickets) == MULTIPLE.current
        assert exact_portfolio_probability(tickets, rule_o=True) == MULTIPLE.rule_o
    finally:
        configure_exact_expectation_cache(None)


def test_bad_old_sentinel_and_invalid_geometry_are_rejected(tmp_path: Path) -> None:
    wrong = BigLottoExpectations(SINGLE.current, SINGLE.current)
    db = tmp_path / "bad-sentinel.sqlite3"
    _write_cache(db, [(1, "[[0,43],[1,6]]", wrong)])
    with pytest.raises(ValueError, match="sentinel"):
        open_exact_expectation_cache_read_only(db)
    db = tmp_path / "bad-geometry.sqlite3"
    _write_cache(db, [(1, "[[0,44],[1,5]]", SINGLE)])
    with pytest.raises(ValueError, match="geometry"):
        builder._read_cache_rows(db)


def test_resume_verifies_both_probabilities_independently_of_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_fast_probability(monkeypatch)
    _, output = _scratch_paths(tmp_path)
    source = tmp_path / "source.sqlite3"
    tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10))
    key = portfolio_geometry_key_json(portfolio_geometry_key(tickets))
    _write_source_database(source, [tickets])
    _write_cache(output, [(2, key, BigLottoExpectations(MULTIPLE.rule_o, Fraction(1, 2)))])
    monkeypatch.setenv(ranking.EXACT_EXPECTATION_CACHE_DB_ENV, str(output))
    with pytest.raises(ValueError, match="output cache verification failed"):
        builder.prepare_plan(source, output, project_root=tmp_path)
