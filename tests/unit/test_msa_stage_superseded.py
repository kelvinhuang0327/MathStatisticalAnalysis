from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from tools import msa_stage_superseded as superseded


def make_db(
    path: Path, *, number: int = 1, state: str = "COMPLETE", count: int = 2, execution: str = "a"
) -> None:
    with sqlite3.connect(path) as con:
        con.executescript("""
            CREATE TABLE replay_backfill_cells (
                cell_identity TEXT PRIMARY KEY, lottery_type TEXT, strategy_id TEXT,
                strategy_version TEXT, execution_version TEXT, dataset_identity TEXT,
                target_draw_id TEXT, target_draw_date TEXT, execution_status TEXT,
                result_identity TEXT, attempts INTEGER, payload_json TEXT
            );
            CREATE INDEX cells_lookup ON replay_backfill_cells
                (lottery_type, strategy_id, target_draw_date, target_draw_id);
            CREATE TABLE replay_backfill_tickets (
                cell_identity TEXT, ticket_position INTEGER, main_numbers_json TEXT,
                special_numbers_json TEXT, PRIMARY KEY(cell_identity, ticket_position)
            );
        """)
        for n in range(count):
            con.execute(
                "INSERT INTO replay_backfill_cells VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    str(n), "BIG_LOTTO", "s", "v1", execution, "dataset", str(n), str(n), state,
                    "r", 1,
                    json.dumps({"cell_identity": str(n), "result_identity": "r", "value": 1}),
                ),
            )
            con.execute(
                "INSERT INTO replay_backfill_tickets VALUES (?,?,?,?)",
                (str(n), 0, json.dumps([number, 2, 3]), "[]"),
            )


def make_marker(stage: Path) -> Path:
    marker = stage.parent / "MERGE_PENDING.json"
    marker.write_text(json.dumps({"db_path": str(stage), "db_sha256": superseded.file_hash(stage)}))
    return marker


def allowed(old: Path, marker: Path, audit: Path, batch: list[Path] | None = None) -> bool:
    return superseded.approved(
        old,
        marker,
        old,
        superseded.file_hash(old),
        audit,
        old.parent / "formal.sqlite3",
        batch or [old],
        superseded.file_hash,
    )


def test_full_proof_and_execution_version(tmp_path: Path) -> None:
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    make_db(old)
    make_db(new, execution="b")
    marker = make_marker(old)
    audit = tmp_path / "audit" / "verified.json"
    result = superseded.verify(old, [new], scratch=tmp_path, audit=audit)
    assert (result.total, result.covered, result.execution_version_different) == (2, 2, 2)
    assert allowed(old, marker, audit)
    assert not allowed(old, marker, audit, [old, new])


@pytest.mark.parametrize("change", ["number", "state", "missing"])
def test_mismatched_cell_is_never_recorded(tmp_path: Path, change: str) -> None:
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    make_db(old)
    make_db(
        new,
        number=9 if change == "number" else 1,
        state="FAILED" if change == "state" else "COMPLETE",
        count=1 if change == "missing" else 2,
    )
    make_marker(old)
    audit = tmp_path / "audit" / "verified.json"
    result = superseded.verify(old, [new], scratch=tmp_path, audit=audit)
    assert result.covered < result.total
    assert result.missing
    assert not audit.exists()


@pytest.mark.parametrize(
    ("column", "value"), [("dataset_identity", "other"), ("attempts", 2)]
)
def test_changed_stored_cell_metadata_blocks(
    tmp_path: Path, column: str, value: object
) -> None:
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    make_db(old, count=1)
    make_db(new, count=1)
    with sqlite3.connect(new) as con:
        con.execute(f"UPDATE replay_backfill_cells SET {column}=?", (value,))
    assert superseded.compare(old, [new]).covered == 0


@pytest.mark.parametrize("change", ["old", "new", "missing", "malformed", "old-version"])
def test_stale_or_corrupt_proof_blocks(tmp_path: Path, change: str) -> None:
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    make_db(old)
    make_db(new)
    marker = make_marker(old)
    audit = tmp_path / "audit" / "verified.json"
    superseded.verify(old, [new], scratch=tmp_path, audit=audit)
    assert allowed(old, marker, audit)
    if change == "missing":
        new.rename(new.with_suffix(".moved"))
    elif change == "malformed":
        audit.write_text("{broken")
    elif change == "old-version":
        audit.write_text(json.dumps({"format_version": 1, "entries": []}))
    else:
        with sqlite3.connect(old if change == "old" else new) as con:
            con.execute(
                "UPDATE replay_backfill_tickets SET main_numbers_json='[7]' WHERE cell_identity='0'"
            )
    assert not allowed(old, marker, audit)


def test_old_proof_version_is_rejected_then_reverified(tmp_path: Path) -> None:
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    make_db(old)
    make_db(new)
    marker = make_marker(old)
    audit = tmp_path / "audit" / "verified.json"
    superseded.verify(old, [new], scratch=tmp_path, audit=audit)
    entries = json.loads(audit.read_text())["entries"]
    audit.write_text(json.dumps({"format_version": 1, "entries": entries}))
    assert not allowed(old, marker, audit)
    superseded.verify(old, [new], scratch=tmp_path, audit=audit)
    assert allowed(old, marker, audit)


def test_direct_cycle_is_rejected(tmp_path: Path) -> None:
    a_dir, b_dir = tmp_path / "a", tmp_path / "b"
    a_dir.mkdir()
    b_dir.mkdir()
    a, b = a_dir / "stage.db", b_dir / "stage.db"
    make_db(a)
    make_db(b)
    make_marker(a)
    make_marker(b)
    audit = tmp_path / "audit" / "verified.json"
    superseded.verify(a, [b], scratch=tmp_path, audit=audit)
    with pytest.raises(ValueError, match="circular"):
        superseded.verify(b, [a], scratch=tmp_path, audit=audit)


def test_delete_guard_requires_proof_and_checks_batch(tmp_path: Path) -> None:
    from tools import msa_delete

    guard = msa_delete._merge_pending_guard  # pyright: ignore[reportPrivateUsage]
    scratch = tmp_path / ".task-data" / "_scratch"
    old_dir, new_dir = scratch / "old", scratch / "new"
    old_dir.mkdir(parents=True)
    new_dir.mkdir()
    old, new = old_dir / "stage.db", new_dir / "stage.db"
    make_db(old)
    make_db(new)
    make_marker(old)
    audit = scratch / "merge_pending_audit" / "superseded_verified.json"
    legacy = audit.with_name("merged_verified.json")
    assert guard(old, scratch, legacy)[0] is not None
    superseded.verify(old, [new], scratch=scratch, audit=audit)
    assert guard(old, scratch, legacy)[0] is None
    assert guard(old, scratch, legacy, batch=[old, new])[0] is not None
    assert guard(old, scratch, legacy, files_only_preview=True)[0] is not None
    with sqlite3.connect(new) as con:
        con.execute("UPDATE replay_backfill_tickets SET main_numbers_json='[7]'")
    assert guard(old, scratch, legacy)[0] is not None


def test_formal_source_is_rechecked_instead_of_whole_file_hash(tmp_path: Path) -> None:
    old, formal = tmp_path / "old.db", tmp_path / "formal.db"
    make_db(old)
    make_db(formal)
    marker = make_marker(old)
    audit = tmp_path / "audit" / "verified.json"
    superseded.verify(old, [formal], scratch=tmp_path, formal=formal, audit=audit)
    check = lambda: superseded.approved(  # noqa: E731
        old, marker, old, superseded.file_hash(old), audit, formal, [old], superseded.file_hash
    )
    assert check()
    with sqlite3.connect(formal) as con:
        con.execute("CREATE TABLE unrelated (x INTEGER)")
    assert check()
    with sqlite3.connect(formal) as con:
        con.execute(
            "UPDATE replay_backfill_tickets SET main_numbers_json='[7]' WHERE cell_identity='0'"
        )
    assert not check()


def test_union_and_ticket_order_and_draw_date_comparison(tmp_path: Path) -> None:
    old, first, second = (tmp_path / name for name in ("old.db", "first.db", "second.db"))
    make_db(old)
    make_db(first, count=1)
    make_db(second)
    with sqlite3.connect(second) as con:
        con.execute("DELETE FROM replay_backfill_tickets WHERE cell_identity='0'")
        con.execute("DELETE FROM replay_backfill_cells WHERE cell_identity='0'")
        con.execute("UPDATE replay_backfill_cells SET target_draw_date='different'")
    result = superseded.compare(old, [first, second])
    assert (result.total, result.covered) == (2, 1)
    with sqlite3.connect(second) as con:
        con.execute("UPDATE replay_backfill_tickets SET main_numbers_json='[3,2,1]'")
    assert superseded.compare(old, [first, second]).covered == 1


def test_payload_bytes_required_for_same_identity(tmp_path: Path) -> None:
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    make_db(old)
    make_db(new)
    with sqlite3.connect(new) as con:
        con.execute("UPDATE replay_backfill_cells SET payload_json=payload_json || ' '")
    result = superseded.compare(old, [new])
    assert result.covered == 0


def test_compare_refuses_cell_after_authorized_draw_endpoint(tmp_path: Path) -> None:
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    make_db(old, count=1)
    make_db(new, count=1)
    with sqlite3.connect(old) as con:
        con.execute("UPDATE replay_backfill_cells SET target_draw_id='115000012'")
    with pytest.raises(ValueError, match="authorized draw endpoint"):
        superseded.compare(old, [new])


def test_changed_identity_payload_ignores_only_identity_keys(tmp_path: Path) -> None:
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    make_db(old)
    make_db(new)
    with sqlite3.connect(old) as con:
        con.execute(
            "UPDATE replay_backfill_cells SET cell_identity='old-id' WHERE cell_identity='0'"
        )
        con.execute(
            "UPDATE replay_backfill_tickets SET cell_identity='old-id' WHERE cell_identity='0'"
        )
        con.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity='old-id'",
            (json.dumps({"cell_identity": "old-id", "result_identity": "old-result", "value": 1}),),
        )
    with sqlite3.connect(new) as con:
        con.execute(
            "UPDATE replay_backfill_cells SET cell_identity='new-id' WHERE cell_identity='0'"
        )
        con.execute(
            "UPDATE replay_backfill_tickets SET cell_identity='new-id' WHERE cell_identity='0'"
        )
        con.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity='new-id'",
            (json.dumps({"cell_identity": "new-id", "result_identity": "new-result", "value": 1}),),
        )
    result = superseded.compare(old, [new])
    assert result.covered == result.total
    assert result.same_identity_payload_bytes == 1
    assert result.changed_identity_payload_equivalent == 1
    with sqlite3.connect(new) as con:
        con.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity='new-id'",
            (json.dumps({"cell_identity": "new-id", "result_identity": "new-result", "value": 2}),),
        )
    assert superseded.compare(old, [new]).covered == 1


@pytest.mark.parametrize(
    ("field", "old_value", "new_value"),
    [("hit_count", 4, 5), ("draw_numbers", [1, 2, 3], [1, 2, 4])],
)
def test_changed_identity_hit_or_draw_payload_blocks(
    tmp_path: Path, field: str, old_value: object, new_value: object
) -> None:
    old, new = tmp_path / "old.db", tmp_path / "new.db"
    make_db(old, count=1)
    make_db(new, count=1)
    old_payload = {"cell_identity": "old", "result_identity": "old-result", field: old_value}
    new_payload = {"cell_identity": "new", "result_identity": "new-result", field: new_value}
    with sqlite3.connect(old) as con:
        con.execute(
            "UPDATE replay_backfill_cells SET cell_identity='old' WHERE cell_identity='0'"
        )
        con.execute(
            "UPDATE replay_backfill_tickets SET cell_identity='old' WHERE cell_identity='0'"
        )
        con.execute("UPDATE replay_backfill_cells SET payload_json=?", (json.dumps(old_payload),))
    with sqlite3.connect(new) as con:
        con.execute(
            "UPDATE replay_backfill_cells SET cell_identity='new' WHERE cell_identity='0'"
        )
        con.execute(
            "UPDATE replay_backfill_tickets SET cell_identity='new' WHERE cell_identity='0'"
        )
        con.execute("UPDATE replay_backfill_cells SET payload_json=?", (json.dumps(new_payload),))
    assert superseded.compare(old, [new]).covered == 0


def test_distinct_marker_database_does_not_hide_changed_old_file(tmp_path: Path) -> None:
    old, marker_db, replacement = (tmp_path / name for name in ("old.db", "marker.db", "new.db"))
    make_db(old)
    make_db(marker_db)
    make_db(replacement)
    marker = make_marker(marker_db)
    audit = tmp_path / "audit" / "verified.json"
    superseded.verify(old, [replacement], scratch=tmp_path, audit=audit)
    check = lambda: superseded.approved(  # noqa: E731
        old,
        marker,
        marker_db,
        superseded.file_hash(marker_db),
        audit,
        tmp_path / "formal.db",
        [old],
        superseded.file_hash,
    )
    assert check()
    with sqlite3.connect(old) as con:
        con.execute(
            "UPDATE replay_backfill_tickets SET main_numbers_json='[7]' WHERE cell_identity='0'"
        )
    assert not check()


def test_batch_reuses_replacement_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools import msa_delete

    scratch = tmp_path / ".task-data" / "_scratch"
    first_dir, second_dir, new_dir = (scratch / name for name in ("first", "second", "new"))
    for directory in (first_dir, second_dir, new_dir):
        directory.mkdir(parents=True)
    first, second, new = (folder / "stage.db" for folder in (first_dir, second_dir, new_dir))
    for db in (first, second, new):
        make_db(db)
    make_marker(first)
    make_marker(second)
    audit = scratch / "merge_pending_audit" / "superseded_verified.json"
    superseded.verify(first, [new], scratch=scratch, audit=audit)
    superseded.verify(second, [new], scratch=scratch, audit=audit)
    original = superseded.file_hash
    calls: list[Path] = []

    def counted(p: Path) -> str:
        calls.append(p)
        return original(p)

    monkeypatch.setattr(superseded, "file_hash", counted)
    cache: dict[Path, tuple[tuple[int, ...], str]] = {}
    guard = msa_delete._merge_pending_guard  # pyright: ignore[reportPrivateUsage]
    legacy = audit.with_name("merged_verified.json")
    assert guard(first, scratch, legacy, batch=[first, second], hash_cache=cache)[0] is None
    assert guard(second, scratch, legacy, batch=[first, second], hash_cache=cache)[0] is None
    assert calls.count(new) == 1


def test_execution_rechecks_replacement_after_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import os

    from tests.unit import test_msa_delete as helpers

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    context = helpers._context(tmp_path)  # pyright: ignore[reportPrivateUsage]
    scratch = context.repo / ".task-data/_scratch"
    old_dir, new_dir = scratch / "old", scratch / "new"
    old_dir.mkdir(parents=True)
    new_dir.mkdir()
    old, new = old_dir / "stage.db", new_dir / "stage.db"
    make_db(old)
    make_db(new)
    make_marker(old)
    audit = scratch / "merge_pending_audit" / "superseded_verified.json"
    superseded.verify(old, [new], scratch=scratch, audit=audit)
    helpers._age_merge_pending_folder(old_dir)  # pyright: ignore[reportPrivateUsage]

    class ChangedInput(helpers.FakeInput):
        def readline(self, size: int = -1) -> str:
            with sqlite3.connect(new) as con:
                con.execute("UPDATE replay_backfill_tickets SET main_numbers_json='[7]'")
            return super().readline(size)

    output = io.StringIO()
    result = context.manager().run(
        str(old), execute=True, stdin=ChangedInput("y\n", interactive=True), stdout=output
    )
    assert result == 1
    assert old.exists()
    assert "含待合併暫存庫" in output.getvalue()
    assert helpers._log_records(context)[-1]["result"] == "BLOCKED_ON_RECHECK"  # pyright: ignore[reportPrivateUsage]


def test_concurrent_verifiers_preserve_both_records(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    first_dir, second_dir, new_dir = (tmp_path / name for name in ("a", "b", "replacement"))
    for directory in (first_dir, second_dir, new_dir):
        directory.mkdir()
    first, second, new = (folder / "stage.db" for folder in (first_dir, second_dir, new_dir))
    for db in (first, second, new):
        make_db(db)
    make_marker(first)
    make_marker(second)
    audit = tmp_path / "audit" / "verified.json"
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(superseded.verify, old, [new], scratch=tmp_path, audit=audit)
            for old in (first, second)
        ]
        for future in futures:
            assert future.result().covered == 2
    entries = json.loads(audit.read_text())["entries"]
    assert {entry["stage_db"] for entry in entries} == {str(first), str(second)}


def test_rechecks_proof_after_final_protection_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import os

    from tests.unit import test_msa_delete as helpers

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    context = helpers._context(tmp_path)  # pyright: ignore[reportPrivateUsage]
    scratch = context.repo / ".task-data/_scratch"
    old_dir, new_dir = scratch / "old", scratch / "new"
    old_dir.mkdir(parents=True)
    new_dir.mkdir()
    old, new = old_dir / "stage.db", new_dir / "stage.db"
    make_db(old)
    make_db(new)
    make_marker(old)
    superseded.verify(
        old, [new], scratch=scratch, audit=scratch / "merge_pending_audit/superseded_verified.json"
    )
    helpers._age_merge_pending_folder(old_dir)  # pyright: ignore[reportPrivateUsage]
    manager = context.manager()
    original = manager._collect_protections  # pyright: ignore[reportPrivateUsage]
    calls = 0

    def change_during_scan(target: Path | None = None):
        nonlocal calls
        result = original(target)
        calls += 1
        if calls == 2:
            with sqlite3.connect(new) as con:
                con.execute("UPDATE replay_backfill_tickets SET main_numbers_json='[7]'")
        return result

    monkeypatch.setattr(manager, "_collect_protections", change_during_scan)
    output = io.StringIO()
    result = manager.run(
        str(old), execute=True, stdin=helpers.FakeInput("y\n", interactive=True), stdout=output
    )
    assert calls >= 2
    assert result == 1
    assert old.exists()
    assert "接替證明在執行前失效" in output.getvalue()


def test_withdraw_matches_expected_proof_and_preserves_others(tmp_path: Path) -> None:
    a_dir, b_dir, source_dir = (tmp_path / name for name in ("a", "b", "source"))
    for directory in (a_dir, b_dir, source_dir):
        directory.mkdir()
    a, b, source = (directory / "stage.db" for directory in (a_dir, b_dir, source_dir))
    for db in (a, b, source):
        make_db(db)
    make_marker(a)
    make_marker(b)
    audit = tmp_path / "audit" / "verified.json"
    superseded.verify(a, [source], scratch=tmp_path, audit=audit)
    superseded.verify(b, [source], scratch=tmp_path, audit=audit)
    with pytest.raises(ValueError, match="does not hash the formal database"):
        superseded.withdraw_proof(a, source, audit=audit, formal=source)
    with pytest.raises(ValueError, match="does not match"):
        superseded.withdraw_proof(a, b, audit=audit)
    superseded.withdraw_proof(a, source, audit=audit)
    entries = json.loads(audit.read_text())["entries"]
    assert [entry["stage_db"] for entry in entries] == [str(b)]


def test_batch_reuses_hash_when_replacement_is_also_a_marker_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import msa_delete

    scratch = tmp_path / ".task-data/_scratch"
    a_dir, c_dir, b_dir = (scratch / name for name in ("a", "c", "b"))
    for directory in (a_dir, c_dir, b_dir):
        directory.mkdir(parents=True)
    a, c, b = (directory / "stage.db" for directory in (a_dir, c_dir, b_dir))
    for db in (a, b, c):
        make_db(db)
    make_marker(a)
    marker_c = c_dir / "MERGE_PENDING.json"
    marker_c.write_text(json.dumps({"db_path": str(b), "db_sha256": superseded.file_hash(b)}))
    audit = scratch / "merge_pending_audit/superseded_verified.json"
    superseded.verify(a, [b], scratch=scratch, audit=audit)
    superseded.verify(c, [b], scratch=scratch, audit=audit)
    proof_hash = superseded.file_hash
    marker_hash = msa_delete._sha256_file  # pyright: ignore[reportPrivateUsage]
    reads: list[Path] = []

    def count_proof(p: Path) -> str:
        reads.append(p)
        return proof_hash(p)

    def count_marker(p: Path) -> str:
        reads.append(p)
        return marker_hash(p)

    monkeypatch.setattr(superseded, "file_hash", count_proof)
    monkeypatch.setattr(msa_delete, "_sha256_file", count_marker)
    cache: dict[Path, tuple[tuple[int, ...], str]] = {}
    guard = msa_delete._merge_pending_guard  # pyright: ignore[reportPrivateUsage]
    legacy = audit.with_name("merged_verified.json")
    assert guard(a, scratch, legacy, batch=[a, c], hash_cache=cache)[0] is None
    assert guard(c, scratch, legacy, batch=[a, c], hash_cache=cache)[0] is None
    assert reads.count(b) == 1
