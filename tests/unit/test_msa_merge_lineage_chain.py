# pyright: reportPrivateUsage=false
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import statistics
import tempfile
import time
import traceback
from collections.abc import Callable, Sequence
from contextlib import redirect_stdout
from pathlib import Path
from typing import TextIO, TypedDict, cast

import pytest
import tools.msa_merge as merge_module
from tests.msa_tool_version_support import stub_official_tool_version
from tools.msa_merge_lineage_chain import (
    _RUN_CELL_STREAM_SQL,
    ChainCandidate,
    ChainLink,
    ChainPlan,
    _RunEvidence,
    chain_decisions,
    plan_latest_complete_chains,
    record_latest_complete_chains,
)
from tools.msa_merge_lineage_decisions import (
    SkippedCohort,
    _manifest_covers_cohort,
)

from lottolab.application.holdout import promotion
from lottolab.application.strategy_source_parity import load_strategy_source_parity
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    resolve_execution_lineage_groups,
    verify_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)

COHORT = ("DAILY_539", "multi", "v1")


@pytest.fixture(autouse=True)
def synthetic_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, merge_module)
    monkeypatch.setattr(
        promotion, "load_boundaries", lambda: {"DAILY_539": {"selection_end": "115000102"}}
    )


class SyntheticChainBenchmark(TypedDict):
    cohorts: int
    cells: int
    database_bytes: int
    candidates: int
    skipped: int
    legacy_aggregate_queries: int
    ordered_stream_queries: int
    legacy_seconds: float
    optimized_seconds: float
    speedup: float
    legacy_query_plan: list[str]
    optimized_query_plan: list[str]


def _at(month: int) -> str:
    return f"2026-{month:02d}-01T00:00:00Z"


def _connection(database: str | Path = ":memory:") -> sqlite3.Connection:
    connection = sqlite3.connect(database)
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


def _freshness_pass(
    _name: str,
    _argv: Sequence[str] | None = None,
    *,
    repo_path: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    del _name, _argv, repo_path, stdout, stderr
    return 0


def _scratch_target(_path: Path, _root: Path) -> bool:
    return True


def _seed_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    created_at: str,
    execution_version: str,
    statuses: Sequence[str] = ("COMPLETE",),
    strategy_id: str = "multi",
) -> None:
    manifest = {
        "run_id": run_id,
        "lottery_type": "DAILY_539",
        "target_draw_ids": [str(115000001 + i) for i in range(len(statuses))],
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
        (run_id, json.dumps(manifest, separators=(",", ":")), len(statuses), created_at),
    )
    for index, status in enumerate(statuses):
        cell_identity = f"cell:{run_id}:{index}"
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
                str(115000001 + index),
                "2026-01-01",
                status,
                f"result:{run_id}:{index}",
                "{}",
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
            (run_id, cell_identity),
        )


def _legacy_version_runs(
    connection: sqlite3.Connection, key: tuple[str, str, str], execution_version: str
) -> list[_RunEvidence]:
    """The pre-optimization per-version aggregate, retained as a test oracle."""
    rows = connection.execute(
        "SELECT r.run_id,r.created_at,r.manifest_json,"
        "SUM(CASE WHEN c.execution_status='COMPLETE' THEN 0 ELSE 1 END) "
        "FROM replay_backfill_runs r "
        "JOIN replay_backfill_run_cells rc ON rc.run_id=r.run_id "
        "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
        "WHERE c.lottery_type=? AND c.strategy_id=? AND c.strategy_version=? "
        "AND c.execution_version=? GROUP BY r.run_id,r.created_at,r.manifest_json",
        (*key, execution_version),
    )
    runs: list[_RunEvidence] = []
    for run_id, created_at, manifest, incomplete_cells in rows:
        if not isinstance(run_id, str) or not isinstance(manifest, str):
            continue
        if not _manifest_covers_cohort(manifest, run_id, key, execution_version):
            continue
        runs.append(
            _RunEvidence(
                run_id=run_id,
                created_at=str(created_at),
                complete=int(incomplete_cells) == 0,
                manifest_text=manifest,
            )
        )
    return runs


def _legacy_chain_plan(
    connection: sqlite3.Connection, evidence_directory: Path
) -> tuple[ChainPlan, int]:
    """Run the original algorithm so the synthetic benchmark has an oracle."""
    verify_execution_lineage_schema(connection)
    versions_by_cohort: dict[tuple[str, str, str], set[str]] = {}
    for lottery, strategy, strategy_version, execution in connection.execute(
        "SELECT DISTINCT lottery_type,strategy_id,strategy_version,execution_version "
        "FROM replay_backfill_cells"
    ):
        key = cast(tuple[str, str, str], (lottery, strategy, strategy_version))
        versions_by_cohort.setdefault(key, set()).add(cast(str, execution))
    existing = {
        cast(tuple[str, str, str], tuple(row))
        for row in connection.execute(
            "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
            "FROM replay_backfill_execution_lineage"
        )
    }
    candidates: list[ChainCandidate] = []
    skipped: list[SkippedCohort] = []
    aggregate_queries = 0
    for key, versions in sorted(versions_by_cohort.items()):
        if len(versions) < 2:
            continue
        if key in existing:
            skipped.append(SkippedCohort(key, "EXISTING_LINEAGE_DECISION"))
            continue
        chosen: dict[str, _RunEvidence] = {}
        for version in sorted(versions):
            aggregate_queries += 1
            runs = _legacy_version_runs(connection, key, version)
            if not runs:
                break
            chosen[version] = max(
                runs, key=lambda run: (run.complete, run.created_at, run.run_id)
            )
        if len(chosen) != len(versions):
            skipped.append(SkippedCohort(key, "NO_MATCHING_RUN_MANIFEST"))
            continue
        order = sorted(
            versions,
            key=lambda version: (
                chosen[version].complete,
                chosen[version].created_at,
                chosen[version].run_id,
                version,
            ),
        )
        if not chosen[order[-1]].complete:
            skipped.append(SkippedCohort(key, "NO_COMPLETE_EXECUTION"))
            continue
        last, before = chosen[order[-1]], chosen[order[-2]]
        if before.complete and (before.created_at, before.run_id) == (
            last.created_at,
            last.run_id,
        ):
            skipped.append(SkippedCohort(key, "LATEST_COMPLETE_RUN_TIED"))
            continue
        links: list[ChainLink] = []
        for version in order:
            run = chosen[version]
            manifest_bytes = run.manifest_text.encode("utf-8")
            run_digest = hashlib.sha256(run.run_id.encode("utf-8")).hexdigest()
            links.append(
                ChainLink(
                    execution_version=version,
                    run_id=run.run_id,
                    run_created_at=run.created_at,
                    complete=run.complete,
                    manifest_bytes=manifest_bytes,
                    source_path=evidence_directory
                    / f"run-manifest-{run_digest}.json",
                    source_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                )
            )
        candidates.append(ChainCandidate(key, tuple(links)))
    return ChainPlan(tuple(candidates), tuple(skipped)), aggregate_queries


def _seed_benchmark_database(
    connection: sqlite3.Connection, *, cohort_count: int = 108, cells_per_run: int = 100
) -> None:
    connection.execute("BEGIN IMMEDIATE")
    for cohort_index in range(cohort_count):
        strategy_id = f"strategy-{cohort_index:03d}"
        for version_index, execution_version in enumerate(("exec-a", "exec-b")):
            run_id = f"bench-{cohort_index:03d}-{execution_version}"
            manifest_strategy = (
                "missing-strategy"
                if cohort_index == 1 and version_index == 1
                else strategy_id
            )
            manifest = json.dumps(
                {
                    "run_id": run_id,
                    "lottery_type": "DAILY_539",
                    "target_draw_ids": [str(115000001 + i) for i in range(cells_per_run)],
                    "strategies": [
                        {
                            "strategy_id": manifest_strategy,
                            "strategy_version": "v1",
                            "execution_version": execution_version,
                        }
                    ],
                },
                separators=(",", ":"),
            )
            connection.execute(
                "INSERT INTO replay_backfill_runs"
                "(run_id,manifest_json,expected_cells,created_at) VALUES(?,?,?,?)",
                (
                    run_id,
                    manifest,
                    cells_per_run,
                    f"2026-01-{version_index + 1:02d}T00:00:00Z",
                ),
            )
            status = (
                "FAILED"
                if cohort_index == 2 or (cohort_index == 0 and version_index == 1)
                else "COMPLETE"
            )
            cell_rows = [
                (
                    f"bench-cell-{cohort_index:03d}-{version_index}-{cell_index:03d}",
                    "DAILY_539",
                    strategy_id,
                    "v1",
                    execution_version,
                    f"dataset-{cohort_index:03d}-{version_index}",
                    str(115000001 + cell_index),
                    "2026-01-01",
                    status,
                    f"result-{cohort_index:03d}-{version_index}-{cell_index:03d}",
                    "{}",
                )
                for cell_index in range(cells_per_run)
            ]
            connection.executemany(
                "INSERT INTO replay_backfill_cells("
                "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
                "dataset_identity,target_draw_id,target_draw_date,execution_status,"
                "result_identity,payload_json,attempts) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
                cell_rows,
            )
            connection.executemany(
                "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
                ((run_id, row[0]) for row in cell_rows),
            )
    connection.commit()


def _synthetic_chain_benchmark(repeats: int = 1) -> SyntheticChainBenchmark:
    with tempfile.TemporaryDirectory(prefix="msa-lineage-chain-benchmark-") as directory:
        database_path = Path(directory) / "synthetic-lineage.sqlite3"
        connection = _connection(database_path)
        try:
            connection.execute("PRAGMA temp_store=MEMORY")
            _seed_benchmark_database(connection)
            database_bytes = database_path.stat().st_size
            if database_bytes >= 30 * 1024 * 1024:
                raise AssertionError(f"synthetic SQLite file too large: {database_bytes} bytes")

            legacy_sql = (
                "SELECT r.run_id,r.created_at,r.manifest_json,"
                "SUM(CASE WHEN c.execution_status='COMPLETE' THEN 0 ELSE 1 END) "
                "FROM replay_backfill_runs r "
                "JOIN replay_backfill_run_cells rc ON rc.run_id=r.run_id "
                "JOIN replay_backfill_cells c ON c.cell_identity=rc.cell_identity "
                "WHERE c.lottery_type=? AND c.strategy_id=? AND c.strategy_version=? "
                "AND c.execution_version=? GROUP BY r.run_id,r.created_at,r.manifest_json"
            )
            legacy_plan_rows = [
                str(row[3])
                for row in connection.execute(
                    "EXPLAIN QUERY PLAN " + legacy_sql,
                    ("DAILY_539", "__plan_probe__", "v1", "exec-a"),
                )
            ]
            stream_plan_rows = [
                str(row[3])
                for row in connection.execute(
                    "EXPLAIN QUERY PLAN " + _RUN_CELL_STREAM_SQL,
                    ('{"DAILY_539":115000102}',),
                )
            ]
            if not any("USE TEMP B-TREE FOR GROUP BY" in row for row in legacy_plan_rows):
                raise AssertionError(
                    "legacy query plan lost its GROUP BY temp tree: "
                    f"{legacy_plan_rows}"
                )
            if any("USE TEMP B-TREE" in row for row in stream_plan_rows):
                raise AssertionError(
                    f"stream query plan still uses a temp B-tree: {stream_plan_rows}"
                )
            if not any("SEARCH rc USING COVERING INDEX" in row for row in stream_plan_rows):
                raise AssertionError(
                    "stream query plan did not use the run_id index: "
                    f"{stream_plan_rows}"
                )

            evidence_directory = Path(directory) / "evidence"
            before_seconds: list[float] = []
            after_seconds: list[float] = []
            expected_aggregate_queries = 0
            observed_stream_queries = 0
            legacy_plan: ChainPlan | None = None
            optimized_plan: ChainPlan | None = None

            def trace(statement: str) -> None:
                nonlocal observed_stream_queries
                if "CROSS JOIN replay_backfill_run_cells AS rc" in statement:
                    observed_stream_queries += 1

            for _ in range(repeats):
                legacy_started = time.perf_counter()
                legacy_plan, aggregate_queries = _legacy_chain_plan(
                    connection, evidence_directory
                )
                before_seconds.append(time.perf_counter() - legacy_started)
                expected_aggregate_queries = aggregate_queries

                connection.set_trace_callback(trace)
                optimized_started = time.perf_counter()
                optimized_plan = plan_latest_complete_chains(connection, evidence_directory)
                after_seconds.append(time.perf_counter() - optimized_started)
                connection.set_trace_callback(None)
                if optimized_plan != legacy_plan:
                    raise AssertionError("optimized plan differs from the legacy plan")
                fixed_timestamp = "2026-12-13T00:00:00Z"
                legacy_decisions = tuple(
                    decision
                    for candidate in legacy_plan.candidates
                    for decision in chain_decisions(
                        candidate,
                        decision_actor="benchmark",
                        timestamp=fixed_timestamp,
                    )
                )
                optimized_decisions = tuple(
                    decision
                    for candidate in optimized_plan.candidates
                    for decision in chain_decisions(
                        candidate,
                        decision_actor="benchmark",
                        timestamp=fixed_timestamp,
                    )
                )
                if optimized_decisions != legacy_decisions:
                    raise AssertionError("optimized lineage decisions differ from legacy decisions")

            if expected_aggregate_queries != 216:
                raise AssertionError(
                    "unexpected legacy aggregate query count: "
                    f"{expected_aggregate_queries}"
                )
            if observed_stream_queries != repeats:
                raise AssertionError(
                    "unexpected ordered stream query count: "
                    f"{observed_stream_queries}"
                )
            if legacy_plan is None or optimized_plan is None:
                raise AssertionError("benchmark did not execute any plan comparisons")

            output_before = io.StringIO()
            output_after = io.StringIO()
            with redirect_stdout(output_before):
                merge_module._print_chain_plan(legacy_plan)
            with redirect_stdout(output_after):
                merge_module._print_chain_plan(optimized_plan)
            if output_before.getvalue() != output_after.getvalue():
                raise AssertionError("preview text output differs from the legacy plan")

            median_before = statistics.median(before_seconds)
            median_after = statistics.median(after_seconds)
            return {
                "cohorts": 108,
                "cells": 21_600,
                "database_bytes": database_bytes,
                "candidates": len(optimized_plan.candidates),
                "skipped": len(optimized_plan.skipped),
                "legacy_aggregate_queries": expected_aggregate_queries,
                "ordered_stream_queries": observed_stream_queries // repeats,
                "legacy_seconds": median_before,
                "optimized_seconds": median_after,
                "speedup": median_before / median_after,
                "legacy_query_plan": legacy_plan_rows,
                "optimized_query_plan": stream_plan_rows,
            }
        finally:
            connection.close()


def test_108_cohort_chain_preview_is_equivalent_and_linear(
    record_property: Callable[[str, object], None],
) -> None:
    metrics = _synthetic_chain_benchmark(repeats=1)
    record_property("lineage_benchmark", json.dumps(metrics, sort_keys=True))
    assert metrics["cohorts"] == 108
    assert metrics["cells"] == 21_600
    assert metrics["database_bytes"] < 30 * 1024 * 1024
    assert metrics["legacy_aggregate_queries"] == 216
    assert metrics["ordered_stream_queries"] == 1


def test_latest_complete_execution_becomes_effective_and_others_are_superseded(
    tmp_path: Path,
) -> None:
    connection = _connection()
    evidence_directory = tmp_path / "chain-evidence"
    try:
        _seed_run(
            connection,
            run_id="run-a",
            created_at=_at(1),
            execution_version="exec-a",
        )
        _seed_run(
            connection,
            run_id="run-c",
            created_at=_at(3),
            execution_version="exec-c",
        )
        _seed_run(
            connection,
            run_id="run-b",
            created_at=_at(2),
            execution_version="exec-b",
        )
        _seed_run(
            connection,
            run_id="run-single",
            created_at=_at(1),
            execution_version="exec-1",
            strategy_id="single",
        )
        connection.commit()

        plan = plan_latest_complete_chains(connection, evidence_directory)
        assert [item.cohort_key for item in plan.candidates] == [COHORT]
        candidate = plan.candidates[0]
        assert [link.execution_version for link in candidate.links] == [
            "exec-a",
            "exec-b",
            "exec-c",
        ]
        assert candidate.effective_execution_version == "exec-c"
        assert not plan.skipped
        assert not evidence_directory.exists()

        connection.execute("BEGIN IMMEDIATE")
        recorded = record_latest_complete_chains(
            connection, evidence_directory, decision_actor="test-owner"
        )
        connection.commit()
        assert len(recorded.candidates) == 1

        rows = connection.execute(
            "SELECT decision_type,execution_version,replacement_execution_version,"
            "source_locator,source_sha256 FROM replay_backfill_execution_lineage "
            "WHERE strategy_id='multi' ORDER BY execution_version"
        ).fetchall()
        assert [(row[0], row[1], row[2]) for row in rows] == [
            ("ACTIVATE", "exec-a", None),
            ("SUPERSEDE", "exec-a", "exec-b"),
            ("SUPERSEDE", "exec-b", "exec-c"),
        ]
        for row in rows:
            source_path = Path(cast(str, row[3]))
            assert source_path.is_file()
            assert hashlib.sha256(source_path.read_bytes()).hexdigest() == row[4]

        resolutions = {
            item.cohort_key: item for item in resolve_execution_lineage_groups(connection)
        }
        assert resolutions[COHORT].lineage_status == "RESOLVED"
        assert resolutions[COHORT].effective_execution_version == "exec-c"
        assert resolutions[("DAILY_539", "single", "v1")].lineage_status != "RESOLVED"

        connection.execute("BEGIN IMMEDIATE")
        repeated = record_latest_complete_chains(
            connection, evidence_directory, decision_actor="test-owner"
        )
        connection.commit()
        assert not repeated.candidates
        assert [item.reason for item in repeated.skipped] == ["EXISTING_LINEAGE_DECISION"]
    finally:
        connection.close()


def test_newer_incomplete_execution_does_not_replace_older_complete_one(
    tmp_path: Path,
) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection,
            run_id="run-old",
            created_at=_at(1),
            execution_version="exec-old",
        )
        _seed_run(
            connection,
            run_id="run-new",
            created_at=_at(2),
            execution_version="exec-new",
            statuses=("COMPLETE", "FAILED"),
        )
        connection.commit()
        plan = plan_latest_complete_chains(connection, tmp_path / "evidence")
        assert len(plan.candidates) == 1
        links = plan.candidates[0].links
        assert [link.execution_version for link in links] == ["exec-new", "exec-old"]
        assert [link.complete for link in links] == [False, True]
        assert plan.candidates[0].effective_execution_version == "exec-old"
    finally:
        connection.close()


def test_cohort_without_any_complete_execution_is_skipped(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection,
            run_id="run-a",
            created_at=_at(1),
            execution_version="exec-a",
            statuses=("PARTIAL",),
        )
        _seed_run(
            connection,
            run_id="run-b",
            created_at=_at(2),
            execution_version="exec-b",
            statuses=("FAILED",),
        )
        connection.commit()
        plan = plan_latest_complete_chains(connection, tmp_path / "evidence")
        assert not plan.candidates
        assert [item.reason for item in plan.skipped] == ["NO_COMPLETE_EXECUTION"]
    finally:
        connection.close()


def test_version_without_matching_manifest_skips_the_cohort(tmp_path: Path) -> None:
    connection = _connection()
    try:
        _seed_run(
            connection,
            run_id="run-a",
            created_at=_at(1),
            execution_version="exec-a",
        )
        _seed_run(
            connection,
            run_id="run-b",
            created_at=_at(2),
            execution_version="exec-b",
        )
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json='{}' WHERE run_id='run-a'"
        )
        connection.commit()
        plan = plan_latest_complete_chains(connection, tmp_path / "evidence")
        assert not plan.candidates
        assert [item.reason for item in plan.skipped] == ["NO_MATCHING_RUN_MANIFEST"]
    finally:
        connection.close()


def test_record_requires_an_open_transaction(tmp_path: Path) -> None:
    connection = _connection()
    try:
        with pytest.raises(ValueError, match="active write transaction"):
            record_latest_complete_chains(connection, tmp_path / "evidence")
    finally:
        connection.close()


def test_msa_merge_chain_mode_defaults_to_read_only_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    connection = _connection()
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    target.parent.mkdir(parents=True)
    _seed_run(connection, run_id="run-a", created_at=_at(1), execution_version="exec-a")
    _seed_run(connection, run_id="run-b", created_at=_at(2), execution_version="exec-b")
    connection.commit()
    destination = sqlite3.connect(target)
    try:
        connection.backup(destination)
    finally:
        destination.close()
        connection.close()

    monkeypatch.setattr(merge_module, "check_main_freshness", _freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", _scratch_target)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )

    result = merge_module.main(["--chain-multi-version-cohorts", "--clone-target", str(target)])

    assert result == 0
    output = capsys.readouterr().out
    assert "SUPERSEDE DAILY_539|multi|v1|exec-a->exec-b" in output
    assert "EFFECTIVE DAILY_539|multi|v1|exec-b" in output
    assert "Preview only; no database or evidence files were written." in output
    assert not (target.parent / "lineage-chain-evidence").exists()
    readback = sqlite3.connect(target)
    try:
        assert readback.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage"
        ).fetchone() == (0,)
    finally:
        readback.close()

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdin", Terminal("y\n"))
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    def no_space_reservation(_workload_bytes: int) -> int:
        return 0

    monkeypatch.setattr(merge_module, "clone_space_requirement", no_space_reservation)
    before_hash = merge_module._sha256(target)
    executed = merge_module.main(
        [
            "--chain-multi-version-cohorts",
            "--execute",
            "--clone-target",
            str(target),
        ]
    )
    assert executed == 0
    after_hash = merge_module._sha256(target)
    record = json.loads(
        (target.parent / "clone-merge-changelog.jsonl").read_text().splitlines()[-1]
    )
    assert record["operation"] == "chain_multi_version_cohorts"
    assert record["before_sha256"] == before_hash
    assert record["after_sha256"] == after_hash


def test_chain_batch_skips_different_strategy_before_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    connection = _connection()
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    target.parent.mkdir(parents=True)
    _seed_run(connection, run_id="run-a", created_at=_at(1), execution_version="exec-a")
    _seed_run(connection, run_id="run-b", created_at=_at(2), execution_version="exec-b")
    connection.commit()
    destination = sqlite3.connect(target)
    try:
        connection.backup(destination)
    finally:
        destination.close()
        connection.close()

    registry_path = tmp_path / "strategy_source_parity.json"
    registry_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": [
                    {
                        "lottery_type": "DAILY_539",
                        "strategy_id": "multi",
                        "strategy_version": "v1",
                        "conclusion": "DIFFERENT",
                        "compared_periods": 40,
                        "different_periods": 2,
                        "reason": "source parity differs",
                        "evidence_path": ".task-data/_scratch/parity/report.csv",
                        "repaired_strategy_id": "multi__source_v1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        merge_module,
        "load_strategy_source_parity",
        lambda: load_strategy_source_parity(registry_path),
    )
    monkeypatch.setattr(merge_module, "check_main_freshness", _freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", _scratch_target)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )
    before = merge_module._sha256(target)

    assert merge_module.main(
        ["--chain-multi-version-cohorts", "--clone-target", str(target)]
    ) == 0
    output = capsys.readouterr().out
    assert "Skipped by source parity: 1" in output
    assert "SKIPPED_SOURCE_PARITY DAILY_539|multi|v1|DIFFERENT" in output
    assert "SUPERSEDE DAILY_539|multi|v1|exec-a->exec-b" not in output
    assert merge_module._sha256(target) == before


def test_install_lineage_schema_then_chain_mode_preview_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    target.parent.mkdir(parents=True)
    connection = sqlite3.connect(target)
    connection.executescript(SCHEMA_SQL)
    connection.execute(
        "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
        (SCHEMA_VERSION, SCHEMA_CHECKSUM),
    )
    connection.commit()
    connection.close()

    monkeypatch.setattr(merge_module, "check_main_freshness", _freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", _scratch_target)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    def approve_input(_prompt: object = "") -> str:
        return "y"

    monkeypatch.setattr("builtins.input", approve_input)

    original_install = merge_module._install_lineage_schema
    install_errors: list[str] = []

    def traced_install(*, check_only: bool, clone_target: Path | None = None) -> int:
        try:
            return original_install(check_only=check_only, clone_target=clone_target)
        except Exception:
            install_errors.append(traceback.format_exc())
            raise

    monkeypatch.setattr(merge_module, "_install_lineage_schema", traced_install)
    installed = merge_module.main(["--install-lineage-schema", "--clone-target", str(target)])
    assert installed == 0, "".join(install_errors)
    assert "Lineage schema installed" in capsys.readouterr().out

    preview = merge_module.main(
        ["--chain-multi-version-cohorts", "--clone-target", str(target)]
    )

    assert preview == 0
    output = capsys.readouterr().out
    assert "Multi-version lineage chains: 0" in output
    assert "Preview only; no database or evidence files were written." in output


def test_msa_merge_chain_mode_refuses_execute_without_a_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    connection = _connection()
    target = tmp_path / ".task-data" / "_scratch" / "formal-clone.sqlite3"
    target.parent.mkdir(parents=True)
    _seed_run(connection, run_id="run-a", created_at=_at(1), execution_version="exec-a")
    _seed_run(connection, run_id="run-b", created_at=_at(2), execution_version="exec-b")
    connection.commit()
    destination = sqlite3.connect(target)
    try:
        connection.backup(destination)
    finally:
        destination.close()
        connection.close()

    monkeypatch.setattr(merge_module, "check_main_freshness", _freshness_pass)
    monkeypatch.setattr(merge_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(merge_module, "is_project_scratch_database_boundary", _scratch_target)
    monkeypatch.setattr(
        merge_module, "_registered_backfill_database", lambda: tmp_path / "formal.sqlite3"
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    result = merge_module.main(
        ["--chain-multi-version-cohorts", "--execute", "--clone-target", str(target)]
    )

    assert result == 1
    assert "interactive terminal confirmation is required" in capsys.readouterr().err
    readback = sqlite3.connect(target)
    try:
        assert readback.execute(
            "SELECT COUNT(*) FROM replay_backfill_execution_lineage"
        ).fetchone() == (0,)
    finally:
        readback.close()


@pytest.mark.parametrize("field", ["target_draw_ids", "targets", "source_targets", "cell"])
def test_latest_chain_ignores_run_outside_selection(tmp_path: Path, field: str) -> None:
    db = _connection()
    try:
        # A version can have multiple runs. One unsafe run must not erase its safe evidence.
        for month, version in enumerate(("v1", "v2", "v1"), start=1):
            _seed_run(
                db,
                run_id=f"r{month}",
                created_at=_at(month),
                execution_version=hashlib.sha256(version.encode()).hexdigest(),
                statuses=("COMPLETE", "COMPLETE"),
            )
        # ReplayBackfill.manifest pins execution_version once for the entire run.
        db.execute(
            "UPDATE replay_backfill_runs SET manifest_json=json_remove(json_set("
            "manifest_json,'$.execution_version',"
            "json_extract(manifest_json,'$.strategies[0].execution_version')),"
            "'$.strategies[0].execution_version')"
        )
        if field == "cell":
            db.execute(
                "UPDATE replay_backfill_cells SET target_draw_id='115000103' "
                "WHERE cell_identity='cell:r3:1'"
            )
        else:
            payload = (
                ["115000103"]
                if field == "target_draw_ids"
                else [{"draw_number": "115000103", "main_numbers": [1, 2, 3, 4, 5]}]
            )
            db.execute(
                "UPDATE replay_backfill_runs SET manifest_json=json_set(manifest_json,?,json(?)) "
                "WHERE run_id='r3'",
                (f"$.{field}", json.dumps(payload)),
            )
        db.commit()
        evidence = tmp_path / "chain"
        plan = plan_latest_complete_chains(db, evidence)
        assert [link.run_id for link in plan.candidates[0].links] == ["r1", "r2"]
        db.execute("BEGIN IMMEDIATE")
        recorded = record_latest_complete_chains(db, evidence)
        db.commit()
        assert recorded == plan
        assert len(list(evidence.iterdir())) == 2
        assert not plan_latest_complete_chains(db, evidence).candidates
    finally:
        db.close()
