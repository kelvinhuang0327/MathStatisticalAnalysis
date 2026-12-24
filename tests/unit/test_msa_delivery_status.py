# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from tools import msa_delivery_status as delivery_status
from tools.msa_merge_lineage_chain import plan_latest_complete_chains
from tools.msa_merge_lineage_decisions import plan_single_version_activations

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.domain.draws import LotteryType
from lottolab.domain.replay_strategy_inventory import (
    ReplayDataStatus,
    ReplayExecutionCapability,
    ReplayLifecycleStatus,
    ReplayStrategyAdapterMapping,
    ReplayStrategyBindingEvidence,
    ReplayStrategyIdentityMapping,
    ReplayStrategyInventoryItem,
)
from lottolab.infrastructure.persistence import project_database_paths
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


def _inventory_item(
    strategy_id: str,
    *,
    lottery: LotteryType = LotteryType.DAILY_539,
    executable: bool = True,
    mapping_kind: str = "PRIMARY",
) -> ReplayStrategyInventoryItem:
    version = "v1"
    mapping = ReplayStrategyIdentityMapping(
        source_kind="FIXTURE",
        source_locator="fixture://inventory",
        strategy_id=strategy_id,
        strategy_version=version,
        mapping_kind=mapping_kind,
    )
    if executable:
        capability = ReplayExecutionCapability.EXECUTABLE
        adapter = ReplayStrategyAdapterMapping(
            replay_adapter="fixture",
            implementation_locator="fixture.Adapter",
            strategy_id=strategy_id,
            strategy_version=version,
        )
        binding_sources = (
            ReplayStrategyBindingEvidence(
                lottery_type=lottery,
                strategy_id=strategy_id,
                strategy_version=version,
                source_kind="FIXTURE",
                source_locator="fixture://binding",
            ),
        )
        data_status = ReplayDataStatus.HAS_HISTORY
        history_count = 1
        reconstructable = True
        wrapper_callable = True
        native_binding = True
        block_reason = None
    else:
        capability = ReplayExecutionCapability.UNAVAILABLE
        adapter = None
        binding_sources = ()
        data_status = ReplayDataStatus.NO_HISTORY
        history_count = 0
        reconstructable = False
        wrapper_callable = False
        native_binding = False
        block_reason = "fixture adapter unavailable"
    return ReplayStrategyInventoryItem(
        lottery_type=lottery,
        strategy_id=strategy_id,
        display_name=strategy_id,
        strategy_version=version,
        source_kind="FIXTURE",
        source_locator="fixture://inventory",
        lifecycle_status=ReplayLifecycleStatus.ONLINE,
        replay_data_status=data_status,
        execution_capability=capability,
        reconstruction_reason="fixture",
        historical_data_count=history_count,
        alias_or_identity_mapping=(mapping,),
        adapter_mapping=adapter,
        backfill_native_binding=native_binding,
        reconstructable=reconstructable,
        wrapper_callable=wrapper_callable,
        execution_block_reason=block_reason,
        backfill_native_binding_sources=binding_sources,
    )


def _open_fixture(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    assert install_cell_lineage_schema(connection)
    connection.commit()
    connection.execute("BEGIN IMMEDIATE")
    assert install_execution_lineage_schema(connection)
    connection.commit()
    return connection


def _seed_cell(
    connection: sqlite3.Connection,
    *,
    strategy_id: str,
    execution_version: str = "exec-1",
    lottery: str = "DAILY_539",
    status: str = "COMPLETE",
    manifest_strategy_id: str | None = None,
    run_id: str | None = None,
) -> str:
    selected_run_id = run_id or f"run-{strategy_id}-{execution_version}"
    draw_id = "115000001"
    manifest = {
        "run_id": selected_run_id,
        "lottery_type": lottery,
        "execution_version": execution_version,
        "target_draw_ids": [draw_id],
        "expected_cells": 1,
        "strategies": [
            {
                "strategy_id": manifest_strategy_id or strategy_id,
                "strategy_version": "v1",
                "execution_version": execution_version,
            }
        ],
    }
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
        "VALUES(?,?,1,?)",
        (selected_run_id, json.dumps(manifest, separators=(",", ":")), "2026-01-01T00:00:00Z"),
    )
    connection.execute(
        "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
        (
            selected_run_id,
            lottery,
            draw_id,
            "2026-01-01",
            "[1,2,3,4,5]",
            "[]",
            f"source:{selected_run_id}",
        ),
    )
    cell_identity = f"cell-{strategy_id}-{execution_version}"
    connection.execute(
        "INSERT INTO replay_backfill_cells(" 
        "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
        "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
        "payload_json,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
        (
            cell_identity,
            lottery,
            strategy_id,
            "v1",
            execution_version,
            f"dataset:{selected_run_id}",
            draw_id,
            "2026-01-01",
            status,
            f"result:{selected_run_id}",
            "{}",
        ),
    )
    connection.execute(
        "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
        (selected_run_id, cell_identity),
    )
    return selected_run_id


def _activate(
    connection: sqlite3.Connection,
    *,
    strategy_id: str,
    execution_version: str = "exec-1",
    lottery: str = "DAILY_539",
) -> None:
    decision = ExecutionLineageDecision(
        decision_id=f"activate-{lottery}-{strategy_id}-{execution_version}",
        decision_type="ACTIVATE",
        lottery_type=lottery,
        strategy_id=strategy_id,
        strategy_version="v1",
        execution_version=execution_version,
        replacement_execution_version=None,
        decision_actor="fixture",
        decision_basis="fixture activation",
        source_locator="fixture://manifest",
        source_sha256="a" * 64,
    )
    if not connection.in_transaction:
        connection.execute("BEGIN IMMEDIATE")
    record_execution_lineage_decision(connection, decision)
    connection.commit()


@pytest.fixture
def delivery_fixture(tmp_path: Path) -> tuple[Path, list[ReplayStrategyInventoryItem]]:
    database = tmp_path / "fixture.sqlite3"
    connection = _open_fixture(database)
    try:
        _seed_cell(connection, strategy_id="done")
        _seed_cell(connection, strategy_id="done-no-rate")
        _seed_cell(connection, strategy_id="not-executable", status="FAILED")
        _seed_cell(connection, strategy_id="no-ranking-window", status="FAILED")
        _seed_cell(connection, strategy_id="no-manifest", manifest_strategy_id="wrong")
        _seed_cell(connection, strategy_id="unresolved")
        _seed_cell(connection, strategy_id="multi", execution_version="exec-a")
        _seed_cell(connection, strategy_id="multi", execution_version="exec-b")
        _seed_cell(
            connection,
            strategy_id="no-boundary",
            lottery="POWER_LOTTO",
        )
        _activate(connection, strategy_id="done")
        _activate(connection, strategy_id="done-no-rate")
        _activate(connection, strategy_id="not-executable")
        _activate(connection, strategy_id="no-ranking-window")
        connection.commit()
    finally:
        connection.close()

    inventory = [
        _inventory_item("done"),
        _inventory_item("done-no-rate"),
        _inventory_item("multi"),
        _inventory_item("no-manifest"),
        _inventory_item("no-boundary", lottery=LotteryType.POWER_LOTTO),
        _inventory_item("no-cells"),
        _inventory_item("not-executable", executable=False),
        _inventory_item("alias", mapping_kind="ALIAS"),
        _inventory_item("no-ranking-window"),
        _inventory_item("unresolved"),
    ]
    return database, inventory


def test_fixture_assigns_every_bucket_and_reports_skips(
    delivery_fixture: tuple[Path, list[ReplayStrategyInventoryItem]],
) -> None:
    database, inventory = delivery_fixture
    report = delivery_status.build_report(
        database,
        inventory=inventory,
        selection_bounds={"DAILY_539": 115000100},
        origin_sha="1" * 40,
        generated_at="2026-12-14T00:00:00Z",
    )

    actual = {str(row["bucket"]) for row in report["strategies"]}
    assert actual == set(delivery_status.BUCKETS)
    assert report["summary"]["DAILY_539"]["denominator"] == 9
    assert report["summary"]["POWER_LOTTO"]["bucket_counts"]["NO_BOUNDARY"] == 1
    assert report["skipped_cohorts"]["by_reason"]["NO_MATCHING_RUN_MANIFEST"] == 1
    assert report["skipped_cohorts"]["by_reason"]["NO_EXPERIMENT_BOUNDARY"] == 1
    assert report["skipped_cohorts"]["by_reason"]["EXISTING_LINEAGE_DECISION"] == 4
    assert report["skipped_cohorts"]["count"] == 6


def test_batched_single_version_activation_plan_matches_official_planner(
    delivery_fixture: tuple[Path, list[ReplayStrategyInventoryItem]],
    tmp_path: Path,
) -> None:
    database, _inventory = delivery_fixture
    connection = delivery_status._read_only_connection(database)
    evidence_directory = tmp_path / "lineage-evidence"
    selection_bounds = {"DAILY_539": 115000100}
    try:
        expected = plan_single_version_activations(
            connection,
            evidence_directory,
            selection_bounds=selection_bounds,
        )
        actual = delivery_status._fast_single_version_activation_plan(
            connection,
            evidence_directory,
            selection_bounds=selection_bounds,
        )
        assert actual == expected
    finally:
        connection.close()


def test_batched_chain_status_matches_official_planner(
    delivery_fixture: tuple[Path, list[ReplayStrategyInventoryItem]],
    tmp_path: Path,
) -> None:
    database, _inventory = delivery_fixture
    connection = delivery_status._read_only_connection(database)
    evidence_directory = tmp_path / "lineage-evidence"
    try:
        activation_plan = delivery_status._fast_single_version_activation_plan(
            connection,
            evidence_directory,
            selection_bounds={"DAILY_539": 115000100},
        )
        expected = plan_latest_complete_chains(connection, evidence_directory)
        actual = delivery_status._fast_chain_status(connection, activation_plan)
        assert actual == (
            {candidate.cohort_key for candidate in expected.candidates},
            {skipped.cohort_key: skipped.reason for skipped in expected.skipped},
        )
    finally:
        connection.close()


def test_batched_active_complete_counts_match_legacy_queries(
    delivery_fixture: tuple[Path, list[ReplayStrategyInventoryItem]],
) -> None:
    database, _inventory = delivery_fixture
    connection = delivery_status._read_only_connection(database)
    active_versions = {
        ("DAILY_539", "done", "v1"): "exec-1",
        ("DAILY_539", "not-executable", "v1"): "exec-1",
        ("DAILY_539", "multi", "v1"): "exec-a",
        ("DAILY_539", "no-cells", "v1"): "exec-1",
    }
    try:
        actual = delivery_status._active_complete_cell_counts(connection, active_versions)
        selected_json = json.dumps(
            [(*key, version) for key, version in sorted(active_versions.items())],
            separators=(",", ":"),
        )
        plan = connection.execute(
            "EXPLAIN QUERY PLAN " + delivery_status._ACTIVE_COMPLETE_CELL_COUNTS_SQL,
            (selected_json,),
        ).fetchall()
        assert any(
            "sqlite_autoindex_replay_backfill_cells_2" in str(row[3]) for row in plan
        )
        expected = {
            key: int(
                connection.execute(
                    "SELECT COUNT(*) FROM replay_backfill_cells "
                    "WHERE lottery_type=? AND strategy_id=? AND strategy_version=? "
                    "AND execution_version=? AND execution_status='COMPLETE'",
                    (*key, execution_version),
                ).fetchone()[0]
            )
            for key, execution_version in active_versions.items()
        }
        assert actual == expected
    finally:
        connection.close()


def test_with_ranking_confirms_done_rates_and_downgrades_missing_rate(
    delivery_fixture: tuple[Path, list[ReplayStrategyInventoryItem]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, inventory = delivery_fixture

    def no_cache_registry(_environment: object) -> dict[str, str]:
        return {}

    monkeypatch.setattr(
        project_database_paths,
        "project_database_environment",
        no_cache_registry,
    )

    def fake_ranking_rows(
        _database: Path, _lottery: str, _window: str
    ) -> list[delivery_status.JsonObject]:
        return [
            {
                "strategy_id": "done",
                "strategy_version": "v1",
                "execution_version": "exec-1",
                "rate": 0.25,
            }
        ]

    monkeypatch.setattr(
        delivery_status,
        "_ranking_rows",
        fake_ranking_rows,
    )
    report = delivery_status.build_report(
        database,
        inventory=inventory,
        selection_bounds={"DAILY_539": 115000100},
        origin_sha="1" * 40,
        with_ranking=True,
        ranking_lottery="DAILY_539",
        ranking_window="RECENT_50",
    )

    assert report["ranking_check"]["checked_strategy_count"] == 2
    assert report["ranking_check"]["non_null_rate_count"] == 1
    assert report["ranking_check"]["api_non_null_rate_strategy_count"] == 1
    assert report["ranking_check"]["registered_non_null_rate_strategy_count"] == 1
    assert report["ranking_check"]["status_mismatch_count"] == 0
    done = next(row for row in report["strategies"] if row["strategy_id"] == "done")
    assert done["ranking_rate_status"] == "HAS_VALUE"
    assert done["ranking_rate_values"] == [0.25]
    missing_rate = next(row for row in report["strategies"] if row["strategy_id"] == "done-no-rate")
    assert missing_rate["bucket"] == "NO_RANKING_WINDOW"


def test_markdown_and_json_round_trip_include_completion_summary(
    delivery_fixture: tuple[Path, list[ReplayStrategyInventoryItem]],
    tmp_path: Path,
) -> None:
    database, inventory = delivery_fixture
    report = delivery_status.build_report(
        database,
        inventory=inventory,
        selection_bounds={"DAILY_539": 115000100},
        origin_sha="2" * 40,
    )

    serialized = json.loads(json.dumps(report, ensure_ascii=False))
    markdown = delivery_status.render_markdown(serialized)
    assert "| TOTAL | 2 | 10 |" in markdown
    assert "## Single-version skipped cohorts" in markdown
    assert "NO_MATCHING_RUN_MANIFEST" in markdown
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(serialized), encoding="utf-8")
    cached = delivery_status.load_cached_report(report_path, database, "2" * 40)
    assert cached == serialized


def test_rankable_windows_excludes_targets_after_selection_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fixed_draw_upper_bound(_lottery: str, _mode: DrawReadMode) -> int:
        return 115000100

    monkeypatch.setattr(delivery_status, "draw_upper_bound", fixed_draw_upper_bound)
    connection = _open_fixture(tmp_path / "mixed-cutoff.sqlite3")
    valid_ids = [str(115000001 + offset) for offset in range(30)]
    future_ids = [str(115000101 + offset) for offset in range(30)]
    draw_ids = [*valid_ids, *future_ids]
    run_id = "mixed-cutoff-run"
    manifest = {
        "run_id": run_id,
        "lottery_type": "DAILY_539",
        "execution_version": "exec-1",
        "target_draw_ids": draw_ids,
        "expected_cells": len(draw_ids),
        "strategies": [
            {
                "strategy_id": "mixed-cutoff",
                "strategy_version": "v1",
                "execution_version": "exec-1",
            }
        ],
    }
    try:
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
            "VALUES(?,?,?,?)",
            (
                run_id,
                json.dumps(manifest, separators=(",", ":")),
                len(draw_ids),
                "2026-01-01T00:00:00Z",
            ),
        )
        for index, draw_id in enumerate(draw_ids):
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
                (
                    run_id,
                    "DAILY_539",
                    draw_id,
                    "2026-01-01",
                    "[1,2,3,4,5]",
                    "[]",
                    f"source:{run_id}:{draw_id}",
                ),
            )
            cell_identity = f"cell-mixed-cutoff-{draw_id}"
            connection.execute(
                "INSERT INTO replay_backfill_cells("
                "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
                "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
                "payload_json,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
                (
                    cell_identity,
                    "DAILY_539",
                    "mixed-cutoff",
                    "v1",
                    "exec-1",
                    f"dataset:{run_id}",
                    draw_id,
                    "2026-01-01",
                    "COMPLETE",
                    f"result:{run_id}:{draw_id}",
                    json.dumps({"ordinal": index}),
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
                (run_id, cell_identity),
            )
        connection.commit()
        _activate(connection, strategy_id="mixed-cutoff")
    finally:
        connection.close()

    report = delivery_status.build_report(
        tmp_path / "mixed-cutoff.sqlite3",
        inventory=[_inventory_item("mixed-cutoff")],
        selection_bounds={"DAILY_539": 115000100},
    )
    row = next(
        row for row in report["strategies"] if row["strategy_id"] == "mixed-cutoff"
    )
    assert row["rankable_windows"] == ["FULL"]


def test_batched_rankable_windows_matches_legacy_status_and_cutoff_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fixed_draw_upper_bound(_lottery: str, _mode: DrawReadMode) -> int:
        return 115000100

    monkeypatch.setattr(delivery_status, "draw_upper_bound", fixed_draw_upper_bound)
    connection = _open_fixture(tmp_path / "batched-rankable.sqlite3")
    short_ids = [str(11500001 + offset) for offset in range(30)]
    long_ids = [str(115000071 + offset) for offset in range(30)]
    future_ids = [str(115000101 + offset) for offset in range(20)]
    eligible_ids = [*short_ids, *long_ids, *future_ids]

    def seed_run(
        strategy_id: str,
        execution_version: str,
        target_ids: list[str],
        *,
        incomplete_status: str | None = None,
    ) -> None:
        run_id = f"run-{strategy_id}-{execution_version}"
        manifest = {
            "run_id": run_id,
            "lottery_type": "DAILY_539",
            "execution_version": execution_version,
            "target_draw_ids": target_ids,
            "expected_cells": len(target_ids),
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
            (
                run_id,
                json.dumps(manifest, separators=(",", ":")),
                len(target_ids),
                "2026-01-01T00:00:00Z",
            ),
        )
        for index, draw_id in enumerate(target_ids):
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES(?,?,?,?,?,?,?)",
                (
                    run_id,
                    "DAILY_539",
                    draw_id,
                    "2026-01-01",
                    "[1,2,3,4,5]",
                    "[]",
                    f"source:{run_id}:{draw_id}",
                ),
            )
            status = (
                incomplete_status
                if incomplete_status is not None and index < 10
                else "COMPLETE"
            )
            cell_identity = f"cell-{run_id}-{draw_id}"
            connection.execute(
                "INSERT INTO replay_backfill_cells("
                "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
                "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
                "payload_json,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
                (
                    cell_identity,
                    "DAILY_539",
                    strategy_id,
                    "v1",
                    execution_version,
                    f"dataset:{run_id}",
                    draw_id,
                    "2026-01-01",
                    status,
                    f"result:{run_id}:{draw_id}",
                    "{}",
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
                (run_id, cell_identity),
            )

    try:
        seed_run("eligible", "exec-1", eligible_ids)
        seed_run("failed", "exec-1", eligible_ids, incomplete_status="FAILED")
        seed_run("warmup", "exec-1", eligible_ids, incomplete_status="NOT_ELIGIBLE")
        seed_run("not-applicable", "exec-1", eligible_ids, incomplete_status="TYPED_CLOSURE")
        seed_run("multi", "exec-old", eligible_ids, incomplete_status="FAILED")
        seed_run("multi", "exec-new", eligible_ids)
        connection.commit()
    finally:
        connection.close()

    database = tmp_path / "batched-rankable.sqlite3"
    read_connection = delivery_status._read_only_connection(database)

    def legacy_result(key: delivery_status.StrategyKey, version: str) -> list[str]:
        rows = read_connection.execute(
            "SELECT rc.run_id,COUNT(DISTINCT t.target_draw_id),"
            "COUNT(DISTINCT CASE WHEN c.execution_status='COMPLETE' "
            "THEN c.target_draw_id END),COUNT(DISTINCT c.target_draw_id) "
            "FROM replay_backfill_run_cells rc "
            "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
            "JOIN replay_backfill_runs r ON r.run_id=rc.run_id "
            "JOIN replay_backfill_targets t ON t.run_id=r.run_id "
            "AND t.lottery_type=c.lottery_type AND t.target_draw_id=c.target_draw_id "
            "WHERE c.lottery_type=? AND c.strategy_id=? AND c.strategy_version=? "
            "AND c.execution_version=? AND CAST(t.target_draw_id AS INTEGER)<=? "
            "GROUP BY rc.run_id",
            (*key, version, 115000100),
        )
        windows: set[str] = set()
        for _run_id, target_count, complete_count, cell_count in rows:
            total = int(target_count)
            if total > 0 and int(complete_count) == total and int(cell_count) == total:
                windows.add("FULL")
                if total >= 50:
                    windows.add("RECENT_50")
        return [window for window in delivery_status.WINDOWS if window in windows]

    try:
        selected = {
            ("DAILY_539", strategy_id, "v1"): version
            for strategy_id, version in (
                ("eligible", "exec-1"),
                ("failed", "exec-1"),
                ("warmup", "exec-1"),
                ("not-applicable", "exec-1"),
                ("multi", "exec-new"),
            )
        }
        batched = delivery_status._rankable_windows_for_identities(
            read_connection, selected
        )
        for key, version in selected.items():
            assert batched[key] == legacy_result(key, version)

        eligible_key = ("DAILY_539", "eligible", "v1")
        assert batched[eligible_key] == ["FULL", "RECENT_50"]
        assert delivery_status._rankable_windows(
            read_connection, eligible_key, "exec-1"
        ) == batched[eligible_key]
        assert batched[("DAILY_539", "failed", "v1")] == []
        assert batched[("DAILY_539", "warmup", "v1")] == []
        assert batched[("DAILY_539", "not-applicable", "v1")] == []
        multi_key = ("DAILY_539", "multi", "v1")
        assert delivery_status._rankable_windows_for_identities(
            read_connection, {multi_key: "exec-old"}
        )[multi_key] == []
    finally:
        read_connection.close()
