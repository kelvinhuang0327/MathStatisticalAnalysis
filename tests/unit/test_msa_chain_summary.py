"""Synthetic-only tests for the read-only chain summary tool.

No formal database, no holdout: every database here is built in ``tmp_path``
from the real replay schema, with sentinel draw ids that must never appear
in the output.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from tools.msa_chain_summary import (
    MAX_LINES,
    Snapshot,
    collect,
    main,
    open_read_only,
    render,
)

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

SENTINEL_DRAW = "999999999"
SHA = "0" * 64


def _seed(path: Path, cohorts: list[tuple[str, str, bool]]) -> Path:
    """Cohorts are (lottery, strategy, chained); each has executions e1, e2."""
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
    connection.execute("BEGIN IMMEDIATE")
    for lottery, strategy, chained in cohorts:
        for execution in ("e1", "e2"):
            connection.execute(
                "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
                "strategy_version,execution_version,dataset_identity,target_draw_id,"
                "target_draw_date,execution_status,result_identity,payload_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    f"{lottery}-{strategy}-{execution}", lottery, strategy, "v1", execution,
                    "synthetic", SENTINEL_DRAW, "2026-01-01", "COMPLETE", "r", "{}",
                ),
            )
        if chained:
            for kind, version, replacement in (
                ("ACTIVATE", "e1", None),
                ("SUPERSEDE", "e1", "e2"),
            ):
                record_execution_lineage_decision(
                    connection,
                    ExecutionLineageDecision(
                        decision_id=f"{lottery}-{strategy}-{kind}",
                        decision_type=kind,  # type: ignore[arg-type]
                        lottery_type=lottery,
                        strategy_id=strategy,
                        strategy_version="v1",
                        execution_version=version,
                        replacement_execution_version=replacement,
                        decision_actor="synthetic-test",
                        decision_basis="synthetic",
                        source_locator="synthetic",
                        source_sha256=SHA,
                    ),
                )
    # A retirement edge for a cell-less cohort: counted, never ranked.
    record_execution_lineage_decision(
        connection,
        ExecutionLineageDecision(
            decision_id="retired-edge",
            decision_type="SUPERSEDE",
            lottery_type="DAILY_539",
            strategy_id="retired-only",
            strategy_version="v1",
            execution_version="e0",
            replacement_execution_version="retired-before-terminal:e0",
            decision_actor="synthetic-test",
            decision_basis="synthetic",
            source_locator="synthetic",
            source_sha256=SHA,
        ),
    )
    connection.commit()
    connection.close()
    return path


def _snapshot(path: Path) -> Snapshot:
    connection = open_read_only(path)
    try:
        return collect(connection, ("DAILY_539", "POWER_LOTTO"))
    finally:
        connection.close()


# (label, before chained, after chained, expected resolved delta, entered, dropped)
CASES = [
    ("85 cohorts chained", 0, 85, 85, 85, 0),
    ("no change", 10, 10, 0, 0, 0),
    ("partial chain", 0, 3, 3, 3, 0),
    ("unchained again", 5, 2, -3, 0, 3),
]


@pytest.mark.parametrize(
    ("label", "before_chained", "after_chained", "delta", "entered", "dropped"), CASES
)
def test_before_after_counts_and_ranking_membership(
    tmp_path: Path,
    label: str,
    before_chained: int,
    after_chained: int,
    delta: int,
    entered: int,
    dropped: int,
) -> None:
    total = max(before_chained, after_chained, 85 if label.startswith("85") else 10)

    def cohorts(chained: int) -> list[tuple[str, str, bool]]:
        return [
            ("DAILY_539" if i % 2 == 0 else "POWER_LOTTO", f"s{i:03d}", i < chained)
            for i in range(total)
        ]

    before = _snapshot(_seed(tmp_path / "before.db", cohorts(before_chained)))
    after_path = _seed(tmp_path / "after.db", cohorts(after_chained))
    digest_before = hashlib.sha256(after_path.read_bytes()).hexdigest()
    after = _snapshot(after_path)
    # Read-only: the database file is byte-identical after collecting.
    assert hashlib.sha256(after_path.read_bytes()).hexdigest() == digest_before

    assert sum(item.resolved for item in after.lotteries) - sum(
        item.resolved for item in before.lotteries
    ) == delta
    text = render(after, before)
    assert len(text.splitlines()) <= MAX_LINES
    assert f"entered ({entered}):" in text
    assert f"dropped ({dropped}):" in text
    assert SENTINEL_DRAW not in text
    assert SENTINEL_DRAW not in json.dumps(after.to_dict())
    daily = after.by_lottery()["DAILY_539"]
    assert daily.retired_edges == 1
    assert daily.multi_version == daily.cohorts
    assert daily.effective_cells_complete == daily.effective_cells_total == daily.resolved


def test_read_only_connection_refuses_writes(tmp_path: Path) -> None:
    path = _seed(tmp_path / "ro.db", [("DAILY_539", "s000", True)])
    connection = open_read_only(path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM replay_backfill_cells")
    finally:
        connection.close()


def test_snapshot_roundtrip_and_schema_guard(tmp_path: Path) -> None:
    snapshot = _snapshot(_seed(tmp_path / "snap.db", [("POWER_LOTTO", "s000", True)]))
    assert Snapshot.from_dict(json.loads(json.dumps(snapshot.to_dict()))) == snapshot
    with pytest.raises(ValueError, match="schema"):
        Snapshot.from_dict({"schema": "other/9", "lotteries": []})
    with pytest.raises(ValueError, match="non-empty"):
        Snapshot.from_dict({"schema": "msa-chain-summary/1", "lotteries": []})


def test_cli_snapshot_then_compare_within_line_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before_db = _seed(
        tmp_path / "before.db", [("DAILY_539", f"s{i:03d}", False) for i in range(85)]
    )
    after_db = _seed(
        tmp_path / "after.db", [("DAILY_539", f"s{i:03d}", True) for i in range(85)]
    )
    snapshot_out = tmp_path / "before.json"
    assert main(["--db", str(before_db), "--snapshot-out", str(snapshot_out)]) == 0
    capsys.readouterr()
    assert main(["--db", str(after_db), "--compare", str(snapshot_out)]) == 0
    out = capsys.readouterr().out
    assert len(out.splitlines()) <= MAX_LINES
    assert "resolved +85" in out
    assert "rank-eligible cohorts +85" in out
    assert SENTINEL_DRAW not in out
