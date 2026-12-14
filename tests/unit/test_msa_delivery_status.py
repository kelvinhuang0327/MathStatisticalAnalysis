from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from tools import msa_delivery_status as delivery_status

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


def test_with_ranking_confirms_done_rates_and_downgrades_missing_rate(
    delivery_fixture: tuple[Path, list[ReplayStrategyInventoryItem]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, inventory = delivery_fixture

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
