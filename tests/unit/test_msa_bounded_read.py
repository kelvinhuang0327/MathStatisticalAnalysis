from __future__ import annotations

import csv
import io
import json
import sqlite3
from pathlib import Path
from typing import cast

import pytest
from tools import msa_bounded_read
from tools.msa_bounded_read import Summary, inspect_file

from lottolab.application.holdout.promotion import selection_upper_bound

END = 115000011


def _run(path: Path, *, draw_field: str | None = None) -> tuple[str, Summary]:
    output = io.StringIO()
    summary = inspect_file(
        path, lottery="BIG_LOTTO", end=END, draw_field=draw_field, grep="needle",
        limit=20, columns=None, table=None, output=output,
    )
    return output.getvalue(), summary


@pytest.mark.parametrize("suffix", ["jsonl", "json", "csv", "tsv"])
def test_supported_text_formats_filter_before_grep(tmp_path: Path, suffix: str) -> None:
    rows = [
        {"target_draw_id": "96000001", "text": "needle old"},
        {"target_draw_id": 115000012, "text": "needle secret 115000012"},
        {"target_draw_id": 115000010, "text": "other"},
    ]
    path = tmp_path / f"rows.{suffix}"
    if suffix == "jsonl":
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    elif suffix == "json":
        path.write_text(json.dumps(rows), encoding="utf-8")
    else:
        with path.open("w", encoding="utf-8", newline="") as stream:
            delimiter = "," if suffix == "csv" else "\t"
            writer = csv.DictWriter(stream, fieldnames=rows[0], delimiter=delimiter)
            writer.writeheader()
            writer.writerows(rows)
    rendered, summary = _run(path)
    assert "needle old" in rendered
    assert "115000012" not in rendered
    assert (summary.visible, summary.hidden, summary.unknown) == (2, 1, 0)


def test_nested_draw_and_unknown_or_mismatched_rows_are_suppressed(tmp_path: Path) -> None:
    path = tmp_path / "rows.jsonl"
    path.write_text("\n".join([
        json.dumps({"target_draw_id": "115000012", "note": "needle secret"}),
        json.dumps({"meta": {"target": 115000013}, "note": "needle nested secret"}),
        json.dumps({"note": "needle missing draw"}),
        "{malformed secret 115000099",
        json.dumps({"lottery_type": "DAILY_539", "target": 1, "note": "needle mismatch"}),
        json.dumps({"target": "96000001", "note": "needle ROC period"}),
    ]) + "\n", encoding="utf-8")
    rendered, summary = _run(path)
    assert "115000012" not in rendered
    assert "115000013" not in rendered
    assert "115000099" not in rendered
    assert "needle ROC period" in rendered
    assert "needle missing draw" not in rendered
    assert "needle mismatch" not in rendered
    assert (summary.visible, summary.hidden, summary.unknown) == (1, 2, 3)


def test_sqlite_is_read_only_and_does_not_create_sidecars(tmp_path: Path) -> None:
    path = tmp_path / "rows.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE records (target_draw_id, text)")
        connection.executemany(
            "INSERT INTO records VALUES (?, ?)",
            [(115000012, "needle secret"), (7, "needle safe")],
        )
    before = path.stat()
    rendered, summary = _run(path)
    after = path.stat()
    assert "115000012" not in rendered
    assert "needle safe" in rendered
    assert (summary.visible, summary.hidden, summary.unknown) == (1, 1, 0)
    before_fingerprint = (before.st_size, before.st_mtime_ns, before.st_ino)
    after_fingerprint = (after.st_size, after.st_mtime_ns, after.st_ino)
    assert before_fingerprint == after_fingerprint
    assert not list(tmp_path.glob("rows.sqlite-*"))


def test_summary_redacts_future_draw_number_in_filename(tmp_path: Path) -> None:
    path = tmp_path / "history-115000012.jsonl"
    path.write_text(json.dumps({"target": 1, "text": "needle"}), encoding="utf-8")
    rendered, _ = _run(path)
    assert "115000012" not in rendered
    assert "[future-draw-hidden]" in rendered


def test_sqlite_projection_never_reads_score_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "rows.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE records (target_draw_id, ticket, score)")
        connection.executemany("INSERT INTO records VALUES (?, ?, ?)", [
            (END, "safe ticket", "private score"), (END + 1, "future ticket", "future score"),
        ])
    reads: list[tuple[str | None, str | None]] = []
    original = sqlite3.connect

    def connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        connection = cast(sqlite3.Connection, original(*args, **kwargs))  # type: ignore[arg-type]
        def authorizer(action: int, table: str | None, column: str | None,
                       _db: str | None, _source: str | None) -> int:
            if action == sqlite3.SQLITE_READ:
                reads.append((table, column))
            return sqlite3.SQLITE_OK
        connection.set_authorizer(authorizer)
        return connection

    monkeypatch.setattr(msa_bounded_read.sqlite3, "connect", connect)
    output = io.StringIO()
    summary = inspect_file(path, lottery="BIG_LOTTO", end=END, draw_field=None, grep=None,
                           limit=20, columns=["ticket"], table=None, output=output)
    assert ("records", "ticket") in reads
    assert ("records", "score") not in reads
    assert "safe ticket" in output.getvalue()
    assert "future ticket" not in output.getvalue()
    assert summary == Summary(1, 1, 0)


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539", "POWER_LOTTO"])
def test_sqlite_never_fetches_future_payload_including_text_draws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lottery: str,
) -> None:
    end = selection_upper_bound(lottery)
    path = tmp_path / "rows.sqlite"
    original = sqlite3.connect
    fetched: list[int] = []

    def track(draw: object, value: str) -> str:
        fetched.append(int(str(draw)))
        return value

    with original(path) as connection:
        connection.create_function("track", 2, track, deterministic=True)
        connection.execute("CREATE TABLE records (draw_id, value, payload GENERATED ALWAYS AS "
                           "(track(draw_id, value)) VIRTUAL)")
        connection.executemany("INSERT INTO records (draw_id, value) VALUES (?, ?)", [
            (end, "end"), (end + 1, "future"), (str(end), "text end"),
            (str(end + 1), "text future"),
        ])
    fetched.clear()

    def connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        connection = cast(sqlite3.Connection, original(*args, **kwargs))  # type: ignore[arg-type]
        connection.create_function("track", 2, track, deterministic=True)
        return connection

    monkeypatch.setattr(msa_bounded_read.sqlite3, "connect", connect)
    output = io.StringIO()
    summary = inspect_file(path, lottery=lottery, end=end, draw_field=None, grep=None,
                           limit=20, columns=["payload"], table=None, output=output)
    assert fetched == [end, end]
    assert summary == Summary(2, 2, 0)
    assert '"text end"' in output.getvalue()
    assert "future" not in output.getvalue()


def test_sqlite_without_rowid_composite_primary_key_and_unusable_identity(tmp_path: Path) -> None:
    path = tmp_path / "keys.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE records (a TEXT, b INTEGER, draw_id, ticket, "
                           "PRIMARY KEY (a, b)) WITHOUT ROWID")
        connection.executemany("INSERT INTO records VALUES (?, ?, ?, ?)", [
            ("a", 1, END, "safe"), ("a", 2, END + 1, "secret"),
        ])
    output = io.StringIO()
    summary = inspect_file(path, lottery="BIG_LOTTO", end=END, draw_field=None, grep=None,
                           limit=20, columns=["ticket"], table=None, output=output)
    assert summary == Summary(1, 1, 0)
    assert "secret" not in output.getvalue()
    path = tmp_path / "no-identity.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE records (rowid, _rowid_, oid, draw_id, ticket)")
    with pytest.raises(ValueError, match="no usable row identity"):
        inspect_file(path, lottery="BIG_LOTTO", end=END, draw_field=None, grep=None,
                     limit=20, columns=["ticket"], table=None, output=io.StringIO())


@pytest.mark.parametrize("suffix", ["json", "sqlite"])
def test_metadata_only_whitelist_and_unknown_rows(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"metadata.{suffix}"
    rows = [
        {"path": "old.db", "cls": "C", "size": 12, "score": "private score",
         "numbers": "private numbers", "draw_id": END},
        {"path": "no-draw.db", "cls": "C", "size": 20, "score": "secret"},
        {"path": "future.db", "cls": "C", "size": 30, "draw_id": END + 1},
    ]
    if suffix == "json":
        path.write_text(json.dumps(rows), encoding="utf-8")
    else:
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE records (path, cls, size, score, numbers, draw_id)")
            connection.executemany("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?)", [
                tuple(row.get(key) for key in
            ("path", "cls", "size", "score", "numbers", "draw_id"))
                for row in rows
            ])
    output = io.StringIO()
    summary = inspect_file(path, lottery="BIG_LOTTO", end=END, draw_field=None, grep=None,
                           limit=20, columns=None, table=None, output=output, metadata_only=True)
    lines = output.getvalue().splitlines()
    objects = [json.loads(line) for line in lines[:-1]]
    assert objects == [{"cls": "C", "path": "old.db", "size": 12},
                       {"cls": "C", "path": "no-draw.db", "size": 20},
                       {"cls": "C", "path": "future.db", "size": 30}]
    assert summary == Summary(3, 0, 0)
    assert "score" not in output.getvalue()
    assert "numbers" not in output.getvalue()
    assert str(END + 1) not in output.getvalue()


def test_metadata_cli_limits_columns_and_never_prints_malformed_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "metadata.jsonl"
    path.write_text('\n'.join([
        json.dumps({"path": "safe.db", "cls": "C", "score": "private score",
                    "draw_id": END, "status": {"numbers": "secret"}}),
        '{"score": "malformed secret",',
    ]), encoding="utf-8")
    assert msa_bounded_read.main([str(path), "--lottery", "BIG_LOTTO", "--metadata-only",
                                  "--columns", "path,score,status", "--limit", "20"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out.splitlines()[0]) == {"path": "safe.db"}
    assert "secret" not in output.out + output.err
    assert "score" not in output.out + output.err
    assert str(END + 1) not in output.out + output.err


def test_sqlite_projected_unknown_rows_do_not_read_requested_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "rows.sqlite"
    original = sqlite3.connect
    accessed: list[str] = []

    def track(value: str) -> str:
        accessed.append(value)
        return value

    with original(path) as connection:
        connection.create_function("track", 1, track, deterministic=True)
        connection.execute("CREATE TABLE records (draw_id, lottery, value, "
                           "payload GENERATED ALWAYS AS (track(value)) VIRTUAL)")
        connection.executemany("INSERT INTO records (draw_id, lottery, value) VALUES (?, ?, ?)", [
            (END, "BIG_LOTTO", "safe"), ("bad", "BIG_LOTTO", "bad draw"),
            (END, "DAILY_539", "wrong game"),
        ])
    accessed.clear()

    def connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        connection = cast(sqlite3.Connection, original(*args, **kwargs))  # type: ignore[arg-type]
        connection.create_function("track", 1, track, deterministic=True)
        return connection

    monkeypatch.setattr(msa_bounded_read.sqlite3, "connect", connect)
    output = io.StringIO()
    summary = inspect_file(path, lottery="BIG_LOTTO", end=END, draw_field=None, grep=None,
                           limit=20, columns=["payload"], table=None, output=output)
    assert summary == Summary(1, 0, 2)
    assert accessed == ["safe"]
    assert "bad draw" not in output.getvalue()
    assert "wrong game" not in output.getvalue()
