from __future__ import annotations

import json
import os
import shutil
import sqlite3
import zlib
from collections.abc import Generator, Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.application.replay_official_ranking import aggregate_ranking
from lottolab.infrastructure.persistence import replay_official_ranking_summary as summary
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionLineageResolution,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    SQLiteBackfillStore,
)

type JsonObject = dict[str, Any]
type Snapshot = tuple[list[JsonObject], list[JsonObject], tuple[Any, ...] | None]


class _SummaryStore:
    def __init__(self, database: Path, mode: DrawReadMode = DrawReadMode.STANDARD) -> None:
        self.database = database
        self.ranking_read_mode = mode


@contextmanager
def _loader(
    snapshot: Snapshot,
) -> Generator[tuple[list[JsonObject], Iterator[JsonObject], tuple[Any, ...] | None]]:
    targets, cells, lineage = snapshot
    active_filter = summary.active_version_filter()
    if active_filter is not None:
        cells = [
            cell
            for cell in cells
            if json.dumps(
                [cell.get("strategy_id"), cell.get("strategy_version")],
                separators=(",", ":"),
            )
            in active_filter
        ]
    yield targets, iter(cells), lineage


def _make_database(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE marker(value INTEGER)")
        connection.execute("INSERT INTO marker VALUES (1)")


def _touch_database(path: Path, version: int) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(f"PRAGMA user_version = {version}")


def _make_ranking_source_database(path: Path, strategies: tuple[str, ...]) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES (?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )
        connection.execute(
            "CREATE TABLE replay_backfill_execution_lineage ("
            "decision_id TEXT PRIMARY KEY, decision_type TEXT, lottery_type TEXT, "
            "strategy_id TEXT, strategy_version TEXT, execution_version TEXT, "
            "replacement_execution_version TEXT, decision_actor TEXT, decision_basis TEXT, "
            "source_locator TEXT, source_sha256 TEXT, source_timestamp TEXT, recorded_at TEXT)"
        )
        for strategy_id in strategies:
            run_id = f"run-{strategy_id}"
            cell_identity = f"cell-{strategy_id}"
            target = {
                "draw_number": "100",
                "draw_date": "2020-01-01",
                "main_numbers": [1, 2, 3, 4, 5, 6],
                "special_numbers": [7],
                "source_identity": "draw-source",
            }
            manifest = {
                "lottery_type": "BIG_LOTTO",
                "target_draw_ids": ["100"],
                "targets": [target],
                "strategies": [{"strategy_id": strategy_id, "strategy_version": "v1"}],
                "execution_version": "e1",
                "dataset_identity": "dataset-1",
                "expected_cells": 1,
            }
            connection.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
                "VALUES (?,?,1,'2020-01-01')",
                (run_id, json.dumps(manifest, sort_keys=True)),
            )
            connection.execute(
                "INSERT INTO replay_backfill_targets VALUES "
                "(?,?,?,?,?,?,?)",
                (
                    run_id,
                    "BIG_LOTTO",
                    "100",
                    "2020-01-01",
                    "[1,2,3,4,5,6]",
                    "[7]",
                    "draw-source",
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_strategy_inventory VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    "BIG_LOTTO",
                    strategy_id,
                    "v1",
                    strategy_id,
                    "ACTIVE",
                    "AVAILABLE",
                    "test",
                    1,
                    1,
                    "NOT_REQUIRED",
                    "inventory-source",
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_cells("
                "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
                "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
                "payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cell_identity,
                    "BIG_LOTTO",
                    strategy_id,
                    "v1",
                    "e1",
                    "dataset-1",
                    "100",
                    "2020-01-01",
                    "COMPLETE",
                    f"result-{strategy_id}",
                    "{}",
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells VALUES (?,?)", (run_id, cell_identity)
            )
            connection.execute(
                "INSERT INTO replay_backfill_tickets("
                "cell_identity,ticket_position,main_numbers_json,special_numbers_json,"
                "main_hit_count,special_hit,prize_tier) VALUES (?,?,?,?,?,?,?)",
                (cell_identity, 1, "[1,2,3,4,5,6]", "[7]", 6, 0, "TEST"),
            )


def _base_snapshot() -> Snapshot:
    targets: list[JsonObject] = [
        {"run_id": "run-a", "target_draw_id": "100", "main": [1, 2, 3]},
    ]
    cells: list[JsonObject] = [
        {
            "run_id": "run-a",
            "strategy_id": "strategy-a",
            "strategy_version": "v1",
            "execution_version": "e1",
            "execution_status": "SUCCESS",
            "result_identity": "result-a",
            "tickets": [[1, [1, 2, 3], []]],
            "ticket_hits": [3],
        }
    ]
    lineage = (
        ExecutionLineageResolution(
            cohort_key=("BIG_LOTTO", "strategy-a", "v1"),
            observed_execution_versions=("e1",),
            lineage_execution_versions=("e1",),
            lineage_status="RESOLVED",
            effective_execution_version="e1",
            reason="explicit activation",
        ),
    )
    return targets, cells, lineage


def _materialize(
    store: _SummaryStore,
    snapshot: Snapshot,
    *,
    window: str = "FULL",
) -> tuple[Snapshot, summary.SummaryMetrics]:
    with summary.collect_summary_metrics() as scope, summary.cached_official_ranking_snapshot(
        store,
        "BIG_LOTTO",
        window,
        include_execution_lineage=True,
        selection_projection=None,
        loader=lambda: _loader(snapshot),
    ) as (targets, cells, lineage):
        actual: Snapshot = (targets, list(cells), lineage)
    assert len(scope.reports) == 1
    return actual, scope.reports[0]


def _concurrent_writer(arguments: tuple[str, int]) -> int:
    path_text, generation = arguments
    path = Path(path_text)
    return summary.write_summary_atomically(
        path,
        {"generation": generation},
        {"cells": [{"generation": generation}]},
    )


@pytest.fixture
def summary_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(summary, "_project_root", lambda: tmp_path)
    monkeypatch.delenv(summary.SUMMARY_DISABLED_ENV, raising=False)
    monkeypatch.delenv(summary.SUMMARY_DIRECTORY_ENV, raising=False)
    return tmp_path


def test_unchanged_database_reuses_verified_summary_without_calling_reader(
    tmp_path: Path, summary_root: Path
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_database(database)
    store = _SummaryStore(database)
    original = _base_snapshot()
    first, first_metrics = _materialize(store, original)
    assert first == original
    assert first_metrics.recomputed_versions == 1
    assert not first_metrics.cache_hit

    @contextmanager
    def forbidden_loader() -> Generator[
        tuple[list[JsonObject], Iterator[JsonObject], tuple[Any, ...] | None]
    ]:
        raise AssertionError("unchanged database should use its cached snapshot")
        yield original[0], iter(original[1]), original[2]

    with summary.collect_summary_metrics() as scope, summary.cached_official_ranking_snapshot(
        store,
        "BIG_LOTTO",
        "FULL",
        include_execution_lineage=True,
        selection_projection=None,
        loader=forbidden_loader,
    ) as (targets, cells, lineage):
        second: Snapshot = (targets, list(cells), lineage)
    assert second == first
    assert scope.reports[0].cache_hit
    assert scope.reports[0].reused_versions == 1
    assert summary_root.joinpath(".task-data", "_scratch", "official-ranking-summary").exists()


def test_materialization_count_respects_selection_end(
    tmp_path: Path, summary_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_ranking_source_database(database, ("strategy-a", "strategy-b"))
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_cells SET target_draw_id='101' WHERE strategy_id='strategy-b'"
        )

    def fake_selection_end(_lottery: str) -> int:
        return 100

    def fake_draw_upper_bound(_lottery: str, _mode: DrawReadMode) -> int:
        return 100

    monkeypatch.setattr(summary, "selection_upper_bound", fake_selection_end)
    monkeypatch.setattr(summary, "draw_upper_bound", fake_draw_upper_bound)
    monkeypatch.setattr(summary, "_MAX_MATERIALIZED_SUMMARY_CELLS", 1)
    actual, metrics = _materialize(
        _SummaryStore(database, DrawReadMode.EXPERIMENT), _base_snapshot()
    )
    assert actual == _base_snapshot()
    assert metrics.cache_bytes > 0


def test_summary_materialization_limit_counts_standard_rows_past_selection_end(
    tmp_path: Path,
    summary_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_ranking_source_database(database, ("strategy-a", "strategy-b"))
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_cells SET target_draw_id='101' "
            "WHERE strategy_id='strategy-b'"
        )

    def fake_selection_end(_lottery: str) -> int:
        return 100

    monkeypatch.setattr(summary, "selection_upper_bound", fake_selection_end)
    store = _SummaryStore(database)
    monkeypatch.setattr(summary, "_MAX_MATERIALIZED_SUMMARY_CELLS", 1)

    original = _base_snapshot()
    with summary.collect_summary_metrics() as scope, summary.cached_official_ranking_snapshot(
        store,
        "BIG_LOTTO",
        "FULL",
        include_execution_lineage=True,
        selection_projection=None,
        loader=lambda: _loader(original),
    ) as (targets, cells, lineage):
        actual: Snapshot = (targets, list(cells), lineage)

    assert actual == original
    assert not scope.reports[0].cache_hit
    assert scope.reports[0].cache_bytes == 0
    assert scope.reports[0].maximum_target_draw_id == "100"
    assert not summary_root.joinpath(
        ".task-data", "_scratch", "official-ranking-summary"
    ).exists()


def test_summary_materialization_count_failure_uses_streaming_loader(
    tmp_path: Path,
    summary_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_ranking_source_database(database, ("strategy-a", "strategy-b"))
    original = _base_snapshot()
    monkeypatch.setattr(summary, "_MAX_MATERIALIZED_SUMMARY_CELLS", 1)

    def forbidden_count(*_args: object, **_kwargs: object) -> sqlite3.Connection:
        raise sqlite3.OperationalError("synthetic count failure")

    monkeypatch.setattr(summary.sqlite3, "connect", forbidden_count)
    actual, metrics = _materialize(_SummaryStore(database), original)

    assert actual == original
    assert metrics.cache_bytes == 0
    assert not metrics.cache_hit
    assert not summary_root.joinpath(
        ".task-data", "_scratch", "official-ranking-summary"
    ).exists()


def test_summary_materialization_limit_keeps_cache_hits_at_the_boundary(
    tmp_path: Path,
    summary_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_ranking_source_database(database, ("strategy-a", "strategy-b"))
    store = _SummaryStore(database)
    original = _base_snapshot()
    monkeypatch.setattr(summary, "_MAX_MATERIALIZED_SUMMARY_CELLS", 2)

    first, first_metrics = _materialize(store, original)
    assert first == original
    assert not first_metrics.cache_hit
    assert first_metrics.cache_bytes > 0

    @contextmanager
    def forbidden_loader() -> Generator[
        tuple[list[JsonObject], Iterator[JsonObject], tuple[Any, ...] | None]
    ]:
        raise AssertionError("a valid small summary should remain reusable at the limit")
        yield original[0], iter(original[1]), original[2]

    with summary.collect_summary_metrics() as scope, summary.cached_official_ranking_snapshot(
        store,
        "BIG_LOTTO",
        "FULL",
        include_execution_lineage=True,
        selection_projection=None,
        loader=forbidden_loader,
    ) as (targets, cells, lineage):
        second: Snapshot = (targets, list(cells), lineage)
    assert second == first
    assert scope.reports[0].cache_hit
    assert scope.reports[0].reused_versions == 3


def test_summary_materialization_limit_streams_above_the_boundary(
    tmp_path: Path,
    summary_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_ranking_source_database(database, ("strategy-a", "strategy-b"))
    store = _SummaryStore(database)
    original = _base_snapshot()
    consumed = 0
    monkeypatch.setattr(summary, "_MAX_MATERIALIZED_SUMMARY_CELLS", 1)

    @contextmanager
    def lazy_loader() -> Generator[
        tuple[list[JsonObject], Iterator[JsonObject], tuple[Any, ...] | None]
    ]:
        def cells() -> Iterator[JsonObject]:
            nonlocal consumed
            for cell in original[1]:
                consumed += 1
                yield cell

        yield original[0], cells(), original[2]

    with summary.collect_summary_metrics() as scope, summary.cached_official_ranking_snapshot(
        store,
        "BIG_LOTTO",
        "FULL",
        include_execution_lineage=True,
        selection_projection=None,
        loader=lazy_loader,
    ) as (targets, cells, lineage):
        assert consumed == 0
        actual: Snapshot = (targets, list(cells), lineage)
    assert actual == original
    assert consumed == len(original[1])
    assert not scope.reports[0].cache_hit
    assert scope.reports[0].cache_bytes == 0
    assert scope.reports[0].maximum_target_draw_id == "100"
    assert not summary_root.joinpath(
        ".task-data", "_scratch", "official-ranking-summary"
    ).exists()


def test_large_summary_bypass_preserves_rank_output_and_existing_cache(
    tmp_path: Path,
    summary_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_ranking_source_database(database, ("strategy-a", "strategy-b"))
    store = SQLiteBackfillStore(database, read_only=True)
    monkeypatch.setattr(summary, "_MAX_MATERIALIZED_SUMMARY_CELLS", 2)

    with summary.collect_summary_metrics() as first_scope, store.official_ranking_data(
        "BIG_LOTTO", "FULL"
    ) as (targets, cells):
        cached_rows = aggregate_ranking("BIG_LOTTO", "FULL", targets, cells, {})
    assert not first_scope.reports[0].cache_hit
    cache_path = next(
        summary_root.joinpath(".task-data", "_scratch", "official-ranking-summary").glob(
            "*.json"
        )
    )
    cache_before = cache_path.read_bytes()

    monkeypatch.setattr(summary, "_MAX_MATERIALIZED_SUMMARY_CELLS", 1)
    with summary.collect_summary_metrics() as second_scope, store.official_ranking_data(
        "BIG_LOTTO", "FULL"
    ) as (targets, cells):
        streamed_rows = aggregate_ranking("BIG_LOTTO", "FULL", targets, cells, {})
    assert not second_scope.reports[0].cache_hit
    assert second_scope.reports[0].cache_bytes == 0
    assert cache_path.read_bytes() == cache_before
    assert json.loads(json.dumps(streamed_rows)) == json.loads(json.dumps(cached_rows))


def test_explicit_summary_disable_skips_large_source_count(
    tmp_path: Path,
    summary_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_ranking_source_database(database, ("strategy-a", "strategy-b"))
    store = _SummaryStore(database)
    original = _base_snapshot()
    monkeypatch.setenv(summary.SUMMARY_DISABLED_ENV, "1")
    monkeypatch.setattr(summary, "_MAX_MATERIALIZED_SUMMARY_CELLS", 0)

    def forbidden_count(_store: Any, _lottery_type: str, _upper_bound: int | None) -> bool:
        raise AssertionError("explicit summary disable should bypass the size query")

    monkeypatch.setattr(summary, "_source_exceeds_materialized_summary_limit", forbidden_count)
    actual, metrics = _materialize(store, original)
    assert actual == original
    assert not metrics.cache_hit
    assert metrics.cache_bytes == 0
    assert not summary_root.joinpath(
        ".task-data", "_scratch", "official-ranking-summary"
    ).exists()


@pytest.mark.parametrize(
    "change",
    [
        "result",
        "status",
        "ticket_numbers",
        "ticket_hits",
        "execution",
        "effective_version",
        "target_draw",
    ],
)
def test_changed_ranking_inputs_rebuild_and_match_uncached_output(
    tmp_path: Path,
    summary_root: Path,
    change: str,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_database(database)
    store = _SummaryStore(database)
    original = _base_snapshot()
    _materialize(store, original)
    targets, cells, lineage = original
    changed_targets = [dict(target) for target in targets]
    changed_cells = [dict(cell) for cell in cells]
    changed_lineage = lineage

    if change == "result":
        changed_cells[0]["result_identity"] = "result-b"
    elif change == "status":
        changed_cells[0]["execution_status"] = "FAILED"
    elif change == "ticket_numbers":
        changed_cells[0]["tickets"] = [[1, [1, 2, 4], []]]
    elif change == "ticket_hits":
        changed_cells[0]["ticket_hits"] = [2]
    elif change == "execution":
        changed_cells.append(
            {
                "run_id": "run-b",
                "strategy_id": "strategy-b",
                "strategy_version": "v2",
                "execution_version": "e2",
                "execution_status": "SUCCESS",
                "result_identity": "result-c",
                "tickets": [],
            }
        )
        changed_targets.append({"run_id": "run-b", "target_draw_id": "101", "main": [4, 5, 6]})
    elif change == "effective_version":
        changed_lineage = (
            ExecutionLineageResolution(
                cohort_key=("BIG_LOTTO", "strategy-a", "v1"),
                observed_execution_versions=("e1", "e2"),
                lineage_execution_versions=("e2",),
                lineage_status="RESOLVED",
                effective_execution_version="e2",
                reason="explicit activation",
            ),
        )
    elif change == "target_draw":
        changed_targets[0]["main"] = [4, 5, 6]

    changed: Snapshot = (changed_targets, changed_cells, changed_lineage)
    _touch_database(database, 1)
    actual, metrics = _materialize(store, changed)
    assert actual == changed
    assert not metrics.cache_hit
    assert metrics.recomputed_versions >= 1


def test_two_new_versions_recompute_only_the_new_version_fingerprints(
    tmp_path: Path,
    summary_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_ranking_source_database(database, ("strategy-a",))
    store = SQLiteBackfillStore(database, read_only=True)

    def read_snapshot() -> tuple[list[JsonObject], list[JsonObject]]:
        with store.official_ranking_data("BIG_LOTTO") as (targets, cells):
            return targets, list(cells)

    read_snapshot()
    updated_database = tmp_path / "ranking-updated.sqlite3"
    _make_ranking_source_database(
        updated_database, ("strategy-a", "strategy-b", "strategy-c")
    )
    os.replace(updated_database, database)
    from lottolab.infrastructure.persistence import replay_official_ranking_reads as reads

    observed_filters: list[frozenset[str] | None] = []
    reader_name = "_database_official_ranking_snapshot"
    original_reader = getattr(reads, reader_name)

    def record_version_filter(*args: Any, **kwargs: Any) -> Any:
        observed_filters.append(kwargs.get("version_filter"))
        return original_reader(*args, **kwargs)

    monkeypatch.setattr(reads, reader_name, record_version_filter)
    with summary.collect_summary_metrics() as scope:
        actual = read_snapshot()
    metrics = scope.reports[0]
    assert observed_filters == [
        frozenset(
            {
                json.dumps(["strategy-b", "v1"], separators=(",", ":")),
                json.dumps(["strategy-c", "v1"], separators=(",", ":")),
            }
        )
    ]
    monkeypatch.setenv(summary.SUMMARY_DISABLED_ENV, "1")
    assert json.loads(json.dumps(actual)) == json.loads(json.dumps(read_snapshot()))
    assert metrics.recomputed_versions == 2
    assert metrics.reused_versions == 1


@pytest.mark.parametrize(
    "change",
    [
        "result_identity",
        "execution_status",
        "ticket_numbers",
        "ticket_hits",
        "run_membership",
        "target_draw",
        "inventory",
        "run_manifest",
        "execution_lineage",
    ],
)
def test_source_fingerprint_changes_name_only_the_affected_method(
    tmp_path: Path, change: str
) -> None:
    original_database = tmp_path / "ranking-original.sqlite3"
    changed_database = tmp_path / "ranking-changed.sqlite3"
    _make_ranking_source_database(original_database, ("strategy-a", "strategy-b"))
    shutil.copyfile(original_database, changed_database)
    original = summary.source_version_fingerprints(original_database, "BIG_LOTTO", None)
    assert original is not None

    with sqlite3.connect(changed_database) as connection:
        if change == "result_identity":
            connection.execute(
                "UPDATE replay_backfill_cells SET result_identity='result-changed' "
                "WHERE cell_identity='cell-strategy-a'"
            )
        elif change == "execution_status":
            connection.execute(
                "UPDATE replay_backfill_cells SET execution_status='FAILED' "
                "WHERE cell_identity='cell-strategy-a'"
            )
        elif change == "ticket_numbers":
            connection.execute(
                "UPDATE replay_backfill_tickets SET main_numbers_json='[1]' "
                "WHERE cell_identity='cell-strategy-a' AND ticket_position=1"
            )
        elif change == "ticket_hits":
            connection.execute(
                "UPDATE replay_backfill_tickets SET main_hit_count=5 "
                "WHERE cell_identity='cell-strategy-a' AND ticket_position=1"
            )
        elif change == "run_membership":
            connection.execute(
                "DELETE FROM replay_backfill_run_cells WHERE run_id='run-strategy-a' "
                "AND cell_identity='cell-strategy-a'"
            )
        elif change == "target_draw":
            connection.execute(
                "UPDATE replay_backfill_targets SET actual_main_numbers_json='[9,8,7,6,5,4]' "
                "WHERE run_id='run-strategy-a'"
            )
        elif change == "inventory":
            connection.execute(
                "UPDATE replay_backfill_strategy_inventory SET display_name='changed' "
                "WHERE run_id='run-strategy-a'"
            )
        elif change == "run_manifest":
            connection.execute(
                "UPDATE replay_backfill_runs SET manifest_json="
                "json_set(manifest_json,'$.scorer_sha256','changed') "
                "WHERE run_id='run-strategy-a'"
            )
        else:
            connection.execute(
                "INSERT INTO replay_backfill_execution_lineage VALUES "
                "('decision-a','ACTIVATE','BIG_LOTTO','strategy-a','v1','e2',NULL,"
                "'test','accepted','local','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',"
                "'2020-01-01','2020-01-01')"
            )

    changed = summary.source_version_fingerprints(changed_database, "BIG_LOTTO", None)
    assert changed is not None
    changed_keys = {
        key
        for key in set(original) | set(changed)
        if original.get(key) != changed.get(key)
    }
    expected_changes = {json.dumps(["strategy-a", "v1"], separators=(",", ":"))}
    if change == "run_membership":
        expected_changes.add("__unlinked__")
    assert changed_keys == expected_changes


def test_code_hash_selection_end_and_window_are_cache_keys(
    tmp_path: Path,
    summary_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_database(database)
    store = _SummaryStore(database)
    original = _base_snapshot()
    _materialize(store, original)

    monkeypatch.setattr(summary, "_reader_digest", lambda: "reader-v2")
    _, code_metrics = _materialize(store, original)
    assert not code_metrics.cache_hit
    assert code_metrics.recomputed_versions == 1

    def changed_selection_end(_lottery: str) -> int:
        return 123

    monkeypatch.setattr(summary, "selection_upper_bound", changed_selection_end)
    _, end_metrics = _materialize(store, original)
    assert not end_metrics.cache_hit

    _, window_metrics = _materialize(store, original, window="RECENT_750")
    assert not window_metrics.cache_hit

    def changed_draw_bound(_lottery: str, _mode: DrawReadMode) -> int:
        return 123

    monkeypatch.setattr(summary, "draw_upper_bound", changed_draw_bound)
    store.ranking_read_mode = DrawReadMode.EXPERIMENT
    _, mode_metrics = _materialize(store, original)
    assert not mode_metrics.cache_hit


@pytest.mark.parametrize("damage", ["partial", "tampered"])
def test_partial_or_tampered_summary_falls_back_to_uncached_reader(
    tmp_path: Path,
    summary_root: Path,
    damage: str,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_database(database)
    store = _SummaryStore(database)
    original = _base_snapshot()
    _materialize(store, original)
    paths = list(
        summary_root.joinpath(".task-data", "_scratch", "official-ranking-summary").glob("*.json")
    )
    assert len(paths) == 1
    if damage == "partial":
        paths[0].write_text('{"metadata":', encoding="utf-8")
    else:
        changed_text = zlib.decompress(paths[0].read_bytes()).decode("utf-8").replace(
            "result-a", "result-z"
        )
        paths[0].write_bytes(zlib.compress(changed_text.encode("utf-8"), level=3))
    actual, metrics = _materialize(store, original)
    assert actual == original
    assert not metrics.cache_hit
    assert metrics.recomputed_versions == 1


def test_disabled_summary_uses_original_reader(
    tmp_path: Path,
    summary_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_database(database)
    store = _SummaryStore(database)
    original = _base_snapshot()
    monkeypatch.setenv(summary.SUMMARY_DISABLED_ENV, "1")
    actual, metrics = _materialize(store, original)
    assert actual == original
    assert not metrics.cache_hit
    assert metrics.recomputed_versions == 0


def test_two_processes_can_atomically_write_the_same_summary(tmp_path: Path) -> None:
    path = tmp_path / "summary.json"
    with ProcessPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(_concurrent_writer, [(str(path), 1), (str(path), 2)]))
    assert all(size > 0 for size in results)
    envelope = summary.read_valid_summary(path)
    assert envelope is not None
    metadata, payload = envelope
    assert metadata["generation"] in (1, 2)
    assert payload == {"cells": [{"generation": metadata["generation"]}]}
