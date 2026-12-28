from __future__ import annotations

import json
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from typing import Any, cast

import pytest

import lottolab.infrastructure.persistence.replay_backfill_lineage as lineage_module
import lottolab.infrastructure.persistence.replay_official_ranking_reads as ranking_reads_module
from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    EXECUTION_LINEAGE_SCHEMA_CHECKSUM,
    EXECUTION_LINEAGE_SCHEMA_VERSION,
    LINEAGE_SCHEMA_CHECKSUM,
    CellLineageDecision,
    DecisionType,
    ExecutionLineageDecision,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    record_cell_lineage_decision,
    record_execution_lineage_decision,
    resolve_cell_lineage_groups,
    resolve_execution_lineage_groups,
    resolve_execution_lineage_groups_for_strategies,
    verify_cell_lineage_schema,
    verify_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    TABLES_WITH_EXECUTION_LINEAGE,
    TABLES_WITH_LINEAGE,
    SQLiteBackfillStore,
)


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    assert install_cell_lineage_schema(connection) is True
    connection.commit()
    return connection


def _cell(
    connection: sqlite3.Connection,
    cell_identity: str,
    *,
    strategy_version: str = "v1",
    target_draw_id: str = "100",
    execution_status: str = "COMPLETE",
    provenance: str | None = "VERIFIED",
    execution_version: str | None = None,
    dataset_identity: str | None = None,
) -> None:
    payload = {} if provenance is None else {"source_history_provenance_status": provenance}
    resolved_execution = execution_version or f"execution-{cell_identity}"
    resolved_dataset = dataset_identity or f"dataset-{cell_identity}"
    connection.execute(
        "INSERT INTO replay_backfill_cells("
        "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
        "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
        "payload_json,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
        (
            cell_identity,
            "BIG_LOTTO",
            "strategy-a",
            strategy_version,
            resolved_execution,
            resolved_dataset,
            target_draw_id,
            "2026-01-01",
            execution_status,
            f"result-{cell_identity}",
            json.dumps(payload),
        ),
    )


def _decision(
    decision_id: str,
    decision_type: str,
    cell_identity: str,
    replacement_cell_identity: str | None = None,
) -> CellLineageDecision:
    return CellLineageDecision(
        decision_id=decision_id,
        decision_type=cast(DecisionType, decision_type),
        cell_identity=cell_identity,
        replacement_cell_identity=replacement_cell_identity,
        decision_actor="owner",
        decision_basis="explicit synthetic test decision",
        source_locator="synthetic://rule13-test",
        source_sha256="a" * 64,
        source_timestamp="2026-11-29T00:00:00Z",
    )


def _record(connection: sqlite3.Connection, decision: CellLineageDecision) -> None:
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    try:
        record_cell_lineage_decision(connection, decision)
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _execution_connection() -> sqlite3.Connection:
    connection = _connection()
    connection.execute("BEGIN IMMEDIATE")
    assert install_execution_lineage_schema(connection) is True
    connection.commit()
    return connection


def _execution_decision(
    decision_id: str,
    decision_type: str,
    execution_version: str,
    replacement_execution_version: str | None = None,
    *,
    strategy_version: str = "v1",
    source_sha256: str | None = "a" * 64,
) -> ExecutionLineageDecision:
    return ExecutionLineageDecision(
        decision_id=decision_id,
        decision_type=cast(DecisionType, decision_type),
        lottery_type="BIG_LOTTO",
        strategy_id="strategy-a",
        strategy_version=strategy_version,
        execution_version=execution_version,
        replacement_execution_version=replacement_execution_version,
        decision_actor="owner",
        decision_basis="explicit synthetic cohort decision",
        source_locator="synthetic://rule13-cohort-test",
        source_sha256=source_sha256,
        source_timestamp="2026-11-29T00:00:00Z",
    )


def _record_execution(
    connection: sqlite3.Connection, decision: ExecutionLineageDecision
) -> None:
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    try:
        record_execution_lineage_decision(connection, decision)
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def test_explicitly_activated_single_cell_is_the_only_effective_cell() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a")
        _record(connection, _decision("decision-a", "ACTIVATE", "cell-a"))

        result = resolve_cell_lineage_groups(connection)

        assert len(result) == 1
        assert result[0].lineage_status == "ACTIVE"
        assert result[0].terminal_cell_identity == "cell-a"
        assert result[0].eligible_for_ranking is True
        assert result[0].eligibility_status == "ELIGIBLE_VERIFIED_COMPLETE"
    finally:
        connection.close()


def test_explicit_supersession_chain_selects_its_terminal() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a")
        _cell(connection, "cell-b")
        _record(connection, _decision("decision-a-b", "SUPERSEDE", "cell-a", "cell-b"))

        result = resolve_cell_lineage_groups(connection)

        assert result[0].lineage_status == "ACTIVE"
        assert result[0].lineage_cell_identities == ("cell-a", "cell-b")
        assert result[0].terminal_cell_identity == "cell-b"
        assert result[0].eligible_for_ranking is True
    finally:
        connection.close()


def test_same_cell_linked_to_multiple_runs_is_counted_once() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a")
        for run_id in ("run-a", "run-b"):
            connection.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
                "VALUES(?,?,1)",
                (run_id, "{}"),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
                (run_id, "cell-a"),
            )
        _record(connection, _decision("decision-a", "ACTIVATE", "cell-a"))

        result = resolve_cell_lineage_groups(connection)

        assert len(result) == 1
        assert result[0].candidate_cell_identities == ("cell-a",)
        assert result[0].lineage_cell_identities == ("cell-a",)
    finally:
        connection.close()


def test_strategy_versions_are_independent_selector_groups() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-v1", strategy_version="v1")
        _cell(connection, "cell-v2", strategy_version="v2")
        _record(connection, _decision("activate-v1", "ACTIVATE", "cell-v1"))
        _record(connection, _decision("activate-v2", "ACTIVATE", "cell-v2"))

        result = resolve_cell_lineage_groups(connection)

        assert len(result) == 2
        assert {row.selector_key[2] for row in result} == {"v1", "v2"}
        assert {row.terminal_cell_identity for row in result} == {"cell-v1", "cell-v2"}
        assert all(row.eligible_for_ranking for row in result)
    finally:
        connection.close()


def test_unmarked_legacy_candidates_remain_ambiguous() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a")
        _cell(connection, "cell-b")

        result = resolve_cell_lineage_groups(connection)

        assert result[0].lineage_status == "AMBIGUOUS"
        assert result[0].eligibility_status == "AMBIGUOUS"
        assert result[0].terminal_cell_identity is None
        assert result[0].eligible_for_ranking is False
    finally:
        connection.close()


def test_single_unmarked_legacy_cell_is_not_auto_promoted() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a")

        result = resolve_cell_lineage_groups(connection)

        assert result[0].lineage_status == "AMBIGUOUS"
        assert result[0].reason == "NO_UNIQUE_EXPLICIT_LINEAGE"
    finally:
        connection.close()


def test_branching_successor_is_rejected() -> None:
    connection = _connection()
    try:
        for cell_id in ("cell-a", "cell-b", "cell-c"):
            _cell(connection, cell_id)
        _record(connection, _decision("decision-a-b", "SUPERSEDE", "cell-a", "cell-b"))

        with pytest.raises(ValueError, match="supersession decision"):
            _record(connection, _decision("decision-a-c", "SUPERSEDE", "cell-a", "cell-c"))
    finally:
        connection.close()


def test_second_disconnected_lineage_chain_is_rejected() -> None:
    connection = _connection()
    try:
        for cell_id in ("cell-a", "cell-b", "cell-c", "cell-d"):
            _cell(connection, cell_id)
        _record(connection, _decision("decision-a-b", "SUPERSEDE", "cell-a", "cell-b"))

        with pytest.raises(ValueError, match="multiple incompatible lineage roots"):
            _record(connection, _decision("decision-c-d", "SUPERSEDE", "cell-c", "cell-d"))
    finally:
        connection.close()


def test_cycle_is_rejected() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a")
        _cell(connection, "cell-b")
        _record(connection, _decision("decision-a-b", "SUPERSEDE", "cell-a", "cell-b"))

        with pytest.raises(ValueError, match="cycle"):
            _record(connection, _decision("decision-b-a", "SUPERSEDE", "cell-b", "cell-a"))
    finally:
        connection.close()


def test_missing_endpoint_is_rejected() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a")

        with pytest.raises(ValueError, match="replacement endpoint does not exist"):
            _record(
                connection,
                _decision("decision-a-missing", "SUPERSEDE", "cell-a", "missing-cell"),
            )
    finally:
        connection.close()


def test_cross_key_supersession_is_rejected() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a", target_draw_id="100")
        _cell(connection, "cell-b", target_draw_id="101")

        with pytest.raises(ValueError, match="exact selector key"):
            _record(connection, _decision("decision-cross-key", "SUPERSEDE", "cell-a", "cell-b"))
    finally:
        connection.close()


def test_duplicate_lineage_record_is_rejected() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a")
        _cell(connection, "cell-b")
        decision = _decision("decision-a-b", "SUPERSEDE", "cell-a", "cell-b")
        _record(connection, decision)

        with pytest.raises(ValueError, match="supersession decision"):
            _record(connection, decision)
    finally:
        connection.close()


def test_lineage_decision_requires_a_hashed_evidence_source() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a")
        decision = _decision("activate-a", "ACTIVATE", "cell-a")
        decision = CellLineageDecision(
            decision_id=decision.decision_id,
            decision_type=decision.decision_type,
            cell_identity=decision.cell_identity,
            replacement_cell_identity=decision.replacement_cell_identity,
            decision_actor=decision.decision_actor,
            decision_basis=decision.decision_basis,
            source_locator=decision.source_locator,
            source_sha256=None,
            source_timestamp=decision.source_timestamp,
        )

        with pytest.raises(ValueError, match="source_sha256"):
            _record(connection, decision)
    finally:
        connection.close()


@pytest.mark.parametrize("provenance", ["UNKNOWN", "UNVERIFIED", None])
def test_unresolved_provenance_never_becomes_rankable(provenance: str | None) -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a", provenance=provenance)
        _record(connection, _decision("decision-a", "ACTIVATE", "cell-a"))

        result = resolve_cell_lineage_groups(connection)

        assert result[0].lineage_status == "ACTIVE"
        assert result[0].terminal_cell_identity == "cell-a"
        assert result[0].eligibility_status == "PROVENANCE_UNRESOLVED"
        assert result[0].eligible_for_ranking is False
    finally:
        connection.close()


def test_explicit_lineage_schema_installation_is_idempotent_and_additive() -> None:
    connection = _connection()
    try:
        _cell(connection, "cell-a")
        assert install_cell_lineage_schema(connection) is False
        connection.commit()

        assert connection.execute(
            "SELECT version,checksum FROM replay_backfill_schema"
        ).fetchone() == (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        assert connection.execute(
            "SELECT version,checksum FROM replay_backfill_lineage_schema"
        ).fetchone() == (1, LINEAGE_SCHEMA_CHECKSUM)
        assert connection.execute(
            "SELECT cell_identity FROM replay_backfill_cells"
        ).fetchall() == [("cell-a",)]
    finally:
        connection.close()


def test_lineage_schema_install_requires_explicit_write_transaction() -> None:
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    try:
        with pytest.raises(ValueError, match="active write transaction"):
            install_cell_lineage_schema(connection)
    finally:
        connection.close()


def test_execution_lineage_is_a_separate_versioned_additive_schema() -> None:
    connection = _connection()
    try:
        assert frozenset(
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ) == TABLES_WITH_LINEAGE
        verify_cell_lineage_schema(connection)

        connection.execute("BEGIN IMMEDIATE")
        assert install_execution_lineage_schema(connection) is True
        connection.commit()

        assert frozenset(
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ) == TABLES_WITH_EXECUTION_LINEAGE
        assert connection.execute(
            "SELECT version,checksum FROM replay_backfill_lineage_schema"
        ).fetchone() == (1, LINEAGE_SCHEMA_CHECKSUM)
        assert connection.execute(
            "SELECT version,checksum FROM replay_backfill_execution_lineage_schema"
        ).fetchone() == (EXECUTION_LINEAGE_SCHEMA_VERSION, EXECUTION_LINEAGE_SCHEMA_CHECKSUM)
        verify_cell_lineage_schema(connection)
        verify_execution_lineage_schema(connection)

        connection.execute("BEGIN IMMEDIATE")
        assert install_cell_lineage_schema(connection) is False
        assert install_execution_lineage_schema(connection) is False
        connection.commit()
    finally:
        connection.close()


def test_cohort_lineage_selects_one_terminal_across_all_targets() -> None:
    connection = _execution_connection()
    try:
        for target in ("100", "101"):
            _cell(
                connection,
                f"old-{target}",
                target_draw_id=target,
                execution_version="exec-old",
                dataset_identity="dataset-old",
            )
            _cell(
                connection,
                f"new-{target}",
                target_draw_id=target,
                execution_version="exec-new",
                dataset_identity="dataset-new",
            )
        _record_execution(
            connection, _execution_decision("activate-old", "ACTIVATE", "exec-old")
        )
        _record_execution(
            connection,
            _execution_decision("supersede-old-new", "SUPERSEDE", "exec-old", "exec-new"),
        )

        resolutions = resolve_execution_lineage_groups(connection)

        assert len(resolutions) == 1
        assert resolutions[0].cohort_key == ("BIG_LOTTO", "strategy-a", "v1")
        assert resolutions[0].observed_execution_versions == ("exec-new", "exec-old")
        assert resolutions[0].lineage_execution_versions == ("exec-old", "exec-new")
        assert resolutions[0].lineage_status == "RESOLVED"
        assert resolutions[0].effective_execution_version == "exec-new"
        assert not hasattr(resolutions[0], "run_ids")
        assert not hasattr(resolutions[0], "dataset_identities")
    finally:
        connection.close()


def test_filtered_cohort_resolution_keeps_strategy_versions_separate() -> None:
    connection = _execution_connection()
    try:
        _cell(
            connection,
            "same-id-v1",
            strategy_version="v1",
            execution_version="exec-v1",
        )
        _cell(
            connection,
            "same-id-v2",
            strategy_version="v2",
            execution_version="exec-v2",
        )
        _record_execution(
            connection,
            _execution_decision("activate-v1", "ACTIVATE", "exec-v1", strategy_version="v1"),
        )
        _record_execution(
            connection,
            _execution_decision("activate-v2", "ACTIVATE", "exec-v2", strategy_version="v2"),
        )

        resolutions = resolve_execution_lineage_groups_for_strategies(
            connection, "BIG_LOTTO", frozenset({"strategy-a"})
        )

        assert [resolution.cohort_key for resolution in resolutions] == [
            ("BIG_LOTTO", "strategy-a", "v1"),
            ("BIG_LOTTO", "strategy-a", "v2"),
        ]
        assert all(resolution.effective_execution_version is not None for resolution in resolutions)
        assert resolve_execution_lineage_groups_for_strategies(
            connection, "DAILY_539", frozenset({"strategy-a"})
        ) == ()
    finally:
        connection.close()


def test_strategy_versions_resolve_independently() -> None:
    connection = _execution_connection()
    try:
        for strategy_version, old, new in (
            ("v1", "v1-old", "v1-new"),
            ("v2", "v2-old", "v2-new"),
        ):
            _cell(
                connection,
                f"{strategy_version}-old",
                strategy_version=strategy_version,
                execution_version=old,
            )
            _cell(
                connection,
                f"{strategy_version}-new",
                strategy_version=strategy_version,
                execution_version=new,
                dataset_identity=f"dataset-{strategy_version}-new",
            )
            _record_execution(
                connection,
                _execution_decision(
                    f"activate-{strategy_version}",
                    "ACTIVATE",
                    old,
                    strategy_version=strategy_version,
                ),
            )
            _record_execution(
                connection,
                _execution_decision(
                    f"supersede-{strategy_version}",
                    "SUPERSEDE",
                    old,
                    new,
                    strategy_version=strategy_version,
                ),
            )

        resolutions = resolve_execution_lineage_groups(connection)

        assert {row.cohort_key[2]: row.effective_execution_version for row in resolutions} == {
            "v1": "v1-new",
            "v2": "v2-new",
        }
    finally:
        connection.close()


def test_observed_execution_outside_chain_is_withheld_as_ambiguous() -> None:
    connection = _execution_connection()
    try:
        for cell_id, execution in (
            ("old", "exec-old"),
            ("new", "exec-new"),
            ("unlinked", "exec-unlinked"),
        ):
            _cell(connection, cell_id, execution_version=execution)
        _record_execution(
            connection, _execution_decision("activate-old", "ACTIVATE", "exec-old")
        )
        _record_execution(
            connection,
            _execution_decision("supersede-old-new", "SUPERSEDE", "exec-old", "exec-new"),
        )

        resolution = resolve_execution_lineage_groups(connection)[0]

        assert resolution.lineage_status == "AMBIGUOUS"
        assert resolution.effective_execution_version is None
        assert resolution.reason == "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"
    finally:
        connection.close()


def test_missing_or_invalid_source_evidence_fails_closed() -> None:
    connection = _execution_connection()
    try:
        _cell(connection, "cell-a", execution_version="exec-a")
        connection.commit()
        assert resolve_execution_lineage_groups(connection)[0].lineage_status == "AMBIGUOUS"

        with pytest.raises(ValueError, match="source_sha256"):
            _record_execution(
                connection,
                _execution_decision(
                    "activate-a", "ACTIVATE", "exec-a", source_sha256="not-a-digest"
                ),
            )
        resolution = resolve_execution_lineage_groups(connection)[0]
        assert resolution.lineage_status == "AMBIGUOUS"
        assert resolution.effective_execution_version is None
    finally:
        connection.close()


def test_duplicate_activation_root_is_rejected_and_competitor_is_withheld() -> None:
    connection = _execution_connection()
    try:
        _cell(connection, "cell-a", execution_version="exec-a")
        _cell(connection, "cell-b", execution_version="exec-b")
        _record_execution(
            connection, _execution_decision("activate-a", "ACTIVATE", "exec-a")
        )

        with pytest.raises(ValueError, match="invalid or duplicate execution lineage"):
            _record_execution(
                connection, _execution_decision("activate-b", "ACTIVATE", "exec-b")
            )
        resolution = resolve_execution_lineage_groups(connection)[0]
        assert resolution.lineage_status == "AMBIGUOUS"
        assert resolution.effective_execution_version is None
    finally:
        connection.close()


def test_branch_and_cycle_are_rejected_without_selecting_a_partial_chain() -> None:
    connection = _execution_connection()
    try:
        for cell_id, execution in (
            ("a", "exec-a"),
            ("b", "exec-b"),
            ("c", "exec-c"),
        ):
            _cell(connection, cell_id, execution_version=execution)
        _record_execution(
            connection, _execution_decision("activate-a", "ACTIVATE", "exec-a")
        )
        _record_execution(
            connection,
            _execution_decision("a-to-b", "SUPERSEDE", "exec-a", "exec-b"),
        )

        with pytest.raises(ValueError, match="supersession decision"):
            _record_execution(
                connection,
                _execution_decision("a-to-c", "SUPERSEDE", "exec-a", "exec-c"),
            )
        with pytest.raises(ValueError, match="cycle"):
            _record_execution(
                connection,
                _execution_decision("b-to-a", "SUPERSEDE", "exec-b", "exec-a"),
            )
        resolution = resolve_execution_lineage_groups(connection)[0]
        assert resolution.lineage_status == "AMBIGUOUS"
        assert resolution.effective_execution_version is None
        assert resolution.reason == "OBSERVED_EXECUTION_OUTSIDE_EXPLICIT_CHAIN"
    finally:
        connection.close()


def test_same_execution_across_runs_and_datasets_is_accepted_without_denominator() -> None:
    connection = _execution_connection()
    try:
        for index, dataset in enumerate(("dataset-a", "dataset-b")):
            cell_id = f"cell-{index}"
            run_id = f"run-{index}"
            _cell(
                connection,
                cell_id,
                execution_version="exec-active",
                dataset_identity=dataset,
                target_draw_id="100",
            )
            connection.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
                "VALUES(?,?,1)",
                (run_id, "{}"),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
                (run_id, cell_id),
            )
        _record_execution(
            connection,
            _execution_decision("activate-active", "ACTIVATE", "exec-active"),
        )

        resolution = resolve_execution_lineage_groups(connection)[0]

        assert resolution.lineage_status == "RESOLVED"
        assert resolution.observed_execution_versions == ("exec-active",)
        assert resolution.effective_execution_version == "exec-active"
        assert not hasattr(resolution, "run_ids")
        assert not hasattr(resolution, "denominator")
    finally:
        connection.close()


def test_store_resolves_each_cohort_without_selecting_runs_or_denominator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _execution_connection()
    try:
        linked_cells = (
            ("old-100", "100", "exec-old", "dataset-old", "run-old-100", "v1"),
            ("new-100-a", "100", "exec-new", "dataset-new-a", "run-new-100-a", "v1"),
            ("new-100-b", "100", "exec-new", "dataset-new-b", "run-new-100-b", "v1"),
            ("old-101", "101", "exec-old", "dataset-old", "run-old-101", "v1"),
            ("new-101", "101", "exec-new", "dataset-new-a", "run-new-101", "v1"),
        )
        for cell_id, target, execution, dataset, run_id, version in linked_cells:
            _cell(
                connection,
                cell_id,
                strategy_version=version,
                target_draw_id=target,
                execution_version=execution,
                dataset_identity=dataset,
            )
            connection.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
                "VALUES(?,?,1)",
                (run_id, "{}"),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
                (run_id, cell_id),
            )
        _cell(
            connection,
            "unmarked-v2",
            strategy_version="v2",
            execution_version="exec-v2-unmarked",
        )
        _record_execution(
            connection,
            _execution_decision("activate-old", "ACTIVATE", "exec-old"),
        )
        _record_execution(
            connection,
            _execution_decision(
                "supersede-old-new", "SUPERSEDE", "exec-old", "exec-new"
            ),
        )

        store = SQLiteBackfillStore(Path("/unused/test-only-store.sqlite3"))
        monkeypatch.setattr(store, "_connect", lambda: nullcontext(connection))

        resolutions = store.resolve_execution_lineage_groups()

        assert [row.cohort_key for row in resolutions] == [
            ("BIG_LOTTO", "strategy-a", "v1"),
            ("BIG_LOTTO", "strategy-a", "v2"),
        ]
        resolved, unmarked = resolutions
        assert resolved.lineage_status == "RESOLVED"
        assert resolved.observed_execution_versions == ("exec-new", "exec-old")
        assert resolved.lineage_execution_versions == ("exec-old", "exec-new")
        assert resolved.effective_execution_version == "exec-new"
        assert unmarked.lineage_status == "AMBIGUOUS"
        assert unmarked.effective_execution_version is None
        assert unmarked.reason == "NO_EXPLICIT_LINEAGE"
        assert not hasattr(resolved, "run_ids")
        assert not hasattr(resolved, "dataset_identities")
        assert not hasattr(resolved, "denominator")
    finally:
        connection.close()


def test_official_ranking_snapshot_reads_rows_and_lineage_in_one_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _execution_connection()
    try:
        target = {
            "draw_number": "100",
            "draw_date": "2026-01-01",
            "main_numbers": [1, 2, 3, 4, 5, 6],
            "special_numbers": [7],
            "source_identity": "synthetic-source",
        }

        def add_run(
            run_id: str,
            strategy_id: str,
            execution_version: str,
            dataset_identity: str,
        ) -> str:
            cell_id = f"{run_id}-cell"
            manifest = {
                "lottery_type": "BIG_LOTTO",
                "execution_version": execution_version,
                "dataset_identity": dataset_identity,
                "strategies": [
                    {
                        "strategy_id": strategy_id,
                        "strategy_version": "v1",
                        "strategy_name": strategy_id,
                    }
                ],
                "target_draw_ids": ["100"],
                "targets": [target],
                "expected_cells": 1,
            }
            connection.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
                "VALUES(?,?,1)",
                (run_id, json.dumps(manifest)),
            )
            connection.execute(
                "INSERT INTO replay_backfill_strategy_inventory("
                "run_id,lottery_type,strategy_id,strategy_version,display_name,"
                "lifecycle_status,data_status,source_kind,executable,available_target_count,"
                "training_status,source_identity) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    "BIG_LOTTO",
                    strategy_id,
                    "v1",
                    strategy_id,
                    "ONLINE",
                    "REBUILDABLE",
                    "NATIVE_REPLAY",
                    1,
                    1,
                    "UNKNOWN",
                    "synthetic-source",
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
                (
                    run_id,
                    "BIG_LOTTO",
                    "100",
                    target["draw_date"],
                    json.dumps(target["main_numbers"]),
                    json.dumps(target["special_numbers"]),
                    target["source_identity"],
                ),
            )
            _cell(
                connection,
                cell_id,
                target_draw_id="100",
                execution_version=execution_version,
                dataset_identity=dataset_identity,
            )
            if strategy_id != "strategy-a":
                connection.execute(
                    "UPDATE replay_backfill_cells SET strategy_id=? WHERE cell_identity=?",
                    (strategy_id, cell_id),
                )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
                (run_id, cell_id),
            )
            return cell_id

        add_run("run-old", "strategy-a", "exec-old", "dataset-old")
        add_run("run-new", "strategy-a", "exec-new", "dataset-new")
        add_run("run-ambiguous", "strategy-b", "exec-unmarked", "dataset-b")
        _record_execution(
            connection,
            _execution_decision("activate-old", "ACTIVATE", "exec-old"),
        )
        _record_execution(
            connection,
            _execution_decision(
                "supersede-old-new", "SUPERSEDE", "exec-old", "exec-new"
            ),
        )
        connection.execute("PRAGMA query_only=ON")
        connection.commit()

        store = SQLiteBackfillStore(Path("/unused/test-only-snapshot-store.sqlite3"))
        connect_calls = 0
        resolved_connections: list[tuple[sqlite3.Connection, bool, int]] = []

        def connect() -> Any:
            nonlocal connect_calls
            connect_calls += 1
            return nullcontext(connection)

        original_resolver = lineage_module.resolve_execution_lineage_groups

        def observe_resolver(current: sqlite3.Connection):
            resolved_connections.append(
                (
                    current,
                    current.in_transaction,
                    int(current.execute("PRAGMA query_only").fetchone()[0]),
                )
            )
            return original_resolver(current)

        monkeypatch.setattr(store, "_connect", connect)
        monkeypatch.setattr(
            lineage_module, "resolve_execution_lineage_groups", observe_resolver
        )

        with store.official_ranking_snapshot("BIG_LOTTO") as (
            targets,
            cells,
            resolutions,
        ):
            cell_rows = list(cells)
            assert connect_calls == 1
            assert len(targets) == 3
            actual_cells = {
                row["cell_identity"]
                for row in cell_rows
                if row["cell_identity"] in {
                    "run-old-cell",
                    "run-new-cell",
                    "run-ambiguous-cell",
                }
            }
            assert actual_cells == {
                "run-old-cell",
                "run-new-cell",
                "run-ambiguous-cell",
            }
            assert connection.in_transaction is True
            assert resolved_connections == [(connection, True, 1)]
            by_cohort = {item.cohort_key: item for item in resolutions}
            resolved = by_cohort[("BIG_LOTTO", "strategy-a", "v1")]
            ambiguous = by_cohort[("BIG_LOTTO", "strategy-b", "v1")]
            assert resolved.lineage_status == "RESOLVED"
            assert resolved.observed_execution_versions == ("exec-new", "exec-old")
            assert resolved.effective_execution_version == "exec-new"
            assert ambiguous.lineage_status == "AMBIGUOUS"
            assert ambiguous.effective_execution_version is None
        assert connection.in_transaction is False
    finally:
        connection.close()


@pytest.mark.parametrize("read_mode", [DrawReadMode.EXPERIMENT, cast(DrawReadMode, "experiment")])
def test_experiment_ranking_does_not_fetch_holdout_outcomes(
    monkeypatch: pytest.MonkeyPatch, read_mode: DrawReadMode,
) -> None:
    def selection_end(lottery: str, mode: DrawReadMode) -> int:
        assert lottery == "BIG_LOTTO" and mode is DrawReadMode.EXPERIMENT
        return 115000011

    monkeypatch.setattr(ranking_reads_module, "draw_upper_bound", selection_end)
    connection = _execution_connection()
    try:
        target = {
            "draw_number": "115000011",
            "draw_date": "2026-02-06",
            "main_numbers": [1, 2, 3, 4, 5, 6],
            "special_numbers": [7],
            "source_identity": "synthetic",
        }
        for run_id, target_id, history_id in (
            ("safe", "115000011", "115000010"),
            ("holdout-target", "115000012", "115000010"),
            ("holdout-history", "115000011", "115000012"),
        ):
            run_target = {**target, "draw_number": target_id}
            manifest = {
                "lottery_type": "BIG_LOTTO",
                "execution_version": run_id,
                "dataset_identity": run_id,
                "strategies": [{"strategy_id": "strategy-a", "strategy_version": "v1"}],
                "target_draw_ids": [target_id],
                "targets": [run_target],
                "source_targets": [{**target, "draw_number": history_id}],
                "expected_cells": 1,
            }
            connection.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
                "VALUES(?,?,1)",
                (run_id, json.dumps(manifest)),
            )
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
                (
                    run_id,
                    "BIG_LOTTO",
                    target_id,
                    target["draw_date"],
                    json.dumps(target["main_numbers"]),
                    json.dumps(target["special_numbers"]),
                    target["source_identity"],
                ),
            )
            _cell(connection, run_id, target_draw_id=target_id, execution_version=run_id)
            connection.execute(
                "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
                (run_id, run_id),
            )
        _cell(connection, "unlinked-holdout", target_draw_id="115000012")
        connection.commit()
        connection.execute("PRAGMA query_only=ON")
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        store = SQLiteBackfillStore(
            Path("/unused/synthetic.sqlite3"), ranking_read_mode=read_mode
        )
        monkeypatch.setattr(store, "_connect", lambda: nullcontext(connection))
        with store.official_ranking_data("BIG_LOTTO") as (targets, cells):
            rows = list(cells)
        assert {row["run_id"] for row in targets} == {"safe"}
        assert not any(row.get("target_draw_id") == "115000012" for row in rows)
        assert not any(row.get("run_id") in {"holdout-target", "holdout-history"} for row in rows)
        target_reads = [s for s in statements if "actual_main_numbers_json" in s]
        assert target_reads and all(
            "CAST(target_draw_id AS INTEGER)<=115000011" in s for s in target_reads
        )
        payload_reads = [s for s in statements if "c.payload_json" in s]
        assert payload_reads
        assert all("CAST(c.target_draw_id AS INTEGER)<=115000011" in s for s in payload_reads)
    finally:
        connection.close()


@pytest.mark.parametrize(
    "schema_state",
    ("missing", "invalid_marker", "incomplete_objects"),
)
def test_official_ranking_snapshot_fails_closed_on_invalid_execution_lineage_schema(
    schema_state: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection() if schema_state == "missing" else _execution_connection()
    try:
        if schema_state == "invalid_marker":
            connection.execute(
                "UPDATE replay_backfill_execution_lineage_schema SET checksum='invalid'"
            )
            connection.commit()
        elif schema_state == "incomplete_objects":
            connection.execute(
                "DROP TRIGGER replay_backfill_execution_lineage_immutable_delete"
            )
            connection.commit()

        store = SQLiteBackfillStore(Path("/unused/test-only-invalid-lineage.sqlite3"))
        monkeypatch.setattr(store, "_connect", lambda: nullcontext(connection))

        with pytest.raises(ValueError, match="schema"), store.official_ranking_snapshot(
            "BIG_LOTTO"
        ):
            pytest.fail("invalid execution-lineage schema yielded ranking data")
        assert connection.in_transaction is False
    finally:
        connection.close()


def test_per_cell_lineage_does_not_select_cohort_execution_version() -> None:
    connection = _execution_connection()
    try:
        _cell(
            connection,
            "old-cell",
            execution_version="exec-old",
            dataset_identity="dataset-old",
        )
        _cell(
            connection,
            "new-cell",
            execution_version="exec-new",
            dataset_identity="dataset-new",
        )
        _record(connection, _decision("cell-activate", "ACTIVATE", "old-cell"))
        _record(
            connection,
            _decision("cell-replace", "SUPERSEDE", "old-cell", "new-cell"),
        )

        cell_result = resolve_cell_lineage_groups(connection)[0]
        execution_result = resolve_execution_lineage_groups(connection)[0]

        assert cell_result.lineage_status == "ACTIVE"
        assert cell_result.terminal_cell_identity == "new-cell"
        assert execution_result.lineage_status == "AMBIGUOUS"
        assert execution_result.effective_execution_version is None
    finally:
        connection.close()
