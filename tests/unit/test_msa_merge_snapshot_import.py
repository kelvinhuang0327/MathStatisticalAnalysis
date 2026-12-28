from __future__ import annotations

# pyright: reportPrivateUsage=false
import sqlite3
from contextlib import nullcontext
from pathlib import Path

import pytest
from tools import msa_merge, msa_merge_runtime


def _db(path: Path, rows: tuple[tuple[int, str], ...]) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
        connection.executemany("INSERT INTO sample VALUES (?, ?)", rows)


def _run_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    copier: object | None = None,
) -> tuple[Path, Path, dict[str, object]]:
    source = tmp_path / "source.sqlite3"
    target = tmp_path / "target.sqlite3"
    _db(source, ((2, "new"),))
    _db(target, ((1, "existing"),))
    monkeypatch.setattr(msa_merge, "_MERGE_TABLES", ("sample",))
    def verify_stage_schema(_connection: sqlite3.Connection) -> None:
        return None

    monkeypatch.setattr(msa_merge, "_verify_stage_schema", verify_stage_schema)

    def validate_manifest(
        _connection: sqlite3.Connection, _manifest: object, *, db_sha256: str
    ) -> None:
        return None

    monkeypatch.setattr(msa_merge, "validate_stage_merge_manifest", validate_manifest)
    if copier is not None:
        monkeypatch.setattr(msa_merge, "_copy_stage_rows", copier)
    manifest: dict[str, object] = {
        "manifest_version": 1,
        "table_rows": {"sample": 1},
    }
    with sqlite3.connect(target) as connection:
        connection.execute("BEGIN IMMEDIATE")
        result = msa_merge._import_stage_from_snapshot(
            source,
            target,
            manifest,
            msa_merge.source_database_hash(source),
            {"sample": 1},
            transaction=lambda: nullcontext(connection),
            allow_identical_overlap=False,
        )
    return source, target, result


def test_snapshot_import_derives_target_counts_from_checked_baseline_and_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _source, target, result = _run_import(tmp_path, monkeypatch)

    assert result["source_rows"] == {"sample": 1}
    assert result["target_before_rows"] == {"sample": 1}
    assert result["target_after_rows"] == {"sample": 2}
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT id, value FROM sample ORDER BY id").fetchall() == [
            (1, "existing"),
            (2, "new"),
        ]
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_temp_master WHERE type='trigger'"
        ).fetchone() == (0,)


def test_snapshot_import_rejects_unreported_extra_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def add_extra(
        _source: sqlite3.Connection,
        target: sqlite3.Connection,
        _table: str,
        _identity_map: dict[str, str],
    ) -> tuple[int, int]:
        target.execute("INSERT INTO sample VALUES (2, 'new')")
        target.execute("INSERT INTO sample VALUES (3, 'extra')")
        return 1, 0

    with pytest.raises(ValueError, match="unreported target changes"):
        _run_import(tmp_path, monkeypatch, add_extra)


def test_snapshot_import_rejects_missing_source_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def omit_row(
        _source: sqlite3.Connection,
        _target: sqlite3.Connection,
        _table: str,
        _identity_map: dict[str, str],
    ) -> tuple[int, int]:
        return 0, 0

    with pytest.raises(ValueError, match="source row coverage mismatch"):
        _run_import(tmp_path, monkeypatch, omit_row)


def test_snapshot_import_blocks_deleting_existing_rows_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, target, _result = _run_import(tmp_path, monkeypatch)

    def delete_existing(
        _source: sqlite3.Connection,
        target_connection: sqlite3.Connection,
        _table: str,
        _identity_map: dict[str, str],
    ) -> tuple[int, int]:
        target_connection.execute("DELETE FROM sample WHERE id=1")
        return 0, 1

    monkeypatch.setattr(msa_merge, "_copy_stage_rows", delete_existing)
    with sqlite3.connect(target) as connection:
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.IntegrityError, match="merge cannot change existing rows"):
            msa_merge._import_stage_from_snapshot(
                source,
                target,
                {"table_rows": {"sample": 1}},
                msa_merge.source_database_hash(source),
                {"sample": 2},
                transaction=lambda: nullcontext(connection),
                allow_identical_overlap=True,
            )
        connection.rollback()
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT id FROM sample ORDER BY id").fetchall() == [(1,), (2,)]


def test_snapshot_import_blocks_updating_existing_rows_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, target, _result = _run_import(tmp_path, monkeypatch)

    def update_existing(
        _source: sqlite3.Connection,
        target_connection: sqlite3.Connection,
        _table: str,
        _identity_map: dict[str, str],
    ) -> tuple[int, int]:
        target_connection.execute("UPDATE sample SET value='changed' WHERE id=1")
        return 0, 1

    monkeypatch.setattr(msa_merge, "_copy_stage_rows", update_existing)
    with sqlite3.connect(target) as connection:
        connection.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.IntegrityError, match="merge cannot change existing rows"):
            msa_merge._import_stage_from_snapshot(
                source,
                target,
                {"table_rows": {"sample": 1}},
                msa_merge.source_database_hash(source),
                {"sample": 2},
                transaction=lambda: nullcontext(connection),
                allow_identical_overlap=True,
            )
        connection.rollback()
    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT value FROM sample WHERE id=1").fetchone() == (
            "existing",
        )


def test_post_merge_integrity_rejects_foreign_key_violation(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
        connection.execute(
            "CREATE TABLE child (parent_id INTEGER REFERENCES parent(id))"
        )
        connection.execute("INSERT INTO child VALUES (404)")

    with pytest.raises(ValueError, match="foreign-key violations"):
        msa_merge._verify_target_integrity(target)


def test_post_merge_integrity_rejects_index_that_disagrees_with_table(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    _db(target, tuple((number, f"needle-{number}") for number in range(1, 9)))
    with sqlite3.connect(target) as connection:
        connection.execute("CREATE INDEX sample_value ON sample(value)")
    connection.close()
    content = bytearray(target.read_bytes())
    position = content.rfind(b"needle-7")
    content[position : position + 8] = b"needle-X"
    target.write_bytes(content)

    with pytest.raises(ValueError, match="integrity_check failed"):
        msa_merge._verify_target_integrity(target)


@pytest.mark.parametrize(
    ("available_bytes", "cache_kib"),
    [(4 * 1024**3, 512 * 1024), (1024**3, 128 * 1024)],
)
def test_post_merge_integrity_sets_cache_then_runs_both_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    available_bytes: int,
    cache_kib: int,
) -> None:
    monkeypatch.setattr(msa_merge_runtime, "available_memory_bytes", lambda: available_bytes)
    target = tmp_path / "target.sqlite3"
    _db(target, ((1, "ok"),))
    executed: list[str] = []
    original_readonly = msa_merge._readonly

    class RecordingConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self.connection = connection

        def execute(self, sql: str) -> sqlite3.Cursor:
            executed.append(sql)
            return self.connection.execute(sql)

        def close(self) -> None:
            self.connection.close()

    def recording_readonly(path: Path) -> RecordingConnection:
        return RecordingConnection(original_readonly(path))

    monkeypatch.setattr(msa_merge, "_readonly", recording_readonly)

    msa_merge._verify_target_integrity(target)

    assert executed == [
        f"PRAGMA cache_size=-{cache_kib}",
        "PRAGMA foreign_key_check",
        "PRAGMA integrity_check",
    ]
