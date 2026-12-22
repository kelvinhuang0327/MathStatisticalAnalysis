from __future__ import annotations

from typing import Any, Protocol, cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.domain.replay_strategy_inventory import (
    ReplayDataStatus,
    ReplayExecutionCapability,
    ReplayLifecycleStatus,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.interfaces.api.replay_backfill import create_replay_backfill_router

ZONE_STRATEGY_ID = "research_biglotto__zone_momentum_complete_v1"
SOURCE_RUN_ID = (
    "zone_successor_stage_642fb680b1a86e13c2594a6585b5c8f3776392936ff0681ac2b43f1846f73b5d"
)


class _JsonResponse(Protocol):
    status_code: int

    def json(self) -> dict[str, Any]: ...


class _JsonTestClient(Protocol):
    def get(self, url: str, *, params: Any = None) -> _JsonResponse: ...


def _json_client(app: Any) -> _JsonTestClient:
    return cast(_JsonTestClient, TestClient(app))


def _snapshot(
    *,
    run_id: str | None = "synthetic-zone-overlay",
    rows: tuple[dict[str, Any], ...] = (),
    cells: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "created_at": "2026-11-09T00:00:00+00:00",
        "dataset_identity": "synthetic-zone-overlay-dataset",
        "execution_version": "synthetic-v1",
        "selection_rule": "LATEST_RUN_BY_CREATED_AT_PER_LOTTERY_TYPE",
        "run_source": {
            "identity_status": "UNKNOWN",
            "source_identity": SOURCE_RUN_ID,
            "source_kind": "REPLAY_BACKFILL_IMPORTED_RESULT",
            "source_locator": SOURCE_RUN_ID,
            "source_hash": None,
            "artifact_only": False,
        },
        "strategy_inventory": list(rows),
        "cell_status_counts": list(cells),
    }


class SyntheticReplayStore:
    def __init__(
        self,
        snapshots: dict[str, dict[str, Any]],
        stored_rows: tuple[dict[str, Any], ...] = (),
    ) -> None:
        self.snapshots = snapshots
        self.stored_rows = stored_rows

    def strategy_history_snapshot(
        self, lottery_type: str, *, run_id: str | None = None
    ) -> dict[str, Any]:
        del run_id
        return self.snapshots[lottery_type]

    def stored_strategy_inventory(self, lottery_type: str) -> list[dict[str, Any]]:
        return [row for row in self.stored_rows if row["lottery_type"] == lottery_type]


def _client(
    snapshots: dict[str, dict[str, Any]],
    stored_rows: tuple[dict[str, Any], ...] = (),
) -> _JsonTestClient:
    app = FastAPI()
    # The inventory endpoint exercised here only uses strategy_history_snapshot.
    store = cast(SQLiteBackfillStore, SyntheticReplayStore(snapshots, stored_rows))
    app.include_router(create_replay_backfill_router(store))
    return _json_client(app)


def _inventory_row(
    *, lottery_type: str, strategy_id: str, version: str, target_count: int = 3
) -> dict[str, Any]:
    return {
        "lottery_type": lottery_type,
        "strategy_id": strategy_id,
        "strategy_version": version,
        "data_status": "HAS_HISTORY",
        "source_kind": "REPLAY_BACKFILL_IMPORTED_RESULT",
        "source_identity": "synthetic-overlay-identity",
        "executable": False,
        "available_target_count": target_count,
        "training_status": "NOT_REQUIRED",
    }


def _complete_cells(
    *, lottery_type: str, strategy_id: str, version: str, cell_count: int = 3
) -> dict[str, Any]:
    return {
        "lottery_type": lottery_type,
        "strategy_id": strategy_id,
        "strategy_version": version,
        "execution_status": "COMPLETE",
        "cell_count": cell_count,
        "ticket_count": cell_count * 2,
        "saved_prediction_cell_count": cell_count,
    }


def test_zone_successor_is_identified_without_fabricated_history_or_binding() -> None:
    inventory = load_replay_strategy_inventory()
    rows = inventory.query(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id=ZONE_STRATEGY_ID,
    )

    assert len(rows) == 1
    item = rows[0]
    assert item.strategy_version == "v1"
    assert item.source_kind == "PRODUCTION_CATALOG"
    assert item.source_locator == (
        "src/lottolab/strategies/catalog.py#strategy_id=" + ZONE_STRATEGY_ID
    )
    assert item.lifecycle_status is ReplayLifecycleStatus.ONLINE
    assert item.replay_data_status is ReplayDataStatus.REBUILDABLE
    assert item.historical_data_count == 0
    assert item.historical_execution_count == 0
    assert item.execution_capability is ReplayExecutionCapability.EXECUTABLE
    assert item.adapter_mapping is not None
    assert item.adapter_mapping.strategy_id == ZONE_STRATEGY_ID
    assert item.adapter_mapping.strategy_version == "v1"
    assert item.backfill_native_binding is True
    assert item.backfill_runnable is True
    assert "no retained per-draw prediction rows" in item.reconstruction_reason
    assert any(
        source.source_kind == "REPLAY_BACKFILL_IMPORTED_RESULT"
        and source.source_locator == SOURCE_RUN_ID
        and source.strategy_version == "v1"
        for source in item.alias_or_identity_mapping
    )


def _zone_parent(payload: dict[str, Any]) -> dict[str, Any]:
    """The substring query also returns the layout. Parent history stays separate."""
    assert payload["total_count"] == len(payload["items"]) == 2
    rows = {row["strategy_id"]: row for row in payload["items"]}
    assert set(rows) == {ZONE_STRATEGY_ID, ZONE_STRATEGY_ID + "_layout"}
    layout = rows[ZONE_STRATEGY_ID + "_layout"]
    assert layout["lottery_type"] == "BIG_LOTTO"
    assert layout["strategy_version"] == "v1+layout_v1"
    assert layout["available_target_count"] == 0
    assert layout["history_counts"]["persisted_cell_count"] == 0
    assert layout["data_status"] == "REBUILDABLE"
    return rows[ZONE_STRATEGY_ID]


def test_replay_backfill_api_overlays_only_the_exact_zone_lottery_id_and_version() -> None:
    big_lotto = _snapshot(
        rows=(
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
            ),
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id="different-zone-strategy",
                version="v1",
            ),
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v2",
            ),
        ),
        cells=(
            _complete_cells(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
            ),
        ),
    )
    power_lotto = _snapshot(
        rows=(
            _inventory_row(
                lottery_type="POWER_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
            ),
        ),
        cells=(
            _complete_cells(
                lottery_type="POWER_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
            ),
        ),
    )
    response = _client(
        {
            "BIG_LOTTO": big_lotto,
            "DAILY_539": _snapshot(),
            "POWER_LOTTO": power_lotto,
        }
    ).get(
        "/api/v1/replay-backfill/strategies",
        params={"lottery_type": "BIG_LOTTO", "q": ZONE_STRATEGY_ID},
    )

    assert response.status_code == 200
    item = _zone_parent(response.json())
    assert item["lottery_type"] == "BIG_LOTTO"
    assert item["strategy_id"] == ZONE_STRATEGY_ID
    assert item["strategy_version"] == "v1"
    assert item["data_status"] == "HAS_HISTORY"
    assert item["inventory_data_status"] == "REBUILDABLE"
    assert item["inventory_source_kind"] == "PRODUCTION_CATALOG"
    assert item["inventory_source_locator"] == (
        "src/lottolab/strategies/catalog.py#strategy_id=" + ZONE_STRATEGY_ID
    )
    assert item["source_kind"] == "REPLAY_BACKFILL_IMPORTED_RESULT"
    assert item["available_target_count"] == 3
    assert item["history_status"] == "HAS_HISTORY"
    assert item["history_source_identity_status"] == "UNKNOWN"
    assert "SOURCE_IDENTITY_UNKNOWN" in item["history_statuses"]
    assert item["history_counts"] == {
        "expected_cell_count": 3,
        "persisted_cell_count": 3,
        "saved_prediction_cell_count": 3,
        "saved_ticket_count": 6,
        "pending_cell_count": 0,
        "execution_status_counts": {
            "COMPLETE": 3,
            "FAILED": 0,
            "NOT_ELIGIBLE": 0,
            "TYPED_CLOSURE": 0,
            "MISSING": 0,
            "PARTIAL": 0,
            "ARTIFACT_ONLY": 0,
        },
    }
    assert item["executable"] is False
    assert item["backfill_native_binding"] is True
    assert item["backfill_runnable"] is True


def test_replay_backfill_history_counts_use_the_selected_run_inventory() -> None:
    selected_run = _snapshot(
        run_id="selected-run",
        rows=(
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
                target_count=3,
            ),
        ),
        cells=(
            _complete_cells(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
            ),
        ),
    )
    other_run_row = _inventory_row(
        lottery_type="BIG_LOTTO",
        strategy_id=ZONE_STRATEGY_ID,
        version="v1",
        target_count=99,
    )
    other_run_row["inventory_run_id"] = "other-run"
    response = _client(
        {
            "BIG_LOTTO": selected_run,
            "DAILY_539": _snapshot(run_id=None),
            "POWER_LOTTO": _snapshot(run_id=None),
        },
        stored_rows=(other_run_row,),
    ).get(
        "/api/v1/replay-backfill/strategies",
        params={"lottery_type": "BIG_LOTTO", "q": ZONE_STRATEGY_ID},
    )

    assert response.status_code == 200
    item = _zone_parent(response.json())
    assert item["available_target_count"] == 3
    assert item["history_counts"] == {
        "expected_cell_count": 3,
        "persisted_cell_count": 3,
        "saved_prediction_cell_count": 3,
        "saved_ticket_count": 6,
        "pending_cell_count": 0,
        "execution_status_counts": {
            "COMPLETE": 3,
            "FAILED": 0,
            "NOT_ELIGIBLE": 0,
            "TYPED_CLOSURE": 0,
            "MISSING": 0,
            "PARTIAL": 0,
            "ARTIFACT_ONLY": 0,
        },
    }


def test_replay_backfill_history_keeps_missing_cells_pending() -> None:
    selected_run = _snapshot(
        run_id="selected-run",
        rows=(
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
                target_count=3,
            ),
        ),
        cells=(
            _complete_cells(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
                cell_count=2,
            ),
        ),
    )
    response = _client(
        {
            "BIG_LOTTO": selected_run,
            "DAILY_539": _snapshot(run_id=None),
            "POWER_LOTTO": _snapshot(run_id=None),
        }
    ).get(
        "/api/v1/replay-backfill/strategies",
        params={"lottery_type": "BIG_LOTTO", "q": ZONE_STRATEGY_ID},
    )

    assert response.status_code == 200
    item = _zone_parent(response.json())
    assert item["history_counts"]["expected_cell_count"] == 3
    assert item["history_counts"]["persisted_cell_count"] == 2
    assert item["history_counts"]["saved_prediction_cell_count"] == 2
    assert item["history_counts"]["saved_ticket_count"] == 4
    assert item["history_counts"]["pending_cell_count"] == 1


def test_replay_backfill_history_preserves_non_success_status_counts() -> None:
    cells = tuple(
        {
            "lottery_type": "BIG_LOTTO",
            "strategy_id": ZONE_STRATEGY_ID,
            "strategy_version": "v1",
            "execution_status": status,
            "cell_count": 1,
            "ticket_count": 2 if status == "FAILED" else 0,
            "saved_prediction_cell_count": 0,
        }
        for status in ("FAILED", "NOT_ELIGIBLE", "MISSING")
    )
    selected_run = _snapshot(
        run_id="selected-run",
        rows=(
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
                target_count=3,
            ),
        ),
        cells=cells,
    )
    response = _client(
        {
            "BIG_LOTTO": selected_run,
            "DAILY_539": _snapshot(run_id=None),
            "POWER_LOTTO": _snapshot(run_id=None),
        }
    ).get(
        "/api/v1/replay-backfill/strategies",
        params={"lottery_type": "BIG_LOTTO", "q": ZONE_STRATEGY_ID},
    )

    assert response.status_code == 200
    item = _zone_parent(response.json())
    counts = item["history_counts"]
    assert counts["expected_cell_count"] == 3
    assert counts["persisted_cell_count"] == 3
    assert counts["saved_prediction_cell_count"] == 0
    assert counts["saved_ticket_count"] == 0
    assert counts["pending_cell_count"] == 0
    assert counts["execution_status_counts"]["FAILED"] == 1
    assert counts["execution_status_counts"]["NOT_ELIGIBLE"] == 1
    assert counts["execution_status_counts"]["MISSING"] == 1
    assert item["history_source_identity_status"] == "UNKNOWN"
    assert "FAILED" in item["history_statuses"]
    assert "INSUFFICIENT_HISTORY" in item["history_statuses"]
    assert "MISSING" in item["history_statuses"]
    assert "HAS_HISTORY" not in item["history_statuses"]


def test_replay_backfill_history_does_not_invent_nonmatching_or_empty_run_counts() -> None:
    wrong_lottery_rows = (
        _inventory_row(
            lottery_type="POWER_LOTTO",
            strategy_id=ZONE_STRATEGY_ID,
            version="v1",
            target_count=99,
        ),
    )
    wrong_version_rows = (
        _inventory_row(
            lottery_type="BIG_LOTTO",
            strategy_id=ZONE_STRATEGY_ID,
            version="v2",
            target_count=99,
        ),
    )
    wrong_strategy_rows = (
        _inventory_row(
            lottery_type="BIG_LOTTO",
            strategy_id="different-zone-strategy",
            version="v1",
            target_count=99,
        ),
    )
    exact_rows = (
        _inventory_row(
            lottery_type="BIG_LOTTO",
            strategy_id=ZONE_STRATEGY_ID,
            version="v1",
            target_count=3,
        ),
    )
    cases: tuple[
        tuple[str | None, tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]], ...
    ] = (
        (
            "selected-run",
            wrong_lottery_rows,
            (
                _complete_cells(
                    lottery_type="POWER_LOTTO",
                    strategy_id=ZONE_STRATEGY_ID,
                    version="v1",
                ),
            ),
        ),
        (
            "selected-run",
            wrong_version_rows,
            (
                _complete_cells(
                    lottery_type="BIG_LOTTO",
                    strategy_id=ZONE_STRATEGY_ID,
                    version="v2",
                ),
            ),
        ),
        (
            "selected-run",
            wrong_strategy_rows,
            (
                _complete_cells(
                    lottery_type="BIG_LOTTO",
                    strategy_id="different-zone-strategy",
                    version="v1",
                ),
            ),
        ),
        ("selected-run", (), ()),
        (
            None,
            exact_rows,
            (
                _complete_cells(
                    lottery_type="BIG_LOTTO",
                    strategy_id=ZONE_STRATEGY_ID,
                    version="v1",
                ),
            ),
        ),
    )

    for run_id, rows, cells in cases:
        snapshot = _snapshot(
            run_id=run_id,
            rows=rows,
            cells=cells,
        )
        response = _client(
            {
                "BIG_LOTTO": snapshot,
                "DAILY_539": _snapshot(run_id=None),
                "POWER_LOTTO": _snapshot(run_id=None),
            }
        ).get(
            "/api/v1/replay-backfill/strategies",
            params={"lottery_type": "BIG_LOTTO", "q": ZONE_STRATEGY_ID},
        )

        assert response.status_code == 200
        item = _zone_parent(response.json())
        assert item["available_target_count"] == 0
        assert item["history_counts"]["expected_cell_count"] == 0
        assert item["history_counts"]["persisted_cell_count"] == 0
        assert item["history_counts"]["saved_prediction_cell_count"] == 0
        assert item["history_counts"]["saved_ticket_count"] == 0
        assert item["history_counts"]["pending_cell_count"] == 0
        assert item["history_status"] != "HAS_HISTORY"


def test_api_does_not_invent_history_when_the_exact_zone_row_is_missing() -> None:
    big_lotto = _snapshot(
        run_id=None,
        rows=(
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v2",
            ),
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id="different-zone-strategy",
                version="v1",
            ),
        ),
        cells=(
            _complete_cells(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v2",
            ),
            _complete_cells(
                lottery_type="BIG_LOTTO",
                strategy_id="different-zone-strategy",
                version="v1",
            ),
        ),
    )
    power_lotto = _snapshot(
        run_id=None,
        rows=(
            _inventory_row(
                lottery_type="POWER_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
            ),
        ),
        cells=(
            _complete_cells(
                lottery_type="POWER_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
            ),
        ),
    )
    response = _client(
        {
            "BIG_LOTTO": big_lotto,
            "DAILY_539": _snapshot(run_id=None),
            "POWER_LOTTO": power_lotto,
        }
    ).get(
        "/api/v1/replay-backfill/strategies",
        params={"q": ZONE_STRATEGY_ID},
    )

    assert response.status_code == 200
    item = _zone_parent(response.json())
    assert item["data_status"] == "REBUILDABLE"
    assert item["inventory_data_status"] == "REBUILDABLE"
    assert item["available_target_count"] == 0
    assert item["history_status"] == "NO_HISTORY"
    assert item["history_run_id"] is None
    assert item["history_counts"]["expected_cell_count"] == 0
    assert item["history_counts"]["persisted_cell_count"] == 0
    assert item["history_counts"]["saved_prediction_cell_count"] == 0
    assert item["history_counts"]["saved_ticket_count"] == 0
    assert item["history_counts"]["pending_cell_count"] == 0
    assert item["executable"] is True
    assert item["backfill_native_binding"] is True
    assert item["backfill_runnable"] is True


def test_combined_zone_and_k30_inventory_uses_exact_overlay_and_paginates() -> None:
    geometry_id = "evolution_h12_k30_geometry_completion"
    random_id = "evolution_h12_k30_matched_random_completion"
    identities = {
        ("BIG_LOTTO", ZONE_STRATEGY_ID, "v1"),
        ("BIG_LOTTO", geometry_id, "v0.1"),
        ("BIG_LOTTO", random_id, "v0.1"),
    }
    big_lotto = _snapshot(
        rows=(
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
                target_count=3,
            ),
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v2",
                target_count=99,
            ),
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=geometry_id,
                version="v0.1",
                target_count=3,
            ),
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=geometry_id,
                version="v0.2",
                target_count=99,
            ),
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=random_id,
                version="v0.1",
                target_count=3,
            ),
        ),
        cells=(
            _complete_cells(
                lottery_type="BIG_LOTTO",
                strategy_id=ZONE_STRATEGY_ID,
                version="v1",
            ),
            _complete_cells(
                lottery_type="BIG_LOTTO",
                strategy_id=geometry_id,
                version="v0.1",
            ),
            _complete_cells(
                lottery_type="BIG_LOTTO",
                strategy_id=random_id,
                version="v0.1",
            ),
        ),
    )
    power_lotto = _snapshot(
        rows=tuple(
            _inventory_row(
                lottery_type="POWER_LOTTO",
                strategy_id=strategy_id,
                version=version,
                target_count=99,
            )
            for _, strategy_id, version in identities
        ),
        cells=tuple(
            _complete_cells(
                lottery_type="POWER_LOTTO",
                strategy_id=strategy_id,
                version=version,
            )
            for _, strategy_id, version in identities
        ),
    )
    client = _client(
        {
            "BIG_LOTTO": big_lotto,
            "DAILY_539": _snapshot(),
            "POWER_LOTTO": power_lotto,
        }
    )

    first = client.get(
        "/api/v1/replay-backfill/strategies",
        params={"lottery_type": "BIG_LOTTO", "q": "comple", "limit": 2},
    )
    assert first.status_code == 200
    first_payload = first.json()
    assert first_payload["total_count"] >= 5
    assert len(first_payload["items"]) == 2
    assert first_payload["next_cursor"]
    page_items = list(first_payload["items"])
    cursor = first_payload["next_cursor"]
    seen_cursors: set[str] = set()
    while cursor is not None:
        assert cursor not in seen_cursors
        seen_cursors.add(cursor)
        response = client.get(
            "/api/v1/replay-backfill/strategies",
            params={"lottery_type": "BIG_LOTTO", "q": "comple", "limit": 2, "cursor": cursor},
        )
        assert response.status_code == 200
        page = response.json()
        assert page["total_count"] == first_payload["total_count"]
        page_items.extend(page["items"])
        cursor = page["next_cursor"]
    assert len(page_items) == first_payload["total_count"]
    page_identities = {
        (item["lottery_type"], item["strategy_id"], item["strategy_version"]) for item in page_items
    }
    assert identities.issubset(page_identities)
    overlay_items = [
        item
        for item in page_items
        if (item["lottery_type"], item["strategy_id"], item["strategy_version"]) in identities
    ]
    assert len(overlay_items) == 3
    assert all(item["data_status"] == "HAS_HISTORY" for item in overlay_items)
    assert {(item["strategy_id"], item["inventory_data_status"]) for item in overlay_items} == {
        (ZONE_STRATEGY_ID, "REBUILDABLE"),
        (geometry_id, "NO_HISTORY"),
        (random_id, "NO_HISTORY"),
    }
    assert all(item["history_status"] == "HAS_HISTORY" for item in overlay_items)
    assert all(item["history_source_identity_status"] == "UNKNOWN" for item in overlay_items)
    assert all(item["available_target_count"] == 3 for item in overlay_items)
    assert all(item["executable"] is False for item in overlay_items)
    assert {
        (item["strategy_id"], item["backfill_native_binding"], item["backfill_runnable"])
        for item in overlay_items
    } == {
        (ZONE_STRATEGY_ID, True, True),
        (geometry_id, False, False),
        (random_id, False, False),
    }
    other_items = [item for item in page_items if item not in overlay_items]
    by_identity = {
        (item["strategy_id"], item["strategy_version"]): item for item in other_items
    }
    legacy_id = "tasklocal_evolution_h1_duplicate_completion_20261105"
    assert by_identity[(legacy_id, "h1-r1")]["data_status"] == "NO_HISTORY"
    assert by_identity[(legacy_id, "h1-r1")]["history_status"] == "NOT_SELECTED_IN_RUN"
    assert by_identity[(legacy_id, "h1-r1")]["available_target_count"] == 0
    assert by_identity[(legacy_id, "h1-prefix-isolated-r1")]["data_status"] == "CODE_ONLY"
    assert by_identity[(legacy_id, "h1-prefix-isolated-r1")]["available_target_count"] == 0
    by_id = {item["strategy_id"]: item for item in other_items}
    assert {"cold_complement_biglotto", "research_biglotto__radical_gap_complete_v2"} <= set(by_id)
    for strategy_id in ("cold_complement_biglotto", "research_biglotto__radical_gap_complete_v2"):
        assert by_id[strategy_id]["data_status"] == "NO_HISTORY"
        assert by_id[strategy_id]["available_target_count"] == 0

    no_random_exact_row = _snapshot(
        run_id=None,
        rows=(
            _inventory_row(
                lottery_type="BIG_LOTTO",
                strategy_id=random_id,
                version="v0.2",
                target_count=99,
            ),
        ),
    )
    no_random_history = _client(
        {
            "BIG_LOTTO": no_random_exact_row,
            "DAILY_539": _snapshot(run_id=None),
            "POWER_LOTTO": power_lotto,
        }
    ).get(
        "/api/v1/replay-backfill/strategies",
        params={"lottery_type": "BIG_LOTTO", "q": random_id},
    )
    assert no_random_history.status_code == 200
    no_history_item = no_random_history.json()["items"][0]
    assert no_history_item["strategy_id"] == random_id
    assert no_history_item["strategy_version"] == "v0.1"
    assert no_history_item["data_status"] == "NO_HISTORY"
    assert no_history_item["inventory_data_status"] == "NO_HISTORY"
    assert no_history_item["history_status"] == "NO_HISTORY"
    assert no_history_item["available_target_count"] == 0
    assert no_history_item["backfill_native_binding"] is False
    assert no_history_item["backfill_runnable"] is False
