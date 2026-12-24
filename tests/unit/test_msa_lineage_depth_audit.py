# pyright: reportPrivateUsage=false
"""Read-only report of counted versions that are shorter than another stored one."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path

import pytest
import tools.msa_lineage_depth_audit as audit

from lottolab.application.holdout import promotion
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionLineageDecision,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    record_execution_lineage_decision,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)

# Columns that hold what was drawn, what was picked, or how it scored.
_RESULT_COLUMNS = {"payload_json", "result_identity"}


@pytest.fixture(autouse=True)
def synthetic_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        promotion,
        "load_boundaries",
        lambda: {"DAILY_539": {"selection_end": "115000102"}},
    )


def _seed(
    connection: sqlite3.Connection,
    strategy_id: str,
    execution_version: str,
    created_at: str,
    draws: Sequence[int],
) -> None:
    run_id = f"run-{strategy_id}-{execution_version}"
    targets = [str(115000000 + draw) for draw in draws]
    manifest = {
        "run_id": run_id,
        "lottery_type": "DAILY_539",
        "target_draw_ids": targets,
        "strategies": [
            {
                "strategy_id": strategy_id,
                "strategy_version": "v1",
                "execution_version": execution_version,
            }
        ],
    }
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
        "VALUES(?,?,?,?)",
        (run_id, json.dumps(manifest, separators=(",", ":")), len(targets), created_at),
    )
    for target in targets:
        identity = f"cell:{run_id}:{target}"
        connection.execute(
            "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
            "strategy_version,execution_version,dataset_identity,target_draw_id,"
            "target_draw_date,execution_status,result_identity,payload_json,attempts) "
            "VALUES(?,'DAILY_539',?,'v1',?,?,?,'2026-01-01','COMPLETE',?,'{}',1)",
            (identity, strategy_id, execution_version, run_id, target, identity),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
            (run_id, identity),
        )


def _activate(connection: sqlite3.Connection, strategy_id: str, execution_version: str) -> None:
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    record_execution_lineage_decision(
        connection,
        ExecutionLineageDecision(
            decision_id=f"activate-{strategy_id}",
            decision_type="ACTIVATE",
            lottery_type="DAILY_539",
            strategy_id=strategy_id,
            strategy_version="v1",
            execution_version=execution_version,
            replacement_execution_version=None,
            decision_actor="test-owner",
            decision_basis="test chain root",
            source_locator="test",
            source_sha256="0" * 64,
            source_timestamp="2026-01-01T00:00:00Z",
        ),
    )
    connection.commit()


def _database(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    for install in (install_cell_lineage_schema, install_execution_lineage_schema):
        connection.execute("BEGIN IMMEDIATE")
        assert install(connection)
        connection.commit()
    # Counted version shorter than an older stored one.
    _seed(connection, "cut", "full", "2026-01-01T00:00:00Z", (1, 2, 3))
    _seed(connection, "cut", "short", "2026-02-01T00:00:00Z", (3,))
    _activate(connection, "cut", "short")
    # Draw 103 is after the selection end: it must not make "later" look longer.
    _seed(connection, "kept", "full", "2026-01-01T00:00:00Z", (1, 2))
    _seed(connection, "kept", "later", "2026-02-01T00:00:00Z", (2, 103))
    _activate(connection, "kept", "full")
    # No decision yet: the planner would take the newest, shorter version.
    _seed(connection, "open", "full", "2026-01-01T00:00:00Z", (1, 2, 3))
    _seed(connection, "open", "short", "2026-02-01T00:00:00Z", (3,))
    # No decision yet, and the newest version is the longest.
    _seed(connection, "grow", "short", "2026-01-01T00:00:00Z", (1,))
    _seed(connection, "grow", "full", "2026-02-01T00:00:00Z", (1, 2))
    connection.commit()
    connection.close()


def test_audit_lists_both_kinds_without_reading_results_or_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "replay.sqlite3"
    _database(database)
    before = database.read_bytes()
    read: set[str] = set()
    real_connect = sqlite3.connect

    def authorize(action: int, table: str | None, column: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_READ and column:
            read.add(column)
            if column in _RESULT_COLUMNS or table == "replay_backfill_tickets":
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def connect(target: str, *, uri: bool) -> sqlite3.Connection:
        connection = real_connect(target, uri=uri)
        connection.set_authorizer(authorize)
        return connection

    monkeypatch.setattr(audit.sqlite3, "connect", connect)
    output = tmp_path / "audit.json"

    assert audit.main([str(database), "--json", str(output)]) == 0

    report = json.loads(output.read_text(encoding="utf-8"))
    assert [
        (item["strategy_id"], item["execution_version"], item["periods"], item["longest_periods"])
        for item in report["effective_shorter"]
    ] == [("cut", "short", 1, 3)]
    assert report["effective_shorter"][0]["longer_versions"] == [
        {"execution_version": "full", "periods": 3, "missing_from_chosen": 2, "retired": False}
    ]
    assert report["effective_shorter"][0]["ranking_withheld_reason"] == (
        "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"
    )
    assert [
        (item["strategy_id"], item["execution_version"], item["periods"], item["longest_periods"])
        for item in report["undecided_shorter"]
    ] == [("open", "short", 1, 3)]
    assert "target_draw_id" in read
    assert not read & _RESULT_COLUMNS
    assert database.read_bytes() == before


def test_audit_can_restrict_to_one_lottery_type(tmp_path: Path) -> None:
    database = tmp_path / "replay.sqlite3"
    _database(database)
    output = tmp_path / "big-lotto-audit.json"

    assert audit.main([str(database), "--json", str(output), "--lottery-type", "BIG_LOTTO"]) == 0

    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["selection_end"] == {}
    assert report["multi_version_cohorts"] == 0
    assert report["effective_shorter"] == []
    assert report["undecided_shorter"] == []


def test_audit_effective_only_skips_undecided_cohorts(tmp_path: Path) -> None:
    database = tmp_path / "replay.sqlite3"
    _database(database)
    output = tmp_path / "effective-only.json"

    assert audit.main(
        [str(database), "--json", str(output), "--lottery-type", "DAILY_539", "--effective-only"]
    ) == 0

    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["effective_only"] is True
    assert [item["strategy_id"] for item in report["effective_shorter"]] == ["cut"]
    assert report["undecided_shorter"] == []


def test_audit_count_only_matches_detail_counts(tmp_path: Path) -> None:
    database = tmp_path / "replay.sqlite3"
    _database(database)
    detailed_output = tmp_path / "detailed.json"
    count_output = tmp_path / "count-only.json"

    assert audit.main(
        [str(database), "--json", str(detailed_output), "--lottery-type", "DAILY_539"]
    ) == 0
    assert audit.main(
        [
            str(database),
            "--json",
            str(count_output),
            "--lottery-type",
            "DAILY_539",
            "--count-only",
        ]
    ) == 0

    detailed = json.loads(detailed_output.read_text(encoding="utf-8"))
    counted = json.loads(count_output.read_text(encoding="utf-8"))
    assert counted["count_only"] is True
    for section in ("effective_shorter", "undecided_shorter"):
        detail_counts = {
            (item["strategy_id"], item["execution_version"]): (
                item["periods"],
                item["longest_periods"],
                [
                    (entry["execution_version"], entry["periods"])
                    for entry in item["longer_versions"]
                ],
            )
            for item in detailed[section]
        }
        count_counts = {
            (item["strategy_id"], item["execution_version"]): (
                item["periods"],
                item["longest_periods"],
                [
                    (entry["execution_version"], entry["periods"])
                    for entry in item["longer_versions"]
                ],
            )
            for item in counted[section]
        }
        assert count_counts == detail_counts


def test_audit_refuses_to_overwrite_a_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "replay.sqlite3"
    _database(database)
    output = tmp_path / "audit.json"
    output.write_text("keep", encoding="utf-8")

    assert audit.main([str(database), "--json", str(output)]) == 2

    assert output.read_text(encoding="utf-8") == "keep"
    assert "REJECTED" in capsys.readouterr().err
