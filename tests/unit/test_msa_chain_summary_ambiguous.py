"""Synthetic-only tests for ``msa_chain_summary.py --list-ambiguous``.

Every database is built in ``tmp_path`` from the real replay schema. Cell draw
ids are a sentinel and one run manifest names a holdout-side draw; neither may
appear in any output. No formal database, home directory or git config is read.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
import tools.msa_chain_summary as summary
from tools.msa_chain_summary import (
    AMBIGUOUS_TSV_COLUMNS,
    MAX_LINES,
    collect,
    list_ambiguous,
    main,
    next_step_for,
    open_read_only,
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

LOTTERY = "DAILY_539"  # experiment selection end 115000102 (config/holdout_boundaries.json)
IN_WINDOW_DRAW = "115000001"
HOLDOUT_SIDE_DRAW = "115000150"
SENTINEL_DRAW = "999999999"
SHA = "0" * 64
REGISTRY = {
    (LOTTERY, "act", "v1"): "EXECUTABLE/NATIVE_BACKFILL_ENGINE",
    (LOTTERY, "holdout", "v1"): "EXECUTABLE/NATIVE_BACKFILL_ENGINE",
    (LOTTERY, "multi", "v1"): "EXECUTABLE/NATIVE_BACKFILL_ENGINE",
    (LOTTERY, "nolink", "v0"): "UNAVAILABLE/REPLAY_BACKFILL_IMPORTED_RESULT",
}


def _database(path: Path) -> sqlite3.Connection:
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
    return connection


def _cell(connection: sqlite3.Connection, strategy: str, version: str, execution: str) -> str:
    identity = f"{strategy}|{version}|{execution}"
    connection.execute(
        "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
        "strategy_version,execution_version,dataset_identity,target_draw_id,"
        "target_draw_date,execution_status,result_identity,payload_json) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (identity, LOTTERY, strategy, version, execution, "synthetic", SENTINEL_DRAW,
         "2026-01-01", "COMPLETE", "r", "{}"),
    )
    return identity


def _run(
    connection: sqlite3.Connection, run_id: str, cell: str, strategy: str, version: str,
    execution: str, target: str,
) -> None:
    manifest = {
        "run_id": run_id,
        "lottery_type": LOTTERY,
        "execution_version": execution,
        "target_draw_ids": [target],
        "expected_cells": 1,
        "strategies": [
            {"strategy_id": strategy, "strategy_version": version, "execution_version": execution}
        ],
    }
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES(?,?,1)",
        (run_id, json.dumps(manifest, separators=(",", ":"))),
    )
    connection.execute(
        "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)", (run_id, cell)
    )


def _decide(
    connection: sqlite3.Connection, strategy: str, kind: str, execution: str,
    replacement: str | None,
) -> None:
    record_execution_lineage_decision(
        connection,
        ExecutionLineageDecision(
            decision_id=f"{strategy}-{kind}-{execution}",
            decision_type=kind,  # type: ignore[arg-type]
            lottery_type=LOTTERY,
            strategy_id=strategy,
            strategy_version="v1",
            execution_version=execution,
            replacement_execution_version=replacement,
            decision_actor="synthetic-test",
            decision_basis="synthetic",
            source_locator="synthetic",
            source_sha256=SHA,
        ),
    )


def _seed(path: Path) -> Path:
    connection = _database(path)
    connection.execute("BEGIN IMMEDIATE")
    # Single version, in-window run manifest, no decision: the planner activates it.
    _run(connection, "run-act", _cell(connection, "act", "v1", "e1"), "act", "v1", "e1",
         IN_WINDOW_DRAW)
    # Single version whose only run reaches past the selection end.
    _run(connection, "run-holdout", _cell(connection, "holdout", "v1", "e1"), "holdout", "v1",
         "e1", HOLDOUT_SIDE_DRAW)
    # Imported cells with no run at all.
    _cell(connection, "nolink", "v0", "e1")
    # Two executions, no decision.
    for execution in ("e1", "e2"):
        cell = _cell(connection, "multi", "v1", execution)
        _run(connection, f"run-multi-{execution}", cell, "multi", "v1", execution,
             IN_WINDOW_DRAW)
    # ACTIVATE e1 only, yet e2 is observed: outside the explicit chain.
    _cell(connection, "outside", "v1", "e1")
    _cell(connection, "outside", "v1", "e2")
    _decide(connection, "outside", "ACTIVATE", "e1", None)
    # A SUPERSEDE edge without any ACTIVATE root.
    _cell(connection, "noroot", "v1", "e1")
    _decide(connection, "noroot", "SUPERSEDE", "e1", "e9")
    # Resolved cohort: never listed.
    _cell(connection, "resolved", "v1", "e1")
    _decide(connection, "resolved", "ACTIVATE", "e1", None)
    connection.commit()
    connection.close()
    return path


def _rows(path: Path) -> dict[str, summary.AmbiguousCohort]:
    connection = open_read_only(path)
    try:
        return {row.strategy_id: row for row in list_ambiguous(connection, (LOTTERY,), REGISTRY)}
    finally:
        connection.close()


def test_lists_each_withheld_cohort_with_reason_and_activation_verdict(tmp_path: Path) -> None:
    path = _seed(tmp_path / "replay.sqlite3")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    rows = _rows(path)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest

    assert set(rows) == {"act", "holdout", "nolink", "multi", "outside", "noroot"}
    expected = {
        "act": ("NO_EXPLICIT_LINEAGE", "ACTIVATE", "PREVIEW_ACTIVATE_SINGLE_VERSION"),
        "holdout": (
            "NO_EXPLICIT_LINEAGE",
            "SKIPPED:NO_MATCHING_RUN_MANIFEST",
            "NEEDS_IN_WINDOW_REPLAY",
        ),
        "nolink": (
            "NO_EXPLICIT_LINEAGE",
            "SKIPPED:NO_MATCHING_RUN_MANIFEST",
            "NOT_REPLAYABLE_KEEP_WITHHELD",
        ),
        "multi": (
            "NO_EXPLICIT_LINEAGE",
            "MULTI_VERSION",
            "PREVIEW_CHAIN_MULTI_VERSION_TERMINAL_EVIDENCE",
        ),
        "outside": (
            "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN",
            "MULTI_VERSION",
            "PREVIEW_EXTEND_EXISTING_CHAINS",
        ),
        "noroot": (
            "NO_ACTIVATION_ROOT",
            "SKIPPED:EXISTING_LINEAGE_DECISION",
            "INSPECT_EXISTING_LINEAGE_DECISIONS",
        ),
    }
    for strategy, (reason, plan, step) in expected.items():
        row = rows[strategy]
        assert (row.lineage_reason, row.activation_plan, row.next_step) == (reason, plan, step)
    assert rows["multi"].execution_versions == ("e1", "e2")
    assert rows["nolink"].registry == "UNAVAILABLE/REPLAY_BACKFILL_IMPORTED_RESULT"
    assert rows["outside"].registry == summary.NOT_REGISTERED

    # The listing agrees with the one-screen summary's ambiguous count.
    connection = open_read_only(path)
    try:
        counts = collect(connection, (LOTTERY,)).lotteries[0]
    finally:
        connection.close()
    assert counts.ambiguous == len(rows)
    assert counts.resolved == 1


def test_cli_writes_tsv_and_line_capped_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _seed(tmp_path / "replay.sqlite3")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(summary, "load_registry_labels", lambda: dict(REGISTRY))
    out_path = tmp_path / "ambiguous.tsv"
    assert main(["--db", str(path), "--lottery", LOTTERY, "--list-ambiguous", str(out_path)]) == 0
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    printed = capsys.readouterr().out
    tsv = out_path.read_text(encoding="utf-8")
    lines = tsv.splitlines()
    assert lines[0].split("\t") == list(AMBIGUOUS_TSV_COLUMNS)
    assert len(lines) == 1 + 6
    assert all(len(line.split("\t")) == len(AMBIGUOUS_TSV_COLUMNS) for line in lines)
    assert len(printed.splitlines()) <= MAX_LINES
    assert "(6 rows)" in printed
    assert f"{LOTTERY} NEEDS_IN_WINDOW_REPLAY : 1" in printed
    for text in (tsv, printed):
        assert SENTINEL_DRAW not in text
        assert HOLDOUT_SIDE_DRAW not in text
    assert not (tmp_path / "lineage-evidence-not-written").exists()
    assert not Path("lineage-evidence-not-written").exists()


def test_list_mode_refuses_snapshot_flags(tmp_path: Path) -> None:
    path = _seed(tmp_path / "replay.sqlite3")
    with pytest.raises(SystemExit):
        main(["--db", str(path), "--list-ambiguous", str(tmp_path / "a.tsv"),
              "--snapshot-out", str(tmp_path / "s.json")])


def test_summary_stays_within_line_cap_for_many_groups(tmp_path: Path) -> None:
    rows = tuple(
        summary.AmbiguousCohort(
            lottery_type=LOTTERY, strategy_id=f"s{i}", strategy_version="v1",
            execution_versions=("e1",), lineage_reason=f"REASON_{i}",
            activation_plan="ACTIVATE", registry=summary.NOT_REGISTERED, next_step="X",
        )
        for i in range(200)
    )
    text = summary.render_ambiguous(rows, tmp_path / "a.tsv")
    assert len(text.splitlines()) <= MAX_LINES
    assert "more groups in TSV" in text


@pytest.mark.parametrize(
    ("reason", "plan", "registry", "step"),
    [
        ("NO_EXPLICIT_LINEAGE", "SKIPPED:NO_EXPERIMENT_BOUNDARY", "EXECUTABLE/X",
         "INSPECT_ACTIVATION_SKIP"),
        ("LINEAGE_CYCLE", "MULTI_VERSION", "EXECUTABLE/X", "INSPECT_EXISTING_LINEAGE_DECISIONS"),
        ("NO_EXPLICIT_LINEAGE", "SKIPPED:NO_MATCHING_RUN_MANIFEST",
         "NOT_REGISTERED:OTHER_VERSION", "NOT_REPLAYABLE_KEEP_WITHHELD"),
    ],
)
def test_next_step_routing(reason: str, plan: str, registry: str, step: str) -> None:
    assert next_step_for(reason, plan, registry) == step


def test_registry_labels_come_from_packaged_inventory() -> None:
    labels = summary.load_registry_labels()
    assert labels[("POWER_LOTTO", "power_biglotto_deviation_2bet", "v0.1-p638-wave3")] == (
        "EXECUTABLE/P638_REPLAY_ADAPTER"
    )
