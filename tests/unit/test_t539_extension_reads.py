"""The fast T539 reads must equal plain SQL over the logical-run views.

The oracle is the obvious query over ``install_t539_extension_views``; the
repositories read the stored tables directly and in parallel instead.
"""

from __future__ import annotations

import json
import random
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from fractions import Fraction
from itertools import product
from math import comb
from pathlib import Path

import pytest

from lottolab.application.holdout.promotion import load_selection_ends
from lottolab.application.multiwindow_success_windows import (
    ExactRational,
    MultiWindowSuccessResultsUnavailableError,
    analyze_multiwindow_success_windows,
    exact_binomial_upper_tail,
)
from lottolab.application.t539_historical import T539ReplayQuery
from lottolab.infrastructure.persistence.multiwindow_success_windows_repositories import (
    SQLiteMultiWindowSuccessSourceReader,
)
from lottolab.infrastructure.persistence.t539_historical_repositories import (
    SQLiteT539HistoricalQueryRepository,
    install_t539_extension_views,
    t539_parallel_read,
)
from lottolab.interfaces.api.multiwindow_success_windows import ExactRationalView

END = int(load_selection_ends()["DAILY_539"])
# Text order puts "100000001" before "99000310", so key order is not draw order.
PARENT_DRAWS = (99_000_308, 99_000_309, 99_000_310, 100_000_001, 100_000_002, END - 2)
CHILD_DRAWS = (END - 1, END, END + 1, END + 2)
DRAWS = PARENT_DRAWS + CHILD_DRAWS
STRATEGIES = {("a", "v1"): 1, ("a", "v2"): 2, ("b", "v1"): 3}
_KEY = "run_id TEXT, strategy_id TEXT, strategy_version TEXT, target_draw_id TEXT"
_SCHEMA = f"""
CREATE TABLE run_metadata (run_id TEXT PRIMARY KEY, schema_version TEXT, lottery_type TEXT,
    source_endpoint TEXT, source_sha256 TEXT, as_of_date TEXT, adapter_source_commit TEXT,
    strategy_set_json TEXT, status TEXT);
CREATE TABLE source_draws (draw_id TEXT PRIMARY KEY, draw_date TEXT UNIQUE,
    main_numbers_json TEXT, draw_order INTEGER UNIQUE);
CREATE TABLE strategy_coverage (run_id TEXT, strategy_id TEXT, strategy_version TEXT,
    lottery_type TEXT, native_ticket_count INTEGER, min_history INTEGER,
    first_eligible_target_draw_id TEXT, expected_target_draw_count INTEGER,
    processed_target_draw_count INTEGER, successful_target_draw_count INTEGER,
    failed_target_draw_count INTEGER, status TEXT,
    PRIMARY KEY (run_id, strategy_id, strategy_version));
CREATE TABLE prediction_tickets ({_KEY}, target_draw_date TEXT, cutoff_draw_id TEXT,
    cutoff_draw_date TEXT, native_ticket_count INTEGER, ticket_position INTEGER,
    main_numbers_json TEXT, hits INTEGER, execution_status TEXT, PRIMARY KEY
    (run_id, strategy_id, strategy_version, target_draw_id, ticket_position));
CREATE TABLE prediction_scores ({_KEY}, ticket_position INTEGER, actual_main_numbers_json TEXT,
    hit_numbers_json TEXT, hits INTEGER, PRIMARY KEY
    (run_id, strategy_id, strategy_version, target_draw_id, ticket_position));
CREATE TABLE failure_ledger ({_KEY}, target_draw_date TEXT, cutoff_draw_id TEXT,
    PRIMARY KEY (run_id, strategy_id, strategy_version, target_draw_id));
CREATE TABLE target_completion ({_KEY}, status TEXT, native_ticket_count INTEGER,
    PRIMARY KEY (run_id, strategy_id, strategy_version, target_draw_id));
CREATE TABLE extension_lineage (run_id TEXT PRIMARY KEY, parent_run_id TEXT NOT NULL);
"""


def _insert(db: sqlite3.Connection, table: str, *values: object) -> None:
    db.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(values))})", values)


def _date(order: int) -> str:
    return f"2030-01-{order:02d}"


def _build(path: Path, *, failed: bool) -> None:
    rng = random.Random(539)
    pool = range(1, 13)  # a small pool, so every hit count from 0 to 5 turns up
    drawn = {draw: sorted(rng.sample(pool, 5)) for draw in DRAWS}
    names = json.dumps([{"strategy_id": s, "strategy_version": v} for s, v in STRATEGIES])
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(_SCHEMA)
        for order, draw in enumerate(DRAWS, start=1):
            _insert(db, "source_draws", str(draw), _date(order), json.dumps(drawn[draw]), order)
        _insert(db, "extension_lineage", "child", "parent")
        for run_id, draws, as_of in (
            ("parent", PARENT_DRAWS, _date(len(PARENT_DRAWS))),
            ("child", CHILD_DRAWS, _date(len(DRAWS))),
        ):
            _insert(
                db, "run_metadata", run_id, "s1", "DAILY_539", "e", "0" * 64, as_of, "c", names,
                "COMPLETE",
            )
            for (strategy, version), native in STRATEGIES.items():
                # The first draw has no history before it.
                targets = [draw for draw in draws if draw != DRAWS[0]]
                count = len(targets)
                _insert(
                    db, "strategy_coverage", run_id, strategy, version, "DAILY_539", native, 1,
                    str(targets[0]), count, count, count, 0, "COMPLETE",
                )
                for draw in targets:
                    order = DRAWS.index(draw) + 1
                    key = (run_id, strategy, version, str(draw))
                    cutoff = (str(DRAWS[order - 2]), _date(order - 1))
                    if failed and (strategy, version, draw) == ("b", "v1", 100_000_001):
                        _insert(db, "failure_ledger", *key, _date(order), cutoff[0])
                        _insert(db, "target_completion", *key, "FAILED", native)
                        continue
                    _insert(db, "target_completion", *key, "SUCCESS", native)
                    for position in range(1, native + 1):
                        ticket = sorted(rng.sample(pool, 5))
                        hits = sorted(set(ticket) & set(drawn[draw]))
                        _insert(
                            db, "prediction_tickets", *key, _date(order), *cutoff, native,
                            position, json.dumps(ticket), len(hits), "SUCCESS",
                        )
                        _insert(
                            db, "prediction_scores", *key, position, json.dumps(drawn[draw]),
                            json.dumps(hits), len(hits),
                        )


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "t539.sqlite3"
    _build(path, failed=True)
    return path


@pytest.fixture
def views(database: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(database)) as connection:
        install_t539_extension_views(connection)
        yield connection


@pytest.mark.parametrize("run_id", ["child", "parent"])
def test_totals_equal_the_view_queries(
    database: Path, views: sqlite3.Connection, run_id: str
) -> None:
    repository = SQLiteT539HistoricalQueryRepository(database)
    rankings = repository.list_rankings(run_id)
    strategies = repository.list_strategies(run_id, limit=10, offset=0)
    assert rankings and strategies
    assert len(rankings.items) == len(strategies.items) == len(STRATEGIES)
    ranked = {(item.strategy_id, item.strategy_version): item for item in rankings.items}

    where = "WHERE run_id = ? AND CAST(target_draw_id AS INTEGER) <= ?"
    for record in strategies.items:
        identity = (record.strategy_id, record.strategy_version)
        scope = f"{where} AND strategy_id = ? AND strategy_version = ?"
        params = (run_id, END, *identity)
        tickets = views.execute(
            "SELECT COUNT(*), MIN(target_draw_date), MAX(target_draw_date) "
            f"FROM prediction_tickets {scope}",
            params,
        ).fetchone()
        hits = views.execute(
            f"SELECT hits, COUNT(*) FROM prediction_scores {scope} GROUP BY hits ORDER BY hits",
            params,
        ).fetchall()
        winners = views.execute(
            f"SELECT COUNT(DISTINCT target_draw_id) FROM prediction_scores {scope} AND hits >= 2",
            params,
        ).fetchone()
        eligible = views.execute(
            f"SELECT COUNT(*) FROM target_completion {scope} AND status = 'SUCCESS'", params
        ).fetchone()
        dates = (record.first_target_draw_date, record.last_target_draw_date)
        assert (record.ticket_count, *dates) == tickets
        assert list(record.hit_distribution) == hits
        rank = ranked[identity]
        assert (rank.total_ticket_count, rank.first_eligible_draw, rank.last_eligible_draw) == (
            tickets
        )
        assert (rank.winning_target_count,) == winners
        assert (rank.eligible_target_count,) == eligible

    for strategy_id in (None, "a", "b"):
        metrics = repository.get_metrics(run_id, strategy_id=strategy_id)
        assert metrics
        scope = where if strategy_id is None else f"{where} AND strategy_id = ?"
        params = (run_id, END) if strategy_id is None else (run_id, END, strategy_id)
        assert (metrics.target_count,) == views.execute(
            f"SELECT COUNT(*) FROM target_completion {scope}", params
        ).fetchone()
        assert (
            metrics.ticket_count, metrics.first_target_draw_date, metrics.last_target_draw_date
        ) == views.execute(
            "SELECT COUNT(*), MIN(target_draw_date), MAX(target_draw_date) "
            f"FROM prediction_tickets {scope}",
            params,
        ).fetchone()
        assert (metrics.winning_target_count,) == views.execute(
            "SELECT COUNT(DISTINCT strategy_id || ':' || strategy_version || ':' || "
            f"target_draw_id) FROM prediction_scores {scope} AND hits >= 2",
            params,
        ).fetchone()
        assert list(metrics.hit_distribution) == views.execute(
            f"SELECT hits, COUNT(*) FROM prediction_scores {scope} GROUP BY hits ORDER BY hits",
            params,
        ).fetchall()


def test_run_summaries_count_an_extension_with_its_parent(
    database: Path, views: sqlite3.Connection
) -> None:
    page = SQLiteT539HistoricalQueryRepository(database).list_runs(limit=10, offset=0)
    assert {item.run_id for item in page.items} == {"child", "parent"}
    for item in page.items:
        expected = tuple(
            views.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id = ?", (item.run_id,))
            .fetchone()[0]
            for table in ("target_completion", "prediction_tickets", "failure_ledger")
        )
        assert (item.eligible_target_count, item.ticket_count, item.failure_count) == expected


@pytest.mark.parametrize("run_id", ["child", "parent"])
def test_every_replay_page_equals_the_view_query(
    database: Path, views: sqlite3.Connection, run_id: str
) -> None:
    repository = SQLiteT539HistoricalQueryRepository(database)
    for strategy, status, date_from, date_to in product(
        (None, "a", "missing"), (None, "SUCCESS", "FAILED"), (None, _date(4)), (None, _date(7))
    ):
        cells = views.execute(
            """
            SELECT tc.strategy_id, tc.strategy_version, tc.target_draw_id, tc.status,
                   COALESCE(pt.target_draw_date, fl.target_draw_date) AS target_draw_date,
                   COALESCE(pt.cutoff_draw_id, fl.cutoff_draw_id), pt.cutoff_draw_date
            FROM target_completion tc
            LEFT JOIN (SELECT DISTINCT run_id, strategy_id, strategy_version, target_draw_id,
                              target_draw_date, cutoff_draw_id, cutoff_draw_date
                       FROM prediction_tickets) pt
              USING (run_id, strategy_id, strategy_version, target_draw_id)
            LEFT JOIN failure_ledger fl
              USING (run_id, strategy_id, strategy_version, target_draw_id)
            WHERE tc.run_id = :run AND CAST(tc.target_draw_id AS INTEGER) <= :end
              AND (:strategy IS NULL OR tc.strategy_id = :strategy)
              AND (:status IS NULL OR tc.status = :status)
              AND (:low IS NULL OR COALESCE(pt.target_draw_date, fl.target_draw_date) >= :low)
              AND (:high IS NULL OR COALESCE(pt.target_draw_date, fl.target_draw_date) <= :high)
            ORDER BY 5, CAST(tc.target_draw_id AS INTEGER), 1, 2
            """,
            {
                "run": run_id, "end": END, "strategy": strategy, "status": status,
                "low": date_from, "high": date_to,
            },
        ).fetchall()
        for limit, offset in ((200, 0), (4, 0), (4, 3), (5, len(cells) - 1), (5, len(cells))):
            page = repository.list_replay(
                run_id,
                T539ReplayQuery(
                    strategy_id=strategy, date_from=date_from, date_to=date_to, status=status,
                    limit=limit, offset=max(offset, 0),
                ),
            )
            assert page is not None
            assert page.total_count == len(cells)
            assert [
                (
                    item.strategy_id, item.strategy_version, item.target_draw_id, item.status,
                    item.target_draw_date, item.cutoff_draw_id, item.cutoff_draw_date,
                )
                for item in page.items
            ] == cells[max(offset, 0) :][:limit]
            for item in page.items:
                native = STRATEGIES[item.strategy_id, item.strategy_version]
                positions = range(1, native + 1) if item.status == "SUCCESS" else ()
                assert [ticket.ticket_position for ticket in item.tickets] == list(positions)
                assert repository.get_target(run_id, item.target_id) == item


def test_window_source_joins_parent_and_child_in_draw_order(tmp_path: Path) -> None:
    path = tmp_path / "complete.sqlite3"
    _build(path, failed=False)
    source = SQLiteMultiWindowSuccessSourceReader(path, "DAILY_539").load_source("child")
    assert source is not None
    visible = [str(draw) for draw in DRAWS[1:] if draw <= END]
    with closing(sqlite3.connect(path)) as db:
        for strategy in source.strategies:
            assert [outcome.target_id for outcome in strategy.observations] == visible
            for outcome in strategy.observations:
                assert outcome.ticket_count == STRATEGIES[
                    strategy.strategy_id, strategy.strategy_version
                ]
                assert (outcome.winning_ticket_count,) == db.execute(
                    "SELECT COUNT(*) FROM prediction_scores WHERE strategy_id = ? "
                    "AND strategy_version = ? AND target_draw_id = ? AND hits >= 2",
                    (strategy.strategy_id, strategy.strategy_version, outcome.target_id),
                ).fetchone()
                assert outcome.cutoff_order == outcome.target_order - 1


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE prediction_scores SET hits = hits + 1 WHERE rowid = 1",
        "UPDATE prediction_tickets SET hits = hits + 1 WHERE rowid = 1",
        "UPDATE prediction_tickets SET main_numbers_json = '[1,2' WHERE rowid = 1",
        "UPDATE prediction_tickets SET execution_status = 'FAILED' WHERE rowid = 1",
        "UPDATE prediction_tickets SET cutoff_draw_id = target_draw_id WHERE rowid = 1",
        f"UPDATE prediction_tickets SET cutoff_draw_id = '{END + 1}' WHERE rowid = 1",
        "UPDATE target_completion SET native_ticket_count = 9 WHERE rowid = 1",
        f"UPDATE target_completion SET status = 'FAILED' WHERE target_draw_id = '{END + 2}'",
        "DELETE FROM prediction_tickets WHERE rowid = 1",
        "DELETE FROM prediction_scores WHERE rowid = 1",
        "DELETE FROM source_draws WHERE draw_id = '100000001'",
        "UPDATE prediction_tickets SET strategy_id = 'stranger' WHERE rowid = 1",
    ],
)
def test_window_source_still_rejects_damaged_evidence(tmp_path: Path, damage: str) -> None:
    path = tmp_path / "damaged.sqlite3"
    _build(path, failed=False)
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute(damage).rowcount > 0
    with pytest.raises(MultiWindowSuccessResultsUnavailableError):
        SQLiteMultiWindowSuccessSourceReader(path, "DAILY_539").load_source("child")


def test_parallel_read_keeps_item_order_and_raises_reader_errors() -> None:
    def connect() -> closing[sqlite3.Connection]:
        return closing(sqlite3.connect(":memory:"))

    def double(connection: sqlite3.Connection, item: int) -> int:
        return int(connection.execute("SELECT ? * 2", (item,)).fetchone()[0])

    for size in (0, 1, 7, 8, 9, 30):
        assert t539_parallel_read(connect, double, range(size)) == [2 * n for n in range(size)]
    with pytest.raises(sqlite3.OperationalError):
        t539_parallel_read(connect, lambda db, _: db.execute("SELECT * FROM absent"), range(3))


@pytest.mark.parametrize("probability", [Fraction(65_621, 575_757), Fraction(3, 4)])
def test_exact_tail_equals_the_plain_sum_on_both_sides(probability: Fraction) -> None:
    count = 60
    terms = [
        comb(count, hits) * probability**hits * (1 - probability) ** (count - hits)
        for hits in range(count + 1)
    ]
    for observed in range(count + 1):
        tail = exact_binomial_upper_tail(
            count, observed, ExactRational.from_fraction(probability)
        )
        assert tail == ExactRational.from_fraction(sum(terms[observed:], Fraction(0)))


def test_adjusted_p_values_equal_the_textbook_procedure(tmp_path: Path) -> None:
    path = tmp_path / "complete.sqlite3"
    _build(path, failed=False)
    source = SQLiteMultiWindowSuccessSourceReader(path, "DAILY_539").load_source("child")
    assert source is not None
    rows = analyze_multiwindow_success_windows(source).rows
    raw = [Fraction(1) if r.raw_p_value is None else r.raw_p_value.as_fraction() for r in rows]
    assert len(set(raw)) > 2
    size = len(raw)
    harmonic = sum((Fraction(1, rank) for rank in range(1, size + 1)), Fraction(0))
    ordered = sorted(raw)
    for row, value in zip(rows, raw, strict=True):
        expected = min(
            [Fraction(1)]
            + [
                other * size * harmonic / rank
                for rank, other in enumerate(ordered, start=1)
                if other >= value
            ]
        )
        assert row.by_adjusted_p_value == ExactRational.from_fraction(expected)


def test_long_integers_are_written_digit_for_digit() -> None:
    numerator, denominator = 10**9_000 + 7, 3**20_000
    view = ExactRationalView.from_value(ExactRational(-numerator, denominator))
    assert view.numerator == "-1" + "0" * 8_999 + "7"
    denominator_text = view.denominator
    assert denominator_text is not None
    digits = 0
    for start in range(0, len(denominator_text), 4_000):
        chunk = denominator_text[start : start + 4_000]
        digits = digits * 10 ** len(chunk) + int(chunk)
    assert digits == denominator
    assert ExactRationalView.from_value(ExactRational(0, 1)).numerator == "0"
