from __future__ import annotations

import sqlite3
from collections.abc import Generator, Iterator
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.infrastructure.persistence import replay_official_ranking_summary as summary
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionLineageResolution,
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
    yield targets, iter(cells), lineage


def _make_database(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE marker(value INTEGER)")
        connection.execute("INSERT INTO marker VALUES (1)")


def _touch_database(path: Path, version: int) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute(f"PRAGMA user_version = {version}")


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
    tmp_path: Path, summary_root: Path
) -> None:
    database = tmp_path / "ranking.sqlite3"
    _make_database(database)
    store = _SummaryStore(database)
    original = _base_snapshot()
    _materialize(store, original)
    targets, cells, lineage = original
    changed_targets = [*targets]
    changed_cells = [*cells]
    for suffix in ("b", "c"):
        run_id = f"run-{suffix}"
        changed_targets.append({"run_id": run_id, "target_draw_id": "10" + suffix, "main": [1]})
        changed_cells.append(
            {
                "run_id": run_id,
                "strategy_id": f"strategy-{suffix}",
                "strategy_version": "v1",
                "execution_version": "e1",
                "execution_status": "SUCCESS",
                "result_identity": f"result-{suffix}",
                "tickets": [],
            }
        )
    changed: Snapshot = (changed_targets, changed_cells, lineage)
    _touch_database(database, 2)
    actual, metrics = _materialize(store, changed)
    assert actual == changed
    assert metrics.recomputed_versions == 2
    assert metrics.reused_versions == 1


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
        changed_text = paths[0].read_text(encoding="utf-8").replace("result-a", "result-z")
        paths[0].write_text(changed_text, encoding="utf-8")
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


