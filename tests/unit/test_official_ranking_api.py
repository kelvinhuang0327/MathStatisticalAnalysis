# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportPrivateUsage=false, reportUnusedFunction=false
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from fractions import Fraction
from math import comb
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import lottolab.infrastructure.persistence.replay_backfill_store as store_module
import lottolab.infrastructure.persistence.replay_official_ranking_reads as ranking_reads_module
import lottolab.interfaces.api.replay_backfill as api_module
from lottolab.application import replay_official_ranking as ranking_module
from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.application.replay_official_ranking import (
    RELIABILITY_FIELDS,
    _aggregate_ranking_materialized,
    aggregate_ranking,
)
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.persistence.official_ranking_result_cache import (
    OfficialRankingResultCache,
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
    SQLiteBackfillStore,
)


@pytest.fixture(autouse=True)
def _use_synthetic_official_ranking_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        api_module,
        "_official_ranking_cache",
        OfficialRankingResultCache(
            tmp_path / "official-ranking-cache",
            program_digest=lambda: "synthetic-api-test-program",
        ),
    )


def _normalized_rows(rows: list[dict[str, Any]]) -> list[str]:
    """Per-run fields only: the cross-run comparison is added after the reducer."""
    return sorted(
        json.dumps(
            {k: v for k, v in row.items() if k not in ranking_module.COMPARISON_FIELDS},
            sort_keys=True,
        )
        for row in json.loads(json.dumps(rows))
    )


def _insert_run_inventory(
    connection: sqlite3.Connection,
    run_id: str,
    lottery_type: str,
    strategy_id: str,
    strategy_version: str,
    *,
    target_count: int,
) -> None:
    connection.execute(
        "INSERT INTO replay_backfill_strategy_inventory "
        "(run_id,lottery_type,strategy_id,strategy_version,display_name,lifecycle_status,"
        "data_status,source_kind,executable,available_target_count,training_status,"
        "source_identity) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            lottery_type,
            strategy_id,
            strategy_version,
            strategy_id,
            "ONLINE",
            "REBUILDABLE",
            "NATIVE_REPLAY",
            1,
            target_count,
            "UNKNOWN",
            "fixture",
        ),
    )


def _insert_ranking_run(
    connection: sqlite3.Connection,
    run_id: str,
    strategy_pairs: list[tuple[str, str]],
    target_ids: list[str],
    *,
    declared_target_ids: list[str] | None = None,
    stored_expected_cells: int | None = None,
    manifest_expected_cells: int | None = None,
    execution_version: str = "execution-v1",
    scoring_metadata: dict[str, Any] | None = None,
) -> None:
    declared_ids = target_ids if declared_target_ids is None else declared_target_ids
    unique_strategy_pairs = list(dict.fromkeys(strategy_pairs))
    expected = len(set(declared_ids)) * len(unique_strategy_pairs)
    targets = [
        {
            "draw_number": draw_id,
            "draw_date": (date(2026, 1, 1) + timedelta(days=int(draw_id[-6:]) - 1)).isoformat(),
            "main_numbers": [1, 2, 3, 4, 5, 6],
            "special_numbers": [7],
            "source_identity": "dataset",
        }
        for draw_id in declared_ids
    ]
    manifest = {
        "lottery_type": "BIG_LOTTO",
        "execution_version": execution_version,
        "dataset_identity": "dataset-v1",
        "rule": "RULE_N",
        "rule_boundary_exclusive": "103000081",
        "scorer_sha256": "a" * 64,
        "prize_rule_version": "synthetic-prize-v1",
        "strategies": [
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "strategy_name": strategy_id,
            }
            for strategy_id, strategy_version in strategy_pairs
        ],
        "target_draw_ids": declared_ids,
        "targets": targets,
        "expected_cells": expected if manifest_expected_cells is None else manifest_expected_cells,
    }
    if scoring_metadata is not None:
        manifest.update(scoring_metadata)
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES (?,?,?)",
        (
            run_id,
            json.dumps(manifest),
            expected if stored_expected_cells is None else stored_expected_cells,
        ),
    )
    for strategy_id, strategy_version in unique_strategy_pairs:
        _insert_run_inventory(
            connection,
            run_id,
            "BIG_LOTTO",
            strategy_id,
            strategy_version,
            target_count=len(set(declared_ids)),
        )
    for draw_id in set(declared_ids):
        target = next(item for item in targets if item["draw_number"] == draw_id)
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,?)",
            (
                run_id,
                "BIG_LOTTO",
                draw_id,
                target["draw_date"],
                json.dumps(target["main_numbers"]),
                json.dumps(target["special_numbers"]),
                "dataset",
            ),
        )


def _insert_ranking_cell(
    connection: sqlite3.Connection,
    run_id: str,
    strategy_id: str,
    strategy_version: str,
    draw_id: str,
    *,
    status: str = "COMPLETE",
    execution_version: str = "execution-v1",
    provenance: str | None = "VERIFIED",
) -> None:
    cell_id = f"{run_id}:{strategy_id}:{strategy_version}:{draw_id}"
    draw_date = (date(2026, 1, 1) + timedelta(days=int(draw_id[-6:]) - 1)).isoformat()
    ticket = [1, 2, 7, 8, 9, 10]
    payload: dict[str, Any] = {}
    if provenance is not None:
        payload["source_history_provenance_status"] = provenance
    if status == "COMPLETE":
        payload = {
            **payload,
            "expected_native_ticket_count": 1,
            "predicted_tickets": [
                {"ticket_position": 1, "main_numbers": ticket, "special_number": None}
            ],
            "winning_numbers": {"main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 7},
        }
    connection.execute(
        "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
        "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
        "execution_status,result_identity,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            cell_id,
            "BIG_LOTTO",
            strategy_id,
            strategy_version,
            execution_version,
            "dataset-v1",
            draw_id,
            draw_date,
            status,
            f"result:{cell_id}",
            json.dumps(payload),
        ),
    )
    connection.execute("INSERT INTO replay_backfill_run_cells VALUES (?,?)", (run_id, cell_id))
    if status == "COMPLETE":
        connection.execute(
            "INSERT INTO replay_backfill_tickets(cell_identity,ticket_position,"
            "main_numbers_json,special_numbers_json) VALUES (?,?,?,?)",
            (cell_id, 1, json.dumps(ticket), "[]"),
        )


def _ranking_scope_equivalence_fixture(database: Path) -> None:
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )
        draw_ids = [str(draw_id) for draw_id in range(100, 162)]
        _insert_ranking_run(connection, "windowed", [("core", "v1")], draw_ids)
        for draw_id in draw_ids:
            if draw_id != "150":
                _insert_ranking_cell(connection, "windowed", "core", "v1", draw_id)
        _insert_ranking_cell(connection, "windowed", "core", "v1", "999")
        _insert_ranking_cell(connection, "windowed", "unexpected", "v1", "120")

        unlinked_above_bound = "windowed:loose:v1:164"
        _insert_ranking_cell(connection, "windowed", "loose", "v1", "164")
        connection.execute(
            "DELETE FROM replay_backfill_run_cells WHERE cell_identity=?",
            (unlinked_above_bound,),
        )
        unlinked_in_window = "windowed:loose:v1:121"
        _insert_ranking_cell(connection, "windowed", "loose", "v1", "121")
        connection.execute(
            "DELETE FROM replay_backfill_run_cells WHERE cell_identity=?",
            (unlinked_in_window,),
        )

        _insert_ranking_run(
            connection, "undetermined", [("uncertain", "v1")], ["110", "111"]
        )
        for draw_id in ("110", "111"):
            _insert_ranking_cell(connection, "undetermined", "uncertain", "v1", draw_id)
        manifest_row = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id='undetermined'"
        ).fetchone()
        manifest = json.loads(manifest_row[0])
        manifest["target_draw_ids"].append("112")
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id='undetermined'",
            (json.dumps(manifest),),
        )

        _insert_ranking_run(
            connection,
            "invalid",
            [],
            ["113"],
            stored_expected_cells=1,
            manifest_expected_cells=1,
        )
        manifest_row = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id='invalid'"
        ).fetchone()
        manifest = json.loads(manifest_row[0])
        manifest["target_draw_ids"] = ["113", "113"]
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id='invalid'",
            (json.dumps(manifest),),
        )
        _insert_ranking_cell(connection, "invalid", "unregistered", "v1", "113")

        _insert_ranking_run(
            connection,
            "windowed-other-execution",
            [("core", "v1")],
            ["100", "101", "102"],
            execution_version="execution-v2",
        )
        for draw_id in ("100", "101", "102"):
            _insert_ranking_cell(
                connection,
                "windowed-other-execution",
                "core",
                "v1",
                draw_id,
                execution_version="execution-v2",
            )


def _ranking_scope_fingerprint(
    targets: list[dict[str, Any]], cells: list[dict[str, Any]]
) -> str:
    payload = json.loads(json.dumps({"targets": targets, "cells": cells}))
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def test_ranking_scope_rows_match_baseline_for_all_windows_and_read_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "scope-equivalence.sqlite3"
    _ranking_scope_equivalence_fixture(database)
    monkeypatch.setattr(store_module, "validate_database_path", lambda path: path)
    monkeypatch.setattr(ranking_reads_module, "draw_upper_bound", lambda _lottery, _mode: 163)

    # Frozen outputs were generated with this fixture by the detached baseline
    # worktree at 12b85e959b40b58149cfe64ec3a282290b193616.
    expected = {
        "STANDARD:FULL": "46aa9b697ad813446ae5068fa210f16e9a363c598eb3c899370b1eaf6b5fb437",
        "STANDARD:RECENT_750": "46aa9b697ad813446ae5068fa210f16e9a363c598eb3c899370b1eaf6b5fb437",
        "STANDARD:RECENT_300": "46aa9b697ad813446ae5068fa210f16e9a363c598eb3c899370b1eaf6b5fb437",
        "STANDARD:RECENT_50": "8c47274e4974b1f3538b19df494aacf4d818dec7617c7beee33f91c7950251dc",
        "EXPERIMENT:FULL": "379eefb6bc668ef5e374798f72814c6d0bdc0e4233dc3b724c2d1b55b1e8e736",
        "EXPERIMENT:RECENT_750": "379eefb6bc668ef5e374798f72814c6d0bdc0e4233dc3b724c2d1b55b1e8e736",
        "EXPERIMENT:RECENT_300": "379eefb6bc668ef5e374798f72814c6d0bdc0e4233dc3b724c2d1b55b1e8e736",
        "EXPERIMENT:RECENT_50": "7ef12359ff5deb46e3934f1f2c15f3c98955428320b396ae0f6f73bf169848dc",
    }
    for mode_name, mode in (
        ("STANDARD", DrawReadMode.STANDARD),
        ("EXPERIMENT", DrawReadMode.EXPERIMENT),
    ):
        for window in ("FULL", "RECENT_750", "RECENT_300", "RECENT_50"):
            store = SQLiteBackfillStore(
                database, read_only=True, ranking_read_mode=mode
            )
            with store.official_ranking_data("BIG_LOTTO", window) as (targets, cells):
                cell_rows = list(cells)
            key = f"{mode_name}:{window}"
            assert _ranking_scope_fingerprint(targets, cell_rows) == expected[key]
            assert any(row.get("scope_status") == "UNLINKED" for row in cell_rows)
            assert any(row.get("scope_status") == "OUTSIDE_MANIFEST" for row in cell_rows)
            assert any(row.get("scope_status") == "WINDOW_UNDETERMINED" for row in cell_rows)
            assert any(row.get("manifest_expected") is True for row in cell_rows)
            assert any(
                row.get("run_diagnostic") == "INVALID_MANIFEST_NO_STRATEGY_IDENTITY"
                for row in cell_rows
            )
            has_above_bound = any(row.get("target_draw_id") == "164" for row in cell_rows)
            assert has_above_bound is (mode is DrawReadMode.STANDARD)

    client = _ranking_client(database, monkeypatch)
    for window in ("FULL", "RECENT_750", "RECENT_300", "RECENT_50"):
        response = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": window, "include_excluded": True},
        )
        assert response.status_code == 200, response.text
        response_rows = [
            *response.json()["items"],
            *(response.json().get("excluded_items") or []),
        ]
        assert any(
            "execution lineage withheld" in row.get("unknown_reason", "")
            for row in response_rows
        )


def _install_synthetic_execution_lineage(
    database: Path,
    decisions: list[ExecutionLineageDecision] | None = None,
) -> None:
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        install_cell_lineage_schema(connection)
        install_execution_lineage_schema(connection)
        if decisions is None:
            cohorts: dict[tuple[str, str, str], set[str]] = {}
            for lottery, strategy, version, execution in connection.execute(
                "SELECT DISTINCT lottery_type,strategy_id,strategy_version,execution_version "
                "FROM replay_backfill_cells"
            ):
                cohorts.setdefault((lottery, strategy, version), set()).add(execution)
            decisions = [
                ExecutionLineageDecision(
                    decision_id=f"synthetic-activate-{index}",
                    decision_type="ACTIVATE",
                    lottery_type=lottery,
                    strategy_id=strategy,
                    strategy_version=version,
                    execution_version=execution,
                    replacement_execution_version=None,
                    decision_actor="synthetic-test-fixture",
                    decision_basis="explicit isolated API fixture lineage",
                    source_locator="synthetic://official-ranking-api-test",
                    source_sha256="a" * 64,
                )
                for index, ((lottery, strategy, version), executions) in enumerate(
                    sorted(cohorts.items())
                )
                if len(executions) == 1
                for execution in sorted(executions)
            ]
        for decision in decisions:
            record_execution_lineage_decision(connection, decision)
        connection.commit()


def _ranking_client(
    database: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    install_lineage: bool = True,
    execution_decisions: list[ExecutionLineageDecision] | None = None,
) -> TestClient:
    if install_lineage:
        _install_synthetic_execution_lineage(database, execution_decisions)
    monkeypatch.setattr(store_module, "validate_database_path", lambda path: path)
    monkeypatch.setattr(
        api_module,
        "project_database_environment",
        lambda _: {"LOTTOLAB_REPLAY_BACKFILL_DB": str(database)},
    )
    monkeypatch.setattr(
        api_module, "load_replay_strategy_inventory", lambda: SimpleNamespace(items=[])
    )
    app = FastAPI()
    app.include_router(
        api_module.create_replay_backfill_router(SQLiteBackfillStore(database, read_only=True))
    )
    return TestClient(app)


def test_official_ranking_api_selects_rule_by_target_within_one_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "era.sqlite3"
    issues = ["103000080", "103000081"]
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(connection, "mixed", [("synthetic", "v1")], issues)
        for issue in issues:
            _insert_ranking_cell(connection, "mixed", "synthetic", "v1", issue)
    client = _ranking_client(database, monkeypatch)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
    )
    assert response.status_code == 200
    row, = response.json()["items"]
    mean = (Fraction(4654, 249711) + Fraction(7729, 249711)) / 2
    assert row["target_ids"] == issues
    assert (row["successes"], row["evaluated"], row["missing"], row["rate"]) == (1, 2, 0, 0.5)
    assert row["baseline"] == row["exact_expectation"] == float(mean)
    assert row["structural_gain"] == 0
    assert row["predictive_gain"] == row["delta"] == float(Fraction(1, 2) - mean)


def test_official_ranking_api_uses_saved_tickets_for_all_three_lotteries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "fixture.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        for lottery, run in [("BIG_LOTTO", "b"), ("POWER_LOTTO", "p"), ("DAILY_539", "d")]:
            issue = "103000081" if lottery == "BIG_LOTTO" else "1"
            is_daily = lottery == "DAILY_539"
            is_power = lottery == "POWER_LOTTO"
            winning = [1, 2, 3, 4, 5] if is_daily else [1, 2, 3, 4, 5, 6]
            ticket = [1, 2, 8, 9, 10] if is_daily else [1, 2, 3, 8, 9, 10]
            if lottery == "BIG_LOTTO":
                ticket = [1, 2, 7, 8, 9, 10]
            special = None if is_daily else 7
            ticket_special = 7 if is_power else None
            connection.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
                "VALUES (?, ?, ?)",
                (
                    run,
                    json.dumps(
                        {
                            "lottery_type": lottery,
                            "execution_version": "e",
                            "dataset_identity": "d",
                            "rule": "RULE_N",
                            "rule_boundary_exclusive": "103000081",
                            "scorer_sha256": "b" * 64,
                            "prize_rule_version": "synthetic-prize-v1",
                            "strategies": [
                                {
                                    "strategy_id": "unregistered",
                                    "strategy_version": "v",
                                    "strategy_name": "Unregistered",
                                }
                            ],
                            "target_draw_ids": [issue],
                            "expected_cells": 1,
                            "targets": [
                                {
                                    "draw_number": issue,
                                    "draw_date": "2026-01-01",
                                    "main_numbers": winning,
                                    "special_numbers": [] if special is None else [special],
                                    "source_identity": "source",
                                }
                            ],
                        }
                    ),
                    1,
                ),
            )
            _insert_run_inventory(connection, run, lottery, "unregistered", "v", target_count=1)
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,?)",
                (
                    run,
                    lottery,
                    issue,
                    "2026-01-01",
                    json.dumps(winning),
                    json.dumps([] if special is None else [special]),
                    "source",
                ),
            )
            payload = {
                "source_history_provenance_status": "VERIFIED",
                "expected_native_ticket_count": 1,
                "predicted_tickets": [
                    {
                        "ticket_position": 1,
                        "main_numbers": ticket,
                        "special_number": ticket_special,
                    }
                ],
                "winning_numbers": {"main_numbers": winning, "special_number": special},
            }
            connection.execute(
                "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
                "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
                "execution_status,result_identity,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run,
                    lottery,
                    "unregistered",
                    "v",
                    "e",
                    "d",
                    issue,
                    "2026-01-01",
                    "COMPLETE",
                    "result",
                    json.dumps(payload),
                ),
            )
            connection.execute("INSERT INTO replay_backfill_run_cells VALUES (?,?)", (run, run))
            connection.execute(
                "INSERT INTO replay_backfill_tickets(cell_identity,ticket_position,"
                "main_numbers_json,special_numbers_json) VALUES (?,?,?,?)",
                (
                    run,
                    1,
                    json.dumps(ticket),
                    json.dumps([] if ticket_special is None else [ticket_special]),
                ),
            )
    _install_synthetic_execution_lineage(database)
    monkeypatch.setattr(store_module, "validate_database_path", lambda p: p)
    monkeypatch.setattr(
        api_module,
        "project_database_environment",
        lambda _: {"LOTTOLAB_REPLAY_BACKFILL_DB": str(database)},
    )
    monkeypatch.setattr(
        api_module, "load_replay_strategy_inventory", lambda: SimpleNamespace(items=[])
    )
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    app = FastAPI()
    app.include_router(
        api_module.create_replay_backfill_router(SQLiteBackfillStore(database, read_only=True))
    )
    client = TestClient(app)
    for lottery in (LotteryType.BIG_LOTTO, LotteryType.POWER_LOTTO, LotteryType.DAILY_539):
        response = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": lottery.value, "window": "RECENT_50"},
        )
        assert response.status_code == 200, response.text
        row = response.json()["items"][0]
        payload = response.json()
        verdict = payload["family_verdict"]
        assert verdict["ranked"] == sum(item["rank"] is not None for item in payload["items"])
        assert verdict["verdict"] in {
            "PREDICTION_SIGNIFICANT",
            "LAYOUT_ONLY",
            "NO_EDGE",
            "NOT_ENOUGH_DATA",
        }
        assert row["registered"] is False
        assert row["ticket_count"] == 1
        assert (row["successes"], row["evaluated"], row["rank"]) == (1, 1, 1)
        if lottery == LotteryType.POWER_LOTTO:
            assert row["baseline"] == float(Fraction(15490, 131461))
            assert (
                row["unknown"],
                row["exact_expectation"],
                row["structural_gain"],
                row["predictive_gain"],
            ) == (
                0,
                float(Fraction(15490, 131461)),
                0.0,
                float(1 - Fraction(15490, 131461)),
            )
    # General Prize (three main hits without special) counts as a win.
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_tickets SET main_numbers_json=? WHERE cell_identity='b'",
            (json.dumps([1, 2, 3, 8, 9, 10]),),
        )
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=json_set(payload_json, "
            "'$.predicted_tickets[0].main_numbers', json(?)) WHERE cell_identity='b'",
            (json.dumps([1, 2, 3, 8, 9, 10]),),
        )
    general_response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "RECENT_50"},
    )
    assert general_response.status_code == 200
    general = general_response.json()["items"][0]
    assert (general["successes"], general["evaluated"]) == (1, 1)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_tickets SET main_numbers_json=? WHERE cell_identity='b'",
            (json.dumps([1, 2, 7, 8, 9, 10]),),
        )
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=json_set(payload_json, "
            "'$.predicted_tickets[0].main_numbers', json(?)) WHERE cell_identity='b'",
            (json.dumps([1, 2, 7, 8, 9, 10]),),
        )
    # Compare the run-streamed reducer with the prior materialized reducer
    # after the JSON round trip for each lottery and every requested window.
    for lottery in ("BIG_LOTTO", "POWER_LOTTO", "DAILY_539"):
        for window in ("FULL", "RECENT_750", "RECENT_300", "RECENT_50"):
            with SQLiteBackfillStore(database, read_only=True).official_ranking_data(
                lottery, window
            ) as (targets, cells):
                evidence = list(cells)
            old = _aggregate_ranking_materialized(lottery, window, targets, evidence, {})
            new = aggregate_ranking(lottery, window, targets, iter(evidence), {})
            assert _normalized_rows(new) == _normalized_rows(old)
    # Missing saved tickets must not be treated as a complete one-ticket set.
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=json_set(payload_json, "
            "'$.expected_native_ticket_count', 2) WHERE cell_identity='b'"
        )
    incomplete = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "RECENT_50"},
    ).json()["items"][0]
    assert (incomplete["unknown"], incomplete["evaluated"], incomplete["rank"]) == (1, 0, None)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=json_set(payload_json, "
            "'$.expected_native_ticket_count', 1) WHERE cell_identity='b'"
        )
    with sqlite3.connect(database) as connection:
        original = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id='b'"
        ).fetchone()[0]
        manifest = json.loads(original)
        manifest["target_draw_ids"].append("2")
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id='b'",
            (json.dumps(manifest),),
        )
    uncertain = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "RECENT_50", "include_excluded": True},
    ).json()["excluded_items"][0]
    assert uncertain["scope_status"] == "WINDOW_UNDETERMINED"
    assert (uncertain["evaluated"], uncertain["rate"], uncertain["rank"]) == (0, None, None)
    for invalid_ids in (["1", "1"], "invalid"):
        invalid = json.loads(original)
        invalid["target_draw_ids"] = invalid_ids
        # Avoid fallback to the valid target list for the malformed-list case.
        invalid.pop("targets", None)
        with sqlite3.connect(database) as connection:
            connection.execute(
                "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id='b'",
                (json.dumps(invalid),),
            )
        row = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": "RECENT_50", "include_excluded": True},
        ).json()["excluded_items"][0]
        assert row["scope_status"] == "WINDOW_UNDETERMINED"
        assert (row["evaluated"], row["rate"], row["rank"]) == (0, None, None)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id='b'", (original,)
        )
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    assert (
        client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": "INVALID"},
        ).status_code
        == 422
    )
    monkeypatch.setattr(api_module, "project_database_environment", lambda _: {})
    assert (
        client.get(
            "/api/v1/replay-backfill/official-ranking", params={"lottery_type": "BIG_LOTTO"}
        ).json()["error_code"]
        == "OFFICIAL_REPLAY_DATABASE_MISMATCH"
    )
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before


def test_recent_window_reads_only_selected_tickets_and_keeps_older_cohort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "fixture.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
            "VALUES ('daily',?,104)",
            (
                json.dumps(
                    {
                        "lottery_type": "DAILY_539",
                        "execution_version": "e1",
                        "dataset_identity": "data1",
                        "rule": "RULE_N",
                        "rule_boundary_exclusive": "103000081",
                        "scorer_sha256": "c" * 64,
                        "prize_rule_version": "synthetic-prize-v1",
                        "strategies": [
                            {
                                "strategy_id": strategy_id,
                                "strategy_version": "v1",
                                "strategy_name": strategy_id,
                            }
                            for strategy_id in ("old-only", "recent")
                        ],
                        "target_draw_ids": [str(i) for i in range(1, 53)],
                        "expected_cells": 104,
                        "targets": [
                            {
                                "draw_number": str(i),
                                "draw_date": (date(2026, 1, 1) + timedelta(days=i - 1)).isoformat(),
                                "main_numbers": [1, 2, 3, 4, 5],
                                "special_numbers": [],
                                "source_identity": "source",
                            }
                            for i in range(1, 53)
                        ],
                    }
                ),
            ),
        )
        for strategy_id in ("old-only", "recent"):
            _insert_run_inventory(
                connection, "daily", "DAILY_539", strategy_id, "v1", target_count=52
            )
        for index in range(52):
            draw_id = str(index + 1)
            draw_date = (date(2026, 1, 1) + timedelta(days=index)).isoformat()
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,?)",
                (
                    "daily",
                    "DAILY_539",
                    draw_id,
                    draw_date,
                    "[1,2,3,4,5]",
                    "[]",
                    "source",
                ),
            )
        for identity, strategy, index in (
            ("old-cell", "old-only", 0),
            ("recent-cell", "recent", 50),
        ):
            draw_id = str(index + 1)
            draw_date = (date(2026, 1, 1) + timedelta(days=index)).isoformat()
            connection.execute(
                "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
                "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
                "execution_status,result_identity,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identity,
                    "DAILY_539",
                    strategy,
                    "v1",
                    "e1",
                    "data1",
                    draw_id,
                    draw_date,
                    "COMPLETE",
                    "result",
                    json.dumps(
                        {
                            "source_history_provenance_status": "VERIFIED",
                            "expected_native_ticket_count": 1,
                            "predicted_tickets": [
                                {
                                    "ticket_position": 1,
                                    "main_numbers": [1, 2, 6, 7, 8],
                                    "special_number": None,
                                }
                            ],
                        }
                    ),
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells VALUES ('daily',?)", (identity,)
            )
            connection.execute(
                "INSERT INTO replay_backfill_tickets(cell_identity,ticket_position,"
                "main_numbers_json,special_numbers_json) VALUES (?,?,?,?)",
                (identity, 1, "[1,2,6,7,8]", "[]"),
            )
        connection.execute(
            "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
            "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
            "execution_status,result_identity,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "unlinked-cell",
                "DAILY_539",
                "unlinked",
                "v1",
                "e1",
                "data1",
                "52",
                "2026-02-21",
                "COMPLETE",
                "result",
                "{}",
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_tickets(cell_identity,ticket_position,"
            "main_numbers_json,special_numbers_json) VALUES (?,?,?,?)",
            ("unlinked-cell", 1, "[1,2,6,7,8]", "[]"),
        )

    monkeypatch.setattr(store_module, "validate_database_path", lambda path: path)
    store = SQLiteBackfillStore(database, read_only=True)
    with store.official_ranking_data("DAILY_539", "RECENT_50") as (targets, cells):
        selected = list(cells)
    assert len(targets) == 50
    old_cell = next(cell for cell in selected if cell["strategy_id"] == "old-only")
    recent_cell = next(
        cell
        for cell in selected
        if cell["strategy_id"] == "recent" and cell["ranking_window_included"]
    )
    unlinked_cell = next(cell for cell in selected if cell["run_id"] == "UNLINKED")
    assert old_cell["ranking_window_included"] is False
    assert old_cell["tickets"] == []
    assert recent_cell["ranking_window_included"] is True
    assert len(recent_cell["tickets"]) == 1
    assert unlinked_cell["tickets"] == []
    assert unlinked_cell["ticket_count"] == 1

    rows = aggregate_ranking("DAILY_539", "RECENT_50", targets, selected, {})
    old_row = next(row for row in rows if row["strategy_id"] == "old-only")
    recent_row = next(row for row in rows if row["strategy_id"] == "recent")
    unlinked_row = next(row for row in rows if row["strategy_id"] == "unlinked")
    assert (old_row["ticket_count"], old_row["evaluated"], old_row["missing"]) == (None, 0, 50)
    assert (
        recent_row["ticket_count"],
        recent_row["successes"],
        recent_row["evaluated"],
    ) == (1, 1, 1)
    assert (unlinked_row["ticket_count"], unlinked_row["evaluated"], unlinked_row["unknown"]) == (
        1,
        0,
        1,
    )


def test_manifest_scope_excludes_history_and_keeps_missing_targets_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "scope.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        for run, ids in (("history", ["201", "202"]), ("no-target", ["301"])):
            manifest: dict[str, Any] = {
                "lottery_type": "DAILY_539",
                "execution_version": "e",
                "dataset_identity": "d",
                "strategies": [{"strategy_id": "s", "strategy_version": "v", "strategy_name": "S"}],
                "target_draw_ids": ids,
                "expected_cells": len(ids),
            }
            if run == "history":
                manifest["targets"] = [
                    {
                        "draw_number": draw,
                        "draw_date": (date(2025, 1, 1) + timedelta(days=int(draw))).isoformat(),
                        "main_numbers": [1, 2, 3, 4, 5],
                        "special_numbers": [],
                        "source_identity": "source",
                    }
                    for draw in ids
                ]
            connection.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
                "VALUES (?,?,?)",
                (run, json.dumps(manifest), len(ids)),
            )
            _insert_run_inventory(connection, run, "DAILY_539", "s", "v", target_count=len(ids))
        for index in range(1, 203):
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,?)",
                (
                    "history",
                    "DAILY_539",
                    str(index),
                    (date(2025, 1, 1) + timedelta(days=index)).isoformat(),
                    "[1,2,3,4,5]",
                    "[]",
                    "source",
                ),
            )
        for run, draw, identity in (
            ("history", "201", "in"),
            ("history", "202", "in-second"),
            ("history", "2", "outside"),
            ("no-target", "301", "unknown"),
        ):
            draw_date = (date(2025, 1, 1) + timedelta(days=int(draw))).isoformat()
            payload = {
                "source_history_provenance_status": "VERIFIED",
                "expected_native_ticket_count": 1,
                "predicted_tickets": [
                    {"ticket_position": 1, "main_numbers": [1, 2, 6, 7, 8], "special_number": None}
                ],
            }
            connection.execute(
                "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
                "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
                "execution_status,result_identity,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    identity,
                    "DAILY_539",
                    "s",
                    "v",
                    "e",
                    "d",
                    draw,
                    draw_date,
                    "COMPLETE",
                    "result",
                    json.dumps(payload),
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells VALUES (?,?)", (run, identity)
            )
            connection.execute(
                "INSERT INTO replay_backfill_tickets(cell_identity,ticket_position,"
                "main_numbers_json,special_numbers_json) VALUES (?,?,?,?)",
                (identity, 1, "[1,2,6,7,8]", "[]"),
            )
    monkeypatch.setattr(store_module, "validate_database_path", lambda p: p)
    with SQLiteBackfillStore(database, read_only=True).official_ranking_data(
        "DAILY_539", "FULL"
    ) as (targets, cells):
        assert {t["target_draw_id"] for t in targets if t["run_id"] == "history"} == {"201", "202"}
        evidence = list(cells)
        rows = aggregate_ranking("DAILY_539", "FULL", targets, iter(evidence), {})
        old = _aggregate_ranking_materialized("DAILY_539", "FULL", targets, evidence, {})
        assert _normalized_rows(rows) == _normalized_rows(old)
    scoped = next(r for r in rows if r["run_id"] == "history" and r["scope_status"] == "MANIFEST")
    assert (scoped["evaluated"], scoped["missing"]) == (2, 0)
    outside = next(r for r in rows if r["scope_status"] == "OUTSIDE_MANIFEST")
    assert (outside["unknown"], outside["missing"], outside["rank"]) == (1, 0, None)
    missing_target = next(r for r in rows if r["run_id"] == "no-target")
    assert (missing_target["unknown"], missing_target["evaluated"], missing_target["rank"]) == (
        1,
        0,
        None,
    )

    # A dated manifest can use a complete, source-bound target row.
    with sqlite3.connect(database) as connection:
        original_manifest = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id='history'"
        ).fetchone()[0]
        partial = json.loads(original_manifest)
        partial["targets"][0].pop("main_numbers")
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id='history'",
            (json.dumps(partial),),
        )
    with SQLiteBackfillStore(database, read_only=True).official_ranking_data(
        "DAILY_539", "FULL"
    ) as (targets, cells):
        rows = aggregate_ranking("DAILY_539", "FULL", targets, cells, {})
    scoped = next(r for r in rows if r["run_id"] == "history" and r["scope_status"] == "MANIFEST")
    assert (scoped["evaluated"], scoped["unknown"], scoped["missing_target_evidence"]) == (2, 0, 0)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id='history'",
            (original_manifest,),
        )

    # The same draw in a different order is still the same draw.
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_targets SET actual_main_numbers_json='[5,4,3,2,1]' "
            "WHERE run_id='history' AND target_draw_id='201'"
        )
    with SQLiteBackfillStore(database, read_only=True).official_ranking_data(
        "DAILY_539", "FULL"
    ) as (targets, cells):
        rows = aggregate_ranking("DAILY_539", "FULL", targets, cells, {})
    scoped = next(r for r in rows if r["run_id"] == "history" and r["scope_status"] == "MANIFEST")
    assert (scoped["evaluated"], scoped["missing_target_evidence"]) == (2, 0)

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_targets SET source_identity='different' "
            "WHERE run_id='history' AND target_draw_id='201'"
        )
    with SQLiteBackfillStore(database, read_only=True).official_ranking_data(
        "DAILY_539", "FULL"
    ) as (targets, cells):
        rows = aggregate_ranking("DAILY_539", "FULL", targets, cells, {})
    scoped = next(r for r in rows if r["run_id"] == "history" and r["scope_status"] == "MANIFEST")
    assert (scoped["evaluated"], scoped["unknown"], scoped["missing_target_evidence"]) == (1, 1, 1)
    assert scoped["rank"] is None

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_targets SET source_identity='source' "
            "WHERE run_id='history' AND target_draw_id='201'"
        )
        old = json.loads(
            connection.execute(
                "SELECT payload_json FROM replay_backfill_cells WHERE cell_identity='in'"
            ).fetchone()[0]
        )
        # A missing special-number field is not a conflict with trusted evidence.
        old["winning_numbers"] = {"main_numbers": [1, 2, 3, 4, 5]}
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity='in'",
            (json.dumps(old),),
        )
    with SQLiteBackfillStore(database, read_only=True).official_ranking_data(
        "DAILY_539", "FULL"
    ) as (targets, cells):
        rows = aggregate_ranking("DAILY_539", "FULL", targets, cells, {})
    scoped = next(r for r in rows if r["run_id"] == "history" and r["scope_status"] == "MANIFEST")
    assert (scoped["evaluated"], scoped["conflicting_target_evidence"]) == (2, 0)
    with sqlite3.connect(database) as connection:
        old["winning_numbers"] = {"main_numbers": [1, 2, 3, 4, 9], "special_number": None}
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity='in'",
            (json.dumps(old),),
        )
        connection.execute(
            "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
            "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
            "execution_status,result_identity,payload_json) SELECT 'other',lottery_type,'other',"
            "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
            "execution_status,result_identity,? FROM replay_backfill_cells "
            "WHERE cell_identity='in'",
            (
                json.dumps(
                    {
                        "source_history_provenance_status": "VERIFIED",
                        "expected_native_ticket_count": 1,
                        "predicted_tickets": [
                            {
                                "ticket_position": 1,
                                "main_numbers": [1, 2, 6, 7, 8],
                                "special_number": None,
                            }
                        ],
                    }
                ),
            ),
        )
        connection.execute("INSERT INTO replay_backfill_run_cells VALUES ('history','other')")
        connection.execute(
            "INSERT INTO replay_backfill_tickets(cell_identity,ticket_position,main_numbers_json,"
            "special_numbers_json) VALUES ('other',1,'[1,2,6,7,8]','[]')"
        )
    with SQLiteBackfillStore(database, read_only=True).official_ranking_data(
        "DAILY_539", "FULL"
    ) as (targets, cells):
        rows = aggregate_ranking("DAILY_539", "FULL", targets, cells, {})
    history_rows = [r for r in rows if r["run_id"] == "history" and r["scope_status"] == "MANIFEST"]
    assert len(history_rows) == 1
    assert all(r["conflicting_target_evidence"] == 1 and r["rank"] is None for r in history_rows)
    assert all(r["unknown"] == 1 for r in history_rows)

    # A target without any date makes the recent-window membership unknowable.
    with sqlite3.connect(database) as connection:
        manifest = json.loads(original_manifest)
        manifest["target_draw_ids"].append("999")
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id='history'",
            (json.dumps(manifest),),
        )
    with SQLiteBackfillStore(database, read_only=True).official_ranking_data(
        "DAILY_539", "RECENT_50"
    ) as (targets, cells):
        rows = aggregate_ranking("DAILY_539", "RECENT_50", targets, cells, {})
    undetermined = [
        r for r in rows if r["run_id"] == "history" and r["scope_status"] == "WINDOW_UNDETERMINED"
    ]
    assert len(undetermined) == 1
    assert all(
        r["evaluated"] == 0 and r["rate"] is None and r["rank"] is None for r in undetermined
    )
    assert all("窗口無法判定" in r["unknown_reason"] for r in undetermined)


def test_numeric_boundary_store_aggregate_api_and_twelve_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import lottolab.application.replay_official_ranking as ranking

    database = tmp_path / "numeric-boundary.sqlite3"
    # This is the independent expected target table, deliberately in reverse order.
    target_table = [(str(i), "2024-01-01") for i in (9, 10, 31)] + [
        (str(100 + i), (date(2024, 1, 1) + timedelta(days=i)).isoformat()) for i in range(1, 50)
    ]
    with sqlite3.connect(database) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        for lottery in ("BIG_LOTTO", "POWER_LOTTO", "DAILY_539"):
            daily = lottery == "DAILY_539"
            winning = [1, 2, 3, 4, 5] if daily else [1, 2, 3, 4, 5, 6]
            special = None if daily else 7
            targets = [
                {
                    "draw_number": i,
                    "draw_date": d,
                    "main_numbers": winning,
                    "special_numbers": [] if daily else [7],
                    "source_identity": "source",
                }
                for i, d in reversed(target_table)
            ]
            conn.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
                "VALUES (?,?,?)",
                (
                    lottery,
                    json.dumps(
                        {
                            "lottery_type": lottery,
                            "execution_version": "e",
                            "dataset_identity": "d",
                            "rule": "RULE_N",
                            "rule_boundary_exclusive": "103000081",
                            "scorer_sha256": "d" * 64,
                            "prize_rule_version": "synthetic-prize-v1",
                            "strategies": [
                                {"strategy_id": "s", "strategy_version": "v", "strategy_name": "S"}
                            ],
                            "target_draw_ids": [t["draw_number"] for t in targets],
                            "expected_cells": len(targets),
                            "targets": targets,
                        }
                    ),
                    len(targets),
                ),
            )
            _insert_run_inventory(conn, lottery, lottery, "s", "v", target_count=len(targets))
            for item in targets:
                draw_id, draw_date = item["draw_number"], item["draw_date"]
                assert isinstance(draw_id, str)
                assert isinstance(draw_date, str)
                ticket = (
                    ([1, 2, 8, 9, 10] if draw_id == "31" else [1, 8, 9, 10, 11])
                    if daily
                    else ([1, 2, 3, 8, 9, 10] if draw_id == "31" else [1, 8, 9, 10, 11, 12])
                )
                ident = lottery + draw_id
                ticket_special = (7 if draw_id == "31" else 8) if lottery == "POWER_LOTTO" else None
                payload = {
                    "source_history_provenance_status": "VERIFIED",
                    "expected_native_ticket_count": 1,
                    "predicted_tickets": [
                        {
                            "ticket_position": 1,
                            "main_numbers": ticket,
                            "special_number": ticket_special,
                        }
                    ],
                    "winning_numbers": {"main_numbers": winning, "special_number": special},
                }
                conn.execute(
                    "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,?)",
                    (
                        lottery,
                        lottery,
                        draw_id,
                        draw_date,
                        json.dumps(winning),
                        json.dumps([] if daily else [7]),
                        "source",
                    ),
                )
                conn.execute(
                    "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
                    "strategy_version,execution_version,dataset_identity,target_draw_id,"
                    "target_draw_date,execution_status,result_identity,payload_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        ident,
                        lottery,
                        "s",
                        "v",
                        "e",
                        "d",
                        draw_id,
                        draw_date,
                        "COMPLETE",
                        "result",
                        json.dumps(payload),
                    ),
                )
                conn.execute("INSERT INTO replay_backfill_run_cells VALUES (?,?)", (lottery, ident))
                conn.execute(
                    "INSERT INTO replay_backfill_tickets(cell_identity,ticket_position,"
                    "main_numbers_json,special_numbers_json) VALUES (?,?,?,?)",
                    (
                        ident,
                        1,
                        json.dumps(ticket),
                        json.dumps([] if ticket_special is None else [ticket_special]),
                    ),
                )
    _install_synthetic_execution_lineage(database)
    monkeypatch.setattr(store_module, "validate_database_path", lambda p: p)
    monkeypatch.setattr(
        api_module,
        "project_database_environment",
        lambda _: {"LOTTOLAB_REPLAY_BACKFILL_DB": str(database)},
    )
    monkeypatch.setattr(
        api_module, "load_replay_strategy_inventory", lambda: SimpleNamespace(items=[])
    )
    sorter_revision = [0]
    monkeypatch.setattr(
        api_module,
        "_official_ranking_cache",
        OfficialRankingResultCache(
            tmp_path / "ranking-cache",
            program_digest=lambda: f"synthetic-sorter-{sorter_revision[0]}",
        ),
    )
    store = SQLiteBackfillStore(database, read_only=True)
    app = FastAPI()
    app.include_router(api_module.create_replay_backfill_router(store))
    client = TestClient(app)
    single_ticket_probability = Fraction(
        sum(comb(6, matches) * comb(43, 6 - matches) for matches in (3, 4, 5, 6)),
        comb(49, 6),
    )
    numeric_key = ranking.ranking_target_sort_key
    results = {}
    for lottery in ("BIG_LOTTO", "POWER_LOTTO", "DAILY_539"):
        for window in ("FULL", "RECENT_750", "RECENT_300", "RECENT_50"):
            variants = []
            for sorter_revision_value, key in enumerate((lambda d, i: (d, i), numeric_key)):
                sorter_revision[0] = sorter_revision_value
                monkeypatch.setattr(ranking, "ranking_target_sort_key", key)
                monkeypatch.setattr(ranking_reads_module, "ranking_target_sort_key", key)
                with store.official_ranking_data(lottery, window) as (targets, cells):
                    selected_cells = list(cells)
                    rows = aggregate_ranking(lottery, window, targets, selected_cells, {})
                response = client.get(
                    "/api/v1/replay-backfill/official-ranking",
                    params={
                        "lottery_type": lottery,
                        "window": window,
                        "include_excluded": True,
                    },
                )
                assert response.status_code == 200
                row = json.loads(json.dumps(rows))[0]
                api_rows = [
                    *response.json()["items"],
                    *(response.json().get("excluded_items") or []),
                ]
                api_row = api_rows[0]
                api_row_without_source = {
                    field: value
                    for field, value in api_row.items()
                    if not field.startswith("parameter_source_")
                    and field != "parameter_lookahead_status"
                    and field != "source_parity"
                }
                assert api_row_without_source == row
                assert api_row["parameter_source_category"] == "PENDING_AUDIT"
                assert api_row["parameter_lookahead_status"] == "NOT_AUDITED"
                assert api_row["source_parity"] == {
                    "conclusion": "NOT_CHECKED",
                    "compared_periods": None,
                    "different_periods": None,
                    "repaired_strategy_id": None,
                    "repaired_strategy_enabled": None,
                }
                if lottery == "BIG_LOTTO":
                    rate = Fraction(api_row["successes"], api_row["evaluated"])
                    expected_api_values = {
                        "rate": rate,
                        "baseline": single_ticket_probability,
                        "delta": rate - single_ticket_probability,
                        "exact_expectation": single_ticket_probability,
                        "structural_gain": Fraction(),
                        "predictive_gain": rate - single_ticket_probability,
                    }
                    for field, exact_value in expected_api_values.items():
                        assert api_row[field] == float(exact_value)
                assert {c["target_draw_id"] for c in selected_cells if c["target_draw_id"]} == set(
                    row["target_ids"]
                )
                variants.append(row)
            old, new = variants
            assert old and new
            if window == "RECENT_50":
                expected_ids = ["31"] + [i for i, _ in target_table[3:]]
                assert new["target_ids"] == expected_ids
                assert old["target_ids"] == ["9", *expected_ids[1:]]
                assert (
                    old["successes"],
                    old["evaluated"],
                    new["successes"],
                    new["evaluated"],
                ) == (0, 50, 1, 50)
                assert old["ticket_sequence_fingerprint"] != new["ticket_sequence_fingerprint"]
                allowed = {
                    "target_ids",
                    "ticket_sequence_fingerprint",
                    "successes",
                    "rate",
                    "delta",
                    "predictive_gain",
                    # Follows the shrunk predictive gain, which moves with one more win.
                    "zero_predictive_gain",
                    *RELIABILITY_FIELDS,
                }
                assert {k: v for k, v in old.items() if k not in allowed} == {
                    k: v for k, v in new.items() if k not in allowed
                }
                if lottery == "BIG_LOTTO":
                    for row in (old, new):
                        exact_rate = Fraction(row["successes"], row["evaluated"])
                        assert row["predictive_gain"] == float(
                            exact_rate - single_ticket_probability
                        )
                    assert old["predictive_gain"] != new["predictive_gain"]
            else:
                assert set(old["target_ids"]) == set(new["target_ids"])
                assert {k: v for k, v in old.items() if k != "target_ids"} == {
                    k: v for k, v in new.items() if k != "target_ids"
                }
            assert (new["missing"], new["unknown"], new["ticket_count"]) == (0, 0, 1)
            if lottery == "POWER_LOTTO":
                assert new["baseline"] == float(Fraction(15490, 131461))
                assert new["rank"] == 1
                assert (
                    new["exact_expectation"],
                    new["structural_gain"],
                    new["predictive_gain"],
                ) == (
                    float(Fraction(15490, 131461)),
                    0.0,
                    float(Fraction(new["successes"], new["evaluated"]) - Fraction(15490, 131461)),
                )
            elif lottery == "BIG_LOTTO":
                assert new["baseline"] == float(single_ticket_probability)
                assert new["rank"] == 1
            results[(lottery, window)] = new
    assert len(results) == 12


def test_manifest_expected_rows_keep_missing_failed_and_out_of_scope_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "completeness.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        strategies = [
            ("complete", "v1"),
            ("empty", "v1"),
            ("partial", "v1"),
            ("status", "v1"),
        ]
        _insert_ranking_run(connection, "run", strategies, ["1", "2"])
        for draw_id in ("1", "2"):
            _insert_ranking_cell(connection, "run", "complete", "v1", draw_id)
        _insert_ranking_cell(connection, "run", "partial", "v1", "1")
        # Two persisted rows equal this identity's two expected targets, but
        # target 3 is outside the immutable manifest and cannot fill target 2.
        _insert_ranking_cell(connection, "run", "partial", "v1", "3")
        _insert_ranking_cell(connection, "run", "status", "v1", "1", status="FAILED")
        _insert_ranking_cell(connection, "run", "status", "v1", "2", status="NOT_ELIGIBLE")
        raw_partial_count = connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_run_cells rc "
            "JOIN replay_backfill_cells c USING(cell_identity) "
            "WHERE rc.run_id='run' AND c.strategy_id='partial'"
        ).fetchone()[0]
        assert raw_partial_count == 2

    client = _ranking_client(database, monkeypatch)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": True},
    )
    assert response.status_code == 200, response.text
    items = [*response.json()["items"], *(response.json().get("excluded_items") or [])]
    by_id = {
        row["strategy_id"]: row
        for row in items
        if row["run_id"] == "run" and row["scope_status"] == "MANIFEST"
    }

    empty = by_id["empty"]
    assert empty["target_ids"] == ["1", "2"]
    assert (empty["successes"], empty["evaluated"], empty["missing"], empty["unknown"]) == (
        0,
        0,
        2,
        0,
    )
    assert (empty["rate"], empty["baseline"], empty["delta"], empty["rank"]) == (
        None,
        None,
        None,
        None,
    )

    partial = by_id["partial"]
    assert (partial["evaluated"], partial["missing"], partial["unknown"]) == (1, 1, 0)
    assert (partial["rate"], partial["baseline"], partial["delta"], partial["rank"]) == (
        None,
        None,
        None,
        None,
    )
    outside = next(
        row
        for row in items
        if row["strategy_id"] == "partial" and row["scope_status"] == "OUTSIDE_MANIFEST"
    )
    assert (outside["rate"], outside["baseline"], outside["delta"], outside["rank"]) == (
        None,
        None,
        None,
        None,
    )
    assert "僅供診斷" in outside["unknown_reason"]

    status = by_id["status"]
    assert (status["successes"], status["evaluated"], status["missing"], status["unknown"]) == (
        0,
        0,
        0,
        0,
    )
    assert (status["failed_count"], status["not_eligible_count"]) == (1, 1)
    assert (status["rate"], status["baseline"], status["delta"], status["rank"]) == (
        None,
        None,
        None,
        None,
    )
    assert "FAILED" in status["unknown_reason"]
    assert "NOT_ELIGIBLE" in status["unknown_reason"]
    complete = by_id["complete"]
    assert (complete["evaluated"], complete["missing"], complete["rate"], complete["rank"]) == (
        2,
        0,
        0.0,  # Issue 1 and 2 precede the seventh prize.
        1,
    )
    with sqlite3.connect(database) as connection:
        persisted = connection.execute(
            "SELECT c.execution_status FROM replay_backfill_run_cells rc "
            "JOIN replay_backfill_cells c USING(cell_identity) "
            "WHERE rc.run_id='run' AND c.strategy_id='status' ORDER BY c.target_draw_id"
        ).fetchall()
    assert [row[0] for row in persisted] == ["FAILED", "NOT_ELIGIBLE"]


def test_run_without_usable_manifest_identity_is_reported_as_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "empty-manifest-identities.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(
            connection,
            "run-without-strategies",
            [],
            ["1"],
            stored_expected_cells=1,
            manifest_expected_cells=1,
        )

    client = _ranking_client(database, monkeypatch)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert not any(row["run_id"] == "run-without-strategies" for row in payload["items"])
    diagnostics = payload["run_diagnostics"]
    assert diagnostics == [
        {
            "kind": "INVALID_MANIFEST_NO_STRATEGY_IDENTITY",
            "run_id": "run-without-strategies",
            "matrix_reason": "invalid_manifest_strategies; expected_cells_mismatch",
            "successes": 0,
            "evaluated": 0,
            "denominator": 0,
            "rate": None,
            "baseline": None,
            "delta": None,
            "rank": None,
        }
    ]
    assert "strategy_id" not in diagnostics[0]
    assert "strategy_version" not in diagnostics[0]


def test_invalid_run_matrices_fail_closed_and_historical_versions_stay_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "invalid-matrices.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )

        _insert_ranking_run(
            connection,
            "duplicate-strategy",
            [("duplicate", "v1"), ("duplicate", "v1")],
            ["1"],
        )
        _insert_ranking_cell(connection, "duplicate-strategy", "duplicate", "v1", "1")

        _insert_ranking_run(
            connection,
            "mismatched-count",
            [("mismatch", "v1")],
            ["1", "2"],
            stored_expected_cells=1,
            manifest_expected_cells=1,
        )
        for draw_id in ("1", "2"):
            _insert_ranking_cell(connection, "mismatched-count", "mismatch", "v1", draw_id)

        _insert_ranking_run(
            connection,
            "duplicate-target",
            [("duplicate-target", "v1")],
            ["1"],
            declared_target_ids=["1", "1"],
        )
        _insert_ranking_cell(connection, "duplicate-target", "duplicate-target", "v1", "1")

        _insert_ranking_run(
            connection,
            "inventory-mismatch",
            [("inventory", "v1")],
            ["1"],
        )
        _insert_ranking_cell(connection, "inventory-mismatch", "inventory", "v1", "1")
        connection.execute(
            "DELETE FROM replay_backfill_strategy_inventory WHERE run_id='inventory-mismatch'"
        )

        _insert_ranking_run(
            connection,
            "versions",
            [("versioned", "v1"), ("versioned", "v2")],
            ["1"],
        )
        _insert_ranking_cell(connection, "versions", "versioned", "v1", "1")
        # Keep both run-scoped historical identities regardless of their scores.
        _insert_ranking_cell(connection, "versions", "versioned", "v2", "1", status="FAILED")

    client = _ranking_client(database, monkeypatch)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": True},
    )
    assert response.status_code == 200, response.text
    items = [*response.json()["items"], *(response.json().get("excluded_items") or [])]

    duplicate_strategy = next(row for row in items if row["run_id"] == "duplicate-strategy")
    assert duplicate_strategy["rank"] is None and duplicate_strategy["rate"] is None
    assert "duplicate_strategy_identity" in duplicate_strategy["unknown_reason"]

    mismatched_count = next(row for row in items if row["run_id"] == "mismatched-count")
    assert mismatched_count["rank"] is None and mismatched_count["rate"] is None
    assert "expected_cells_mismatch" in mismatched_count["unknown_reason"]

    duplicate_target = next(row for row in items if row["run_id"] == "duplicate-target")
    assert duplicate_target["rank"] is None and duplicate_target["rate"] is None
    assert "duplicate_target_identity" in duplicate_target["unknown_reason"]

    inventory_mismatch = next(row for row in items if row["run_id"] == "inventory-mismatch")
    assert inventory_mismatch["rank"] is None and inventory_mismatch["rate"] is None
    assert "strategy_inventory_mismatch" in inventory_mismatch["unknown_reason"]

    version_rows = [row for row in items if row["run_id"] == "versions"]
    assert {row["strategy_version"] for row in version_rows} == {"v1", "v2"}
    assert all(row["rate"] is not None for row in version_rows if row["strategy_version"] == "v1")
    assert next(row for row in version_rows if row["strategy_version"] == "v2")["failed_count"] == 1


def test_official_ranking_keeps_strategy_versions_in_separate_rank_cohorts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "version-rank-cohorts.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(
            connection,
            "same-run",
            [("versioned", "v1"), ("versioned", "v2")],
            ["1"],
        )
        _insert_ranking_cell(connection, "same-run", "versioned", "v1", "1")
        _insert_ranking_cell(connection, "same-run", "versioned", "v2", "1")

    client = _ranking_client(database, monkeypatch)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
    )

    assert response.status_code == 200, response.text
    rows = response.json()["items"]
    assert {row["strategy_version"] for row in rows} == {"v1", "v2"}
    assert {row["strategy_version"]: row["rank"] for row in rows} == {"v1": 1, "v2": 1}


def test_official_ranking_api_uses_one_lineage_snapshot_and_never_legacy_selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "single-snapshot.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(connection, "run", [("strategy", "v1")], ["1"])
        _insert_ranking_cell(connection, "run", "strategy", "v1", "1")

    client = _ranking_client(database, monkeypatch)
    snapshot_calls = 0
    original_snapshot = SQLiteBackfillStore.official_ranking_snapshot

    def counted_snapshot(
        store: SQLiteBackfillStore, lottery_type: str, window: str = "FULL"
    ) -> Any:
        nonlocal snapshot_calls
        snapshot_calls += 1
        return original_snapshot(store, lottery_type, window)

    def forbidden_legacy_selector(*_: Any, **__: Any) -> Any:
        pytest.fail("official ranking must not call the legacy selector")

    monkeypatch.setattr(SQLiteBackfillStore, "official_ranking_snapshot", counted_snapshot)
    monkeypatch.setattr(SQLiteBackfillStore, "official_ranking_data", forbidden_legacy_selector)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
    )

    assert response.status_code == 200, response.text
    assert snapshot_calls == 1
    assert response.json()["items"][0]["run_id"] == "run"


@pytest.mark.parametrize("lineage_schema", ["missing", "malformed"])
def test_official_ranking_api_fails_closed_without_legacy_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lineage_schema: str,
) -> None:
    database = tmp_path / f"{lineage_schema}-lineage.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(connection, "run", [("strategy", "v1")], ["1"])
        _insert_ranking_cell(connection, "run", "strategy", "v1", "1")

    client = _ranking_client(
        database,
        monkeypatch,
        install_lineage=lineage_schema == "malformed",
    )
    if lineage_schema == "malformed":
        with sqlite3.connect(database) as connection:
            connection.execute(
                "UPDATE replay_backfill_execution_lineage_schema SET checksum='invalid'"
            )

    def forbidden_legacy_selector(*_: Any, **__: Any) -> Any:
        pytest.fail("official ranking must not call the legacy selector")

    monkeypatch.setattr(SQLiteBackfillStore, "official_ranking_data", forbidden_legacy_selector)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
    )

    assert response.status_code == 503
    assert response.json()["error_code"] == "REPLAY_BACKFILL_UNAVAILABLE"


def test_official_ranking_suppresses_superseded_executions_across_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "superseded-execution.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        for run_id, strategy_version, execution_version in (
            ("old-run", "v1", "exec-old"),
            ("new-run", "v1", "exec-new"),
            ("independent-version-run", "v2", "exec-v2"),
        ):
            _insert_ranking_run(
                connection,
                run_id,
                [("strategy", strategy_version)],
                ["1", "2"],
                execution_version=execution_version,
            )
            for draw_id in ("1", "2"):
                _insert_ranking_cell(
                    connection,
                    run_id,
                    "strategy",
                    strategy_version,
                    draw_id,
                    execution_version=execution_version,
                )

    decisions = [
        ExecutionLineageDecision(
            decision_id="activate-old-v1",
            decision_type="ACTIVATE",
            lottery_type="BIG_LOTTO",
            strategy_id="strategy",
            strategy_version="v1",
            execution_version="exec-old",
            replacement_execution_version=None,
            decision_actor="synthetic-test-fixture",
            decision_basis="explicit test lineage root",
            source_locator="synthetic://ranking-lineage-test",
            source_sha256="b" * 64,
        ),
        ExecutionLineageDecision(
            decision_id="supersede-v1",
            decision_type="SUPERSEDE",
            lottery_type="BIG_LOTTO",
            strategy_id="strategy",
            strategy_version="v1",
            execution_version="exec-old",
            replacement_execution_version="exec-new",
            decision_actor="synthetic-test-fixture",
            decision_basis="explicit test supersession",
            source_locator="synthetic://ranking-lineage-test",
            source_sha256="b" * 64,
        ),
        ExecutionLineageDecision(
            decision_id="activate-v2",
            decision_type="ACTIVATE",
            lottery_type="BIG_LOTTO",
            strategy_id="strategy",
            strategy_version="v2",
            execution_version="exec-v2",
            replacement_execution_version=None,
            decision_actor="synthetic-test-fixture",
            decision_basis="independent strategy version",
            source_locator="synthetic://ranking-lineage-test",
            source_sha256="b" * 64,
        ),
    ]
    client = _ranking_client(database, monkeypatch, execution_decisions=decisions)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
    )

    assert response.status_code == 200, response.text
    rows = response.json()["items"]
    assert {row["run_id"] for row in rows} == {"new-run", "independent-version-run"}
    active_v1 = next(row for row in rows if row["run_id"] == "new-run")
    independent_v2 = next(row for row in rows if row["run_id"] == "independent-version-run")
    assert (active_v1["strategy_version"], active_v1["execution_version"]) == ("v1", "exec-new")
    assert (active_v1["evaluated"], active_v1["target_ids"]) == (2, ["1", "2"])
    assert (independent_v2["strategy_version"], independent_v2["execution_version"]) == (
        "v2",
        "exec-v2",
    )
    assert independent_v2["evaluated"] == 2


def test_ambiguous_execution_lineage_withholds_all_ranking_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "ambiguous-execution.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        for run_id, execution_version in (("left-run", "exec-left"), ("right-run", "exec-right")):
            _insert_ranking_run(
                connection,
                run_id,
                [("strategy", "v1")],
                ["1", "2"],
                execution_version=execution_version,
            )
            for draw_id in ("1", "2"):
                _insert_ranking_cell(
                    connection,
                    run_id,
                    "strategy",
                    "v1",
                    draw_id,
                    execution_version=execution_version,
                )

    client = _ranking_client(database, monkeypatch, execution_decisions=[])
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": True},
    )

    assert response.status_code == 200, response.text
    rows = [*response.json()["items"], *(response.json().get("excluded_items") or [])]
    assert {row["run_id"] for row in rows} == {"left-run", "right-run"}
    assert all(row["evaluated"] == 0 and row["unknown"] == 2 for row in rows)
    assert all(
        (row["rate"], row["baseline"], row["delta"], row["rank"]) == (None,) * 4 for row in rows
    )
    assert all("execution lineage withheld" in row["unknown_reason"] for row in rows)


def test_only_verified_saved_provenance_can_contribute_to_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "provenance.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        strategies = [
            ("verified", "v1"),
            ("unknown", "v1"),
            ("unverified", "v1"),
            ("malformed", "v1"),
            ("absent", "v1"),
            ("failed", "v1"),
            ("not-eligible", "v1"),
        ]
        _insert_ranking_run(connection, "run", strategies, ["1"])
        _insert_ranking_cell(connection, "run", "verified", "v1", "1")
        _insert_ranking_cell(connection, "run", "unknown", "v1", "1", provenance="UNKNOWN")
        _insert_ranking_cell(connection, "run", "unverified", "v1", "1", provenance="UNVERIFIED")
        _insert_ranking_cell(connection, "run", "malformed", "v1", "1", provenance="bogus")
        _insert_ranking_cell(connection, "run", "absent", "v1", "1", provenance=None)
        _insert_ranking_cell(
            connection,
            "run",
            "failed",
            "v1",
            "1",
            status="FAILED",
            provenance="UNVERIFIED",
        )
        _insert_ranking_cell(
            connection,
            "run",
            "not-eligible",
            "v1",
            "1",
            status="NOT_ELIGIBLE",
            provenance="UNKNOWN",
        )

    client = _ranking_client(database, monkeypatch)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": True},
    )

    assert response.status_code == 200, response.text
    all_rows = [*response.json()["items"], *(response.json().get("excluded_items") or [])]
    rows = {row["strategy_id"]: row for row in all_rows}
    verified = rows["verified"]
    assert (verified["evaluated"], verified["unknown"], verified["rank"]) == (1, 0, 1)
    for strategy in ("unknown", "unverified", "malformed", "absent"):
        row = rows[strategy]
        assert (row["evaluated"], row["unknown"]) == (0, 1)
        assert (row["rate"], row["baseline"], row["delta"], row["rank"]) == (None,) * 4
        assert "SOURCE_HISTORY_PROVENANCE_" in row["unknown_reason"]
    assert (rows["failed"]["failed_count"], rows["failed"]["rank"]) == (1, None)
    assert (rows["not-eligible"]["not_eligible_count"], rows["not-eligible"]["rank"]) == (1, None)


def test_official_ranking_output_order_is_stable_across_hash_seeds() -> None:
    target = {
        "run_id": "rank-run",
        "target_draw_id": "001",
        "target_draw_date": "2026-01-01",
        "main": "[1,2,3,4,5,6]",
        "special": "[7]",
        "target_unverified": False,
    }
    cells: list[dict[str, Any]] = []

    def add_cell(
        strategy_id: str,
        run_id: str,
        *,
        provenance: str = "VERIFIED",
        ticket: list[int] | None = None,
    ) -> None:
        cells.append(
            {
                "cell_identity": f"{run_id}:{strategy_id}",
                "run_id": run_id,
                "target_draw_id": "001",
                "target_draw_date": "2026-01-01",
                "strategy_id": strategy_id,
                "strategy_version": "v1",
                "execution_version": "execution-v1",
                "dataset_identity": "dataset-v1",
                "scope_status": "MANIFEST",
                "execution_status": "COMPLETE",
                "ranking_window_included": True,
                "ticket_count": 1,
                "tickets": (
                    [[1, json.dumps(ticket), "[]"]] if ticket is not None else []
                ),
                "ticket_evidence_valid": ticket is not None,
                "source_history_provenance_status": provenance,
                "payload_winning_present": False,
            }
        )

    # Keep input order explicit. Ranking values and existing ranked-row display
    # order must remain unchanged by a fix to the unranked row order.
    add_cell("rank-a", "rank-run", ticket=[20, 21, 22, 23, 24, 25])
    add_cell("rank-z", "rank-run", ticket=[1, 2, 3, 4, 5, 6])
    unknown_target = {**target, "run_id": "unknown-run"}
    for index in range(16):
        strategy_id = f"unknown-{index:02d}"
        cells.append(
            {
                "cell_identity": f"unknown-run:{strategy_id}",
                "run_id": "unknown-run",
                "target_draw_id": "001",
                "target_draw_date": "2026-01-01",
                "strategy_id": strategy_id,
                "strategy_version": "v1",
                "execution_version": "execution-v1",
                "dataset_identity": "dataset-v1",
                "scope_status": "MANIFEST",
                "execution_status": "MISSING",
                "manifest_expected": True,
                "manifest_matrix_valid": True,
                "manifest_matrix_reason": None,
                "lineage_withheld_reason": "NO_EXPLICIT_LINEAGE",
            }
        )

    payload = json.dumps(
        {"targets": [target, unknown_target], "cells": cells},
        separators=(",", ":"),
    )
    script = (
        "import json,sys; "
        "from lottolab.application.replay_official_ranking import aggregate_ranking; "
        "p=json.load(sys.stdin); "
        "r=aggregate_ranking('BIG_LOTTO','FULL',p['targets'],p['cells'],{}); "
        "sys.stdout.write(json.dumps(r,sort_keys=True,separators=(',',':')))"
    )
    repo_root = Path(__file__).resolve().parents[2]
    outputs: list[str] = []
    for seed in ("1", "2", "17", "91"):
        environment = os.environ.copy()
        environment.update(
            PYTHONHASHSEED=seed,
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONPATH=str(repo_root / "src"),
        )
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=repo_root,
            env=environment,
            input=payload,
            text=True,
            capture_output=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        outputs.append(completed.stdout)

    assert len(set(outputs)) == 1
    rows = json.loads(outputs[0])
    ranked = [row for row in rows if row["run_id"] == "rank-run" and row["ticket_count"] == 1]
    assert [(row["strategy_id"], row["rank"]) for row in ranked] == [
        ("rank-a", 2),
        ("rank-z", 1),
    ]
    assert [(row["successes"], row["rate"]) for row in ranked] == [(0, 0.0), (1, 1.0)]
    unknown = [row for row in rows if row["run_id"] == "unknown-run"]
    assert unknown
    assert all(
        (row["rate"], row["baseline"], row["delta"], row["rank"]) == (None,) * 4
        and row["ranking_exclusion_reason"] == "SOURCE_UNKNOWN"
        for row in unknown
    )


@pytest.mark.parametrize("rule_field", ["rule", "rule_boundary_exclusive"])
def test_unqualified_run_metadata_withholds_all_ranking_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule_field: str
) -> None:
    database = tmp_path / "unqualified-ranking-metadata.sqlite3"
    scenarios = (
        ("missing-scorer", {"scorer_sha256": None}, None),
        ("missing-rule", {rule_field: None}, None),
        ("missing-prize-version", {"prize_rule_version": None}, None),
        ("incomplete-window", {}, None),
        ("unverified-history", {}, "UNVERIFIED"),
    )
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        for run_id, metadata, provenance in scenarios:
            _insert_ranking_run(
                connection,
                run_id,
                [(run_id, "v1")],
                ["1", "2"],
                scoring_metadata=metadata,
            )
            target_ids = ["1"] if run_id == "incomplete-window" else ["1", "2"]
            for draw_id in target_ids:
                _insert_ranking_cell(
                    connection,
                    run_id,
                    run_id,
                    "v1",
                    draw_id,
                    provenance=provenance or "VERIFIED",
                )

    client = _ranking_client(database, monkeypatch)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": True},
    )
    assert response.status_code == 200, response.text
    rows = {
        row["run_id"]: row
        for row in [*response.json()["items"], *(response.json().get("excluded_items") or [])]
        if row["scope_status"] == "MANIFEST"
    }
    reason_codes = {
        "missing-scorer": "RANK_QUALIFICATION_SCORER_IDENTITY_MISSING",
        "missing-rule": "RANK_QUALIFICATION_HISTORICAL_RULE_METADATA_MISSING",
        "missing-prize-version": "RANK_QUALIFICATION_PRIZE_RULE_VERSION_MISSING",
        "incomplete-window": "RANK_QUALIFICATION_INCOMPLETE_WINDOW",
        "unverified-history": "RANK_QUALIFICATION_SOURCE_HISTORY_PROVENANCE_UNVERIFIED",
    }
    assert set(rows) == set(reason_codes)
    observed_codes: set[str] = set()
    for run_id, expected_code in reason_codes.items():
        row = rows[run_id]
        assert (row["rate"], row["baseline"], row["delta"], row["rank"]) == (None,) * 4
        assert expected_code in row["unknown_reason"]
        observed_codes.add(expected_code)
    assert len(observed_codes) == len(reason_codes)
    assert observed_codes == set(reason_codes.values())


def test_short_window_diagnostic_ids_stay_within_window_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "short-window-diagnostics.sqlite3"
    manifest_targets = [str(i) for i in range(1, 56)]
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(connection, "run", [("legal", "v1")], manifest_targets)
        for draw_id in manifest_targets:
            _insert_ranking_cell(connection, "run", "legal", "v1", draw_id)
        for draw_id in ("1", "2", "6", "7"):
            _insert_ranking_cell(connection, "run", "diagnostic", "v1", draw_id)

    client = _ranking_client(database, monkeypatch)
    for window, size in (("RECENT_750", 750), ("RECENT_300", 300), ("RECENT_50", 50)):
        response = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": window, "include_excluded": True},
        )
        assert response.status_code == 200, response.text
        selected_targets = set(manifest_targets[-size:])
        diagnostics = [
            row
            for row in [*response.json()["items"], *(response.json().get("excluded_items") or [])]
            if row["scope_status"] == "OUTSIDE_MANIFEST"
        ]
        assert diagnostics, response.json()["items"]
        assert all(set(row["target_ids"]) <= selected_targets for row in diagnostics)


def test_manifest_external_identity_is_diagnostic_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "manifest-external-identity.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(connection, "run", [("legal", "v1")], ["1"])
        _insert_ranking_cell(connection, "run", "legal", "v1", "1")
        _insert_ranking_cell(connection, "run", "outside", "v1", "1")

    client = _ranking_client(database, monkeypatch)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": True},
    )
    assert response.status_code == 200, response.text
    items = [*response.json()["items"], *(response.json().get("excluded_items") or [])]
    legal = next(row for row in items if row["strategy_id"] == "legal")
    outside = next(row for row in items if row["strategy_id"] == "outside")
    assert legal["scope_status"] == "MANIFEST"
    assert legal["rank"] == 1
    assert outside["scope_status"] == "OUTSIDE_MANIFEST"
    assert (outside["rate"], outside["baseline"], outside["delta"], outside["rank"]) == (
        None,
        None,
        None,
        None,
    )


def test_short_window_diagnostics_are_bounded_when_run_dates_are_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "undetermined-window-diagnostics.sqlite3"
    manifest_targets = [str(i) for i in range(1, 56)]
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(connection, "undetermined-run", [("legal", "v1")], manifest_targets)
        for draw_id in manifest_targets:
            _insert_ranking_cell(connection, "undetermined-run", "legal", "v1", draw_id)
        for draw_id in ("56", "57"):
            _insert_ranking_cell(connection, "undetermined-run", "diagnostic", "v1", draw_id)
        manifest_json = connection.execute(
            "SELECT manifest_json FROM replay_backfill_runs WHERE run_id='undetermined-run'"
        ).fetchone()[0]
        manifest = json.loads(manifest_json)
        manifest["targets"][0]["draw_date"] = "not-a-date"
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id='undetermined-run'",
            (json.dumps(manifest),),
        )

    client = _ranking_client(database, monkeypatch)
    for window, size in (("RECENT_750", 750), ("RECENT_300", 300), ("RECENT_50", 50)):
        response = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": window, "include_excluded": True},
        )
        assert response.status_code == 200, response.text
        rows = [
            row
            for row in [*response.json()["items"], *(response.json().get("excluded_items") or [])]
            if row["run_id"] == "undetermined-run"
        ]
        assert rows
        assert all(set(row["target_ids"]) <= set(manifest_targets) for row in rows)
        assert all(len(row["target_ids"]) <= size for row in rows)


def test_artifact_only_run_cells_are_not_evaluated_ranking_periods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "artifact-only-ranking-cell.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(connection, "artifact-run", [("n3-artifact", "v1")], ["1"])
        _insert_ranking_cell(
            connection,
            "artifact-run",
            "n3-artifact",
            "v1",
            "1",
            status="ARTIFACT_ONLY",
        )

    client = _ranking_client(database, monkeypatch)
    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": True},
    )
    assert response.status_code == 200, response.text
    row = next(item for item in response.json()["items"] if item["run_id"] == "artifact-run")
    assert (row["successes"], row["evaluated"], row["unknown"]) == (0, 0, 1)
    assert (row["rate"], row["baseline"], row["delta"], row["rank"]) == (None,) * 4


def _one_ticket_ranking_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    # The API cache tests below count calls to the legacy evaluator fallback.
    monkeypatch.setattr(ranking_module, "GEOMETRY_CLASS_COMPOSITION_MAX", 0)
    database = tmp_path / "exact-expectation-ranking.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(connection, "cache-run", [("cache-strategy", "v1")], ["1"])
        _insert_ranking_cell(connection, "cache-run", "cache-strategy", "v1", "1")
    return _ranking_client(database, monkeypatch)


@pytest.mark.parametrize(
    ("contents", "expected_reason"),
    [
        (None, "SOURCE_FILE_MISSING"),
        ("{", "SOURCE_FILE_INVALID_JSON"),
        ('{"schema_version":1,"schema_version":1,"entries":[]}', "DUPLICATE_JSON_KEY"),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": [
                        {
                            "lottery_type": "BIG_LOTTO",
                            "strategy_id": "cache-strategy",
                            "strategy_version": "v1",
                            "category": "NOT_A_CATEGORY",
                            "lookahead_status": "UNDETERMINED",
                        }
                    ],
                }
            ),
            "UNKNOWN_CATEGORY",
        ),
    ],
)
def test_official_ranking_stays_available_when_parameter_registry_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    contents: str | None,
    expected_reason: str,
) -> None:
    from lottolab.application import strategy_parameter_sources

    registry_path = tmp_path / "sources.json"
    if contents is not None:
        registry_path.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(
        api_module,
        "load_strategy_parameter_sources",
        lambda: strategy_parameter_sources.load_strategy_parameter_sources(registry_path),
    )
    client = _one_ticket_ranking_client(tmp_path, monkeypatch)

    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["parameter_source_summary"]["registry_status"] == "FALLBACK"
    assert payload["parameter_source_summary"]["failure_reason"] == expected_reason
    assert payload["parameter_source_summary"]["counts_by_category"]["PENDING_AUDIT"] == 1
    row = payload["items"][0]
    assert row["parameter_source_category"] == "PENDING_AUDIT"
    assert row["parameter_lookahead_status"] == "NOT_AUDITED"
    assert row["parameter_source_reason"] == expected_reason


def test_official_ranking_marks_version_mismatch_pending_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lottolab.application import strategy_parameter_sources

    registry_path = tmp_path / "sources.json"
    registry_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": [
                    {
                        "lottery_type": "BIG_LOTTO",
                        "strategy_id": "cache-strategy",
                        "strategy_version": "v2",
                        "category": "SOURCE_UNKNOWN",
                        "lookahead_status": "UNDETERMINED",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        api_module,
        "load_strategy_parameter_sources",
        lambda: strategy_parameter_sources.load_strategy_parameter_sources(registry_path),
    )
    client = _one_ticket_ranking_client(tmp_path, monkeypatch)

    response = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["parameter_source_summary"]["registry_status"] == "READY"
    assert payload["parameter_source_summary"]["counts_by_category"]["PENDING_AUDIT"] == 1
    row = payload["items"][0]
    assert row["parameter_source_category"] == "PENDING_AUDIT"
    assert row["parameter_lookahead_status"] == "NOT_AUDITED"
    assert row["parameter_source_text"] == "參數：尚未稽核"  # noqa: RUF001
    assert row["parameter_source_reason"] == "VERSION_NOT_IN_SOURCE_FILE"


def test_default_official_ranking_excludes_unverifiable_versions_and_reports_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "eligibility-ranking.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(
            connection,
            "eligibility-run",
            [("verified", "v1"), ("unknown-source", "v1")],
            ["1"],
        )
        _insert_ranking_cell(connection, "eligibility-run", "verified", "v1", "1")
        _insert_ranking_cell(
            connection,
            "eligibility-run",
            "unknown-source",
            "v1",
            "1",
            provenance="UNKNOWN",
        )
    client = _ranking_client(database, monkeypatch)
    params = {"lottery_type": "BIG_LOTTO", "window": "FULL"}
    default = client.get("/api/v1/replay-backfill/official-ranking", params=params)
    assert default.status_code == 200, default.text
    payload = default.json()
    assert [row["strategy_id"] for row in payload["items"]] == ["verified"]
    assert payload["eligibility_summary"] == {
        "strategy_versions": 2,
        "included": 1,
        "excluded": 1,
        "excluded_by_reason": {
            "NO_MANIFEST": 0,
            "CUTOFF_UNKNOWN": 0,
            "SOURCE_UNKNOWN": 1,
            "CONFIRMED_FUTURE_PARAMETERS": 0,
        },
    }
    assert payload["excluded_items"] is None
    excluded = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={**params, "include_excluded": "true"},
    )
    assert excluded.status_code == 200, excluded.text
    assert excluded.json()["excluded_items"][0]["ranking_exclusion_reason"] == "SOURCE_UNKNOWN"


def _write_one_ticket_expectation_cache(
    database: Path, numerator: str = "7729", denominator: str = "249711"
) -> None:
    key = "[[0,43],[1,6]]"
    pair = ranking_module.BigLottoExpectations(
        Fraction(4654, 249711), Fraction(int(numerator), int(denominator))
    )
    with sqlite3.connect(database) as connection:
        connection.execute(ranking_module.EXACT_EXPECTATION_SCHEMA)
        connection.execute(
            "INSERT INTO exact_any_prize_expectation VALUES (1,?,?,?,?)",
            (key, *pair.cache_values(1, key)),
        )


def test_official_ranking_response_is_identical_with_persistent_expectation_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    client = _one_ticket_ranking_client(tmp_path, monkeypatch)
    monkeypatch.delenv("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB", raising=False)
    ranking_module.configure_exact_expectation_cache(None)
    ranking_module._geometry_probability.cache_clear()
    calls = 0

    def evaluate(*_args: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            m3_plus=Fraction(4654, 249711), official_any_prize=Fraction(7729, 249711)
        )

    monkeypatch.setattr(ranking_module, "ranking_draws", lambda: object())
    monkeypatch.setattr(ranking_module, "evaluate_portfolio", evaluate)
    path = tmp_path / "expectations.sqlite3"
    _write_one_ticket_expectation_cache(path)
    try:
        without_cache = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
        )
        assert without_cache.status_code == 200, without_cache.text
        assert calls == 1

        ranking_module.configure_exact_expectation_cache(path)
        ranking_module._geometry_probability.cache_clear()
        with_cache = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
        )
        assert with_cache.status_code == 200, with_cache.text
        assert with_cache.json() == without_cache.json()
        assert calls == 1
    finally:
        ranking_module.configure_exact_expectation_cache(None)
        ranking_module._geometry_probability.cache_clear()


def test_official_ranking_ignores_wrong_one_ticket_cache_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    client = _one_ticket_ranking_client(tmp_path, monkeypatch)
    path = tmp_path / "wrong-expectations.sqlite3"
    _write_one_ticket_expectation_cache(path, "1", "2")
    ranking_module._geometry_probability.cache_clear()
    calls = 0

    def evaluate(*_args: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            m3_plus=Fraction(4654, 249711), official_any_prize=Fraction(7729, 249711)
        )

    monkeypatch.setattr(ranking_module, "ranking_draws", lambda: object())
    monkeypatch.setattr(ranking_module, "evaluate_portfolio", evaluate)
    try:
        ranking_module.configure_exact_expectation_cache(path)
        response = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
        )
        assert response.status_code == 200, response.text
        row = response.json()["items"][0]
        assert row["exact_expectation"] == pytest.approx(float(Fraction(4654, 249711)))
        assert calls == 1
    finally:
        ranking_module.configure_exact_expectation_cache(None)
        ranking_module._geometry_probability.cache_clear()


@pytest.mark.parametrize("bad_schema", ["missing_table", "wrong_columns"])
def test_official_ranking_ignores_cache_without_expected_table_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_schema: str
) -> None:
    from types import SimpleNamespace

    client = _one_ticket_ranking_client(tmp_path, monkeypatch)
    path = tmp_path / f"{bad_schema}.sqlite3"
    with sqlite3.connect(path) as connection:
        if bad_schema == "wrong_columns":
            connection.execute(
                "CREATE TABLE exact_any_prize_expectation(ticket_count INTEGER,geometry_key TEXT)"
            )
    ranking_module._geometry_probability.cache_clear()
    calls = 0

    def evaluate(*_args: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            m3_plus=Fraction(4654, 249711), official_any_prize=Fraction(7729, 249711)
        )

    monkeypatch.setattr(ranking_module, "ranking_draws", lambda: object())
    monkeypatch.setattr(ranking_module, "evaluate_portfolio", evaluate)
    try:
        ranking_module.configure_exact_expectation_cache(path)
        response = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["items"][0]["exact_expectation"] == pytest.approx(
            float(Fraction(4654, 249711))
        )
        assert calls == 1
    finally:
        ranking_module.configure_exact_expectation_cache(None)
        ranking_module._geometry_probability.cache_clear()


def test_experiment_writes_leave_official_ranking_bytes_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lottolab.infrastructure.persistence.experiment_results_store import ExperimentResultsStore
    from lottolab.interfaces.api.experiment_results import create_experiment_results_router

    client = _one_ticket_ranking_client(tmp_path, monkeypatch)
    monkeypatch.setenv("LOTTOLAB_EXPERIMENT_RESULTS_DB", str(tmp_path / "experiments.sqlite3"))
    experiment_app = FastAPI()
    experiment_app.include_router(create_experiment_results_router())
    experiment_client = TestClient(experiment_app)
    params = {"lottery_type": "BIG_LOTTO", "window": "FULL"}
    before = client.get("/api/v1/replay-backfill/official-ranking", params=params)
    assert before.status_code == 200, before.text
    assert before.json()["items"]
    store = ExperimentResultsStore()
    common: dict[str, Any] = {
        "strategy_id": "test", "strategy_version": "v1", "lottery_type": "BIG_LOTTO",
        "evaluation_window": "50", "success_periods": 1, "evaluated_periods": 2,
        "missing_periods": 0, "baseline_rate": 0.25, "exact_expectation": 0.3,
        "ticket_count": 1, "success_definition": "any", "source_commit": "abc",
        "params_sha256": "abc", "seed": 1, "source_path": "fixture", "recorded_at": "2026-01-01",
    }
    store.put(
        [common, {**common, "strategy_version": "v2"}, {**common, "evaluation_window": "100"}]
    )
    after = client.get("/api/v1/replay-backfill/official-ranking", params=params)
    assert after.status_code == 200, after.text
    before_sha = hashlib.sha256(before.content).hexdigest()
    after_sha = hashlib.sha256(after.content).hexdigest()
    assert before.content == after.content
    assert before_sha == after_sha
    rows = experiment_client.get("/api/experiment-results").json()["items"]
    assert len(rows) == 3
    assert all(row["result_kind"] == "EXPERIMENT" for row in rows)


def test_official_ranking_api_excludes_confirmed_future_and_preserves_holm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lottolab.application import strategy_parameter_sources

    database = tmp_path / "confirmed-future-api.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        _insert_ranking_run(
            connection,
            "run-cf",
            [("future-s", "v1"), ("clean-s", "v1")],
            ["1"],
        )
        _insert_ranking_cell(connection, "run-cf", "future-s", "v1", "1")
        _insert_ranking_cell(connection, "run-cf", "clean-s", "v1", "1")

    registry_path = tmp_path / "sources.json"
    registry_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": [
                    {
                        "lottery_type": "BIG_LOTTO",
                        "strategy_id": "future-s",
                        "strategy_version": "v1",
                        "category": "BACKTEST_SELECTED",
                        "lookahead_status": "CONFIRMED_FUTURE",
                        "display_text": "參數：確認用到未來資料",  # noqa: RUF001
                    },
                    {
                        "lottery_type": "BIG_LOTTO",
                        "strategy_id": "clean-s",
                        "strategy_version": "v1",
                        "category": "RULES_OR_MATH",
                        "lookahead_status": "CONFIRMED_NO_FUTURE",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        api_module,
        "load_strategy_parameter_sources",
        lambda: strategy_parameter_sources.load_strategy_parameter_sources(registry_path),
    )
    monkeypatch.setattr(
        strategy_parameter_sources, "DEFAULT_PARAMETER_SOURCE_PATH", registry_path
    )
    client = _ranking_client(database, monkeypatch)

    resp = client.get(
        "/api/v1/replay-backfill/official-ranking",
        params={"lottery_type": "BIG_LOTTO", "window": "FULL", "include_excluded": "true"},
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert [row["strategy_id"] for row in payload["items"]] == ["clean-s"]
    assert payload["items"][0]["rank"] == 1
    assert payload["items"][0]["comparison_rank"] is None
    assert payload["items"][0]["comparison_group_size"] == 1
    assert payload["eligibility_summary"]["excluded_by_reason"]["CONFIRMED_FUTURE_PARAMETERS"] == 1
    assert len(payload["excluded_items"]) == 1
    excluded = payload["excluded_items"][0]
    assert excluded["strategy_id"] == "future-s"
    assert excluded["rank"] is None
    assert excluded["comparison_rank"] is None
    assert excluded["ranking_exclusion_reason"] == "CONFIRMED_FUTURE_PARAMETERS"
    assert payload["family_verdict"]["ranked"] == 1
    assert payload["family_verdict"]["tested"] <= 1
