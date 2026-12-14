from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from tools.msa_observed_chain_gap import (
    inspect_metadata,
    validate_database_copy,
    validate_scratch_output,
)

LOTTERY = "BIG_LOTTO"
STRATEGY = "example_strategy"
VERSION = "v1"


def make_db(
    path: Path,
    *,
    cells: list[tuple[str, str]],
    decisions: list[tuple[str, str, str | None, str, str, str, str]],
) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE replay_backfill_cells (
            lottery_type TEXT, strategy_id TEXT, strategy_version TEXT,
            execution_version TEXT, target_draw_id TEXT
        );
        CREATE TABLE replay_backfill_execution_lineage (
            decision_type TEXT, execution_version TEXT,
            replacement_execution_version TEXT, decision_actor TEXT,
            decision_basis TEXT, source_locator TEXT, source_sha256 TEXT,
            lottery_type TEXT, strategy_id TEXT, strategy_version TEXT
        );
        """
    )
    connection.executemany(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?)",
        [(LOTTERY, STRATEGY, VERSION, execution, draw_id) for execution, draw_id in cells],
    )
    connection.executemany(
        "INSERT INTO replay_backfill_execution_lineage VALUES(?,?,?,?,?,?,?,?,?,?)",
        [(*decision, LOTTERY, STRATEGY, VERSION) for decision in decisions],
    )
    connection.commit()
    connection.close()


def inspect(
    path: Path,
    *,
    cells: list[tuple[str, str]],
    decisions: list[tuple[str, str, str | None, str, str, str, str]],
    bound: int = 3,
) -> tuple[dict[str, Any], dict[str, Any]]:
    make_db(path, cells=cells, decisions=decisions)
    target = {"lottery_type": LOTTERY, "strategy_id": STRATEGY, "strategy_version": VERSION}
    result, audit = inspect_metadata(
        path,
        path.with_name("formal.sqlite3"),
        [target],
        selection_bound_for=lambda _lottery: bound,
    )
    return result[(LOTTERY, STRATEGY, VERSION)], audit


def decision(
    kind: str, execution: str, replacement: str | None = None
) -> tuple[str, str, str | None, str, str, str, str]:
    return (kind, execution, replacement, "owner", "fixture evidence", "fixture.json", "a" * 64)


def test_resolved_chain_reports_root_terminal_and_covered_versions(tmp_path: Path) -> None:
    row, audit = inspect(
        tmp_path / "copy.sqlite3",
        cells=[("a", "1"), ("b", "2")],
        decisions=[decision("ACTIVATE", "a"), decision("SUPERSEDE", "a", "b")],
    )
    assert row["resolver_status"] == "RESOLVED"
    assert row["explicit_activation_roots"] == ["a"]
    assert row["explicit_terminal_candidates"] == ["b"]
    assert row["out_of_chain_observed_versions"] == []
    assert audit["unchanged"] is True
    assert audit["sqlite_query_only"] is True


def test_observed_version_outside_existing_chain_is_not_activated(tmp_path: Path) -> None:
    row, _audit = inspect(
        tmp_path / "copy.sqlite3",
        cells=[("a", "1"), ("b", "2")],
        decisions=[decision("ACTIVATE", "a")],
    )
    assert row["resolver_reason"] == "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"
    assert row["out_of_chain_observed_versions"] == ["b"]
    assert row["effective_execution_version"] is None


def test_multiple_roots_and_branch_are_ambiguous(tmp_path: Path) -> None:
    roots, _ = inspect(
        tmp_path / "roots.sqlite3",
        cells=[("a", "1"), ("b", "2")],
        decisions=[decision("ACTIVATE", "a"), decision("ACTIVATE", "b")],
    )
    assert roots["resolver_reason"] == "MULTIPLE_ACTIVATION_ROOTS"

    branch, _ = inspect(
        tmp_path / "branch.sqlite3",
        cells=[("root", "1"), ("left", "2"), ("right", "3")],
        decisions=[
            decision("ACTIVATE", "root"),
            decision("SUPERSEDE", "root", "left"),
            decision("SUPERSEDE", "root", "right"),
        ],
    )
    assert branch["resolver_reason"] == "BRANCHED_OR_MERGED_LINEAGE"


def test_cycle_is_ambiguous(tmp_path: Path) -> None:
    row, _ = inspect(
        tmp_path / "cycle.sqlite3",
        cells=[("a", "1"), ("x", "2"), ("y", "3")],
        decisions=[
            decision("ACTIVATE", "a"),
            decision("SUPERSEDE", "x", "y"),
            decision("SUPERSEDE", "y", "x"),
        ],
    )
    assert row["resolver_reason"] == "LINEAGE_CYCLE"


def test_strategy_version_is_part_of_exact_cohort_identity(tmp_path: Path) -> None:
    path = tmp_path / "versions.sqlite3"
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE replay_backfill_cells (
            lottery_type TEXT, strategy_id TEXT, strategy_version TEXT,
            execution_version TEXT, target_draw_id TEXT
        );
        CREATE TABLE replay_backfill_execution_lineage (
            decision_type TEXT, execution_version TEXT,
            replacement_execution_version TEXT, decision_actor TEXT,
            decision_basis TEXT, source_locator TEXT, source_sha256 TEXT,
            lottery_type TEXT, strategy_id TEXT, strategy_version TEXT
        );
        """
    )
    connection.executemany(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?)",
        [(LOTTERY, STRATEGY, "v1", "a", "1"), (LOTTERY, STRATEGY, "v2", "b", "2")],
    )
    connection.commit()
    connection.close()
    targets = [
        {"lottery_type": LOTTERY, "strategy_id": STRATEGY, "strategy_version": "v1"},
        {"lottery_type": LOTTERY, "strategy_id": STRATEGY, "strategy_version": "v2"},
    ]
    rows, _ = inspect_metadata(
        path, path.with_name("formal.sqlite3"), targets, selection_bound_for=lambda _lottery: 3
    )
    assert rows[(LOTTERY, STRATEGY, "v1")]["observed_execution_versions"] == ["a"]
    assert rows[(LOTTERY, STRATEGY, "v2")]["observed_execution_versions"] == ["b"]


def test_cutoff_is_applied_inside_sql_and_future_rows_are_excluded(tmp_path: Path) -> None:
    row, audit = inspect(
        tmp_path / "cutoff.sqlite3",
        cells=[("before", "2"), ("after", "4")],
        decisions=[],
        bound=3,
    )
    assert row["observed_execution_versions"] == ["before"]
    assert row["selection_upper_bound"] == 3
    assert audit["selection_bound_applied_in_sql"] is True


def test_no_decisions_and_run_evidence_stay_unknown(tmp_path: Path) -> None:
    row, _ = inspect(
        tmp_path / "no-evidence.sqlite3",
        cells=[("a", "1"), ("b", "2")],
        decisions=[],
    )
    assert row["resolver_reason"] == "NO_EXPLICIT_LINEAGE"
    assert row["explicit_activation_roots"] == []
    assert row["planner_candidate_status"] == "UNKNOWN_WITHOUT_RUN_MANIFEST_READ"
    assert row["run_manifest_and_target_proof"] == "UNKNOWN_NOT_READ_BY_SCOPE"


def test_formal_database_path_is_rejected(tmp_path: Path) -> None:
    formal = tmp_path / "formal.sqlite3"
    formal.touch()
    with pytest.raises(ValueError, match="formal"):
        inspect_metadata(formal, formal, [])


def test_only_recognized_copy_and_scratch_output_are_accepted(tmp_path: Path) -> None:
    approved = tmp_path / "scratch" / "copy.sqlite3"
    approved.parent.mkdir()
    approved.touch()
    formal = tmp_path / "data" / "replay.sqlite3"
    formal.parent.mkdir()
    formal.touch()
    assert validate_database_copy(approved, approved, formal) == approved.resolve()
    wrong = tmp_path / "other.sqlite3"
    wrong.touch()
    with pytest.raises(ValueError, match="recognized"):
        validate_database_copy(wrong, approved, formal)

    scratch_root = tmp_path / "project" / ".task-data" / "_scratch"
    scratch_root.mkdir(parents=True)
    inside = scratch_root / "n11"
    outside = tmp_path / "other"
    assert validate_scratch_output(inside, scratch_root) == inside.resolve()
    with pytest.raises(ValueError, match="under"):
        validate_scratch_output(outside, scratch_root)


def test_historical_identity_keeps_disjoint_repair_separate() -> None:
    from tools.msa_observed_chain_gap import historical_full_value_identities

    value = {
        "BIG_LOTTO/FULL": {
            "items": [
                {"strategy_id": "legacy__name", "strategy_version": "v1", "rate": 0.5},
                {
                    "strategy_id": "legacy__name__disjoint_repair_v1",
                    "strategy_version": "v1",
                    "rate": None,
                },
            ]
        }
    }
    identities = historical_full_value_identities(value)
    assert identities == {(LOTTERY, "legacy__name", "v1")}
