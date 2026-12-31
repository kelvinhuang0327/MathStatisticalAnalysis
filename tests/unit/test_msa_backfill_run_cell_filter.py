# pyright: reportPrivateUsage=false

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Generator
from typing import cast

import pytest
from tools import msa_backfill_resume as resume


@pytest.fixture
def connection() -> Generator[sqlite3.Connection]:
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE replay_backfill_run_cells ("
        "run_id TEXT NOT NULL, cell_identity TEXT NOT NULL, "
        "PRIMARY KEY(run_id,cell_identity))"
    )
    db.executemany(
        "INSERT INTO replay_backfill_run_cells VALUES (?,?)",
        (
            ("run-a", "cell-a"),
            ("run-b", "cell-a"),
            ("run-c", "unwanted"),
            ("run-d", "quote-'雪😀\\\""),
            ("run-e", sqlite3.Binary(b"blob")),
            ("run-f", "b'blob'"),
        ),
    )
    db.execute("PRAGMA query_only=ON")
    try:
        yield db
    finally:
        db.close()


def _matches(cursor: sqlite3.Cursor, wanted: Collection[str]) -> list[tuple[str, str]]:
    return [(str(run), str(cell)) for run, cell in cursor if str(cell) in wanted]


def test_filtered_rows_match_one_unfiltered_scan_and_preserve_non_text_identity(
    connection: sqlite3.Connection,
) -> None:
    try:
        connection.execute("SELECT value FROM json_each('[]')")
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: json_each":
            raise
        pytest.skip("SQLite JSON extension is unavailable; fallback is tested separately")
    wanted = {"cell-a", "quote-'雪😀\\\"", "b'blob'"}
    baseline = _matches(connection.execute(resume._RUN_CELL_SELECT), wanted)
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    before = connection.total_changes
    filtered = _matches(resume._run_cell_rows(connection, wanted), wanted)
    connection.set_trace_callback(None)

    assert sorted(filtered) == sorted(baseline)
    assert sorted(filtered) == [
        ("run-a", "cell-a"),
        ("run-b", "cell-a"),
        ("run-d", "quote-'雪😀\\\""),
        ("run-e", "b'blob'"),
        ("run-f", "b'blob'"),
    ]
    queries = [sql for sql in statements if sql.startswith(resume._RUN_CELL_SELECT)]
    assert len(queries) == 1
    assert "json_each" in queries[0]
    assert connection.total_changes == before
    assert connection.execute("PRAGMA query_only").fetchone() == (1,)


def test_empty_request_does_not_return_unrelated_rows(connection: sqlite3.Connection) -> None:
    assert list(resume._run_cell_rows(connection, set())) == []


def test_large_filter_uses_single_streaming_fallback(
    connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(resume, "_MAX_RUN_CELL_FILTER_BYTES", 10)
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    wanted = {"cell-a"}
    result = _matches(resume._run_cell_rows(connection, wanted), wanted)
    connection.set_trace_callback(None)
    assert sorted(result) == [("run-a", "cell-a"), ("run-b", "cell-a")]
    assert [sql for sql in statements if sql.startswith(resume._RUN_CELL_SELECT)] == [
        resume._RUN_CELL_SELECT
    ]


def test_sqlite_length_limit_uses_streaming_fallback(connection: sqlite3.Connection) -> None:
    previous = connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 512)
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    try:
        wanted = {"cell-a", "x" * 100}
        result = _matches(resume._run_cell_rows(connection, wanted), wanted)
    finally:
        connection.set_trace_callback(None)
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous)
    assert sorted(result) == [("run-a", "cell-a"), ("run-b", "cell-a")]
    assert [sql for sql in statements if sql.startswith(resume._RUN_CELL_SELECT)] == [
        resume._RUN_CELL_SELECT
    ]


class _FailingJsonConnection:
    def __init__(self, connection: sqlite3.Connection, message: str) -> None:
        self.connection = connection
        self.message = message
        self.statements: list[str] = []

    def getlimit(self, category: int) -> int:
        return self.connection.getlimit(category)

    def execute(self, sql: str, parameters: tuple[str, ...] = ()) -> sqlite3.Cursor:
        self.statements.append(sql)
        if "json_each" in sql:
            raise sqlite3.OperationalError(self.message)
        return self.connection.execute(sql, parameters)


def test_missing_json_extension_falls_back_without_losing_associations(
    connection: sqlite3.Connection,
) -> None:
    wrapped = _FailingJsonConnection(connection, "no such table: json_each")
    wanted = {"cell-a", "b'blob'"}
    result = _matches(resume._run_cell_rows(cast(sqlite3.Connection, wrapped), wanted), wanted)
    assert sorted(result) == [
        ("run-a", "cell-a"),
        ("run-b", "cell-a"),
        ("run-e", "b'blob'"),
        ("run-f", "b'blob'"),
    ]
    assert len(wrapped.statements) == 2
    assert wrapped.statements[-1] == resume._RUN_CELL_SELECT


def test_other_sql_errors_are_not_hidden(connection: sqlite3.Connection) -> None:
    wrapped = _FailingJsonConnection(connection, "database is locked")
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        resume._run_cell_rows(cast(sqlite3.Connection, wrapped), {"cell-a"})
    assert len(wrapped.statements) == 1
