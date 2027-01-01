from __future__ import annotations

import fcntl
import inspect
import json
import os
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import date, timedelta
from pathlib import Path
from typing import BinaryIO

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tools import msa_backfill_resume as resume

import lottolab.infrastructure.persistence.project_database_paths as project_database_paths
from lottolab.application.historical_replay_adapters import ReplayStrategyBinding
from lottolab.application.holdout.promotion import load_selection_ends
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.use_cases.replay_backfill import JsonObject
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.infrastructure.imports.csv_draws import parse_draw_csv
from lottolab.infrastructure.persistence.draw_schema import resolve_local_data_paths
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.infrastructure.persistence.repositories import SQLiteDrawDataRepository
from lottolab.interfaces.cli import replay_backfill as replay_backfill_cli

SOCIAL_STRATEGY = "biglotto_social_wisdom_anti_popularity"
LAYOUT_STRATEGY = "legacy_biglotto__biglotto_2bet_final__7eaedb330a07_layout"
EVOLUTION_STRATEGY = "legacy_biglotto__evolution_engine__3df019c31ce4"


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, resume)


@pytest.fixture
def project_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / ".task-data" / "_scratch").mkdir(parents=True)
    monkeypatch.setattr(project_database_paths, "PROJECT_ROOT", root)
    return root


def _source_database(
    tmp_path: Path, *, draw_count: int = 12, first_draw_id: int = 100000001
) -> Path:
    paths = resolve_local_data_paths(environ={"LOTTOLAB_DATA_DIR": str(tmp_path / "draw-source")})
    records = ["lottery_type,draw_number,draw_date,main_numbers,special_numbers,source"]
    for offset in range(draw_count):
        draw_date = date(2020, 1, 1) + timedelta(days=offset)
        records.append(
            f"BIG_LOTTO,{first_draw_id + offset},{draw_date.isoformat()},"
            "1|2|3|4|5|6,7,synthetic"
        )
    document = parse_draw_csv("\n".join(records) + "\n", filename="synthetic.csv")
    assert document.is_valid
    SQLiteDrawDataRepository(paths).apply_valid_import(document)
    return paths.database


def _output_database(project_root: Path, label: str) -> Path:
    scratch = project_root / ".task-data" / "_scratch" / "msa-pytest.bfr1"
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch / f"{label}.sqlite3"


def _cli_args(
    source: Path,
    database: Path,
    strategy_id: str = SOCIAL_STRATEGY,
    *,
    max_cells: int | None = None,
) -> list[str]:
    args = [
        "--lottery-type",
        LotteryType.BIG_LOTTO.value,
        "--source-database",
        str(source),
        "--database",
        str(database),
        "--strategy-id",
        strategy_id,
        "--all-draws",
    ]
    if max_cells is not None:
        args.extend(("--max-cells", str(max_cells)))
    return args


def _resume_args(source: Path, database: Path, *strategy_ids: str) -> list[str]:
    args = [
        "--lottery-type",
        LotteryType.BIG_LOTTO.value,
        "--source-database",
        str(source),
        "--database",
        str(database),
        "--all-draws",
    ]
    for strategy_id in strategy_ids:
        args.extend(("--strategy-id", strategy_id))
    return args


def _database_digest(database: Path) -> str:
    return replay_backfill_cli.source_database_hash(database)


@pytest.mark.parametrize("excluded", [EVOLUTION_STRATEGY, EVOLUTION_STRATEGY + "_layout"])
@pytest.mark.parametrize("run", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
def test_excluded_evolution_is_rejected_before_writing(
    excluded: str,
    run: bool,
    mixed: bool,
    project_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_database(tmp_path)
    database = _output_database(project_root, "exclusion")
    database.write_bytes(b"unchanged")
    before = database.read_bytes()
    strategies = (excluded, SOCIAL_STRATEGY) if mixed else (excluded,)
    args = _resume_args(source, database, *strategies)
    if run:
        args.append("--run")
    calls: list[object] = []

    def record_call(*args: object) -> None:
        calls.append(args)

    monkeypatch.setattr(resume, "_execute_missing_segment", record_call)
    assert resume.main(args) == 1
    assert database.read_bytes() == before
    assert calls == []
    captured = capsys.readouterr()
    assert excluded in captured.err
    assert "ADR-0006" in captured.err
    assert "segments" not in captured.out


def test_exclusion_applies_only_to_big_lotto(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def selection_reached(_: object) -> None:
        raise resume.ResumeError("selection reached")

    monkeypatch.setattr(resume, "_selection_from_args", selection_reached)
    args = ["--lottery-type", LotteryType.DAILY_539.value, "--source-database", "/missing",
            "--database", "/missing-output", "--strategy-id", EVOLUTION_STRATEGY, "--all-draws"]
    assert resume.main(args) == 1
    assert "selection reached" in capsys.readouterr().err


def _table_rows_without_time_columns(
    database: Path,
) -> dict[str, tuple[tuple[object, ...], ...]]:
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    try:
        table_names = tuple(
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        )
        time_columns = {"created_at", "updated_at", "created_on", "updated_on", "timestamp"}
        result: dict[str, tuple[tuple[object, ...], ...]] = {}
        for table_name in table_names:
            quoted_table = table_name.replace('"', '""')
            columns = tuple(
                str(row[1])
                for row in connection.execute(f'PRAGMA table_info("{quoted_table}")')
                if str(row[1]).casefold() not in time_columns
            )
            projection = ",".join(f'"{column}"' for column in columns)
            order = ",".join(str(index) for index in range(1, len(columns) + 1))
            rows = connection.execute(
                f'SELECT {projection} FROM "{quoted_table}" ORDER BY {order}'
            ).fetchall()
            result[table_name] = tuple(tuple(row) for row in rows)
        return result
    finally:
        connection.close()


def test_segments_group_different_progress_and_gaps() -> None:
    draws = tuple(
        ReplayDraw(
            LotteryType.BIG_LOTTO,
            str(100000001 + index),
            date(2020, 1, 1) + timedelta(days=index),
            (1, 2, 3, 4, 5, 6),
            7,
        )
        for index in range(6)
    )
    segments = resume.build_resume_segments(
        draws,
        {
            "a": {draws[0].draw_number, draws[1].draw_number, draws[4].draw_number},
            "b": {draws[0].draw_number, draws[2].draw_number, draws[3].draw_number},
            "c": {draws[4].draw_number},
            "complete": set(),
        },
    )
    assert [(segment.strategy_ids, len(segment.target_draws)) for segment in segments] == [
        (("a", "b"), 1),
        (("a",), 1),
        (("b",), 2),
        (("a", "c"), 1),
    ]


def test_segments_support_only_last_period_and_already_complete() -> None:
    draws = tuple(
        ReplayDraw(
            LotteryType.BIG_LOTTO,
            str(100000001 + index),
            date(2020, 1, 1) + timedelta(days=index),
            (1, 2, 3, 4, 5, 6),
            7,
        )
        for index in range(4)
    )
    last = resume.build_resume_segments(draws, {"last": {draws[-1].draw_number}})
    assert len(last) == 1
    assert last[0].target_draws == (draws[-1],)
    assert resume.build_resume_segments(draws, {"complete": set()}) == ()


def test_resume_fills_only_missing_cells_and_complete_run_is_a_noop(
    project_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source_database(tmp_path, draw_count=12)
    database = _output_database(project_root, "partial")
    assert replay_backfill_cli.main(_cli_args(source, database, max_cells=3)) == 2
    capsys.readouterr()

    args = _resume_args(source, database, SOCIAL_STRATEGY)
    assert resume.main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["expected_cells"] == 12
    assert plan["actual_cells"] == 3
    assert plan["missing_cells"] == 9
    assert len(plan["segments"]) == 1
    assert plan["segments"][0]["strategy_count"] == 1
    assert plan["segments"][0]["period_count"] == 9

    assert resume.main([*args, "--run"]) == 0
    assert SQLiteBackfillStore(database, read_only=True).query()["total_count"] == 12
    capsys.readouterr()

    def fail_if_called(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("complete backfill started another replay")

    monkeypatch.setattr(replay_backfill_cli, "main", fail_if_called)
    assert resume.main(args) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "COMPLETED"


def test_latest_plan_and_resume_match_bounded_direct_replay(
    project_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _source_database(tmp_path, draw_count=12)
    database = _output_database(project_root, "latest-resume")
    baseline = _output_database(project_root, "latest-baseline")
    args = [
        item for item in _resume_args(source, database, SOCIAL_STRATEGY) if item != "--all-draws"
    ]
    args.extend(("--latest", "4"))

    assert resume.main(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["expected_cells"] == plan["missing_cells"] == 4
    assert plan["evaluation_scopes"] == [{
        "strategy_ids": [SOCIAL_STRATEGY],
        "read_mode": "experiment",
        "latest": 4,
        "period_count": 4,
        "first_draw_id": "100000009",
        "first_draw_date": "2020-01-09",
        "last_draw_id": "100000012",
        "last_draw_date": "2020-01-12",
    }]
    assert plan["segments"][0]["target_draw_ids"] == [
        "100000009", "100000010", "100000011", "100000012"
    ]
    assert not database.exists()

    partial_args = [item for item in _cli_args(source, database) if item != "--all-draws"]
    assert replay_backfill_cli.main([*partial_args, "--latest", "4", "--max-cells", "2"]) == 2
    capsys.readouterr()
    assert resume.main(args) == 0
    partial = json.loads(capsys.readouterr().out)
    assert partial["actual_cells"] == partial["missing_cells"] == 2
    assert partial["segments"][0]["target_draw_ids"] == ["100000011", "100000012"]

    assert resume.main([*args, "--run"]) == 0
    completed = json.loads(capsys.readouterr().out)
    assert completed["mode"] == "COMPLETED"
    baseline_args = [item for item in _cli_args(source, baseline) if item != "--all-draws"]
    assert replay_backfill_cli.main([*baseline_args, "--latest", "4"]) == 0
    capsys.readouterr()
    assert _table_rows_without_time_columns(database) == _table_rows_without_time_columns(baseline)
    before = _database_digest(database)
    assert resume.main([*args, "--run"]) == 0
    assert json.loads(capsys.readouterr().out)["missing_cells"] == 0
    assert _database_digest(database) == before


def test_latest_selection_never_includes_draws_after_selection_end(
    project_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    selection_end = int(load_selection_ends()["BIG_LOTTO"])
    source = _source_database(tmp_path, draw_count=6, first_draw_id=selection_end - 2)
    database = _output_database(project_root, "latest-boundary")
    args = [
        item for item in _resume_args(source, database, SOCIAL_STRATEGY) if item != "--all-draws"
    ]

    assert resume.main([*args, "--latest", "2"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["segments"][0]["target_draw_ids"] == [
        str(selection_end - 1), str(selection_end)
    ]
    assert plan["evaluation_scopes"][0]["last_draw_id"] == str(selection_end)
    assert resume.main([*args, "--latest", "4"]) == 1
    assert "only 3 available" in capsys.readouterr().err
    assert not database.exists()


@pytest.mark.parametrize(
    "selection_args",
    [
        ["--latest", "0"],
        ["--latest", "-1"],
        ["--latest", "2", "--end-date", "2020-01-10"],
        ["--all-draws", "--end-date", "2020-01-10"],
    ],
)
def test_latest_rejects_invalid_or_mixed_selection_without_writes(
    selection_args: list[str], project_root: Path, tmp_path: Path
) -> None:
    source = _source_database(tmp_path)
    database = _output_database(project_root, "latest-invalid")
    args = [
        item for item in _resume_args(source, database, SOCIAL_STRATEGY) if item != "--all-draws"
    ]
    assert resume.main([*args, *selection_args]) == 1
    assert not database.exists()


@pytest.mark.parametrize(
    ("mismatch", "message"),
    (
        ("program", "program identity mismatch"),
        ("source", "source data identity mismatch"),
        ("version", "strategy version mismatch"),
        ("lock", "writer lock held"),
    ),
)
def test_identity_or_lock_mismatch_refuses_without_changing_database(
    mismatch: str,
    message: str,
    project_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_database(tmp_path, draw_count=8)
    database = _output_database(project_root, f"mismatch-{mismatch}")
    assert replay_backfill_cli.main(_cli_args(source, database, max_cells=1)) == 2
    before = _database_digest(database)
    args = _resume_args(source, database, SOCIAL_STRATEGY)
    lock: BinaryIO | None = None

    if mismatch == "program":
        monkeypatch.setattr(replay_backfill_cli, "execution_source_identity", lambda: "changed")
    elif mismatch == "source":
        connection = sqlite3.connect(source)
        connection.execute(
            "UPDATE draws SET source_reference='changed' WHERE draw_number='100000001'"
        )
        connection.commit()
        connection.close()
    elif mismatch == "version":
        original_inventory = resume.native_strategy_inventory

        def changed_inventory(
            lottery_type: LotteryType,
            *,
            include_explicit_k5_research: bool = False,
        ) -> tuple[tuple[ReplayStrategyBinding, ...], JsonObject]:
            bindings, accounts = original_inventory(
                lottery_type,
                include_explicit_k5_research=include_explicit_k5_research,
            )
            changed: list[ReplayStrategyBinding] = []
            for binding in bindings:
                if binding.strategy.strategy_id == SOCIAL_STRATEGY:
                    binding = replace(
                        binding,
                        strategy=replace(binding.strategy, strategy_version="test-version-2"),
                    )
                changed.append(binding)
            return tuple(changed), accounts

        monkeypatch.setattr(resume, "native_strategy_inventory", changed_inventory)
    else:
        lock_path = database.parent / f"{database.name}.writer.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = lock_path.open("a+b")
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    if mismatch == "lock":
        assert lock is not None
        try:
            assert resume.main([*args, "--run"]) == 1
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
    else:
        assert resume.main([*args, "--run"]) == 1
    assert message in capsys.readouterr().err
    assert _database_digest(database) == before


@pytest.mark.parametrize(
    ("mutation", "message"),
    (
        ("fingerprint", "strategy version/fingerprint mismatch"),
        ("missing_strategy", "strategy version/fingerprint mismatch in stored run manifest"),
        ("missing_manifest", "stored cell has no run manifest"),
        ("missing_linked_run", "stored cell references missing run manifest"),
        ("non_object_linked_run", "stored run manifest is malformed"),
        ("duplicate_cell", "multiple stored cells share a requested strategy and target"),
        ("malformed_payload", "Expecting value"),
        ("non_object_payload", "stored cell payload is malformed"),
    ),
)
def test_existing_cell_rejections_remain_fail_closed(
    mutation: str,
    message: str,
    project_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_database(tmp_path, draw_count=8)
    database = _output_database(project_root, f"reject-{mutation}")
    assert replay_backfill_cli.main(_cli_args(source, database, max_cells=1)) == 2
    connection = sqlite3.connect(database)
    row = connection.execute(
        "SELECT cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
        "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
        "payload_json FROM replay_backfill_cells LIMIT 1"
    ).fetchone()
    assert row is not None
    cell_id = str(row[0])
    if mutation == "fingerprint":
        payload = json.loads(str(row[10]))
        payload["strategy_fingerprint"] = "changed-fingerprint"
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
            (json.dumps(payload), cell_id),
        )
    elif mutation == "missing_strategy":
        run_id, raw_manifest = connection.execute(
            "SELECT r.run_id,r.manifest_json FROM replay_backfill_runs r "
            "JOIN replay_backfill_run_cells rc USING(run_id) WHERE rc.cell_identity=?",
            (cell_id,),
        ).fetchone()
        manifest = json.loads(str(raw_manifest))
        manifest["strategies"] = []
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
            (json.dumps(manifest), run_id),
        )
    elif mutation == "missing_manifest":
        connection.execute(
            "DELETE FROM replay_backfill_run_cells WHERE cell_identity=?", (cell_id,)
        )
    elif mutation == "missing_linked_run":
        connection.execute(
            "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
            ("missing-run", cell_id),
        )
    elif mutation == "non_object_linked_run":
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES(?,?,?)",
            ("non-object-run", "[]", 1),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES(?,?)",
            ("non-object-run", cell_id),
        )
    elif mutation == "duplicate_cell":
        duplicate = list(row)
        duplicate[0] = "duplicate-cell-identity"
        duplicate[3] = "duplicate-version"
        connection.execute(
            "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
            "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
            "execution_status,result_identity,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            duplicate,
        )
    else:
        payload_json = "not-json" if mutation == "malformed_payload" else "[]"
        connection.execute(
            "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
            (payload_json, cell_id),
        )
    connection.commit()
    connection.close()

    before = _database_digest(database)
    assert resume.main(_resume_args(source, database, SOCIAL_STRATEGY)) == 1
    assert message in capsys.readouterr().err
    assert _database_digest(database) == before


def test_existing_manifest_is_decoded_once_for_many_cells_and_run_cells_is_scanned_once(
    project_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_database(tmp_path, draw_count=2000)
    database = _output_database(project_root, "manifest-once-2000")
    assert replay_backfill_cli.main(_cli_args(source, database)) == 2
    assert SQLiteBackfillStore(database, read_only=True).query()["total_count"] == 2000
    capsys.readouterr()

    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    try:
        manifest_json = str(
            connection.execute(
                "SELECT manifest_json FROM replay_backfill_runs LIMIT 1"
            ).fetchone()[0]
        )
    finally:
        connection.close()

    original_loads = json.loads
    manifest_decodes = 0
    loader_manifest_decodes = 0
    run_cell_queries: list[str] = []
    original_read_connection = SQLiteBackfillStore.read_connection

    @contextmanager
    def trace_read_connection(
        store: SQLiteBackfillStore,
    ) -> Generator[sqlite3.Connection]:
        with original_read_connection(store) as traced_connection:
            traced_connection.set_trace_callback(run_cell_queries.append)
            try:
                yield traced_connection
            finally:
                traced_connection.set_trace_callback(None)

    monkeypatch.setattr(SQLiteBackfillStore, "read_connection", trace_read_connection)

    def count_manifest_decodes(value: str, *args: object, **kwargs: object) -> object:
        nonlocal loader_manifest_decodes, manifest_decodes
        if value == manifest_json:
            manifest_decodes += 1
            if inspect.stack()[1].function == "_load_existing_cells":
                loader_manifest_decodes += 1
        return original_loads(value, *args, **kwargs)

    monkeypatch.setattr(resume.json, "loads", count_manifest_decodes)
    assert resume.main(_resume_args(source, database, SOCIAL_STRATEGY)) == 0
    capsys.readouterr()
    assert manifest_decodes == 2
    assert loader_manifest_decodes == 1
    assert sum(
        statement.strip().casefold().startswith(
            "select run_id,cell_identity from replay_backfill_run_cells"
        )
        for statement in run_cell_queries
    ) == 1

    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    try:
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT run_id,cell_identity FROM replay_backfill_run_cells"
        ).fetchall()
    finally:
        connection.close()
    assert sum("SCAN replay_backfill_run_cells" in str(row[3]) for row in plan) == 1


def test_layout_warmup_existing_cell_breaks_direct_replay_but_resume_skips_it(
    project_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_database(tmp_path, draw_count=8)
    database = _output_database(project_root, "layout-warmup")
    assert replay_backfill_cli.main(
        _cli_args(source, database, LAYOUT_STRATEGY, max_cells=1)
    ) == 2

    assert replay_backfill_cli.main(_cli_args(source, database, LAYOUT_STRATEGY)) == 1
    assert "insufficient history for layout parent" in capsys.readouterr().err

    result = resume.main([*_resume_args(source, database, LAYOUT_STRATEGY), "--run"])
    assert result == 0
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["status_counts"]["NOT_ELIGIBLE"] == 1
    assert "insufficient history for layout parent" not in output.err
    assert SQLiteBackfillStore(database, read_only=True).query()["total_count"] == 8
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT attempts,execution_status FROM replay_backfill_cells "
            "WHERE target_draw_id='100000001'"
        ).fetchone()
    finally:
        connection.close()
    assert row == (1, "NOT_ELIGIBLE")


def test_overlapping_manifest_without_cells_is_identity_checked_read_only(
    project_root: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _source_database(tmp_path, draw_count=8)
    database = _output_database(project_root, "manifest-only")
    bindings, _accounts = native_strategy_inventory(
        LotteryType.BIG_LOTTO,
        include_explicit_k5_research=True,
    )
    strategy = next(
        binding.strategy
        for binding in bindings
        if binding.strategy.strategy_id == SOCIAL_STRATEGY
    )
    SQLiteBackfillStore(database).prepare(
        {
            "run_id": "manifest-only-prior-run",
            "expected_cells": 8,
            "lottery_type": LotteryType.BIG_LOTTO.value,
            "execution_version": "old-program-identity",
            "source_hash": "old-source-hash",
            "source_locator": "old-source-locator",
            "dataset_identity": "old-dataset-identity",
            "target_draw_ids": ["100000001"],
            "strategies": [asdict(strategy)],
        }
    )
    before = _database_digest(database)

    assert resume.main([*_resume_args(source, database, SOCIAL_STRATEGY), "--run"]) == 1
    assert "program identity mismatch" in capsys.readouterr().err
    assert _database_digest(database) == before
    assert SQLiteBackfillStore(database, read_only=True).query()["total_count"] == 0


@pytest.mark.parametrize("kill_after_cells", (1, 15, 30, 45, 59))
def test_sigkill_at_five_progress_checkpoints_resumes_to_uninterrupted_database(
    kill_after_cells: int,
    project_root: Path,
    tmp_path: Path,
) -> None:
    source = _source_database(tmp_path, draw_count=60)
    baseline = _output_database(project_root, "sigkill-baseline")
    assert replay_backfill_cli.main(_cli_args(source, baseline)) == 2
    assert SQLiteBackfillStore(baseline, read_only=True).query()["total_count"] == 60

    database = _output_database(project_root, f"sigkill-{kill_after_cells:02d}")
    project_root_literal = repr(str(project_root))
    argv_literal = repr([*_resume_args(source, database, SOCIAL_STRATEGY), "--run"])
    notify_read, notify_write = os.pipe()
    release_read, release_write = os.pipe()
    script = f"""
import os
from pathlib import Path
import lottolab.infrastructure.persistence.project_database_paths as project_paths
project_paths.PROJECT_ROOT = Path({project_root_literal})
from lottolab.application.use_cases.historical_replay_controller import HistoricalReplayController
original = HistoricalReplayController.execute
calls = [0]
def gate(self, request):
    result = original(self, request)
    calls[0] += 1
    if calls[0] == {kill_after_cells}:
        os.write({notify_write}, b'K')
        os.read({release_read}, 1)
    return result
HistoricalReplayController.execute = gate
import msa_backfill_resume
msa_backfill_resume.check_official_tool_version = lambda *_args, **_kwargs: 0
raise SystemExit(msa_backfill_resume.main({argv_literal}))
"""
    repository_root = Path(resume.__file__).resolve().parents[1]
    env = {
        "PYTHONPATH": os.pathsep.join(
            (str(repository_root / "src"), str(repository_root / "tools"))
        ),
        "PYTHONUNBUFFERED": "1",
    }
    try:
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", script],
            cwd=repository_root,
            env=env,
            pass_fds=(notify_write, release_read),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        os.close(notify_write)
        notify_write = -1
        os.close(release_read)
        release_read = -1
        reached_checkpoint = os.read(notify_read, 1)
        assert reached_checkpoint == b"K", "replay exited before the requested cell checkpoint"
        process.send_signal(signal.SIGKILL)
        process.communicate()
        assert process.returncode == -signal.SIGKILL
    finally:
        for file_descriptor in (notify_read, notify_write, release_read, release_write):
            if file_descriptor >= 0:
                os.close(file_descriptor)

    assert resume.main([*_resume_args(source, database, SOCIAL_STRATEGY), "--run"]) == 0
    assert _table_rows_without_time_columns(database) == _table_rows_without_time_columns(
        baseline
    )
