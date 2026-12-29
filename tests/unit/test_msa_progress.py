from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest
from tools import msa_progress as progress

from lottolab.infrastructure.persistence.replay_backfill_store import SCHEMA_SQL


def _manifest(
    path: Path,
    run_id: str,
    strategies: list[str],
    *,
    complete: bool = True,
    lottery_type: str = "BIG_LOTTO",
) -> progress.StageSummary:
    expected = {"cells": len(strategies), "targets": 1, "strategies": len(strategies)}
    observed = dict(expected)
    if not complete:
        observed["cells"] = max(0, len(strategies) - 1)
    path.write_text(
        json.dumps(
            {
                "manifest_version": 2,
                "task_id": path.parent.name,
                "run_ids": [run_id],
                "runs": [
                    {
                        "run_id": run_id,
                        "lottery_type": lottery_type,
                        "expected_counts": expected,
                        "observed_counts": observed,
                        "status_counts": {"OK": observed["cells"]},
                    }
                ],
                "strategies": [
                    {
                        "run_id": run_id,
                        "strategy_id": strategy_id,
                        "strategy_version": "v1",
                    }
                    for strategy_id in strategies
                ],
            }
        ),
        encoding="utf-8",
    )
    return progress.inspect_stage_manifest(path)


def test_pending_files_dedupe_and_report_outside_strategy_and_missing_exclusion(
    tmp_path: Path,
) -> None:
    first = _manifest(
        tmp_path / "first.json",
        "run-1",
        ["native-a", "outside-id", "excluded-current"],
    )
    second = _manifest(tmp_path / "second.json", "run-2", ["native-a"])
    report = progress.build_report(
        main_commit="a" * 40,
        executable={
            ("BIG_LOTTO", "native-a", "v1"),
            ("BIG_LOTTO", "native-b", "v1"),
            ("BIG_LOTTO", "excluded-current", "v1"),
        },
        exclusions={
            ("BIG_LOTTO", "retired-id", "v1"),
            ("BIG_LOTTO", "excluded-current", "v1"),
        },
        exclusion_entry_count=2,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[first, second],
    )

    pending = report["pending_files"]
    assert isinstance(pending, list)
    pending_rows = cast(list[dict[str, object]], pending)
    assert [row["new_strategy_count"] for row in pending_rows] == [1, 0]
    assert [row["already_pending_count"] for row in pending_rows] == [0, 1]
    assert pending_rows[0]["outside_current_list"] == ["outside-id"]
    assert pending_rows[0]["excluded_count"] == 1
    denominator = cast(dict[str, object], report["denominator"])
    assert denominator["exclusion_entries_not_in_current_list"] == ["retired-id"]
    assert report["uncovered_count"] == 1


def test_small_report_preserves_enabled_method_and_lottery_counts() -> None:
    identities = {
        ("BIG_LOTTO", "big-a", "v1"),
        ("BIG_LOTTO", "big-b", "v1"),
        ("DAILY_539", "daily-a", "v1"),
        ("POWER_LOTTO", "power-a", "v1"),
    }
    enabled = {
        ("BIG_LOTTO", "big-a", "v1"),
        ("DAILY_539", "daily-a", "v1"),
        ("POWER_LOTTO", "power-a", "v1"),
    }
    report = progress.build_report(
        main_commit="1" * 40,
        executable=identities,
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=enabled,
        imported_run_ids=set(),
        stage_summaries=[],
    )

    assert report["enabled"] == {
        "definition": "正式回放庫 replay_backfill_execution_lineage 的 ACTIVATE 決策",
        "count": 3,
        "by_lottery": {"BIG_LOTTO": 1, "DAILY_539": 1, "POWER_LOTTO": 1},
        "method_count": 3,
    }
    denominator = cast(dict[str, object], report["denominator"])
    methods = cast(dict[str, object], report["methods"])
    assert denominator["count"] == 4
    assert methods["enabled"] == 3
    assert methods["denominator"] == 4


def test_render_text_shows_forecast_failure_without_changing_report() -> None:
    report = progress.build_report(
        main_commit="a" * 40,
        executable=set(),
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[],
    )
    report["forward_forecast"] = "FileNotFoundError: records.jsonl missing"

    rendered = progress.render_text(report)

    assert "前瞻預測：無法判斷（FileNotFoundError: records.jsonl missing）" in rendered  # noqa: RUF001


@pytest.mark.parametrize(
    ("error", "message"),
    (
        (FileNotFoundError("records.jsonl missing"), "FileNotFoundError"),
        (ValueError("records.jsonl line 1 is invalid JSON"), "ValueError"),
    ),
)
def test_forward_forecast_failures_are_returned_as_unknown(
    error: Exception, message: str
) -> None:
    def fail(_root: Path) -> dict[str, object]:
        raise error

    result = progress.collect_forward_forecast(Path("/unused"), collector=fail)

    assert isinstance(result, str)
    assert message in result


def test_pending_file_union_is_order_independent_and_keeps_version_identity(tmp_path: Path) -> None:
    first_run = "run-first"
    second_run = "run-second"
    first_path = tmp_path / "first.json"
    second_path = tmp_path / "second.json"
    first_identities = {
        ("BIG_LOTTO", "same-name", "v1"),
        ("BIG_LOTTO", "same-name", "v2"),
        ("BIG_LOTTO", "other", "v1"),
    }
    second_identities = {
        ("BIG_LOTTO", "same-name", "v2"),
        ("BIG_LOTTO", "other", "v1"),
    }
    first = progress.StageSummary(
        first_path,
        "待匯入",
        frozenset({first_run}),
        frozenset(first_identities),
        {first_run: frozenset(first_identities)},
        created_at="2026-01-01T00:00:00Z",
    )
    second = progress.StageSummary(
        second_path,
        "待匯入",
        frozenset({second_run}),
        frozenset(second_identities),
        {second_run: frozenset(second_identities)},
        created_at="2026-01-02T00:00:00Z",
    )
    source_statuses = {
        ("BIG_LOTTO", "same-name", "v1"): "DIFFERENT",
        ("BIG_LOTTO", "same-name", "v2"): "UNRESOLVED",
    }

    def build(summaries: list[progress.StageSummary]) -> dict[str, object]:
        return progress.build_report(
            main_commit="a" * 40,
            executable=first_identities,
            exclusions=set(),
            exclusion_entry_count=0,
            enabled_from_database={("BIG_LOTTO", "other", "v1")},
            imported_run_ids=set(),
            stage_summaries=summaries,
            source_statuses=source_statuses,
        )

    forward = build([first, second])
    reverse = build([second, first])

    forward_rows = cast(list[dict[str, object]], forward["pending_files"])
    reverse_rows = cast(list[dict[str, object]], reverse["pending_files"])
    assert [row["new_strategy_count"] for row in forward_rows] == [2, 0]
    assert [row["already_enabled_count"] for row in forward_rows] == [1, 1]
    assert [row["already_pending_count"] for row in forward_rows] == [0, 2]
    assert forward_rows == reverse_rows
    assert forward_rows[0]["source_status_counts"] == {
        "NO_ORIGINAL": 0,
        "SAME": 0,
        "TIE_ONLY": 0,
        "DIFFERENT": 1,
        "UNSEEDED": 0,
        "UNRESOLVED": 1,
        "UNREGISTERED": 1,
        "UNKNOWN": 0,
    }


def test_imported_same_stage_keeps_identity_evidence_without_activation(tmp_path: Path) -> None:
    identities = [f"power-{index}" for index in range(16)]
    stage = _manifest(
        tmp_path / "pwa4.json", "pwa4-run", identities, lottery_type="POWER_LOTTO"
    )
    stage = progress.inspect_stage_manifest(stage.path, imported_run_ids={"pwa4-run"})
    expected = {
        ("POWER_LOTTO", strategy_id, "v1") for strategy_id in identities
    }
    report = progress.build_report(
        main_commit="b" * 40,
        executable=expected,
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids={"pwa4-run"},
        stage_summaries=[stage],
        imported_identities_by_run={"pwa4-run": frozenset(expected)},
    )

    assert stage.status == "已匯入"
    assert not stage.identities
    row = cast(list[dict[str, object]], report["pending_files"])[0]
    assert row["imported_strategy_count"] == 16
    assert row["imported_enabled_count"] == 0
    assert row["imported_not_enabled_count"] == 16
    assert row["partial_import_count"] == 0


def test_partial_import_and_unknown_or_unregistered_source_stay_visible(tmp_path: Path) -> None:
    stage = _manifest(
        tmp_path / "partial.json", "partial-run", ["known", "missing"], complete=False
    )
    imported = {("BIG_LOTTO", "known", "v1")}
    report = progress.build_report(
        main_commit="c" * 40,
        executable=imported | {("BIG_LOTTO", "missing", "v1")},
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids={"partial-run"},
        stage_summaries=[stage],
        imported_identities_by_run={"partial-run": frozenset(imported)},
        partial_run_ids={"partial-run"},
        source_statuses={("BIG_LOTTO", "known", "v1"): "UNRESOLVED"},
    )

    row = cast(list[dict[str, object]], report["pending_files"])[0]
    assert stage.status == "回放未完成"
    assert row["partial_import_count"] == 1
    assert row["partial_import_run_count"] == 1
    assert row["partial_import_not_enabled_count"] == 1
    projection = cast(dict[str, object], report["pending_source_projection"])
    assert projection["assumed_all_pending"] == 0
    assert projection["registered_nonblocking_pending"] == 0
    assert projection["source_blocked_pending"] == 0
    assert projection["source_unregistered_pending"] == 0
    assert projection["imported_not_enabled"] == 1
    assert row["source_status_counts"] == {
        "NO_ORIGINAL": 0,
        "SAME": 0,
        "TIE_ONLY": 0,
        "DIFFERENT": 0,
        "UNSEEDED": 0,
        "UNRESOLVED": 1,
        "UNREGISTERED": 1,
        "UNKNOWN": 0,
    }


def test_file_with_imported_and_pending_runs_separates_mixed_from_partial_run(
    tmp_path: Path,
) -> None:
    imported_run = "already-imported"
    pending_run = "not-yet-imported"
    imported_identity = ("BIG_LOTTO", "imported", "v1")
    pending_identity = ("BIG_LOTTO", "pending", "v1")
    stage = progress.StageSummary(
        tmp_path / "mixed-runs.json",
        "待匯入",
        frozenset({imported_run, pending_run}),
        frozenset({imported_identity, pending_identity}),
        {
            imported_run: frozenset({imported_identity}),
            pending_run: frozenset({pending_identity}),
        },
    )

    report = progress.build_report(
        main_commit="f" * 40,
        executable={imported_identity, pending_identity},
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids={imported_run},
        stage_summaries=[stage],
        imported_identities_by_run={imported_run: frozenset({imported_identity})},
    )

    row = cast(list[dict[str, object]], report["pending_files"])[0]
    assert row["new_strategy_count"] == 1
    assert row["imported_strategy_count"] == 1
    assert row["file_mixed_import_state"] is True
    assert row["partial_import_run_count"] == 0
    assert row["partial_import_count"] == 0


def test_official_full_ranking_reader_uses_registered_bounded_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[tuple[str, str, object]] = []
    database = tmp_path / "formal.sqlite3"
    database.write_bytes(b"unchanged")

    class FakeStore:
        def __init__(self, database: Path, *, read_only: bool, ranking_read_mode: object) -> None:
            assert database == tmp_path / "formal.sqlite3"
            assert read_only is True
            assert ranking_read_mode is progress.DrawReadMode.EXPERIMENT

        @contextmanager
        def official_ranking_snapshot(
            self, lottery: str, window: str, *, selection_projection: object
        ) -> Generator[
            tuple[
                list[dict[str, object]],
                Iterator[dict[str, object]],
                tuple[object, ...],
            ]
        ]:
            calls.append((lottery, window, selection_projection))
            yield ([{"target_draw_id": "100000001"}], iter([]), ())

    def project_database(_environment: dict[str, str]) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(database)}

    def selection_ends() -> dict[str, str]:
        return {lottery: "115000084" for lottery in progress.LOTTERY_ORDER}

    def fake_aggregate(
        lottery: str,
        _window: str,
        _targets: object,
        _cells: object,
        _names: object,
        **_kwargs: object,
    ) -> list[dict[str, object]]:
        return [
            {"strategy_id": f"{lottery.lower()}-ranked", "strategy_version": "v1", "rank": 1},
            {"strategy_id": f"{lottery.lower()}-unknown", "strategy_version": "v1", "rank": None},
        ]

    monkeypatch.setattr(progress, "project_database_environment", project_database)
    monkeypatch.setattr(progress, "load_selection_ends", selection_ends)
    monkeypatch.setattr(progress, "SQLiteBackfillStore", FakeStore)
    monkeypatch.setattr(
        progress,
        "load_replay_strategy_inventory",
        lambda: type("I", (), {"items": []})(),
    )
    monkeypatch.setattr(progress, "aggregate_ranking", fake_aggregate)

    snapshot = progress.read_official_full_ranked_identities(
        database,
        main_commit="d" * 40,
    )

    assert snapshot is not None
    assert snapshot["window"] == "FULL"
    assert snapshot["main_commit"] == "d" * 40
    assert snapshot["lineage_verified"] is True
    assert snapshot["ui_comparable"] is False
    assert len(cast(str, snapshot["identity_sha256"])) == 64
    assert set(cast(dict[str, float], snapshot["ranking_seconds_by_lottery"])) == set(
        progress.LOTTERY_ORDER
    )
    assert "peak_rss_delta_mib" in snapshot
    candidate_ids = cast(list[object], snapshot["selection_bounded_ranked_identities"])
    assert len(candidate_ids) == 3
    assert [call[0:2] for call in calls] == [
        (lottery, "FULL") for lottery in progress.LOTTERY_ORDER
    ]
    candidates = {
        (progress.LOTTERY_ORDER[index], f"{lottery.lower()}-ranked", "v1")
        for index, lottery in enumerate(progress.LOTTERY_ORDER)
    }
    report = progress.build_report(
        main_commit="d" * 40,
        executable=candidates,
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[],
        ranking_snapshot=snapshot,
    )
    ranking = cast(dict[str, object], report["ranking_snapshot"])
    preview = cast(dict[str, object], ranking["selection_bounded_preview"])
    assert ranking["ranked"] is None
    assert preview["count"] == 3
    assert preview["by_lottery"] == {
        lottery: 1 for lottery in progress.LOTTERY_ORDER
    }
    source = cast(dict[str, object], ranking["source"])
    assert source["identity_sha256"] == snapshot["identity_sha256"]
    assert "ranking_elapsed_seconds" in source
    rendered = progress.render_text(report)
    assert "挑選期界線內 FULL 預覽 3 組" in rendered
    assert "計時秒數大樂透" in rendered
    assert "RSS 峰值差" in rendered


def test_official_full_ranking_reader_rejects_database_change_during_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "formal.sqlite3"
    database.write_bytes(b"snapshot-before")

    class FakeStore:
        def __init__(
            self,
            _database: Path,
            *,
            read_only: bool,
            ranking_read_mode: object,
        ) -> None:
            assert read_only is True
            assert ranking_read_mode is progress.DrawReadMode.EXPERIMENT

        @contextmanager
        def official_ranking_snapshot(
            self, _lottery: str, _window: str, *, selection_projection: object
        ) -> Generator[
            tuple[
                list[dict[str, object]],
                Iterator[dict[str, object]],
                tuple[object, ...],
            ]
        ]:
            yield ([], iter([]), ())
            database.write_bytes(b"snapshot changed while ranking was read")

    def project_database(_environment: dict[str, str]) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(database)}

    def selection_ends() -> dict[str, str]:
        return {lottery: "115000084" for lottery in progress.LOTTERY_ORDER}

    def empty_aggregate(
        _lottery: str,
        _window: str,
        _targets: object,
        _cells: object,
        _names: object,
        **_kwargs: object,
    ) -> list[dict[str, object]]:
        return []

    monkeypatch.setattr(progress, "project_database_environment", project_database)
    monkeypatch.setattr(progress, "load_selection_ends", selection_ends)
    monkeypatch.setattr(progress, "SQLiteBackfillStore", FakeStore)
    monkeypatch.setattr(
        progress,
        "load_replay_strategy_inventory",
        lambda: type("I", (), {"items": []})(),
    )
    monkeypatch.setattr(progress, "aggregate_ranking", empty_aggregate)

    with pytest.raises(progress.ProgressError, match="讀取期間有變動"):
        progress.read_official_full_ranked_identities(database, main_commit="e" * 40)


def test_scratch_clone_must_be_guarded_for_the_current_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    main_root = tmp_path / "project"
    scratch = main_root / ".task-data" / "_scratch" / "pgc2"
    scratch.mkdir(parents=True)
    source = main_root / "data" / "databases" / "replay-backfill.sqlite3"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"same database bytes")
    clone = scratch / "replay-backfill.sqlite3"
    clone.write_bytes(source.read_bytes())
    sidecar = Path(f"{clone}.holder.json")
    sidecar.write_text(
        json.dumps(
            {
                "holder": "pgc2-progress-states",
                "source_path": str(source.resolve()),
                "source_size_bytes": source.stat().st_size,
            }
        ),
        encoding="utf-8",
    )
    def fake_main_root(_root: Path) -> Path:
        return main_root

    monkeypatch.setattr(progress, "resolve_main_checkout_root", fake_main_root)
    monkeypatch.setenv("MSA_TASK_CODE", "pgc2-progress-states")

    assert progress.is_task_owned_formal_clone(clone, source) is True
    monkeypatch.setenv("MSA_TASK_CODE", "another-task")
    assert progress.is_task_owned_formal_clone(clone, source) is False


def test_expired_ranking_snapshot_is_unknown_instead_of_using_enabled_count() -> None:
    identity = ("BIG_LOTTO", "native-a", "v1")
    report = progress.build_report(
        main_commit="e" * 40,
        executable={identity},
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database={identity},
        imported_run_ids=set(),
        stage_summaries=[],
        ranking_snapshot={
            "ranked_identities": [[*identity]],
            "window": "FULL",
            "main_commit": "f" * 40,
            "lineage_verified": True,
            "ui_comparable": True,
        },
    )

    snapshot = cast(dict[str, object], report["ranking_snapshot"])
    assert str(snapshot["status"]).startswith("UNKNOWN")
    assert snapshot["ranked"] is None


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [(["--json"], False), (["--json", "--with-ranking"], True)],
)
def test_progress_cli_ranking_is_opt_in(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    expected: bool,
) -> None:
    seen: list[bool] = []

    def collect(_repo_root: Path, *, with_ranking: bool = False) -> dict[str, object]:
        seen.append(with_ranking)
        return {"ranking_snapshot": None}

    monkeypatch.setattr(progress, "collect_report", collect)
    def checkout_root(_root: Path) -> Path:
        return Path("/missing")

    monkeypatch.setattr(progress, "resolve_main_checkout_root", checkout_root)

    assert progress.main(arguments) == 0
    assert seen == [expected]
    assert '"ranking_snapshot": null' in capsys.readouterr().out


def test_current_checkout_text_has_no_lag_notice(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    report = progress.build_report(
        main_commit="a" * 40,
        executable=set(),
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[],
    )
    report["source_freshness"] = {}
    monkeypatch.setattr(progress, "collect_report", Mock(return_value=report))
    monkeypatch.setattr(progress, "resolve_main_checkout_root", Mock(return_value=tmp_path))
    monkeypatch.setattr(progress, "collect_forward_forecast", Mock(return_value="unavailable"))

    assert progress.main([]) == 0
    output = capsys.readouterr().out
    assert "origin/main " + "a" * 40 in output
    assert "落後但輸入未變" not in output


def test_malformed_and_incomplete_manifests_are_reported(tmp_path: Path) -> None:
    broken_path = tmp_path / "broken.json"
    broken_path.write_text("{broken", encoding="utf-8")
    broken = progress.inspect_stage_manifest(broken_path)
    incomplete = _manifest(tmp_path / "incomplete.json", "run-open", ["native-a"], complete=False)
    report = progress.build_report(
        main_commit="b" * 40,
        executable={("BIG_LOTTO", "native-a", "v1")},
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[broken, incomplete],
    )

    issues = report["issues"]
    assert isinstance(issues, list)
    issue_rows = cast(list[dict[str, object]], issues)
    assert {row["status"] for row in issue_rows} == {"格式錯誤", "回放未完成"}


def test_discovery_finds_nested_manifest_without_a_name_allowlist(tmp_path: Path) -> None:
    nested = tmp_path / "task" / "group" / "stage"
    nested.mkdir(parents=True)
    marker = nested / "MERGE_PENDING.json"
    marker.write_text("{}", encoding="utf-8")

    assert progress.discover_manifests(tmp_path) == [marker]


def test_imported_manifest_run_uses_formal_inventory_for_identity_evidence(tmp_path: Path) -> None:
    stage = _manifest(tmp_path / "imported.json", "already-imported", ["native-a"])
    imported = progress.inspect_stage_manifest(
        stage.path,
        imported_run_ids={"already-imported"},
    )

    assert imported.status == "已匯入"
    assert not imported.identities
    assert not imported.identities_by_run


def test_active_import_lease_stops_before_database_open(tmp_path: Path) -> None:
    database = tmp_path / "missing.sqlite3"
    lease = tmp_path / "active.lease.json"
    lease.write_text("{}", encoding="utf-8")

    with pytest.raises(progress.ImportInProgressError, match="未讀取正式庫"):
        progress.read_formal_inventory(
            database,
            lease,
            progress.load_selection_ends(),
        )
    assert not database.exists()


def test_formal_cell_count_cache_serializes_concurrent_readers(tmp_path: Path) -> None:
    database = tmp_path / "counts.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        "CREATE TABLE replay_backfill_cells("
        "cell_identity TEXT, lottery_type TEXT, target_draw_id TEXT);"
        "CREATE INDEX replay_backfill_filter ON replay_backfill_cells(lottery_type,target_draw_id);"
        "CREATE TABLE replay_backfill_run_cells(run_id TEXT, cell_identity TEXT);"
        "CREATE INDEX replay_run_cells_by_run ON replay_backfill_run_cells(run_id,cell_identity);"
        "INSERT INTO replay_backfill_cells VALUES"
        "('inside','BIG_LOTTO','1'),('outside','BIG_LOTTO','2');"
        "INSERT INTO replay_backfill_run_cells VALUES('run','inside'),('run','outside');"
    )
    selection = {"BIG_LOTTO": "1", "DAILY_539": "1", "POWER_LOTTO": "1"}
    seen_run_counts: list[int] = []

    def query() -> dict[str, dict[str, int]]:
        local = sqlite3.connect(database)
        local.set_trace_callback(
            lambda sql: seen_run_counts.append(1)
            if "LEFT JOIN replay_backfill_cells" in sql
            else None
        )
        try:
            return progress.read_bounded_cell_counts(
                local, (1, 2, 3, 4), selection, {"run": "BIG_LOTTO"}, tmp_path / "cache"
            )
        finally:
            local.close()

    with ThreadPoolExecutor(max_workers=5) as pool:
        def run_query(_: int) -> dict[str, dict[str, int]]:
            return query()

        results = list(pool.map(run_query, range(5)))

    assert results == [results[0]] * 5
    assert results[0]["BIG_LOTTO"] == {"run": 1}
    assert len(seen_run_counts) == 1

    schema_connection = sqlite3.connect(":memory:")
    schema_connection.executescript(SCHEMA_SQL)
    bounded_sql = progress.BOUNDED_CELL_ROWIDS_SQL.format(
        coverage_columns=",strategy_id,target_draw_id",
        index_hint=" INDEXED BY replay_backfill_filter"
    )
    bounded_plan = schema_connection.execute(
        f"EXPLAIN QUERY PLAN {bounded_sql}", ("BIG_LOTTO", 1)
    ).fetchall()
    bounded_plan_text = " ".join(str(row) for row in bounded_plan)
    assert "COVERING INDEX replay_backfill_filter" in bounded_plan_text
    joined_plan = schema_connection.execute(
        f"EXPLAIN QUERY PLAN {progress.RUN_CELL_ROWIDS_SQL}"
    ).fetchall()
    joined_details = [str(row[3]) for row in joined_plan]
    assert joined_details[0] == "SCAN rc"
    assert any("SEARCH c USING COVERING INDEX" in detail for detail in joined_details)
    assert not any("SCAN c" in detail for detail in joined_details)

    overflow_sql = (
        "SELECT rc.run_id FROM replay_backfill_cells AS c"
        " INDEXED BY replay_backfill_filter JOIN replay_backfill_run_cells AS rc"
        " USING(cell_identity) WHERE c.lottery_type=?"
        " AND NOT (CAST(c.target_draw_id AS INTEGER) <= ?)"
    )
    old_plan = schema_connection.execute(
        f"EXPLAIN QUERY PLAN {overflow_sql}", ("BIG_LOTTO", 1)
    ).fetchall()
    old_details = [str(row[3]) for row in old_plan]
    assert old_details[0].startswith("SEARCH c USING INDEX replay_backfill_filter")
    assert old_details[1] == "SCAN rc"
    assert old_details != joined_details
    schema_connection.close()


def test_formal_cell_count_cache_recomputes_for_new_database_version(tmp_path: Path) -> None:
    database = tmp_path / "counts.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        "CREATE TABLE replay_backfill_cells("
        "cell_identity TEXT, lottery_type TEXT, target_draw_id TEXT);"
        "CREATE INDEX replay_backfill_filter ON replay_backfill_cells(lottery_type,target_draw_id);"
        "CREATE TABLE replay_backfill_run_cells(run_id TEXT, cell_identity TEXT);"
        "INSERT INTO replay_backfill_cells VALUES('inside','BIG_LOTTO','1');"
        "INSERT INTO replay_backfill_run_cells VALUES('run','inside');"
    )
    selection = {"BIG_LOTTO": "1", "DAILY_539": "1", "POWER_LOTTO": "1"}
    cache_root = tmp_path / "cache"
    counts = progress.read_bounded_cell_counts(
        connection, (1, 2, 3, 4), selection, {"run": "BIG_LOTTO"}, cache_root
    )
    connection.execute(
        "INSERT INTO replay_backfill_cells VALUES('second','BIG_LOTTO','1')"
    )
    connection.execute("INSERT INTO replay_backfill_run_cells VALUES('run','second')")
    connection.commit()
    refreshed = progress.read_bounded_cell_counts(
        connection, (1, 2, 3, 5), selection, {"run": "BIG_LOTTO"}, cache_root
    )
    connection.close()

    assert counts["BIG_LOTTO"] == {"run": 1}
    assert refreshed["BIG_LOTTO"] == {"run": 2}


def test_formal_cell_count_cache_rejects_version_three(tmp_path: Path) -> None:
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE replay_backfill_cells("
        "cell_identity TEXT, lottery_type TEXT, target_draw_id TEXT);"
        "CREATE TABLE replay_backfill_run_cells(run_id TEXT, cell_identity TEXT);"
        "INSERT INTO replay_backfill_cells VALUES('one','BIG_LOTTO','1');"
        "INSERT INTO replay_backfill_run_cells VALUES('run','one');"
    )
    database_stat = (1, 2, 3, 4)
    selection = {lottery: "1" for lottery in progress.LOTTERY_ORDER}
    old_key = hashlib.sha256(
        json.dumps(
            {
                "cache_version": 3,
                "database_stat": list(database_stat),
                "selection_ends": selection,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    (cache_root / "msa-progress-formal-counts.json").write_text(
        json.dumps(
            {
                "key": old_key,
                "counts": {
                    "BIG_LOTTO": {"run": 999},
                    "DAILY_539": {},
                    "POWER_LOTTO": {},
                },
            }
        ),
        encoding="utf-8",
    )

    counts = progress.read_bounded_cell_counts(
        connection, database_stat, selection, {"run": "BIG_LOTTO"}, cache_root
    )

    assert counts["BIG_LOTTO"] == {"run": 1}
    connection.close()


def test_formal_cell_counts_use_cell_lottery_and_mark_dangling_and_mixed_runs(
    tmp_path: Path,
) -> None:
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE replay_backfill_cells("
        "cell_identity TEXT, lottery_type TEXT, strategy_id TEXT, target_draw_id TEXT);"
        "CREATE INDEX replay_backfill_filter ON replay_backfill_cells(lottery_type,target_draw_id);"
        "CREATE TABLE replay_backfill_run_cells(run_id TEXT, cell_identity TEXT);"
        "INSERT INTO replay_backfill_cells VALUES"
        "('inside','DAILY_539','single','1'),('overflow-1','BIG_LOTTO','out-1','2'),"
        "('overflow-2','BIG_LOTTO','out-2','3'),('overflow-3','BIG_LOTTO','out-3','4'),"
        "('mixed-big','BIG_LOTTO','big','1'),('mixed-power','POWER_LOTTO','power','1'),"
        "('replacement-a','BIG_LOTTO','same-strategy','1'),"
        "('replacement-b','BIG_LOTTO','same-strategy','1');"
        "INSERT INTO replay_backfill_run_cells VALUES"
        "('unlisted-run','inside'),('many-overflow','overflow-1'),"
        "('many-overflow','overflow-2'),('many-overflow','overflow-3'),"
        "('mixed-run','mixed-big'),('mixed-run','mixed-power'),"
        "('duplicate-replacement','replacement-a'),"
        "('duplicate-replacement','replacement-b'),"
        "('dangling-run','absent-cell');"
    )
    unknown: set[str] = set()
    counts = progress.read_bounded_cell_counts(
        connection,
        (1, 2, 3, 4),
        {lottery: "1" for lottery in progress.LOTTERY_ORDER},
        {"many-overflow": "BIG_LOTTO", "mixed-run": "BIG_LOTTO"},
        None,
        unknown_run_ids=unknown,
    )

    assert counts["DAILY_539"] == {"unlisted-run": 1}
    assert counts["BIG_LOTTO"] == {"mixed-run": 1, "duplicate-replacement": 2}
    assert counts["POWER_LOTTO"] == {"mixed-run": 1}
    assert "many-overflow" not in counts["BIG_LOTTO"]
    assert unknown == {"mixed-run", "dangling-run", "duplicate-replacement"}


def test_formal_cell_count_sql_steps_scale_linearly() -> None:
    def make_database(size: int) -> sqlite3.Connection:
        connection = sqlite3.connect(":memory:")
        connection.executescript(SCHEMA_SQL)
        cells = [
            (
                f"cell-{index}",
                "BIG_LOTTO",
                f"strategy-{index}",
                "v1",
                "exec-v1",
                "dataset-v1",
                "100" if index < size * 9 // 10 else "200",
                "2026-01-01",
                "COMPLETE",
                f"result-{index}",
                "{}",
                1,
            )
            for index in range(size)
        ]
        connection.executemany(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", cells
        )
        connection.executemany(
            "INSERT INTO replay_backfill_run_cells VALUES(?,?)",
            [("run", f"cell-{index}") for index in range(size)],
        )
        return connection

    def measure(size: int) -> int:
        connection = make_database(size)
        steps = 0

        def count_steps() -> int:
            nonlocal steps
            steps += 100
            return 0

        connection.set_progress_handler(count_steps, 100)
        counts = progress.read_bounded_cell_counts(
            connection,
            (1, 2, 3, 4),
            {lottery: "100" for lottery in progress.LOTTERY_ORDER},
            {"run": "BIG_LOTTO"},
            None,
        )
        connection.set_progress_handler(None, 0)
        assert counts["BIG_LOTTO"] == {"run": size * 9 // 10}
        connection.close()
        return steps

    steps_1000 = measure(1000)
    steps_2000 = measure(2000)
    assert steps_1000 > 0
    assert steps_2000 / steps_1000 < 3


def test_formal_cell_count_reads_with_a_cache_that_holds_the_identity_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    database = tmp_path / "formal.sqlite3"
    writer = sqlite3.connect(database)
    writer.executescript(SCHEMA_SQL)
    writer.execute(
        "CREATE TABLE IF NOT EXISTS replay_backfill_execution_lineage("
        "decision_type TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT)"
    )
    writer.commit()
    writer.close()
    cache_sizes: list[int] = []

    def capture_cache_size(
        connection: sqlite3.Connection, *_args: object, **_kwargs: object
    ) -> dict[str, dict[str, int]]:
        cache_sizes.append(cast(int, connection.execute("PRAGMA cache_size").fetchone()[0]))
        return {lottery: {} for lottery in progress.LOTTERY_ORDER}

    monkeypatch.setattr(progress, "read_bounded_cell_counts", capture_cache_size)
    progress.read_formal_inventory(
        database, tmp_path / "inactive.lease.json", progress.load_selection_ends()
    )

    # A negative value is a size in KiB; the default of 2,000 KiB reread the index per run.
    assert cache_sizes == [-262144]


def test_formal_cell_count_waiter_recovers_after_lock_holder_is_killed(
    tmp_path: Path,
) -> None:
    database = tmp_path / "counts.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        "CREATE TABLE replay_backfill_cells("
        "cell_identity TEXT, lottery_type TEXT, target_draw_id TEXT);"
        "CREATE INDEX replay_backfill_filter ON replay_backfill_cells(lottery_type,target_draw_id);"
        "CREATE TABLE replay_backfill_run_cells(run_id TEXT, cell_identity TEXT);"
        "INSERT INTO replay_backfill_cells VALUES('inside','BIG_LOTTO','1');"
        "INSERT INTO replay_backfill_run_cells VALUES('run','inside');"
    )
    connection.close()
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    lock_path = cache_root / "msa-progress-formal-counts.lock"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl,sys,time; lock=open(sys.argv[1],'a+b'); "
            "fcntl.flock(lock.fileno(),fcntl.LOCK_EX); print('locked',flush=True); "
            "time.sleep(60)",
            str(lock_path),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "locked"
    waiter = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sqlite3,sys; from pathlib import Path; "
            "from tools import msa_progress as p; "
            "print('waiting',file=sys.stderr,flush=True); "
            "c=sqlite3.connect(sys.argv[1]); counts=p.read_bounded_cell_counts("
            "c,(1,2,3,4),{'BIG_LOTTO':'1','DAILY_539':'1','POWER_LOTTO':'1'},"
            "{'run':'BIG_LOTTO'},Path(sys.argv[2])); "
            "assert counts['BIG_LOTTO']=={'run':1}; print('completed')",
            str(database),
            str(cache_root),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert waiter.stderr is not None
    assert waiter.stderr.readline().strip() == "waiting"
    try:
        holder.terminate()
        holder.wait(timeout=5)
        stdout, stderr = waiter.communicate(timeout=10)
        assert waiter.returncode == 0, stderr
        assert stdout.strip() == "completed"
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()
        if waiter.poll() is None:
            waiter.kill()
            waiter.wait()


def test_formal_inventory_counts_activate_lineage_only(tmp_path: Path) -> None:
    database = tmp_path / "formal.sqlite3"
    lease = tmp_path / "inactive.lease.json"
    connection = sqlite3.connect(database)
    connection.executescript(
        "CREATE TABLE replay_backfill_execution_lineage("
        "decision_type TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT);"
        "CREATE TABLE replay_backfill_runs(run_id TEXT, expected_cells INTEGER);"
        "CREATE TABLE replay_backfill_targets(run_id TEXT, lottery_type TEXT, target_draw_id TEXT);"
        "CREATE TABLE replay_backfill_strategy_inventory("
        "run_id TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT);"
        "CREATE TABLE replay_backfill_cells("
        "cell_identity TEXT, lottery_type TEXT, target_draw_id TEXT);"
        "CREATE TABLE replay_backfill_run_cells(run_id TEXT, cell_identity TEXT);"
    )
    connection.executemany(
        "INSERT INTO replay_backfill_execution_lineage VALUES(?,?,?,?)",
        [
            ("ACTIVATE", "BIG_LOTTO", "native-a", "v1"),
            ("ACTIVATE", "BIG_LOTTO", "native-a", "v1"),
            ("SUPERSEDE", "BIG_LOTTO", "native-b", "v1"),
            ("ACTIVATE", "POWER_LOTTO", "native-c", "v2"),
        ],
    )
    connection.execute("INSERT INTO replay_backfill_runs VALUES('imported-run', 1)")
    connection.execute(
        "INSERT INTO replay_backfill_targets VALUES(?,?,?)",
        ("imported-run", "BIG_LOTTO", "1"),
    )
    connection.execute(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?)", ("cell-1", "BIG_LOTTO", "1")
    )
    connection.execute("INSERT INTO replay_backfill_run_cells VALUES('imported-run', 'cell-1')")
    connection.execute(
        "INSERT INTO replay_backfill_strategy_inventory VALUES(?,?,?,?)",
        ("imported-run", "BIG_LOTTO", "native-a", "v1"),
    )
    connection.commit()
    connection.close()

    formal = progress.read_formal_inventory(
        database,
        lease,
        progress.load_selection_ends(),
    )

    assert formal.activated == {
        ("BIG_LOTTO", "native-a", "v1"),
        ("POWER_LOTTO", "native-c", "v2"),
    }
    assert formal.imported_run_ids == {"imported-run"}
    assert formal.imported_identities_by_run == {
        "imported-run": frozenset({("BIG_LOTTO", "native-a", "v1")})
    }
    assert formal.partial_run_ids == set()


def test_formal_inventory_uses_same_selection_scope_for_expected_and_actual_cells(
    tmp_path: Path,
) -> None:
    selection_ends = progress.load_selection_ends()
    upper_bound = int(selection_ends["BIG_LOTTO"])
    database = tmp_path / "formal.sqlite3"
    lease = tmp_path / "inactive.lease.json"
    connection = sqlite3.connect(database)
    connection.executescript(
        "CREATE TABLE replay_backfill_execution_lineage("
        "decision_type TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT);"
        "CREATE TABLE replay_backfill_runs(run_id TEXT, expected_cells INTEGER);"
        "CREATE TABLE replay_backfill_targets(run_id TEXT, lottery_type TEXT, target_draw_id TEXT);"
        "CREATE TABLE replay_backfill_strategy_inventory("
        "run_id TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT);"
        "CREATE TABLE replay_backfill_cells("
        "cell_identity TEXT, lottery_type TEXT, target_draw_id TEXT);"
        "CREATE TABLE replay_backfill_run_cells(run_id TEXT, cell_identity TEXT);"
    )
    connection.executemany(
        "INSERT INTO replay_backfill_runs VALUES(?,?)",
        [("complete", 4), ("partial", 2), ("outside", 1), ("orphan", 1)],
    )
    connection.executemany(
        "INSERT INTO replay_backfill_targets VALUES(?,?,?)",
        [
            ("complete", "BIG_LOTTO", str(upper_bound - 1)),
            ("complete", "BIG_LOTTO", str(upper_bound + 1)),
            ("partial", "BIG_LOTTO", str(upper_bound - 2)),
            ("partial", "BIG_LOTTO", str(upper_bound)),
            ("outside", "BIG_LOTTO", str(upper_bound + 1)),
            ("malformed", "BIG_LOTTO", "not-an-integer"),
        ],
    )
    connection.executemany(
        "INSERT INTO replay_backfill_strategy_inventory VALUES(?,?,?,?)",
        [
            ("complete", "BIG_LOTTO", "complete-a", "v1"),
            ("complete", "BIG_LOTTO", "complete-b", "v1"),
            ("partial", "BIG_LOTTO", "partial-a", "v1"),
            ("outside", "BIG_LOTTO", "outside-a", "v1"),
            ("malformed", "BIG_LOTTO", "malformed-a", "v1"),
        ],
    )
    cell_rows = [
        ("complete-in-a", "BIG_LOTTO", str(upper_bound - 1)),
        ("complete-in-b", "BIG_LOTTO", str(upper_bound - 1)),
        ("complete-out-a", "BIG_LOTTO", str(upper_bound + 1)),
        ("complete-out-b", "BIG_LOTTO", str(upper_bound + 1)),
        ("partial-in", "BIG_LOTTO", str(upper_bound - 2)),
        ("outside-out", "BIG_LOTTO", str(upper_bound + 1)),
        ("orphan-in", "BIG_LOTTO", str(upper_bound)),
    ]
    connection.executemany(
        "INSERT INTO replay_backfill_cells VALUES(?,?,?)", cell_rows
    )
    connection.executemany(
        "INSERT INTO replay_backfill_run_cells VALUES(?,?)",
        [
            ("complete", "complete-in-a"),
            ("complete", "complete-in-b"),
            ("complete", "complete-out-a"),
            ("complete", "complete-out-b"),
            ("partial", "partial-in"),
            ("outside", "outside-out"),
            ("orphan", "orphan-in"),
        ],
    )
    connection.commit()
    connection.close()

    formal = progress.read_formal_inventory(
        database,
        lease,
        selection_ends,
    )

    assert formal.imported_run_ids == {"complete", "partial"}
    assert formal.partial_run_ids == {"partial"}
    assert formal.unknown_run_ids == {"orphan", "malformed"}
    assert formal.imported_identities_by_run == {
        "complete": frozenset(
            {
                ("BIG_LOTTO", "complete-a", "v1"),
                ("BIG_LOTTO", "complete-b", "v1"),
            }
        ),
        "partial": frozenset({("BIG_LOTTO", "partial-a", "v1")}),
    }


def test_unknown_formal_run_is_not_reported_pending_or_complete(tmp_path: Path) -> None:
    identity = ("BIG_LOTTO", "orphan-strategy", "v1")
    stage = _manifest(tmp_path / "orphan.json", "orphan-run", [identity[1]])
    report = progress.build_report(
        main_commit="d" * 40,
        executable={identity},
        exclusions=set(),
        exclusion_entry_count=0,
        enabled_from_database=set(),
        imported_run_ids=set(),
        stage_summaries=[stage],
        unknown_run_ids={"orphan-run"},
    )

    row = cast(list[dict[str, object]], report["pending_files"])[0]
    assert row["new_strategy_count"] == 0
    assert row["run_count_pending"] == 0
    assert row["import_state_unknown_run_count"] == 1
    issues = cast(list[dict[str, object]], report["issues"])
    assert any(
        isinstance(status := item.get("status"), str) and status.startswith("UNKNOWN")
        for item in issues
    )


def test_stale_checkout_with_unchanged_inputs_is_allowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def git_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "merge-base" in args:
            return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="")
        if "rev-list" in args:
            return subprocess.CompletedProcess(args=args, returncode=0, stdout="3\n", stderr="")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="a" * 40, stderr="")

    monkeypatch.setattr(progress.subprocess, "run", git_run)
    calls: list[tuple[object, dict[str, object]]] = []

    def check_unaffected(*args: object, **kwargs: object) -> SimpleNamespace:
        calls.append((args, kwargs))
        return SimpleNamespace(status="UNAFFECTED", changed_inputs=(), unknown_reasons=())

    monkeypatch.setattr(progress, "check_job_inputs", check_unaffected)

    result = progress.ensure_source_matches_origin_main(tmp_path, "c" * 40)

    assert result == {
        "status": "UNCHANGED_INPUTS",
        "computed_at_commit": "a" * 40,
        "compared_to_commit": "c" * 40,
        "behind_commits": 3,
    }
    assert calls[0][1]["entry_points"] == ["tools/msa_progress.py"]
    assert calls[0][1]["extra_inputs"] == [
        "config/ranking_coverage_exclusions.json",
        "config/strategy_source_parity.json",
        "config/holdout_boundaries.json",
        "config/holdout_legacy_strategies.json",
    ]


@pytest.mark.parametrize(
    ("status", "changed", "unknown", "reported"),
    [
        (
            "AFFECTED",
            ("config/strategy_source_parity.json",),
            (),
            "config/strategy_source_parity.json",
        ),
        (
            "UNKNOWN",
            (),
            ("dynamic input at tools/msa_progress.py",),
            "dynamic input at tools/msa_progress.py",
        ),
    ],
)
def test_stale_checkout_rejects_changed_or_unknown_inputs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    status: str,
    changed: tuple[str, ...],
    unknown: tuple[str, ...],
    reported: str,
) -> None:
    def git_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "merge-base" in args:
            return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="")
        if "rev-list" in args:
            return subprocess.CompletedProcess(args=args, returncode=0, stdout="3\n", stderr="")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="a" * 40, stderr="")

    monkeypatch.setattr(progress.subprocess, "run", git_run)
    def check_inputs(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            status=status, changed_inputs=changed, unknown_reasons=unknown
        )

    monkeypatch.setattr(progress, "check_job_inputs", check_inputs)

    with pytest.raises(progress.ProgressError, match=reported) as caught:
        progress.ensure_source_matches_origin_main(tmp_path, "c" * 40)

    assert "msa_update_main.py" in str(caught.value)


def _progress_gate_git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repository), *arguments],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _progress_gate_repository(tmp_path: Path, changed_path: str) -> tuple[Path, str, str]:
    repository = tmp_path / "progress-input-repository"
    repository.mkdir()
    _progress_gate_git(repository, "init", "-b", "main")
    files = {
        "tools/msa_progress.py": (
            "from app.strategy_registry import STRATEGIES\n"
            "def collect(): return STRATEGIES\n"
        ),
        "src/app/__init__.py": "",
        "src/app/strategy_registry.py": (
            "from app.strategy_descriptors.alpha import STRATEGY\n"
            "STRATEGIES = (STRATEGY,)\n"
        ),
        "src/app/strategy_descriptors/__init__.py": "",
        "src/app/strategy_descriptors/alpha.py": "STRATEGY = 'alpha'\n",
        "config/ranking_coverage_exclusions.json": "{}\n",
        "config/strategy_source_parity.json": "{}\n",
        "config/holdout_boundaries.json": "{}\n",
        "config/holdout_legacy_strategies.json": "{}\n",
        "docs/unrelated.md": "initial\n",
    }
    for relative, content in files.items():
        destination = repository / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
    _progress_gate_git(repository, "add", ".")
    _progress_gate_git(
        repository,
        "-c",
        "user.name=Progress test",
        "-c",
        "user.email=progress@example.invalid",
        "commit",
        "-m",
        "base",
    )
    old_commit = _progress_gate_git(repository, "rev-parse", "HEAD")
    _progress_gate_git(repository, "checkout", "-b", "ahead")
    target = repository / changed_path
    target.write_text(target.read_text(encoding="utf-8") + "changed\n", encoding="utf-8")
    _progress_gate_git(repository, "add", changed_path)
    _progress_gate_git(
        repository,
        "-c",
        "user.name=Progress test",
        "-c",
        "user.email=progress@example.invalid",
        "commit",
        "-m",
        "changed input",
    )
    ahead_commit = _progress_gate_git(repository, "rev-parse", "HEAD")
    _progress_gate_git(repository, "checkout", "main")
    return repository, old_commit, ahead_commit


@pytest.mark.parametrize(
    "changed_path",
    [
        "tools/msa_progress.py",
        "config/ranking_coverage_exclusions.json",
        "config/strategy_source_parity.json",
        "config/holdout_boundaries.json",
        "config/holdout_legacy_strategies.json",
        "src/app/strategy_descriptors/alpha.py",
    ],
)
def test_stale_checkout_rejects_each_progress_input(
    tmp_path: Path, changed_path: str
) -> None:
    repository, _old_commit, ahead_commit = _progress_gate_repository(tmp_path, changed_path)

    with pytest.raises(progress.ProgressError, match=changed_path):
        progress.ensure_source_matches_origin_main(repository, ahead_commit)


def test_stale_checkout_allows_unrelated_change(tmp_path: Path) -> None:
    repository, old_commit, ahead_commit = _progress_gate_repository(
        tmp_path, "docs/unrelated.md"
    )

    result = progress.ensure_source_matches_origin_main(repository, ahead_commit)

    assert result == {
        "status": "UNCHANGED_INPUTS",
        "computed_at_commit": old_commit,
        "compared_to_commit": ahead_commit,
        "behind_commits": 1,
    }


def test_progress_cli_loads_input_checker_when_run_as_script(tmp_path: Path) -> None:
    child_env = dict(os.environ)
    child_env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, str(Path(progress.__file__).resolve()), "--help"],
        check=False,
        capture_output=True,
        text=True,
        env=child_env,
        cwd=tmp_path,
    )

    assert result.returncode == 0
    assert "usage:" in result.stdout
    assert "ModuleNotFoundError" not in result.stderr


def test_progress_entrypoint_loads_forecast_tools_package_in_child_process(
    tmp_path: Path,
) -> None:
    script = Path(progress.__file__).resolve()
    child_env = dict(os.environ)
    child_env.pop("PYTHONPATH", None)
    child_code = (
        "import json, runpy, sys, types; "
        "script = sys.argv[1]; namespace = runpy.run_path(script, run_name='progress_cli'); "
        "globals_ = namespace['main'].__globals__; "
        "globals_['collect_report'] = lambda *_a, **_k: "
        "{'strategy_source': {'commit': 'test-commit'}, 'source_freshness': {}}; "
        "globals_['resolve_main_checkout_root'] = lambda root: root; "
        "forecast = types.ModuleType('tools.msa_forecast_due'); "
        "forecast.collect_progress_summary = lambda root: "
        "{'lotteries': [{'lottery': 'BIG_LOTTO'}, {'lottery': 'DAILY_539'}, "
        "{'lottery': 'POWER_LOTTO'}]}; "
        "sys.modules['tools.msa_forecast_due'] = forecast; "
        "raise SystemExit(namespace['main'](['--json']))"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            child_code,
            str(script),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=child_env,
        cwd=tmp_path,
    )

    assert result.returncode == 0
    report = json.loads(result.stdout)
    assert report["forward_forecast"] == {
        "lotteries": [
            {"lottery": "BIG_LOTTO"},
            {"lottery": "DAILY_539"},
            {"lottery": "POWER_LOTTO"},
        ]
    }


def test_replacement_pairs_use_only_documented_suffixes() -> None:
    identities = {
        ("BIG_LOTTO", "native-a", "v1"),
        ("BIG_LOTTO", "native-a_sourcefix", "v2"),
        ("BIG_LOTTO", "native-b__sourcefix_extra", "v1"),
    }

    assert len(progress.replacement_pairs(identities)) == 1
    assert progress.method_count(identities) == 2


def test_replacement_pair_suffix_can_appear_inside_the_strategy_id() -> None:
    identities = {
        ("BIG_LOTTO", "native-c_extra", "v1"),
        ("BIG_LOTTO", "native-c_sourcefix_extra", "v2"),
    }

    assert len(progress.replacement_pairs(identities)) == 1


def test_enabled_method_count_uses_replacements_in_the_full_denominator() -> None:
    old = ("BIG_LOTTO", "native-a", "v1")
    revised = ("BIG_LOTTO", "native-a_sourcefix", "v2")
    unrelated = ("BIG_LOTTO", "native-b", "v1")
    denominator = {old, revised, unrelated}
    enabled = {old, unrelated}
    pairs = progress.replacement_pairs(denominator)

    assert progress.method_count(enabled, paired_replacements=pairs) == 1


def test_confirmed_future_parameters_exclusion_still_counts_as_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "official.sqlite3"
    database.write_bytes(b"placeholder")

    class _FakeStore:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        @contextmanager
        def official_ranking_snapshot(
            self, _lottery: str, _window: str, **_kwargs: object
        ) -> Generator[
            tuple[list[dict[str, object]], list[dict[str, object]], list[object]]
        ]:
            yield ([{"target_draw_id": "114000001"}], [], [])

    def _fake_aggregate(
        lottery: str, *_args: object, **_kwargs: object
    ) -> list[dict[str, object]]:
        if lottery != "BIG_LOTTO":
            return []
        return [
            {
                "strategy_id": "cf-strategy",
                "strategy_version": "v1",
                "rank": None,
                "ranking_exclusion_reason": "CONFIRMED_FUTURE_PARAMETERS",
                "scope_status": "MANIFEST",
                "target_ids": ["114000001"],
                "start_date": "2026-01-01",
                "end_date": "2026-01-01",
            },
            {
                "strategy_id": "missing-manifest",
                "strategy_version": "v1",
                "rank": None,
                "scope_status": "UNLINKED",
            },
        ]

    def _fake_env(_env: object) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(database)}

    monkeypatch.setattr(progress, "SQLiteBackfillStore", _FakeStore)
    monkeypatch.setattr(
        progress,
        "load_selection_ends",
        lambda: {"BIG_LOTTO": "114000001", "DAILY_539": "114000001", "POWER_LOTTO": "114000001"},
    )
    monkeypatch.setattr(progress, "aggregate_ranking", _fake_aggregate)
    monkeypatch.setattr(progress, "project_database_environment", _fake_env)
    result = progress.read_official_full_ranked_identities(database, main_commit="a" * 40)
    assert result is not None
    assert result["selection_bounded_ranked_identities"] == [["BIG_LOTTO", "cf-strategy", "v1"]]
