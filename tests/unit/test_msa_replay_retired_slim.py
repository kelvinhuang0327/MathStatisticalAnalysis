from __future__ import annotations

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
    _decision(connection, "ACTIVATE", "single", "old")
    _decision(connection, "SUPERSEDE", "single", "old", "new")
    _decision(connection, "ACTIVATE", "chain", "root")
    _decision(connection, "SUPERSEDE", "chain", "root", "middle")
    _decision(connection, "SUPERSEDE", "chain", "middle", "terminal")
    _decision(connection, "ACTIVATE", "unique", "only")
    _decision(connection, "SUPERSEDE", "unactivated", "old", "new")

    candidates, effective, superseded = lineage_states(connection)

    assert candidates == {("POWER_LOTTO", "single", "v1", "old")}
    assert ("POWER_LOTTO", "single", "v1", "new") in effective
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
    sqlite3.connect(source).close()
    output = tmp_path / "result"

    def fail_after_partial_clone(_source: Path, destination: Path) -> None:
        destination.write_bytes(b"partial")
        raise OSError("simulated interruption")

    def allow_test_output(path: Path) -> Path:
        return path

    monkeypatch.setattr(msa_replay_retired_slim, "_require_scratch_output", allow_test_output)
    monkeypatch.setattr(msa_replay_retired_slim, "_clone_apfs", fail_after_partial_clone)

    with pytest.raises(OSError, match="simulated interruption"):
        msa_replay_retired_slim.slim(source, output, None)

    assert not output.exists()
    assert not list(tmp_path.glob(".result.partial-*"))
