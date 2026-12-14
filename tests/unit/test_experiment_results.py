# pyright: reportUnknownVariableType=false, reportUnknownMemberType=false, reportUnknownArgumentType=false
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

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
