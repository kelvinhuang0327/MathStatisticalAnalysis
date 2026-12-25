from __future__ import annotations

import csv
import shutil
import sqlite3
from pathlib import Path

import pytest
from tools import msa_replay_retired_slim
from tools.msa_replay_retired_slim import lineage_states


def _db() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE replay_backfill_execution_lineage ("
        "decision_type TEXT,lottery_type TEXT,strategy_id TEXT,strategy_version TEXT,"
        "execution_version TEXT,replacement_execution_version TEXT)"
    )
    return connection


def _decision(
    connection: sqlite3.Connection,
    kind: str,
    strategy: str,
    execution: str,
    replacement: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO replay_backfill_execution_lineage VALUES(?,?,?,?,?,?)",
        (kind, "POWER_LOTTO", strategy, "v1", execution, replacement),
    )


def test_only_single_edge_retired_execution_is_a_removal_candidate() -> None:
    connection = _db()
    _decision(connection, "ACTIVATE", "single", "new")
    _decision(connection, "SUPERSEDE", "single", "old", "new")
    _decision(connection, "ACTIVATE", "marker", "terminal")
    _decision(
        connection,
        "SUPERSEDE",
        "marker",
        "old",
        f"{msa_replay_retired_slim.RETIRED_EXECUTION_PREFIX}old",
    )
    _decision(connection, "ACTIVATE", "not_replaced", "current")
    _decision(connection, "SUPERSEDE", "not_replaced", "old", "never")
    _decision(connection, "ACTIVATE", "chain", "root")
    _decision(connection, "SUPERSEDE", "chain", "root", "middle")
    _decision(connection, "SUPERSEDE", "chain", "middle", "terminal")
    _decision(connection, "ACTIVATE", "unique", "only")
    _decision(connection, "SUPERSEDE", "unactivated", "old", "new")

    candidates, effective, superseded = lineage_states(connection)

    assert candidates == {
        ("POWER_LOTTO", "single", "v1", "old"),
        ("POWER_LOTTO", "marker", "v1", "old"),
    }
    assert ("POWER_LOTTO", "single", "v1", "new") in effective
    assert ("POWER_LOTTO", "single", "v1", "new") not in candidates
    assert ("POWER_LOTTO", "marker", "v1", "terminal") in effective
    assert ("POWER_LOTTO", "not_replaced", "v1", "old") not in candidates
    assert ("POWER_LOTTO", "chain", "v1", "middle") not in candidates
    assert ("POWER_LOTTO", "chain", "v1", "root") not in candidates
    assert ("POWER_LOTTO", "chain", "v1", "terminal") in effective
    assert ("POWER_LOTTO", "unique", "v1", "only") not in candidates
    assert ("POWER_LOTTO", "unactivated", "v1", "old") not in candidates
    assert superseded[("POWER_LOTTO", "chain", "v1")] == [
        ("root", "middle"),
        ("middle", "terminal"),
    ]


def test_missing_lineage_keeps_every_execution() -> None:
    connection = sqlite3.connect(":memory:")
    candidates, effective, superseded = lineage_states(connection)

    assert candidates == set()
    assert effective == set()
    assert superseded == {}


def test_interrupted_clone_leaves_no_published_output_or_partial_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.sqlite3"
    connection = sqlite3.connect(source)
    connection.execute(
        "CREATE TABLE replay_backfill_cells (cell_identity TEXT PRIMARY KEY, "
        "lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, "
        "execution_version TEXT, payload_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_execution_lineage (decision_type TEXT, "
        "lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, execution_version TEXT, "
        "replacement_execution_version TEXT)"
    )
    connection.commit()
    connection.close()
    output = tmp_path / "result"

    def fail_after_partial_clone(_source: Path, destination: Path) -> None:
        destination.write_bytes(b"partial")
        raise OSError("simulated interruption")

    def allow_test_output(path: Path) -> Path:
        return path

    monkeypatch.setattr(msa_replay_retired_slim, "_require_scratch_output", allow_test_output)
    monkeypatch.setattr(msa_replay_retired_slim, "_clone_apfs", fail_after_partial_clone)
    monkeypatch.setattr(msa_replay_retired_slim.sys, "platform", "darwin")

    with pytest.raises(OSError, match="simulated interruption"):
        msa_replay_retired_slim.slim(source, output, None)

    assert not output.exists()
    assert not list(tmp_path.glob(".result.partial-*"))


def _slim_fixture(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE replay_backfill_cells (cell_identity TEXT PRIMARY KEY, "
        "lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, "
        "execution_version TEXT, payload_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_tickets (ticket_identity TEXT PRIMARY KEY, "
        "cell_identity TEXT REFERENCES replay_backfill_cells(cell_identity), "
        "main_numbers_json TEXT, special_numbers_json TEXT)"
    )
    connection.execute(
        "CREATE TABLE replay_backfill_execution_lineage (decision_type TEXT, "
        "lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, execution_version TEXT, "
        "replacement_execution_version TEXT)"
    )
    connection.executemany(
        "INSERT INTO replay_backfill_execution_lineage VALUES(?,?,?,?,?,?)",
        [
            ("ACTIVATE", "POWER_LOTTO", "method", "v1", "old", None),
            ("SUPERSEDE", "POWER_LOTTO", "method", "v1", "old", "current"),
        ],
    )
    cells = [
        (f"old-{index:04}", "POWER_LOTTO", "method", "v1", "old", "x" * 1024)
        for index in range(1000)
    ]
    cells.append(("current-0000", "POWER_LOTTO", "method", "v1", "current", "live"))
    connection.executemany(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?)", cells
    )
    connection.executemany(
        "INSERT INTO replay_backfill_tickets VALUES(?,?,?,?)",
        [
            (f"ticket-{index:04}", f"old-{index:04}", "[1,2,3]", "[4]")
            for index in range(1000)
        ],
    )
    connection.commit()
    connection.close()


def _allow_scratch_output(path: Path) -> Path:
    return path


def _copy_clone_for_test(origin: Path, target: Path) -> None:
    shutil.copyfile(origin, target)


def test_inventory_counts_strategy_versions_and_execution_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.sqlite3"
    _slim_fixture(source)
    output = tmp_path / "inventory.csv"
    monkeypatch.setattr(
        msa_replay_retired_slim, "_require_scratch_output", _allow_scratch_output
    )

    msa_replay_retired_slim.inventory(source, output)

    with output.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    retired = next(row for row in rows if row["lineage_state"] == "retired")
    active = next(row for row in rows if row["lineage_state"] == "active")
    total = next(row for row in rows if row["lineage_state"] == "all_classified")
    unclassified = next(row for row in rows if row["lineage_state"] == "unclassified")
    assert retired["strategy_version_count"] == "1"
    assert retired["execution_version_count"] == "1"
    assert retired["cell_count"] == "1000"
    assert retired["ticket_count"] == "1000"
    assert int(retired["content_bytes"]) > 0
    assert active["cell_count"] == "1"
    assert active["ticket_count"] == "0"
    assert total["strategy_version_count"] == "1"
    assert total["execution_version_count"] == "2"
    assert total["cell_count"] == "1001"
    assert unclassified["cell_count"] == "0"


def test_default_slim_skips_vacuum_and_flag_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "source.sqlite3"
    _slim_fixture(source)
    monkeypatch.setattr(msa_replay_retired_slim.sys, "platform", "darwin")
    monkeypatch.setattr(
        msa_replay_retired_slim, "_require_scratch_output", _allow_scratch_output
    )
    monkeypatch.setattr(
        msa_replay_retired_slim, "_clone_apfs", _copy_clone_for_test
    )

    retained = tmp_path / "retained"
    assert msa_replay_retired_slim.main(
        ["slim", str(source), "--output", str(retained), "--lottery", "POWER_LOTTO"]
    ) == 0
    output = capsys.readouterr().out
    assert "SPACE_PREFLIGHT_ALGORITHM=" in output
    assert "SPACE_PREFLIGHT_DELETED_CELLS=1000" in output
    retained_connection = sqlite3.connect(retained / "slim.sqlite3")
    assert retained_connection.execute("PRAGMA freelist_count").fetchone()[0] > 0
    assert retained_connection.execute(
        "SELECT COUNT(*) FROM replay_backfill_cells WHERE execution_version='old'"
    ).fetchone()[0] == 0
    assert retained_connection.execute(
        "SELECT COUNT(*) FROM replay_backfill_cells WHERE execution_version='current'"
    ).fetchone()[0] == 1
    retained_connection.close()

    vacuumed = tmp_path / "vacuumed"
    assert msa_replay_retired_slim.main(
        [
            "slim",
            str(source),
            "--output",
            str(vacuumed),
            "--lottery",
            "POWER_LOTTO",
            "--vacuum",
        ]
    ) == 0
    vacuumed_connection = sqlite3.connect(vacuumed / "slim.sqlite3")
    assert vacuumed_connection.execute("PRAGMA freelist_count").fetchone()[0] == 0
    vacuumed_connection.close()
