"""Tests for own-lottery scoped ranking reads, summary invalidation, and worker lifecycle."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.application.replay_official_ranking import aggregate_ranking
from lottolab.infrastructure.persistence import replay_backfill_lineage as lineage_mod
from lottolab.infrastructure.persistence import replay_official_ranking_summary as summary
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    SQLiteBackfillStore,
)


def _seed_multi_lottery_store(
    database: Path,
    *,
    include_unlinked: bool = False,
    include_outside_manifest: bool = False,
) -> None:
    """Create a complete v2 + lineage store with all three lotteries."""
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES (?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )
        lineage_mod.install_cell_lineage_schema(connection)
        lineage_mod.install_execution_lineage_schema(connection)

        configs: tuple[tuple[str, list[int], list[int], tuple[str, str]], ...] = (
            ("BIG_LOTTO", [1, 2, 3, 4, 5, 6], [7], ("114000001", "114000002")),
            ("DAILY_539", [1, 2, 3, 4, 5], [], ("114000001", "114000002")),
            ("POWER_LOTTO", [1, 2, 3, 4, 5, 6], [2], ("114000001", "114000002")),
        )
        for lottery, main_nums, special_nums, draw_ids in configs:
            for sid in ("strat-a", "strat-b"):
                run_id = f"run-{lottery.lower()}-{sid}"
                targets = [
                    {
                        "draw_number": draw_id,
                        "draw_date": f"2025-01-0{idx + 1}",
                        "main_numbers": main_nums,
                        "special_numbers": special_nums,
                        "source_identity": f"src-{lottery}",
                    }
                    for idx, draw_id in enumerate(draw_ids)
                ]
                manifest = {
                    "lottery_type": lottery,
                    "target_draw_ids": list(draw_ids),
                    "targets": targets,
                    "strategies": [{"strategy_id": sid, "strategy_version": "v1"}],
                    "execution_version": "e1",
                    "dataset_identity": f"ds-{lottery}",
                    "expected_cells": len(draw_ids),
                }
                connection.execute(
                    "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,"
                    "created_at) VALUES (?,?,?,'2025-01-01')",
                    (run_id, json.dumps(manifest, sort_keys=True), len(draw_ids)),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_strategy_inventory VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        lottery,
                        sid,
                        "v1",
                        sid,
                        "ACTIVE",
                        "AVAILABLE",
                        "test",
                        1,
                        len(draw_ids),
                        "NOT_REQUIRED",
                        "inv-src",
                    ),
                )
                for idx, draw_id in enumerate(draw_ids):
                    draw_date = f"2025-01-0{idx + 1}"
                    connection.execute(
                        "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,?)",
                        (
                            run_id,
                            lottery,
                            draw_id,
                            draw_date,
                            json.dumps(main_nums),
                            json.dumps(special_nums),
                            f"src-{lottery}",
                        ),
                    )
                    cell_id = f"cell-{lottery}-{sid}-{draw_id}"
                    payload = {
                        "expected_native_ticket_count": 1,
                        "source_history_provenance_status": "VERIFIED",
                        "winning_numbers": {"main": main_nums, "special": special_nums},
                    }
                    connection.execute(
                        "INSERT INTO replay_backfill_cells("
                        "cell_identity,lottery_type,strategy_id,strategy_version,"
                        "execution_version,dataset_identity,target_draw_id,target_draw_date,"
                        "execution_status,result_identity,payload_json) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            cell_id,
                            lottery,
                            sid,
                            "v1",
                            "e1",
                            f"ds-{lottery}",
                            draw_id,
                            draw_date,
                            "COMPLETE",
                            f"res-{cell_id}",
                            json.dumps(payload, sort_keys=True),
                        ),
                    )
                    connection.execute(
                        "INSERT INTO replay_backfill_run_cells VALUES (?,?)",
                        (run_id, cell_id),
                    )
                    connection.execute(
                        "INSERT INTO replay_backfill_tickets("
                        "cell_identity,ticket_position,main_numbers_json,special_numbers_json,"
                        "main_hit_count,special_hit,prize_tier) VALUES (?,?,?,?,?,?,?)",
                        (
                            cell_id,
                            1,
                            json.dumps(main_nums),
                            json.dumps(special_nums),
                            len(main_nums),
                            len(special_nums),
                            "FIRST",
                        ),
                    )
                lineage_mod.record_execution_lineage_decision(
                    connection,
                    lineage_mod.ExecutionLineageDecision(
                        decision_id=f"act-{lottery}-{sid}",
                        decision_type="ACTIVATE",
                        lottery_type=lottery,
                        strategy_id=sid,
                        strategy_version="v1",
                        execution_version="e1",
                        replacement_execution_version=None,
                        decision_actor="test",
                        decision_basis="synthetic",
                        source_locator="test://fixture",
                        source_sha256="a" * 64,
                    ),
                )
            if include_unlinked:
                unlinked_id = f"cell-{lottery}-unlinked"
                connection.execute(
                    "INSERT INTO replay_backfill_cells("
                    "cell_identity,lottery_type,strategy_id,strategy_version,"
                    "execution_version,dataset_identity,target_draw_id,target_draw_date,"
                    "execution_status,result_identity,payload_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        unlinked_id,
                        lottery,
                        "strat-a",
                        "v1",
                        "e1",
                        f"ds-{lottery}",
                        "114000003",
                        "2025-01-03",
                        "COMPLETE",
                        f"res-{unlinked_id}",
                        "{}",
                    ),
                )
            if include_outside_manifest:
                outside_id = f"cell-{lottery}-outside"
                connection.execute(
                    "INSERT INTO replay_backfill_cells("
                    "cell_identity,lottery_type,strategy_id,strategy_version,"
                    "execution_version,dataset_identity,target_draw_id,target_draw_date,"
                    "execution_status,result_identity,payload_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        outside_id,
                        lottery,
                        "strat-a",
                        "v1",
                        "e1",
                        f"ds-{lottery}",
                        "114000004",
                        "2025-01-04",
                        "COMPLETE",
                        f"res-{outside_id}",
                        "{}",
                    ),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_run_cells VALUES (?,?)",
                    (f"run-{lottery.lower()}-strat-a", outside_id),
                )


def _snapshot_json(
    database: Path,
    lottery: str,
    window: str,
    mode: DrawReadMode,
    *,
    include_lineage: bool = True,
) -> str:
    store = SQLiteBackfillStore(database, read_only=True, ranking_read_mode=mode)
    if include_lineage:
        with store.official_ranking_snapshot(lottery, window) as (targets, cells, lin):
            payload: dict[str, Any] = {
                "targets": targets,
                "cells": list(cells),
                "lineage": [item.__dict__ for item in lin],
            }
    else:
        with store.official_ranking_data(lottery, window) as (targets, cells):
            payload = {"targets": targets, "cells": list(cells)}
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)


def test_k5_scratch_copy_never_creates_summary_while_official_path_reuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(summary, "_project_root", lambda: tmp_path)
    monkeypatch.delenv(summary.SUMMARY_DISABLED_ENV, raising=False)
    monkeypatch.delenv(summary.SUMMARY_DIRECTORY_ENV, raising=False)

    scratch_db = tmp_path / ".task-data" / "_scratch" / "temp-clone" / "replay-backfill.sqlite3"
    scratch_db.parent.mkdir(parents=True, exist_ok=True)
    _seed_multi_lottery_store(scratch_db)

    summary_dir = tmp_path / ".task-data" / "_scratch" / "official-ranking-summary"
    scratch_store = SQLiteBackfillStore(
        scratch_db, read_only=True, ranking_read_mode=DrawReadMode.EXPERIMENT
    )
    with summary.collect_summary_metrics() as scope, scratch_store.official_ranking_snapshot(
        "POWER_LOTTO", "RECENT_50"
    ) as (_targets, cells, _lin):
        _ = list(cells)
    assert not scope.reports[0].cache_hit
    assert scope.reports[0].cache_bytes == 0
    assert not summary_dir.exists() or not list(summary_dir.glob("*.json"))

    official_db = tmp_path / "data" / "databases" / "replay-backfill.sqlite3"
    official_db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(scratch_db, official_db)
    official_store = SQLiteBackfillStore(
        official_db, read_only=True, ranking_read_mode=DrawReadMode.EXPERIMENT
    )
    with summary.collect_summary_metrics() as first_scope, official_store.official_ranking_snapshot(
        "POWER_LOTTO", "RECENT_50"
    ) as (_targets, cells, _lin):
        first_cells = list(cells)
    assert not first_scope.reports[0].cache_hit
    assert first_scope.reports[0].cache_bytes > 0
    assert len(list(summary_dir.glob("*.json"))) == 1

    with (
        summary.collect_summary_metrics() as second_scope,
        official_store.official_ranking_snapshot("POWER_LOTTO", "RECENT_50") as (
            _targets,
            cells,
            _lin,
        ),
    ):
        second_cells = list(cells)
    assert second_scope.reports[0].cache_hit
    assert json.dumps(second_cells, sort_keys=True) == json.dumps(first_cells, sort_keys=True)


@pytest.mark.parametrize(
    "mutation",
    [
        "cell_status",
        "cell_result",
        "cell_date",
        "ticket_numbers",
        "ticket_hits",
        "ticket_position",
        "add_cell",
        "delete_cell",
        "add_link",
        "delete_link",
        "manifest",
        "activation_decision",
    ],
)
def test_k4_every_source_mutation_invalidates_summary_and_matches_uncached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    monkeypatch.setattr(summary, "_project_root", lambda: tmp_path)
    monkeypatch.delenv(summary.SUMMARY_DISABLED_ENV, raising=False)
    monkeypatch.delenv(summary.SUMMARY_DIRECTORY_ENV, raising=False)

    database = tmp_path / "data" / "databases" / "replay-backfill.sqlite3"
    database.parent.mkdir(parents=True, exist_ok=True)
    _seed_multi_lottery_store(database, include_unlinked=(mutation == "add_link"))

    store = SQLiteBackfillStore(
        database, read_only=True, ranking_read_mode=DrawReadMode.STANDARD
    )
    with summary.collect_summary_metrics() as initial_scope, store.official_ranking_snapshot(
        "BIG_LOTTO", "FULL"
    ) as (_targets, cells, _lin):
        _ = list(cells)
    assert not initial_scope.reports[0].cache_hit
    assert initial_scope.reports[0].cache_bytes > 0

    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        if mutation == "cell_status":
            connection.execute(
                "UPDATE replay_backfill_cells SET execution_status='FAILED' "
                "WHERE cell_identity='cell-BIG_LOTTO-strat-a-114000001'"
            )
        elif mutation == "cell_result":
            connection.execute(
                "UPDATE replay_backfill_cells SET result_identity='res-changed' "
                "WHERE cell_identity='cell-BIG_LOTTO-strat-a-114000001'"
            )
        elif mutation == "cell_date":
            connection.execute(
                "UPDATE replay_backfill_cells SET target_draw_date='2025-01-09' "
                "WHERE cell_identity='cell-BIG_LOTTO-strat-a-114000001'"
            )
        elif mutation == "ticket_numbers":
            connection.execute(
                "UPDATE replay_backfill_tickets SET main_numbers_json='[1,2,3,4,5,9]' "
                "WHERE cell_identity='cell-BIG_LOTTO-strat-a-114000001' AND ticket_position=1"
            )
        elif mutation == "ticket_hits":
            connection.execute(
                "UPDATE replay_backfill_tickets SET main_hit_count=4 "
                "WHERE cell_identity='cell-BIG_LOTTO-strat-a-114000001' AND ticket_position=1"
            )
        elif mutation == "ticket_position":
            connection.execute(
                "UPDATE replay_backfill_tickets SET ticket_position=2 "
                "WHERE cell_identity='cell-BIG_LOTTO-strat-a-114000001' AND ticket_position=1"
            )
        elif mutation == "add_cell":
            connection.execute(
                "INSERT INTO replay_backfill_cells("
                "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
                "dataset_identity,target_draw_id,target_draw_date,execution_status,"
                "result_identity,payload_json) VALUES "
                "('cell-BIG_LOTTO-extra','BIG_LOTTO','strat-a','v1','e1','ds-BIG_LOTTO',"
                "'114000009','2025-01-09','COMPLETE','res-extra','{}')"
            )
        elif mutation == "delete_cell":
            connection.execute(
                "DELETE FROM replay_backfill_tickets "
                "WHERE cell_identity='cell-BIG_LOTTO-strat-b-114000002'"
            )
            connection.execute(
                "DELETE FROM replay_backfill_run_cells "
                "WHERE cell_identity='cell-BIG_LOTTO-strat-b-114000002'"
            )
            connection.execute(
                "DELETE FROM replay_backfill_cells "
                "WHERE cell_identity='cell-BIG_LOTTO-strat-b-114000002'"
            )
        elif mutation == "add_link":
            connection.execute(
                "INSERT INTO replay_backfill_run_cells VALUES "
                "('run-big_lotto-strat-a','cell-BIG_LOTTO-unlinked')"
            )
        elif mutation == "delete_link":
            connection.execute(
                "DELETE FROM replay_backfill_run_cells "
                "WHERE run_id='run-big_lotto-strat-a' "
                "AND cell_identity='cell-BIG_LOTTO-strat-a-114000001'"
            )
        elif mutation == "manifest":
            connection.execute(
                "UPDATE replay_backfill_runs SET manifest_json="
                "json_set(manifest_json,'$.scorer_sha256','new-scorer') "
                "WHERE run_id='run-big_lotto-strat-a'"
            )
        elif mutation == "activation_decision":
            connection.execute("BEGIN")
            lineage_mod.record_execution_lineage_decision(
                connection,
                lineage_mod.ExecutionLineageDecision(
                    decision_id="sup-big-a",
                    decision_type="SUPERSEDE",
                    lottery_type="BIG_LOTTO",
                    strategy_id="strat-a",
                    strategy_version="v1",
                    execution_version="e1",
                    replacement_execution_version="e2",
                    decision_actor="test",
                    decision_basis="synthetic",
                    source_locator="test://fixture",
                    source_sha256="b" * 64,
                ),
            )

    with summary.collect_summary_metrics() as after_scope, store.official_ranking_snapshot(
        "BIG_LOTTO", "FULL"
    ) as (targets, cells, lin):
        cached_after = json.dumps(
            {
                "targets": targets,
                "cells": list(cells),
                "lineage": [item.__dict__ for item in lin],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
    assert not after_scope.reports[0].cache_hit

    monkeypatch.setenv(summary.SUMMARY_DISABLED_ENV, "1")
    uncached_after = _snapshot_json(database, "BIG_LOTTO", "FULL", DrawReadMode.STANDARD)
    assert cached_after == uncached_after


@pytest.mark.parametrize("lottery", ["BIG_LOTTO", "DAILY_539", "POWER_LOTTO"])
@pytest.mark.parametrize("window", ["FULL", "RECENT_750", "RECENT_300", "RECENT_50"])
@pytest.mark.parametrize("mode", [DrawReadMode.EXPERIMENT, DrawReadMode.STANDARD])
@pytest.mark.parametrize("include_lineage", [True, False])
def test_k1_synthetic_all_lotteries_windows_modes_and_unlinked_outside_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lottery: str,
    window: str,
    mode: DrawReadMode,
    include_lineage: bool,
) -> None:
    monkeypatch.setenv(summary.SUMMARY_DISABLED_ENV, "1")
    database = tmp_path / "multi.sqlite3"
    _seed_multi_lottery_store(
        database, include_unlinked=True, include_outside_manifest=True
    )
    snapshot = _snapshot_json(database, lottery, window, mode, include_lineage=include_lineage)
    parsed = json.loads(snapshot)
    assert len(parsed["targets"]) == 4
    unlinked = [c for c in parsed["cells"] if c.get("scope_status") == "UNLINKED"]
    outside = [c for c in parsed["cells"] if c.get("scope_status") == "OUTSIDE_MANIFEST"]
    assert len(unlinked) == 1
    assert len(outside) == 1
    store = SQLiteBackfillStore(database, read_only=True, ranking_read_mode=mode)
    with store.official_ranking_data(lottery, window) as (targets, cells):
        rows = aggregate_ranking(lottery, window, targets, cells, {})
    assert rows


def test_k7_own_lottery_queries_avoid_full_table_scans_and_temp_sort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(summary.SUMMARY_DISABLED_ENV, "1")
    database = tmp_path / "multi.sqlite3"
    _seed_multi_lottery_store(database)

    traced: list[str] = []
    real_connect = sqlite3.connect

    def tracing_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(traced.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracing_connect)
    store = SQLiteBackfillStore(
        database, read_only=True, ranking_read_mode=DrawReadMode.EXPERIMENT
    )
    with store.official_ranking_snapshot("POWER_LOTTO", "RECENT_50") as (_t, cells, _l):
        _ = list(cells)

    normalized = [" ".join(sql.split()) for sql in traced]
    assert not any(
        "SELECT DISTINCT run_id FROM replay_backfill_run_cells" in sql for sql in normalized
    )
    assert not any(
        "NOT IN (SELECT r.cell_identity FROM replay_backfill_run_cells" in sql
        for sql in normalized
    )
    assert not any(
        sql
        == "SELECT lottery_type,strategy_id,strategy_version,execution_version "
        "FROM replay_backfill_cells"
        for sql in normalized
    )

    with real_connect(database) as conn:
        plan = conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT c.strategy_id,c.strategy_version,t.cell_identity,t.ticket_position,"
            "t.main_numbers_json,t.special_numbers_json,t.main_hit_count,t.special_hit,"
            "t.prize_tier "
            "FROM replay_backfill_cells AS c "
            "INDEXED BY sqlite_autoindex_replay_backfill_cells_2 "
            "JOIN replay_backfill_tickets AS t ON t.cell_identity=c.cell_identity "
            "WHERE c.lottery_type=? AND c.strategy_id>=? AND c.strategy_id<=?",
            ("BIG_LOTTO", "strat-a", "strat-b"),
        ).fetchall()
    plan_text = " | ".join(str(row[3]) for row in plan)
    assert "USE TEMP B-TREE" not in plan_text
    assert "SEARCH c USING INDEX" in plan_text
    assert "SEARCH t USING INDEX" in plan_text


@pytest.mark.parametrize("kill_signal", [signal.SIGTERM, signal.SIGKILL])
def test_k6_fingerprint_workers_bounded_to_two_and_exit_within_10s_on_parent_death(
    tmp_path: Path, kill_signal: signal.Signals
) -> None:
    assert summary.MAX_FINGERPRINT_WORKERS <= 2

    database = tmp_path / "k6.sqlite3"
    _seed_multi_lottery_store(database)
    ready_file = tmp_path / "ready.txt"
    driver = tmp_path / "driver.py"
    driver.write_text(
        "\n".join(
            [
                "import sqlite3, time",
                "from pathlib import Path",
                "from lottolab.infrastructure.persistence import (",
                "    replay_official_ranking_summary as summary,",
                ")",
                f"DB = Path({str(database)!r})",
                f"READY = Path({str(ready_file)!r})",
                "if __name__ == '__main__':",
                "    summary._PARALLEL_FINGERPRINT_MIN_BYTES = 0",
                "    locker = sqlite3.connect(DB, isolation_level=None)",
                "    from concurrent.futures import ProcessPoolExecutor",
                "    orig_map = ProcessPoolExecutor.map",
                "    def locking_map(self, fn, *iterables, **kwargs):",
                "        locker.execute('BEGIN EXCLUSIVE')",
                "        READY.write_text('locked', encoding='utf-8')",
                "        return orig_map(self, fn, *iterables, **kwargs)",
                "    ProcessPoolExecutor.map = locking_map",
                "    summary.source_version_fingerprints(DB, 'BIG_LOTTO', None)",
            ]
        ),
        encoding="utf-8",
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(summary.__file__).resolve().parents[3])
    proc = subprocess.Popen([sys.executable, "-B", str(driver)], env=env)
    try:
        deadline = time.monotonic() + 10.0
        worker_pids: list[int] = []
        while time.monotonic() < deadline:
            if ready_file.exists():
                child_out = subprocess.run(
                    ["pgrep", "-P", str(proc.pid)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                raw_pids = [
                    int(line.strip())
                    for line in child_out.stdout.splitlines()
                    if line.strip().isdigit()
                ]
                pids: list[int] = []
                for pid in raw_pids:
                    cmd_out = subprocess.run(
                        ["ps", "-o", "command=", "-p", str(pid)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if "resource_tracker" not in cmd_out.stdout:
                        pids.append(pid)
                if pids:
                    worker_pids = sorted(set(pids))
                    break
            time.sleep(0.05)
        assert worker_pids, "expected fingerprint worker process to start"
        assert len(worker_pids) <= 2

        os.kill(proc.pid, kill_signal)
        proc.wait(timeout=5.0)

        gone_deadline = time.monotonic() + 10.0
        alive = list(worker_pids)
        while time.monotonic() < gone_deadline and alive:
            still_alive: list[int] = []
            for pid in alive:
                try:
                    os.kill(pid, 0)
                except (ProcessLookupError, PermissionError):
                    continue
                still_alive.append(pid)
            alive = still_alive
            if alive:
                time.sleep(0.1)
        assert alive == [], f"worker processes still alive after 10s: {alive}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
