# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
from __future__ import annotations

import ast
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import lottolab.infrastructure.persistence.experiment_results_store as experiment_store
from lottolab.infrastructure.persistence.experiment_results_store import ExperimentResultsStore
from lottolab.interfaces.api.experiment_results import create_experiment_results_router


def record(**changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "strategy_id": "strategy",
        "strategy_version": "v1",
        "lottery_type": "BIG_LOTTO",
        "evaluation_window": "50",
        "success_periods": 4,
        "evaluated_periods": 10,
        "missing_periods": 1,
        "baseline_rate": 0.2,
        "exact_expectation": 0.3,
        "ticket_count": 5,
        "success_definition": "any prize",
        "source_commit": "abc",
        "params_sha256": "abc",
        "seed": 7,
        "source_path": "sample.json",
        "recorded_at": "2026-12-13T00:00:00Z",
    }
    value.update(changes)
    return value


def test_upsert_and_distinct_keys(tmp_path: Path) -> None:
    store = ExperimentResultsStore(tmp_path / "results.sqlite3")
    store.put([record()])
    store.put([record(success_periods=7)])
    assert len(store.list()) == 1
    assert store.list()[0]["success_periods"] == 7
    store.put([record(evaluation_window="100"), record(strategy_version="v2")])
    assert len(store.list()) == 3
    assert len(store.list(window="100")) == 1
    assert len(store.list(lottery_type="DAILY_539")) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"evaluated_periods": 0},
        {"success_periods": 11},
        {"baseline_rate": 1.1},
        {"missing_periods": -1},
        {"ticket_count": 0},
        {"seed": True},
    ],
)
def test_rejects_invalid_records_without_partial_write(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    store = ExperimentResultsStore(tmp_path / "results.sqlite3")
    with pytest.raises(ValueError):
        store.put([record(), record(**change)])
    assert not store.database.exists()


def test_rejects_missing_and_accepts_null_expectation(tmp_path: Path) -> None:
    store = ExperimentResultsStore(tmp_path / "results.sqlite3")
    missing = record()
    del missing["source_path"]
    with pytest.raises(ValueError, match="source_path"):
        store.put([missing])
    row = record()
    del row["exact_expectation"]
    store.put([row])
    assert store.list()[0]["exact_expectation"] is None


def test_database_path_rejects_data_and_symlink(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(data, target_is_directory=True)
    for path in (data / "results.sqlite3", alias / "results.sqlite3"):
        with pytest.raises(ValueError, match="data/"):
            ExperimentResultsStore(path)
    assert list(data.iterdir()) == []


def test_official_modules_do_not_import_experiment_store() -> None:
    root = Path(__file__).resolve().parents[2]
    modules = (
        "src/lottolab/application/replay_official_ranking.py",
        "src/lottolab/infrastructure/persistence/replay_backfill_store.py",
        "src/lottolab/interfaces/api/replay_backfill.py",
    )
    for module in modules:
        tree = ast.parse((root / module).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(item.name for item in node.names)]
            else:
                continue
            assert all("experiment_results_store" not in name for name in names), module


def test_api_returns_metrics_and_filters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = tmp_path / "results.sqlite3"
    monkeypatch.setenv("LOTTOLAB_EXPERIMENT_RESULTS_DB", str(database))
    store = ExperimentResultsStore(database)
    store.put(
        [
            record(),
            record(strategy_version="v2", exact_expectation=None),
            record(lottery_type="DAILY_539", evaluation_window="100"),
        ]
    )
    app = FastAPI()
    app.include_router(create_experiment_results_router())
    client = TestClient(app)
    items = client.get("/api/experiment-results").json()["items"]
    assert len(items) == 3
    assert all(row["result_kind"] == "EXPERIMENT" for row in items)
    result = client.get(
        "/api/experiment-results", params={"lottery_type": "BIG_LOTTO", "window": "50"}
    ).json()["items"]
    assert len(result) == 2
    assert result[0]["delta"] == pytest.approx(0.2)
    assert result[0]["structural_gain"] == pytest.approx(0.1)
    assert result[0]["predictive_gain"] == pytest.approx(0.1)
    assert result[1]["structural_gain"] is None
    assert result[1]["predictive_gain"] is None
    assert json.loads(json.dumps(items)) == items


def test_ranking_exclusions_round_trip_and_upsert(tmp_path: Path) -> None:
    store = ExperimentResultsStore(tmp_path / "results.sqlite3")
    row = {
        "strategy_id": "unverified-strategy",
        "strategy_version": "v1",
        "lottery_type": "BIG_LOTTO",
        "evaluation_window": "RECENT_300",
        "run_id": "run-1",
        "ranking_exclusion_reason": "SOURCE_UNKNOWN",
        "unknown_reason": "RANK_QUALIFICATION_SOURCE_HISTORY_PROVENANCE_UNKNOWN",
    }
    exclusion = {**row, "exclusion_reason": row["ranking_exclusion_reason"]}
    store.put_ranking_exclusions([exclusion])
    store.put_ranking_exclusions([{**exclusion, "unknown_reason": "refreshed source evidence"}])
    rows = store.list_ranking_exclusions("BIG_LOTTO", "RECENT_300")
    assert len(rows) == 1
    assert rows[0]["exclusion_reason"] == "SOURCE_UNKNOWN"
    assert json.loads(rows[0]["source_record_json"])["unknown_reason"] == (
        "refreshed source evidence"
    )


def test_empty_ranking_exclusion_import_is_a_noop(tmp_path: Path) -> None:
    store = ExperimentResultsStore(tmp_path / "empty.sqlite3")
    store.put_ranking_exclusions([])
    assert not store.database.exists()


def exclusion_v2(**changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "strategy_id": "strategy",
        "strategy_version": "v1",
        "lottery_type": "BIG_LOTTO",
        "evaluation_window": "RECENT_50",
        "run_id": "run-1",
        "execution_version": "exec-1",
        "dataset_identity": "dataset-1",
        "scope_status": "MANIFEST",
        "ticket_count": 2,
        "target_ids": ["000000100"],
        "exclusion_reason": "SOURCE_UNKNOWN",
        "unknown_reason": "unverified",
    }
    row.update(changes)
    return row


def _selection_end_100(_lottery: str) -> int:
    return 100


def _selection_end_99(_lottery: str) -> int:
    return 99


def test_legacy_rejects_duplicate_batch_and_conflicting_updates_atomically(tmp_path: Path) -> None:
    database = tmp_path / "results.sqlite3"
    store = ExperimentResultsStore(database)
    with pytest.raises(ValueError, match="duplicate legacy"):
        store.put_ranking_exclusions([exclusion_v2(), exclusion_v2(ticket_count=5)])
    assert not database.exists()
    store.put_ranking_exclusions([exclusion_v2()])
    before = store.list_ranking_exclusions()
    with pytest.raises(ValueError, match="cannot be safely overwritten"):
        store.put_ranking_exclusions([
            exclusion_v2(strategy_id="new"), exclusion_v2(ticket_count=5),
        ])
    assert store.list_ranking_exclusions() == before
    store.put_ranking_exclusions([exclusion_v2(unknown_reason="rechecked")])
    assert len(store.list_ranking_exclusions()) == 1
    updated = json.loads(store.list_ranking_exclusions()[0]["source_record_json"])
    assert updated["unknown_reason"] == "rechecked"


def test_legacy_does_not_overwrite_when_identity_evidence_appears_or_disappears(
    tmp_path: Path,
) -> None:
    store = ExperimentResultsStore(tmp_path / "results.sqlite3")
    legacy = exclusion_v2()
    del legacy["dataset_identity"]
    store.put_ranking_exclusions([legacy])
    with pytest.raises(ValueError, match="cannot be safely overwritten"):
        store.put_ranking_exclusions([exclusion_v2()])
    assert len(store.list_ranking_exclusions()) == 1


def test_v2_preserves_legacy_and_distinct_ranking_identities_and_upserts(tmp_path: Path) -> None:
    store = ExperimentResultsStore(tmp_path / "results.sqlite3")
    first = exclusion_v2()
    store.put_ranking_exclusions([first])  # Existing five-field identity remains untouched.
    store.put_ranking_exclusions(
        [first, exclusion_v2(ticket_count=5), exclusion_v2(scope_status="UNLINKED"),
         exclusion_v2(execution_version="exec-2"), exclusion_v2(dataset_identity="dataset-2"),
         exclusion_v2(ticket_count=None)],
        archive_version=2,
    )
    store.put_ranking_exclusions([exclusion_v2(unknown_reason="rechecked")], archive_version=2)
    rows = store.list_ranking_exclusions("BIG_LOTTO", "RECENT_50")
    assert len(rows) == 7
    legacy = [row for row in rows if row["archive_version"] == 1]
    versioned = [row for row in rows if row["archive_version"] == 2]
    assert len(legacy) == 1 and len(versioned) == 6
    assert json.loads(legacy[0]["source_record_json"])["unknown_reason"] == "unverified"
    assert len({row["archive_identity"] for row in versioned}) == 6
    assert [json.loads(row["source_record_json"])["unknown_reason"] for row in versioned].count(
        "rechecked"
    ) == 1
    assert store.list_ranking_exclusions("DAILY_539", "RECENT_50") == []


def test_v2_concurrent_upserts_leave_distinct_rows_intact(tmp_path: Path) -> None:
    store = ExperimentResultsStore(tmp_path / "results.sqlite3")
    store.put_ranking_exclusions([exclusion_v2()], archive_version=2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                store.put_ranking_exclusions, [exclusion_v2(ticket_count=count)], archive_version=2
            )
            for count in (2, 5)
        ]
        for future in futures:
            future.result()
    rows = store.list_ranking_exclusions()
    assert {json.loads(row["source_record_json"])["ticket_count"] for row in rows} == {2, 5}


@pytest.mark.parametrize("change", [
    {"ticket_count": 0}, {"ticket_count": True}, {"ticket_count": 9_007_199_254_740_992},
    {"scope_status": "INVALID"},
    {"execution_version": ""}, {"dataset_identity": None},
    {"target_ids": None}, {"target_ids": ["000000000"]},
    {"target_ids": ["000000100", "000000100"]}, {"target_ids": [100]},
])
def test_v2_rejects_invalid_identity_before_creating_database(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    store = ExperimentResultsStore(tmp_path / "results.sqlite3")
    with pytest.raises(ValueError):
        store.put_ranking_exclusions([exclusion_v2(), exclusion_v2(**change)], archive_version=2)
    assert not store.database.exists()


def test_v2_requires_explicit_ticket_count_and_rejects_duplicate_batch_atomically(
    tmp_path: Path,
) -> None:
    store = ExperimentResultsStore(tmp_path / "results.sqlite3")
    missing = exclusion_v2()
    del missing["ticket_count"]
    with pytest.raises(ValueError, match="ticket_count"):
        store.put_ranking_exclusions([missing], archive_version=2)
    assert not store.database.exists()
    store.put_ranking_exclusions([exclusion_v2()], archive_version=2)
    before = store.list_ranking_exclusions()
    with pytest.raises(ValueError, match="duplicate"):
        store.put_ranking_exclusions(
            [exclusion_v2(unknown_reason="changed"), exclusion_v2(unknown_reason="other")],
            archive_version=2,
        )
    assert store.list_ranking_exclusions() == before


def test_v2_does_not_read_or_overwrite_a_corrupt_existing_identity(tmp_path: Path) -> None:
    database = tmp_path / "results.sqlite3"
    store = ExperimentResultsStore(database)
    store.put_ranking_exclusions([exclusion_v2()], archive_version=2)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE ranking_exclusions_v2 SET source_record_json=?",
            (json.dumps(exclusion_v2(ticket_count=5)),),
        )
    with pytest.raises(ValueError, match="invalid stored v2"):
        store.list_ranking_exclusions()
    with pytest.raises(ValueError, match="invalid stored v2"):
        store.put_ranking_exclusions([exclusion_v2()], archive_version=2)
    with sqlite3.connect(database) as connection:
        stored = connection.execute(
            "SELECT source_record_json FROM ranking_exclusions_v2"
        ).fetchone()
    assert stored is not None and json.loads(stored[0])["ticket_count"] == 5


def test_v2_enforces_selection_boundary_on_write_and_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(experiment_store, "selection_upper_bound", _selection_end_100)
    store = ExperimentResultsStore(tmp_path / "results.sqlite3")
    with pytest.raises(ValueError, match="outside the selection period"):
        store.put_ranking_exclusions(
            [exclusion_v2(), exclusion_v2(strategy_id="other", target_ids=["000000101"])],
            archive_version=2,
        )
    assert not store.database.exists()
    store.put_ranking_exclusions([exclusion_v2()], archive_version=2)
    monkeypatch.setattr(experiment_store, "selection_upper_bound", _selection_end_99)
    with pytest.raises(ValueError, match="invalid stored v2"):
        store.list_ranking_exclusions()
    with pytest.raises(ValueError, match="outside the selection period"):
        store.put_ranking_exclusions([exclusion_v2()], archive_version=2)


def test_api_v2_import_returns_both_legacy_and_separate_versioned_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "results.sqlite3"
    monkeypatch.setenv("LOTTOLAB_EXPERIMENT_RESULTS_DB", str(database))
    store = ExperimentResultsStore(database)
    store.put_ranking_exclusions([exclusion_v2()])
    app = FastAPI()
    app.include_router(create_experiment_results_router())
    client = TestClient(app)
    response = client.post(
        "/api/experiment-results/ranking-exclusions",
        json={"archive_version": 2, "items": [exclusion_v2(), exclusion_v2(ticket_count=5)]},
    )
    assert response.status_code == 200 and response.json() == {"written": 2}
    items = client.get("/api/experiment-results").json()["items"]
    assert len(items) == 3
    assert [item["archive_version"] for item in items].count(1) == 1
    versioned = [item for item in items if item["archive_version"] == 2]
    assert {item["ticket_count"] for item in versioned} == {2, 5}
    assert len({item["archive_identity"] for item in versioned}) == 2
    assert all(item["success_rate"] is None for item in items)
    invalid = client.post(
        "/api/experiment-results/ranking-exclusions",
        json={"archive_version": 2, "items": [exclusion_v2(), exclusion_v2()]},
    )
    assert invalid.status_code == 422
    assert client.get("/api/experiment-results").json()["items"] == items
    invalid_version = client.post(
        "/api/experiment-results/ranking-exclusions",
        json={"archive_version": True, "items": [exclusion_v2()]},
    )
    assert invalid_version.status_code == 422


def test_api_v2_rejects_target_outside_selection_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "results.sqlite3"
    monkeypatch.setenv("LOTTOLAB_EXPERIMENT_RESULTS_DB", str(database))
    monkeypatch.setattr(experiment_store, "selection_upper_bound", _selection_end_100)
    app = FastAPI()
    app.include_router(create_experiment_results_router())
    client = TestClient(app)
    response = client.post(
        "/api/experiment-results/ranking-exclusions",
        json={"archive_version": 2, "items": [exclusion_v2(target_ids=["000000101"])]},
    )
    assert response.status_code == 422
    assert not database.exists()


def test_experiment_results_api_displays_persisted_ranking_exclusions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "results.sqlite3"
    monkeypatch.setenv("LOTTOLAB_EXPERIMENT_RESULTS_DB", str(database))
    store = ExperimentResultsStore(database)
    row = {
        "strategy_id": "cutoff-unknown",
        "strategy_version": "v2",
        "lottery_type": "POWER_LOTTO",
        "evaluation_window": "RECENT_300",
        "run_id": "run-2",
        "exclusion_reason": "CUTOFF_UNKNOWN",
        "unknown_reason": "RANK_QUALIFICATION_INCOMPLETE_WINDOW",
    }
    store.put_ranking_exclusions([row])
    app = FastAPI()
    app.include_router(create_experiment_results_router())
    client = TestClient(app)
    payload = client.get(
        "/api/experiment-results",
        params={"lottery_type": "POWER_LOTTO", "window": "RECENT_300"},
    ).json()
    assert len(payload["items"]) == 1
    assert payload["items"][0]["result_kind"] == "RANKING_EXCLUDED"
    assert payload["items"][0]["exclusion_reason"] == "CUTOFF_UNKNOWN"
    assert payload["items"][0]["success_rate"] is None
    assert payload["items"][0]["unknown_reason"] == "RANK_QUALIFICATION_INCOMPLETE_WINDOW"


def test_experiment_results_api_imports_ranking_exclusions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "results.sqlite3"
    monkeypatch.setenv("LOTTOLAB_EXPERIMENT_RESULTS_DB", str(database))
    app = FastAPI()
    app.include_router(create_experiment_results_router())
    client = TestClient(app)
    response = client.post(
        "/api/experiment-results/ranking-exclusions",
        json={
            "items": [
                {
                    "strategy_id": "missing-manifest",
                    "strategy_version": "v3",
                    "lottery_type": "DAILY_539",
                    "evaluation_window": "RECENT_300",
                    "run_id": "run-3",
                    "exclusion_reason": "NO_MANIFEST",
                    "unknown_reason": "no run manifest",
                }
            ]
        },
    )

    assert response.status_code == 200
    assert response.json() == {"written": 1}
    items = client.get(
        "/api/experiment-results",
        params={"lottery_type": "DAILY_539", "window": "RECENT_300"},
    ).json()["items"]
    assert len(items) == 1
    assert items[0]["result_kind"] == "RANKING_EXCLUDED"
    assert items[0]["exclusion_reason"] == "NO_MANIFEST"
    assert items[0]["unknown_reason"] == "no run manifest"
