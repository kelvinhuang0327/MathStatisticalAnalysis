from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import lottolab.infrastructure.persistence.project_database_paths as project_database_paths
from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    Daily539ReplayAdapter,
    PowerLottoReplayAdapter,
    ReplayStrategyBinding,
)
from lottolab.application.use_cases.replay_backfill import (
    BackfillSelection,
    ReplayBackfill,
    identity,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    ReplayBehavior,
    ReplayDraw,
    ReplayStrategy,
    ReplayTicket,
)
from lottolab.infrastructure.imports.csv_draws import parse_draw_csv
from lottolab.infrastructure.persistence.draw_schema import resolve_local_data_paths
from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
    project_database_environment,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    SQLiteBackfillStore,
)
from lottolab.infrastructure.persistence.replay_history_selection_end import (
    ReplayHistoryPageStore,
)
from lottolab.infrastructure.persistence.repositories import SQLiteDrawDataRepository
from lottolab.interfaces.api.replay_backfill import create_app, create_replay_backfill_router
from lottolab.interfaces.cli import replay_backfill as replay_backfill_cli
from lottolab.interfaces.cli.main import app
from lottolab.interfaces.cli.replay_backfill import (
    build_adapter,
    main,
    native_strategy_inventory,
)
from lottolab.strategies.adapters.base import CausalDrawRow


class Producer:
    strategy_id = "two-tickets"
    fail = False
    calls = 0

    def get_bets(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("intentional isolated strategy failure")
        return ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 7))


@pytest.fixture(autouse=True)
def isolate_project_database_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, request: Any
) -> None:
    """Keep CLI registry resolution inside a disposable fake canonical project."""
    if request.node.name.startswith(("test_import_stage_", "test_export_and_import_stage_")):
        # Stage regression tests use only explicitly selected scratch databases.
        return
    project_root = tmp_path / "canonical-project"
    database_directory = project_root / "data" / "databases"
    database_directory.mkdir(parents=True)
    (project_root / ".task-data" / "_scratch").mkdir(parents=True)
    (project_root / ".gitignore").write_text("/.task-data/_scratch/\n", encoding="utf-8")
    subprocess.run(
        ["git", "init", "--quiet", str(project_root)],
        check=True,
        capture_output=True,
        text=True,
    )
    fake_database = database_directory / "replay-backfill.sqlite3"
    _create_empty_backfill_database(fake_database)
    (database_directory / "database-locations.json").write_text(
        json.dumps(
            {
                "version": 1,
                "read_databases": {"LOTTOLAB_REPLAY_BACKFILL_DB": "replay-backfill.sqlite3"},
                "writable_databases": [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(project_database_paths, "PROJECT_ROOT", project_root)
    assert canonical_project_root() == project_root


@pytest.fixture
def test_only_external_database_root(tmp_path: Path, request: Any):
    """Give CLI test injection a named root without depending on pytest's temp name."""
    if request.node.name.startswith(("test_import_stage_", "test_export_and_import_stage_")):
        scratch = canonical_project_root() / ".task-data" / "_scratch" / "msa-g1-tests"
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="stage-regression-", dir=scratch) as directory:
            yield Path(directory)
        return
    root = tmp_path / "canonical-project" / ".task-data" / "_scratch" / "msa-pytest.replay-backfill"
    root.mkdir()
    yield root


def worker(
    tmp_path: Path,
    *,
    producer: Producer | None = None,
    draws: tuple[ReplayDraw, ...] | None = None,
    store: SQLiteBackfillStore | None = None,
    source_history_provenance_status: str | None = None,
) -> tuple[ReplayBackfill, Producer, SQLiteBackfillStore]:
    producer = producer or Producer()
    strategy = ReplayStrategy(
        producer.strategy_id,
        "two-tickets",
        "v1",
        ReplayBehavior.DETERMINISTIC,
        2,
        2,
        fingerprint="source-v1",
    )
    adapter = BigLottoReplayAdapter((ReplayStrategyBinding(strategy, producer),))
    draws = draws or tuple(
        ReplayDraw(
            LotteryType.BIG_LOTTO,
            str(100000001 + n),
            date(2020, 1, 1) + timedelta(days=n),
            (1, 2, 3, 4, 5, 6),
            7,
        )
        for n in range(12)
    )
    store = store or SQLiteBackfillStore(tmp_path / "replay.sqlite3")
    return (
        ReplayBackfill(
            adapter=adapter,
            strategies=(strategy,),
            draws=draws,
            source_identity="synthetic-fixture-v1",
            store=store,
            execution_version="test-source-v1",
            source_history_provenance_status=source_history_provenance_status,
        ),
        producer,
        store,
    )


def _test_database_path(tmp_path: Path, filename: str) -> Path:
    scratch = tmp_path / "msa-pytest.replay-backfill"
    scratch.mkdir(parents=True, exist_ok=True)
    return scratch / f"{tmp_path.name}-{filename}"


def test_main_three_research_api_uses_saved_event_and_keeps_failed_unknown(tmp_path: Path) -> None:
    """Main-three and eight-tier outcomes have different denominators and semantics."""
    database = _test_database_path(tmp_path, "main-three.sqlite3")
    store = SQLiteBackfillStore(database)
    run_id, sid, version = "saved-research-run", "cluster", "v0.2"
    targets = [
        {"draw_number": str(100000000 + i), "draw_date": f"2020-01-0{i}",
         "main_numbers": [1, 2, 3, 4, 5, 6], "special_numbers": [7],
         "source_identity": "fixture-data"}
        for i in (1, 2, 3)
    ]
    store.prepare({
        "run_id": run_id, "lottery_type": "BIG_LOTTO", "dataset_identity": "fixture-data",
        "expected_cells": 3, "targets": targets,
        "strategies": [
            {"strategy_id": sid, "strategy_name": "cluster", "strategy_version": version}
        ],
    })
    cells: list[dict[str, Any]] = []
    for i, target in enumerate(targets, 1):
        first = [1, 2, 7, 8, 9, 10] if i == 1 else [1, 2, 3, 7, 8, 9]
        numbers = [first, [11, 12, 13, 14, 15, 16], [17, 18, 19, 20, 21, 22]]
        failed = i == 3
        result = {
            "cell_identity": f"cell-{i}", "lottery_type": "BIG_LOTTO",
            "strategy_id": sid, "strategy_version": version, "execution_version": "saved-v1",
            "dataset_identity": "fixture-data", "target_draw_id": target["draw_number"],
            "target_draw_date": target["draw_date"],
            "execution_status": "FAILED" if failed else "COMPLETE",
            "source_history_provenance_status": "UNVERIFIED", "expected_native_ticket_count": 3,
            "winning_numbers": {"main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 7},
            "predicted_tickets": ([] if failed else [
                {"ticket_position": pos, "main_numbers": values, "special_number": None}
                for pos, values in enumerate(numbers, 1)
            ]),
            "hit_details": ([] if failed else [
                {"ticket_position": pos, "zone1_hits": len(set(values) & {1, 2, 3, 4, 5, 6}),
                 "zone2_hit": 7 in values, "is_winner": pos == 1, "prize_tier": None}
                for pos, values in enumerate(numbers, 1)
            ]),
            "combination_success": None if failed else True,
            "research_success_event": "MAIN_HITS_GE_3_ANY_OF_THREE",
            "research_scorer_version": "fixture-scorer",
            "research_success": None if failed else i == 2,
        }
        result["result_identity"] = identity(result)
        cells.append(result)
    store.save_many(run_id, tuple(cells))
    api = FastAPI()
    api.include_router(create_replay_backfill_router(SQLiteBackfillStore(database, read_only=True)))
    client = cast(httpx.Client, TestClient(api))
    params = {"run_id": run_id, "strategy_id": sid, "strategy_version": version, "period": "ALL"}
    summary = client.get("/api/v1/replay-backfill/research-main-three-summary", params=params)
    assert summary.status_code == 200
    group = summary.json()["groups"][0]
    assert (group["eligible_draws"], group["unknown_draws"], group["successes"]) == (2, 1, 1)
    assert group["success_rate_percent"] == 50
    assert group["unknown_provenance_draws"] == 3
    assert group["baseline_success_rate_percent"] == pytest.approx(100 * 32528 / 582659)
    page = client.get(
        "/api/v1/replay-backfill/predictions", params={**params, "lottery_type": "BIG_LOTTO"}
    )
    assert page.status_code == 200
    items = page.json()["items"]
    assert [item["research_main_three"]["success"] for item in items] == [False, True, None]
    assert [item["research_main_three"]["status"] for item in items] == [
        "SCORABLE", "SCORABLE", "UNKNOWN"
    ]
    assert items[0]["uniform_eight_reference"]["any_prize"] is True
    # A run may link results with different six-key identities. Never mix their denominators.
    other = json.loads(json.dumps(cells[0]))
    other["cell_identity"] = "cell-other-source"
    other["dataset_identity"] = "other-source"
    other.pop("result_identity")
    other["result_identity"] = identity(other)
    store.save_many(run_id, (other,))
    regrouped = client.get("/api/v1/replay-backfill/research-main-three-summary", params=params)
    assert regrouped.status_code == 200
    groups = {entry["dataset_identity"]: entry for entry in regrouped.json()["groups"]}
    assert set(groups) == {"fixture-data", "other-source"}
    assert (groups["fixture-data"]["eligible_draws"], groups["fixture-data"]["unknown_draws"]) == (
        2, 1
    )
    assert (groups["other-source"]["eligible_draws"], groups["other-source"]["unknown_draws"]) == (
        1, 0
    )


def test_resume_after_interruption_and_idempotence(tmp_path: Path) -> None:
    engine, producer, store = worker(
        tmp_path, store=SQLiteBackfillStore(_test_database_path(tmp_path, "resume.sqlite3"))
    )
    selection = BackfillSelection(latest=8)
    interrupted_run_ids: list[str] = []

    def interrupt(summary: dict[str, Any]) -> None:
        interrupted_run_ids.append(summary["run_id"])
        raise KeyboardInterrupt("simulate worker loss after durable commit")

    with pytest.raises(KeyboardInterrupt):
        engine.execute(selection, batch_size=3, progress=interrupt)
    assert len(interrupted_run_ids) == 1
    run_id = interrupted_run_ids[0]
    assert store.summary(run_id)["valid_result_cells"] == 3
    before = store.query()["items"]
    resumed, _, _ = worker(tmp_path, producer=producer, store=store)
    result = resumed.execute(selection, batch_size=2)
    assert result["valid_result_cells"] == 8
    assert result["pending_cells"] == 0
    assert result["existing_skipped_count"] == 3
    assert result["newly_calculated_count"] == 5
    assert result["failed_count"] == 0
    assert producer.calls == 8
    assert store.query(limit=3)["items"] == before
    completed_payloads = json.loads(json.dumps(store.query()["items"]))
    repeated = resumed.execute(selection)
    assert repeated["existing_skipped_count"] == 8
    assert repeated["newly_calculated_count"] == 0
    assert producer.calls == 8
    assert store.query()["total_count"] == 8
    assert json.loads(json.dumps(store.query()["items"])) == completed_payloads


def test_run_manifest_uses_ticket_evidence_and_complete_inventory(tmp_path: Path) -> None:
    engine, _, store = worker(tmp_path)
    result = engine.execute(BackfillSelection(latest=3))
    manifest = store.run_manifest(result["run_id"])
    assert manifest["rule"] == "RULE_O"
    assert manifest["rule_boundary_exclusive"] == 103000081
    assert manifest["scorer_version"] == "rule-o-era-scorer-v1"
    assert len(manifest["scorer_sha256"]) == 64
    cells = store.query(run_id=result["run_id"])["items"]
    versions = {
        detail["prize_rule_version"] for cell in cells for detail in cell["hit_details"]
    }
    assert versions == {manifest["prize_rule_version"]}
    with sqlite3.connect(store.database) as connection:
        inventory = connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_strategy_inventory WHERE run_id=?",
            (result["run_id"],),
        ).fetchone()[0]
        actual = connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_run_cells WHERE run_id=?", (result["run_id"],)
        ).fetchone()[0]
    assert inventory == len(manifest["strategies"]) == 1
    assert actual == manifest["expected_cells"] == 3


def test_unversioned_tickets_remain_unqualified_on_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, producer, store = worker(tmp_path, source_history_provenance_status="VERIFIED")
    original = BigLottoReplayAdapter.evaluate

    def legacy(adapter: BigLottoReplayAdapter, *args: Any, **kwargs: Any) -> Any:
        return replace(original(adapter, *args, **kwargs), prize_rule_version=None)

    monkeypatch.setattr(BigLottoReplayAdapter, "evaluate", legacy)
    first = engine.execute(BackfillSelection(latest=1))
    last_date = engine.draws[-1].draw_date
    second = engine.execute(BackfillSelection(start_date=last_date, end_date=last_date))
    assert first["run_id"] != second["run_id"]
    assert second["existing_skipped_count"] == producer.calls == 1
    for result in (first, second):
        assert store.run_manifest(result["run_id"])["prize_rule_version"] is None
        (cell,) = store.query(run_id=result["run_id"])["items"]
        assert cell["execution_status"] == "COMPLETE"
        assert len(cell["hit_details"]) == 2
        assert all("prize_rule_version" not in ticket for ticket in cell["hit_details"])

    # The legacy result is the last draw. Catch a conflict before saving the
    # first, newly versioned draw, even with a batch size of one.
    monkeypatch.setattr(BigLottoReplayAdapter, "evaluate", original)
    with pytest.raises(ValueError, match="multiple prize_rule_version"):
        engine.execute(BackfillSelection(latest=2), batch_size=1)
    assert len(store.list_runs()) == 2
    assert store.query()["total_count"] == 1


@pytest.mark.parametrize("second_version", ["another-version", None])
def test_run_fails_when_ticket_prize_versions_differ(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_version: str | None
) -> None:
    engine, _, store = worker(tmp_path)
    original = BigLottoReplayAdapter.evaluate
    seen = 0

    def evaluate(adapter: BigLottoReplayAdapter, *args: Any, **kwargs: Any) -> Any:
        nonlocal seen
        seen += 1
        result = original(adapter, *args, **kwargs)
        version = "observed-version-1" if seen == 1 else second_version
        return replace(result, prize_rule_version=version)

    monkeypatch.setattr(BigLottoReplayAdapter, "evaluate", evaluate)
    with pytest.raises(ValueError, match="multiple prize_rule_version"):
        engine.execute(BackfillSelection(latest=1))
    assert seen == 2
    assert not store.database.exists()


def test_inventory_uses_source_identity_when_fingerprint_is_null(tmp_path: Path) -> None:
    engine, _, store = worker(tmp_path)
    engine.sources = {"two-tickets": {"fingerprint": None, "source_identity": "actual-source"}}
    result = engine.execute(BackfillSelection(latest=1))
    with sqlite3.connect(store.database) as connection:
        rows = connection.execute(
            "SELECT strategy_id,source_identity FROM replay_backfill_strategy_inventory "
            "WHERE run_id=?",
            (result["run_id"],),
        ).fetchall()
    assert rows == [("two-tickets", "actual-source")]


def test_retry_with_different_prize_version_does_not_modify_prior_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FirstTargetFails(Producer):
        def get_bets(
            self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
        ) -> tuple[tuple[int, ...], ...]:
            self.calls += 1
            if self.fail and len(history) == 9:
                raise RuntimeError("synthetic first-target failure")
            return ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 7))

    producer = FirstTargetFails()
    producer.fail = True
    engine, _, store = worker(tmp_path, producer=producer)
    selection = BackfillSelection(latest=3)
    first = engine.execute(selection, batch_size=3)
    assert first["failed_count"] == 1
    before = json.loads(json.dumps(store.query()["items"]))
    run_count = len(store.list_runs())
    producer.fail = False
    original = BigLottoReplayAdapter.evaluate

    def changed_version(adapter: BigLottoReplayAdapter, *args: Any, **kwargs: Any) -> Any:
        return replace(original(adapter, *args, **kwargs), prize_rule_version="different-version")

    monkeypatch.setattr(BigLottoReplayAdapter, "evaluate", changed_version)
    with pytest.raises(ValueError, match="multiple prize_rule_version"):
        engine.execute(selection, batch_size=1, retry_failed=True)
    assert json.loads(json.dumps(store.query()["items"])) == before
    assert len(store.list_runs()) == run_count


@pytest.mark.parametrize("lottery", [LotteryType.DAILY_539, LotteryType.POWER_LOTTO])
def test_non_biglotto_run_persists_observed_scoring_identity(
    tmp_path: Path, lottery: LotteryType
) -> None:
    class FixtureProducer:
        strategy_id = "synthetic-non-biglotto"

        def get_one_bet(
            self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
        ) -> tuple[tuple[int, ...], int | None]:
            if lottery_type is LotteryType.DAILY_539:
                return (1, 2, 3, 4, 5), None
            return (1, 2, 3, 4, 5, 6), 2

    strategy = ReplayStrategy(
        "synthetic-non-biglotto", "synthetic", "v1", ReplayBehavior.DETERMINISTIC, 1, 1
    )
    binding = ReplayStrategyBinding(strategy, FixtureProducer())
    adapter = (
        Daily539ReplayAdapter((binding,))
        if lottery is LotteryType.DAILY_539
        else PowerLottoReplayAdapter((binding,))
    )
    main = (1, 2, 3, 4, 5) if lottery is LotteryType.DAILY_539 else (1, 2, 3, 4, 5, 6)
    special = None if lottery is LotteryType.DAILY_539 else 2
    draws = (
        ReplayDraw(lottery, "114000001", date(2025, 1, 1), main, special),
        ReplayDraw(lottery, "114000002", date(2025, 1, 2), main, special),
    )
    store = SQLiteBackfillStore(_test_database_path(tmp_path, "non-biglotto.sqlite3"))
    engine = ReplayBackfill(
        adapter=adapter, strategies=(strategy,), draws=draws, source_identity="synthetic",
        store=store, execution_version="synthetic", source_history_provenance_status="VERIFIED",
    )
    result = engine.execute(BackfillSelection(latest=1))
    manifest = store.run_manifest(result["run_id"])
    cell = store.query(run_id=result["run_id"])["items"][0]
    assert manifest["rule"] == f"{lottery.value}_RULE_CURRENT_ALL_DRAWS"
    assert manifest["rule_boundary_exclusive"] == 114000001
    assert len(manifest["scorer_sha256"]) == 64
    assert manifest["prize_rule_version"] == cell["hit_details"][0]["prize_rule_version"]
    assert result["valid_result_cells"] == 1


def test_skip_completed_cells_by_six_column_key_across_runs(tmp_path: Path) -> None:
    engine, producer, store = worker(tmp_path)
    first = engine.execute(BackfillSelection(latest=3))
    resumed, _, _ = worker(tmp_path, producer=producer, store=store)

    second = resumed.execute(BackfillSelection(latest=5))

    assert first["run_id"] != second["run_id"]
    assert second["existing_skipped_count"] == 3
    assert second["newly_calculated_count"] == 2
    assert second["valid_result_cells"] == 5
    assert producer.calls == 5
    assert store.query(run_id=second["run_id"])["total_count"] == 5


def test_batch_partition_parity_and_all_native_tickets(tmp_path: Path) -> None:
    a, _, store_a = worker(
        tmp_path, store=SQLiteBackfillStore(_test_database_path(tmp_path, "a.sqlite3"))
    )
    b, _, store_b = worker(
        tmp_path, store=SQLiteBackfillStore(_test_database_path(tmp_path, "b.sqlite3"))
    )
    a.execute(BackfillSelection(latest=8), batch_size=1, max_cells=4)
    a.execute(BackfillSelection(latest=8), batch_size=1)
    b.execute(BackfillSelection(latest=8), batch_size=8)
    assert store_a.query()["items"] == store_b.query()["items"]
    row = store_a.query(limit=1)["items"][0]
    assert len(row["predicted_tickets"]) == len(row["hit_details"]) == 2
    assert [ticket["ticket_position"] for ticket in row["predicted_tickets"]] == [1, 2]
    assert [hit["ticket_position"] for hit in row["hit_details"]] == [1, 2]
    assert [h["zone1_hits"] for h in row["hit_details"]] == [6, 5]
    assert [h["zone2_hit"] for h in row["hit_details"]] == [False, True]
    assert row["prize_results"] == ["FIRST", "SECOND"]
    assert row["combination_success"] is True


def test_complete_hit_positions_survive_store_and_http_projection(tmp_path: Path) -> None:
    engine, _, store = worker(
        tmp_path, store=SQLiteBackfillStore(_test_database_path(tmp_path, "http.sqlite3"))
    )
    summary = engine.execute(BackfillSelection(latest=1))
    run_id = str(summary["run_id"])
    read_only_store = SQLiteBackfillStore(store.database, read_only=True)
    stored_rows = read_only_store.query(run_id=run_id)["items"]
    assert len(stored_rows) == 1
    payload = cast(dict[str, Any], stored_rows[0])
    payload_without_identity = {
        key: value for key, value in payload.items() if key != "result_identity"
    }
    assert payload["result_identity"] == identity(payload_without_identity)
    assert payload["execution_status"] == "COMPLETE"
    assert [ticket["ticket_position"] for ticket in payload["predicted_tickets"]] == [1, 2]
    assert [hit["ticket_position"] for hit in payload["hit_details"]] == [1, 2]
    assert [
        {field: hit[field] for field in ("zone1_hits", "zone2_hit", "is_winner", "prize_tier")}
        for hit in payload["hit_details"]
    ] == [
        {"zone1_hits": 6, "zone2_hit": False, "is_winner": True, "prize_tier": "FIRST"},
        {"zone1_hits": 5, "zone2_hit": True, "is_winner": True, "prize_tier": "SECOND"},
    ]

    with sqlite3.connect(store.database.as_uri() + "?mode=ro", uri=True) as connection:
        child_rows = connection.execute(
            "SELECT ticket_position,main_numbers_json,special_numbers_json,"
            "main_hit_count,special_hit,prize_tier "
            "FROM replay_backfill_tickets WHERE cell_identity=? ORDER BY ticket_position",
            (payload["cell_identity"],),
        ).fetchall()
    for ticket, hit, child in zip(
        payload["predicted_tickets"], payload["hit_details"], child_rows, strict=True
    ):
        assert child[0] == ticket["ticket_position"] == hit["ticket_position"]
        assert json.loads(child[1]) == ticket["main_numbers"]
        assert json.loads(child[2]) == (
            [] if ticket["special_number"] is None else [ticket["special_number"]]
        )
        assert child[3:] == (
            hit["zone1_hits"],
            int(hit["zone2_hit"]),
            hit["prize_tier"],
        )

    app = FastAPI()
    app.include_router(create_replay_backfill_router(read_only_store))
    client = cast(httpx.Client, TestClient(app))
    root = "/api/v1/replay-backfill"
    results = client.get(root + "/results", params={"run_id": run_id})
    assert results.status_code == 200
    result_payload = results.json()["items"][0]
    assert result_payload["cell_identity"] == payload["cell_identity"]
    assert result_payload["result_identity"] == payload["result_identity"]
    run = client.get(root + "/runs/" + run_id)
    assert run.status_code == 200
    assert run.json()["valid_result_cells"] == 1
    predictions = client.get(
        root + "/predictions",
        params={
            "lottery_type": "BIG_LOTTO",
            "run_id": run_id,
            "strategy_id": "two-tickets",
            "period": "ALL",
        },
    )
    assert predictions.status_code == 200
    public_item = predictions.json()["items"][0]
    assert public_item["identity_status"] == "VERIFIED"
    assert public_item["evaluation_status"] == "EVALUATED"
    assert public_item["prediction_cutoff"]["status"] == "VERIFIED"
    assert public_item["prediction_cutoff"]["source_identity"] == (
        f"causal-history:{payload['cell_identity']}"
    )
    assert public_item["prediction_cutoff"]["source_locator"] == (
        f"replay-input://{run_id}/{payload['cell_identity']}"
        f"?history_draw_count={len(engine.draws) - 1}"
    )
    assert public_item["prediction_cutoff"]["source_hash"] == payload["history_fingerprint"]
    assert public_item["prediction_cutoff"]["history_draw_count"] == len(engine.draws) - 1
    with sqlite3.connect(store.database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_sources "
            "WHERE run_id=? AND source_kind='CAUSAL_HISTORY'",
            (run_id,),
        ).fetchone()[0] == 1
    direct_run = store.list_runs()[0]
    assert direct_run["source_identity"] == payload["dataset_identity"]
    assert direct_run["source_kind"] == "OFFICIAL_HISTORICAL"
    assert direct_run["source_locator"] == "synthetic-fixture-v1"
    assert direct_run["source_hash"] == identity({"source_locator": "synthetic-fixture-v1"})
    direct_sources = direct_run["sources"]
    assert {source["source_kind"] for source in direct_sources} == {
        "OFFICIAL_HISTORICAL",
        "CAUSAL_HISTORY",
    }

    # Saving the same cell again is idempotent: neither the payload nor the
    # per-cell source row is duplicated or changed.
    store.save_many(run_id, (payload,))
    store.save_many(run_id, (payload,))
    with sqlite3.connect(store.database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_sources "
            "WHERE run_id=? AND source_kind='CAUSAL_HISTORY'",
            (run_id,),
        ).fetchone()[0] == 1
    public_tickets = public_item["predicted_tickets"]
    assert [ticket["ticket_position"] for ticket in public_tickets] == [1, 2]
    assert [ticket["main_hit_count"] for ticket in public_tickets] == [6, 5]
    assert [ticket["special_hit"] for ticket in public_tickets] == [False, True]
    assert [ticket["prize_tier"] for ticket in public_tickets] == ["FIRST", "SECOND"]
    assert client.get(root + "/runs/missing").status_code == 404
    run_list = client.get(root + "/runs", params={"lottery_type": "BIG_LOTTO"})
    assert run_list.status_code == 200
    run_summary = run_list.json()["items"][0]
    assert run_summary["source_count"] == 2
    assert run_summary["main_source"]["source_kind"] == "OFFICIAL_HISTORICAL"
    assert "sources" not in run_summary
    assert client.get(root + "/results", params={"limit": 201}).status_code == 422


def test_runs_api_pages_compact_source_summaries(tmp_path: Path) -> None:
    engine, _, store = worker(
        tmp_path, store=SQLiteBackfillStore(_test_database_path(tmp_path, "run-pages.sqlite3"))
    )
    run_ids = {str(engine.execute(BackfillSelection(latest=1))["run_id"])}
    run_ids.update({"synthetic-run-1", "synthetic-run-2"})
    with sqlite3.connect(store.database) as connection:
        for index, run_id in enumerate(sorted(run_ids)):
            if not run_id.startswith("synthetic-"):
                continue
            manifest = json.dumps(
                {"run_id": run_id, "lottery_type": "BIG_LOTTO", "status": "COMPLETED"}
            )
            connection.execute(
                "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
                    "VALUES(?,?,1,?)",
                (run_id, manifest, f"2026-01-0{index + 1}T00:00:00+00:00"),
            )
            connection.execute(
                "INSERT INTO replay_backfill_sources "
                "(run_id,source_identity,source_kind,source_locator,source_hash,artifact_only) "
                "VALUES(?,?,?,?,?,0)",
                (run_id, f"source-{index}", "OFFICIAL_HISTORICAL", "fixture", "hash"),
            )
    app = FastAPI()
    app.include_router(
        create_replay_backfill_router(ReplayHistoryPageStore(store.database, read_only=True))
    )
    client = cast(httpx.Client, TestClient(app))
    path = "/api/v1/replay-backfill/runs"
    first = client.get(path, params={"limit": 1})
    assert first.status_code == 200
    first_payload = first.json()
    assert first_payload["total_count"] == 3
    assert first_payload["next_cursor"] is not None
    summaries = list(first_payload["items"])
    cursor = first_payload["next_cursor"]
    while cursor is not None:
        next_page = client.get(path, params={"limit": 1, "cursor": cursor})
        assert next_page.status_code == 200
        next_payload = next_page.json()
        summaries.extend(next_payload["items"])
        cursor = next_payload["next_cursor"]
    assert {item["run_id"] for item in summaries} == run_ids
    assert all(
        item["source_count"] == 1
        for item in summaries
        if item["run_id"].startswith("synthetic-")
    )
    assert all("sources" not in item for item in summaries)


def test_run_listing_index_cache_invalidates_after_database_change(tmp_path: Path) -> None:
    database = _test_database_path(tmp_path, "run-listing-cache.sqlite3")
    engine, _, writer = worker(tmp_path, store=SQLiteBackfillStore(database))
    engine.execute(BackfillSelection(latest=1))
    reader = ReplayHistoryPageStore(database, read_only=True)
    assert reader.warm_run_listing_cache()
    assert len(reader.run_listing_index(None)) == 1

    manifest = {
        "run_id": "synthetic-latest-run",
        "lottery_type": "DAILY_539",
        "status": "COMPLETED",
    }
    with sqlite3.connect(writer.database) as connection:
        connection.execute(
            "INSERT INTO replay_backfill_runs"
            "(run_id,manifest_json,expected_cells,created_at) VALUES(?,?,1,?)",
            (
                "synthetic-latest-run",
                json.dumps(manifest, ensure_ascii=False, separators=(",", ":")),
                "9999-01-01T00:00:00+00:00",
            ),
        )

    assert reader.run_listing_index(None)[0][0] == "synthetic-latest-run"
    assert reader.run_listing_index("DAILY_539")[0][0] == "synthetic-latest-run"
    page = reader.run_listing_page("DAILY_539", offset=0, limit=1)
    assert page == [
        {
            "run_id": "synthetic-latest-run",
            "lottery_type": "DAILY_539",
            "created_at": "9999-01-01T00:00:00+00:00",
            "execution_version": None,
            "dataset_identity": None,
            "source_identity": None,
            "source_kind": None,
            "source_locator": None,
            "source_hash": None,
            "source_count": 0,
            "main_source": None,
            "target_draw_count": None,
            "expected_cell_count": 1,
            "status": "COMPLETED",
            "status_counts": None,
        }
    ]


def test_unfiltered_prediction_page_matches_manifest_strategy_pages(tmp_path: Path) -> None:
    engine, _, store = worker(
        tmp_path,
        store=SQLiteBackfillStore(
            _test_database_path(tmp_path, "prediction-manifest-filter.sqlite3")
        ),
    )
    run_id = str(engine.execute(BackfillSelection(latest=3))["run_id"])
    manifest = store.run_manifest(run_id)
    strategy_ids = [
        entry["strategy_id"] for entry in manifest["strategies"]
    ]
    app = FastAPI()
    app.include_router(
        create_replay_backfill_router(ReplayHistoryPageStore(store.database, read_only=True))
    )
    client = cast(httpx.Client, TestClient(app))

    unfiltered = client.get(
        "/api/v1/replay-backfill/predictions",
        params={"lottery_type": "BIG_LOTTO", "run_id": run_id, "period": "ALL", "limit": 50},
    )
    assert unfiltered.status_code == 200
    unfiltered_payload = unfiltered.json()
    filtered_items: list[dict[str, Any]] = []
    for selected_strategy_id in strategy_ids:
        filtered = client.get(
            "/api/v1/replay-backfill/predictions",
            params={
                "lottery_type": "BIG_LOTTO",
                "run_id": run_id,
                "strategy_id": selected_strategy_id,
                "period": "ALL",
                "limit": 50,
            },
        )
        assert filtered.status_code == 200
        filtered_items.extend(filtered.json()["items"])

    assert unfiltered_payload["total_count"] == len(filtered_items)
    assert unfiltered_payload["items"] == filtered_items


def test_history_prediction_page_handles_more_than_sqlite_variable_limit(
    tmp_path: Path,
) -> None:
    database = _test_database_path(tmp_path, "prediction-large-manifest.sqlite3")
    engine, _, writer = worker(tmp_path, store=SQLiteBackfillStore(database))
    run_id = str(engine.execute(BackfillSelection(latest=3))["run_id"])
    manifest_value = json.loads(json.dumps(writer.run_manifest(run_id)))
    manifest = cast(dict[str, Any], manifest_value)
    strategies = cast(list[dict[str, Any]], manifest["strategies"])
    strategies.extend(
        {"strategy_id": f"synthetic-strategy-{index}"} for index in range(1_100)
    )
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
            (json.dumps(manifest, ensure_ascii=False, separators=(",", ":")), run_id),
        )

    expected = SQLiteBackfillStore(database, read_only=True).prediction_page(
        lottery_type="BIG_LOTTO",
        run_id=run_id,
        strategy_id=None,
        from_date=None,
        to_date=None,
        period=None,
        limit=50,
    )
    class LimitedVariableHistoryPageStore(ReplayHistoryPageStore):
        @contextmanager
        def _open_connection(
            self,
            database: Path,
            *,
            write: bool,
            verify_schema: bool = True,
        ) -> Generator[sqlite3.Connection]:
            with super()._open_connection(
                database, write=write, verify_schema=verify_schema
            ) as connection:
                connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
                yield connection

    history_store = LimitedVariableHistoryPageStore(database, read_only=True)
    actual = history_store.prediction_page(
        lottery_type="BIG_LOTTO",
        run_id=run_id,
        strategy_id=None,
        from_date=None,
        to_date=None,
        period=None,
        limit=50,
    )
    assert actual == expected

    strategies[0]["strategy_id"] = ""
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
            (json.dumps(manifest, ensure_ascii=False, separators=(",", ":")), run_id),
        )
    legacy_expected = SQLiteBackfillStore(database, read_only=True).prediction_page(
        lottery_type="BIG_LOTTO",
        run_id=run_id,
        strategy_id=None,
        from_date=None,
        to_date=None,
        period=None,
        limit=50,
    )
    assert history_store.prediction_page(
        lottery_type="BIG_LOTTO",
        run_id=run_id,
        strategy_id=None,
        from_date=None,
        to_date=None,
        period=None,
        limit=50,
    ) == legacy_expected


def test_invalid_causal_history_count_rolls_back_cell_and_source_rows(tmp_path: Path) -> None:
    engine, _, store = worker(
        tmp_path, store=SQLiteBackfillStore(_test_database_path(tmp_path, "invalid-input.sqlite3"))
    )
    run_id = str(engine.execute(BackfillSelection(latest=1))["run_id"])
    original = cast(dict[str, Any], store.query(run_id=run_id)["items"][0])
    invalid = {
        **original,
        "cell_identity": "invalid-causal-cell",
        "target_draw_id": "100000013",
        "target_draw_date": "2020-01-13",
    }
    invalid["history_count"] = 0
    invalid["result_identity"] = identity(
        {key: value for key, value in invalid.items() if key != "result_identity"}
    )

    with pytest.raises(ValueError, match="causal prediction input conflicts"):
        store.save(run_id, invalid)

    with sqlite3.connect(store.database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_cells WHERE cell_identity=?",
            ("invalid-causal-cell",),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_sources "
            "WHERE run_id=? AND source_identity=?",
            (run_id, "causal-history:invalid-causal-cell"),
        ).fetchone()[0] == 0


@pytest.mark.parametrize(
    ("invalid_field", "invalid_value"),
    [
        ("bool", True),
        ("zero", 0),
        ("negative", -1),
        ("string", "2"),
    ],
)
def test_causal_history_count_validation_rolls_back(
    tmp_path: Path, invalid_field: str, invalid_value: object
) -> None:
    engine, _, store = worker(
        tmp_path,
        store=SQLiteBackfillStore(_test_database_path(tmp_path, "invalid-count.sqlite3")),
    )
    run_id = str(engine.execute(BackfillSelection(latest=1))["run_id"])
    original = cast(dict[str, Any], store.query(run_id=run_id)["items"][0])
    invalid = {
        **original,
        "cell_identity": f"invalid-count-{invalid_field}",
        "target_draw_id": "100000013",
        "target_draw_date": "2020-01-13",
    }
    invalid["history_count"] = invalid_value
    invalid["result_identity"] = identity(
        {key: value for key, value in invalid.items() if key != "result_identity"}
    )

    with pytest.raises(ValueError, match="causal prediction input conflicts"):
        store.save(run_id, invalid)

    with sqlite3.connect(store.database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_cells WHERE cell_identity=?",
            (invalid["cell_identity"],),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_sources "
            "WHERE run_id=? AND source_identity=?",
            (run_id, f"causal-history:{invalid['cell_identity']}"),
        ).fetchone()[0] == 0


@pytest.mark.parametrize(
    ("mutation", "value", "expected_reason"),
    [
        ("history_count", 101, "CUTOFF_SOURCE_RECORD_CONFLICT"),
        ("history_count", True, "CUTOFF_INPUT_IDENTITY_CONFLICT"),
        ("history_fingerprint", "f" * 64, "CUTOFF_SOURCE_RECORD_CONFLICT"),
    ],
)
def test_prediction_cutoff_rejects_history_count_mismatch(
    tmp_path: Path, mutation: str, value: object, expected_reason: str
) -> None:
    engine, _, store = worker(
        tmp_path,
        store=SQLiteBackfillStore(_test_database_path(tmp_path, "cutoff-count-mismatch.sqlite3")),
    )
    run_id = str(engine.execute(BackfillSelection(latest=1))["run_id"])
    original = cast(dict[str, Any], store.query(run_id=run_id)["items"][0])
    payload = {**original, mutation: value}
    payload["result_identity"] = identity(
        {key: value for key, value in payload.items() if key != "result_identity"}
    )
    with sqlite3.connect(store.database) as connection:
        connection.execute(
            "UPDATE replay_backfill_cells SET result_identity=?,payload_json=? "
            "WHERE cell_identity=?",
            (
                payload["result_identity"],
                json.dumps(payload, sort_keys=True, separators=(",", ":")),
                payload["cell_identity"],
            ),
        )

    app = FastAPI()
    read_only_store = SQLiteBackfillStore(store.database, read_only=True)
    app.include_router(create_replay_backfill_router(read_only_store))
    response = cast(httpx.Client, TestClient(app)).get(
        "/api/v1/replay-backfill/predictions",
        params={
            "lottery_type": "BIG_LOTTO",
            "run_id": run_id,
            "strategy_id": "two-tickets",
            "period": "ALL",
        },
    )
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["prediction_cutoff"]["status"] == "UNTRUSTED"
    assert item["prediction_cutoff"]["reason_code"] == expected_reason
    assert item["source_history_provenance_status"] == "UNKNOWN"


def test_causal_source_conflict_rolls_back_batch(tmp_path: Path) -> None:
    engine, _, store = worker(
        tmp_path,
        store=SQLiteBackfillStore(_test_database_path(tmp_path, "source-conflict.sqlite3")),
    )
    run_id = str(engine.execute(BackfillSelection(latest=1))["run_id"])
    original = cast(dict[str, Any], store.query(run_id=run_id)["items"][0])
    original_source_identity = f"causal-history:{original['cell_identity']}"
    with sqlite3.connect(store.database) as connection:
        connection.execute(
            "UPDATE replay_backfill_sources SET source_hash=? "
            "WHERE run_id=? AND source_identity=?",
            ("f" * 64, run_id, original_source_identity),
        )

    candidate: dict[str, Any] = {
        **original,
        "cell_identity": "rollback-causal-cell",
        "target_draw_id": "100000013",
        "target_draw_date": "2020-01-13",
        "execution_status": "FAILED",
        "predicted_tickets": [],
        "hit_details": [],
        "prize_results": [],
        "combination_success": None,
        "error_reason": "synthetic source conflict rollback probe",
    }
    candidate["result_identity"] = identity(
        {key: value for key, value in candidate.items() if key != "result_identity"}
    )

    with pytest.raises(ValueError, match="causal prediction input source identity conflicts"):
        store.save_many(run_id, (candidate, original))

    with sqlite3.connect(store.database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_cells WHERE cell_identity=?",
            ("rollback-causal-cell",),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_sources "
            "WHERE run_id=? AND source_identity=?",
            (run_id, "causal-history:rollback-causal-cell"),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT source_hash FROM replay_backfill_sources "
            "WHERE run_id=? AND source_identity=?",
            (run_id, original_source_identity),
        ).fetchone()[0] == "f" * 64


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("VERIFIED", "VERIFIED"),
        ("UNKNOWN", "UNKNOWN"),
        ("UNVERIFIED", "UNVERIFIED"),
        (None, "UNKNOWN"),
    ],
)
def test_source_history_provenance_status_round_trips_to_official_readback(
    tmp_path: Path, status: str | None, expected: str
) -> None:
    database = _test_database_path(tmp_path, "provenance.sqlite3")
    engine, _, _store = worker(
        tmp_path,
        store=SQLiteBackfillStore(database),
        source_history_provenance_status=status,
    )
    summary = engine.execute(BackfillSelection(latest=1))
    run_id = str(summary["run_id"])

    read_only_store = SQLiteBackfillStore(database, read_only=True)
    persisted = cast(dict[str, Any], read_only_store.query(run_id=run_id)["items"][0])
    assert persisted["source_history_provenance_status"] == expected
    payload_without_identity = {
        key: value for key, value in persisted.items() if key != "result_identity"
    }
    assert persisted["result_identity"] == identity(payload_without_identity)

    app = FastAPI()
    app.include_router(create_replay_backfill_router(read_only_store))
    client = cast(httpx.Client, TestClient(app))
    results = client.get("/api/v1/replay-backfill/results", params={"run_id": run_id})
    assert results.status_code == 200
    assert results.json()["items"][0]["source_history_provenance_status"] == expected
    predictions = client.get(
        "/api/v1/replay-backfill/predictions",
        params={
            "lottery_type": "BIG_LOTTO",
            "run_id": run_id,
            "strategy_id": "two-tickets",
            "period": "ALL",
        },
    )
    assert predictions.status_code == 200
    assert predictions.json()["items"][0]["source_history_provenance_status"] == expected


def test_invalid_source_history_provenance_status_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="source_history_provenance_status"):
        worker(tmp_path, source_history_provenance_status="verified")


def test_legacy_result_reads_unknown_without_rewriting_or_migrating(tmp_path: Path) -> None:
    database = _test_database_path(tmp_path, "legacy-provenance.sqlite3")
    engine, _, _store = worker(tmp_path, store=SQLiteBackfillStore(database))
    run_id = str(engine.execute(BackfillSelection(latest=1))["run_id"])
    with sqlite3.connect(database) as connection:
        cell_identity, raw_payload = connection.execute(
            "SELECT cell_identity,payload_json FROM replay_backfill_cells"
        ).fetchone()
        payload = cast(dict[str, Any], json.loads(raw_payload))
        payload.pop("source_history_provenance_status")
        payload["result_identity"] = identity(
            {key: value for key, value in payload.items() if key != "result_identity"}
        )
        connection.execute(
            "UPDATE replay_backfill_cells SET result_identity=?,payload_json=? "
            "WHERE cell_identity=?",
            (
                payload["result_identity"],
                json.dumps(payload, sort_keys=True, separators=(",", ":")),
                cell_identity,
            ),
        )
        connection.execute(
            "DELETE FROM replay_backfill_sources WHERE run_id=? AND source_identity=?",
            (run_id, f"causal-history:{cell_identity}"),
        )
        schema_version = connection.execute("PRAGMA schema_version").fetchone()[0]

    read_only_store = SQLiteBackfillStore(database, read_only=True)
    result = cast(dict[str, Any], read_only_store.query(run_id=run_id)["items"][0])
    assert result["source_history_provenance_status"] == "UNKNOWN"

    app = FastAPI()
    app.include_router(create_replay_backfill_router(read_only_store))
    client = cast(httpx.Client, TestClient(app))
    results = client.get("/api/v1/replay-backfill/results", params={"run_id": run_id})
    assert results.status_code == 200
    assert results.json()["items"][0]["source_history_provenance_status"] == "UNKNOWN"
    predictions = client.get(
        "/api/v1/replay-backfill/predictions",
        params={
            "lottery_type": "BIG_LOTTO",
            "run_id": run_id,
            "strategy_id": "two-tickets",
            "period": "ALL",
        },
    )
    assert predictions.status_code == 200
    assert predictions.json()["items"][0]["source_history_provenance_status"] == "UNKNOWN"
    assert predictions.json()["items"][0]["prediction_cutoff"]["status"] == "UNKNOWN"
    assert predictions.json()["items"][0]["prediction_cutoff"]["reason_code"] == (
        "PREDICTION_INPUT_NOT_RECORDED"
    )

    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        persisted_payload = json.loads(
            connection.execute(
                "SELECT payload_json FROM replay_backfill_cells WHERE cell_identity=?",
                (cell_identity,),
            ).fetchone()[0]
        )
        assert "source_history_provenance_status" not in persisted_payload
        assert "prediction_input" not in persisted_payload
        assert connection.execute(
            "SELECT COUNT(*) FROM replay_backfill_sources "
            "WHERE run_id=? AND source_identity=?",
            (run_id, f"causal-history:{cell_identity}"),
        ).fetchone()[0] == 0
        assert connection.execute("PRAGMA schema_version").fetchone()[0] == schema_version


def test_missing_causal_source_keeps_provenance_but_cutoff_unknown(tmp_path: Path) -> None:
    database = _test_database_path(tmp_path, "missing-causal-source.sqlite3")
    engine, _, _store = worker(
        tmp_path,
        store=SQLiteBackfillStore(database),
        source_history_provenance_status="VERIFIED",
    )
    run_id = str(engine.execute(BackfillSelection(latest=1))["run_id"])
    with sqlite3.connect(database) as connection:
        connection.execute(
            "DELETE FROM replay_backfill_sources "
            "WHERE run_id=? AND source_kind='CAUSAL_HISTORY'",
            (run_id,),
        )

    app = FastAPI()
    app.include_router(create_replay_backfill_router(SQLiteBackfillStore(database, read_only=True)))
    response = cast(httpx.Client, TestClient(app)).get(
        "/api/v1/replay-backfill/predictions",
        params={
            "lottery_type": "BIG_LOTTO",
            "run_id": run_id,
            "strategy_id": "two-tickets",
            "period": "ALL",
        },
    )
    assert response.status_code == 200
    item = response.json()["items"][0]
    assert item["source_history_provenance_status"] == "VERIFIED"
    assert item["prediction_cutoff"]["status"] == "UNKNOWN"
    assert item["prediction_cutoff"]["reason_code"] == "PREDICTION_INPUT_NOT_RECORDED"


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "invalid"])
def test_predictions_api_rejects_malformed_hit_positions(tmp_path: Path, mutation: str) -> None:
    engine, _, store = worker(
        tmp_path, store=SQLiteBackfillStore(_test_database_path(tmp_path, "negative.sqlite3"))
    )
    summary = engine.execute(BackfillSelection(latest=1))
    run_id = str(summary["run_id"])
    payload = cast(dict[str, Any], store.query(run_id=run_id)["items"][0])
    hits = cast(list[dict[str, Any]], payload["hit_details"])
    if mutation == "missing":
        hits[0].pop("ticket_position")
    elif mutation == "duplicate":
        hits[1]["ticket_position"] = hits[0]["ticket_position"]
    else:
        hits[0]["ticket_position"] = 0
    payload_without_identity = {
        key: value for key, value in payload.items() if key != "result_identity"
    }
    payload["result_identity"] = identity(payload_without_identity)
    with sqlite3.connect(store.database) as connection:
        connection.execute(
            "UPDATE replay_backfill_cells SET result_identity=?,payload_json=? "
            "WHERE cell_identity=?",
            (
                payload["result_identity"],
                json.dumps(payload, sort_keys=True, separators=(",", ":")),
                payload["cell_identity"],
            ),
        )

    app = FastAPI()
    app.include_router(
        create_replay_backfill_router(SQLiteBackfillStore(store.database, read_only=True))
    )
    client = cast(httpx.Client, TestClient(app))
    response = client.get(
        "/api/v1/replay-backfill/predictions",
        params={"lottery_type": "BIG_LOTTO", "run_id": run_id, "period": "ALL"},
    )
    assert response.status_code == 200
    public_item = response.json()["items"][0]
    assert public_item["identity_status"] == "UNTRUSTED"
    assert public_item["evaluation_status"] == "UNTRUSTED"


def test_failure_isolation_retry_and_warmup_are_not_success(tmp_path: Path) -> None:
    engine, producer, store = worker(
        tmp_path, store=SQLiteBackfillStore(_test_database_path(tmp_path, "failure.sqlite3"))
    )
    producer.fail = True
    result = engine.execute(BackfillSelection(all_draws=True))
    assert result["failed_cells"] == 10
    assert result["missing_history_cells"] == 2
    assert result["valid_result_cells"] == 0
    failed_app = FastAPI()
    failed_app.include_router(
        create_replay_backfill_router(SQLiteBackfillStore(store.database, read_only=True))
    )
    failed_predictions = cast(httpx.Client, TestClient(failed_app)).get(
        "/api/v1/replay-backfill/predictions",
        params={
            "lottery_type": "BIG_LOTTO",
            "run_id": result["run_id"],
            "period": "ALL",
        },
    )
    assert failed_predictions.status_code == 200
    for item in failed_predictions.json()["items"]:
        if item["prediction_status"] != "COMPLETE":
            assert item["evaluation_status"] != "EVALUATED"
    producer.fail = False
    result = engine.execute(BackfillSelection(all_draws=True), retry_failed=True)
    assert result["valid_result_cells"] == 10
    assert result["missing_history_cells"] == 2
    assert result["coverage_percent"] < 100
    assert store.query()["total_count"] == 12


def test_generation_cannot_see_target_or_future_outcomes(tmp_path: Path) -> None:
    engine, _, store = worker(tmp_path)
    binding = engine.strategies[0]
    seen: list[str] = []

    class SpyAdapter(BigLottoReplayAdapter):
        def generate(
            self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
        ) -> tuple[ReplayTicket, ...]:
            assert all(row.sort_key < target.sort_key for row in history)
            assert target.main_numbers == (0,)
            assert target.special_number is None
            seen.append(target.draw_number)
            return super().generate(strategy, history, target)

    adapter = SpyAdapter((ReplayStrategyBinding(binding, Producer()),))
    engine = ReplayBackfill(
        adapter=adapter,
        strategies=(binding,),
        draws=engine.draws,
        source_identity="fixture",
        store=store,
        execution_version="v1",
    )
    engine.execute(BackfillSelection(latest=3))
    assert seen == [d.draw_number for d in engine.draws[-3:]]


def test_production_strategy_predictions_ignore_changed_future_outcomes(tmp_path: Path) -> None:
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    binding = next(
        b for b in bindings if b.strategy.strategy_id == "biglotto_social_wisdom_anti_popularity"
    )
    base, _, _ = worker(tmp_path)
    mutated = (
        *base.draws[:-1],
        replace(base.draws[-1], main_numbers=(11, 12, 13, 14, 15, 16), special_number=17),
    )
    outputs: list[list[Any]] = []
    for n, draws in enumerate((base.draws, mutated)):
        store = SQLiteBackfillStore(tmp_path / f"future-{n}.sqlite3")
        engine = ReplayBackfill(
            adapter=build_adapter(LotteryType.BIG_LOTTO, (binding,)),
            strategies=(binding.strategy,),
            draws=draws,
            source_identity="same-fixture",
            store=store,
            execution_version="v1",
        )
        engine.execute(BackfillSelection(latest=2))
        outputs.append([r["predicted_tickets"] for r in store.query()["items"]])
    assert outputs[0] == outputs[1]


def test_query_api_filters_pagination_status_and_read_only(tmp_path: Path) -> None:
    engine, _, store = worker(tmp_path)
    result = engine.execute(BackfillSelection(all_draws=True))
    app = FastAPI()
    app.include_router(
        create_replay_backfill_router(SQLiteBackfillStore(store.database, read_only=True))
    )
    client = cast(httpx.Client, TestClient(app))
    path = "/api/v1/replay-backfill"
    response = client.get(
        path + "/results",
        params={
            "lottery_type": "BIG_LOTTO",
            "strategy_id": "two-tickets",
            "start_date": "2020-01-03",
            "end_date": "2020-01-08",
            "limit": 2,
            "offset": 1,
            "execution_status": "COMPLETE",
        },
    )
    assert response.status_code == 200
    assert response.json()["total_count"] == 6
    assert len(response.json()["items"]) == 2
    target = response.json()["items"][0]["target_draw_id"]
    assert (
        client.get(path + "/results", params={"target_draw_id": target}).json()["total_count"] == 1
    )
    assert client.get(path + "/results", params={"limit": 201}).status_code == 422
    assert (
        client.get(path + "/results?start_date=2021-01-01&end_date=2020-01-01").status_code == 422
    )
    assert client.get(path + "/runs/" + result["run_id"]).json()["valid_result_cells"] == 10
    assert client.get(path + "/runs/missing").status_code == 404
    assert client.post(path + "/results").status_code == 405
    assert (
        client.get(path + "/results", params={"strategy_id": "' OR 1=1 --"}).json()["items"] == []
    )


def test_predictions_api_pins_requested_run_across_newer_runs(tmp_path: Path) -> None:
    engine, _, store = worker(
        tmp_path, store=SQLiteBackfillStore(_test_database_path(tmp_path, "predictions.sqlite3"))
    )
    selection = BackfillSelection(all_draws=True)
    original = engine.execute(selection)
    # A newer target-window run reuses existing COMPLETE cells instead of
    # recomputing the same logical work under a different execution identity.
    newer = engine.execute(BackfillSelection(latest=5))
    assert newer["existing_skipped_count"] == 5
    assert newer["newly_calculated_count"] == 0
    assert original["run_id"] != newer["run_id"]

    app = FastAPI()
    app.include_router(
        create_replay_backfill_router(SQLiteBackfillStore(store.database, read_only=True))
    )
    client = cast(httpx.Client, TestClient(app))
    root = "/api/v1/replay-backfill/predictions"
    params = {
        "lottery_type": "BIG_LOTTO",
        "strategy_id": "two-tickets",
        "period": "ALL",
        "limit": 5,
        "run_id": original["run_id"],
    }

    first = client.get(root, params=params)
    assert first.status_code == 200
    assert first.json()["run_id"] == original["run_id"]
    assert first.json()["total_count"] == len(engine.draws)
    assert len(first.json()["items"]) == 5
    assert first.json()["next_cursor"]

    second = client.get(root, params={**params, "cursor": first.json()["next_cursor"]})
    assert second.status_code == 200
    assert second.json()["run_id"] == original["run_id"]
    assert (
        second.json()["items"][0]["target_draw_number"]
        != first.json()["items"][-1]["target_draw_number"]
    )

    latest = client.get(
        root,
        params={key: value for key, value in params.items() if key not in {"run_id", "cursor"}},
    )
    assert latest.status_code == 200
    assert latest.json()["run_id"] == newer["run_id"]

    wrong_lottery = client.get(
        root,
        params={**params, "lottery_type": "DAILY_539"},
    )
    assert wrong_lottery.status_code == 422
    missing_run = client.get(root, params={**params, "run_id": "missing"})
    assert missing_run.status_code == 404


def test_contract_api_uses_bounded_stable_pages_and_recomputed_coverage(tmp_path: Path) -> None:
    engine, _, store = worker(tmp_path)
    engine.execute(BackfillSelection(all_draws=True))
    app = FastAPI()
    app.include_router(
        create_replay_backfill_router(SQLiteBackfillStore(store.database, read_only=True))
    )
    client = cast(httpx.Client, TestClient(app))
    root = "/api/v1/replay-backfill"

    first = client.get(root + "/strategies", params={"lottery_type": "BIG_LOTTO", "limit": 5})
    assert first.status_code == 200
    strategy_payload = first.json()
    assert len(strategy_payload["items"]) == 5
    assert strategy_payload["total_count"] > 5
    second = client.get(
        root + "/strategies",
        params={"lottery_type": "BIG_LOTTO", "limit": 5, "cursor": strategy_payload["next_cursor"]},
    )
    assert second.status_code == 200
    assert not {
        (item["strategy_id"], item["strategy_version"]) for item in strategy_payload["items"]
    }.intersection(
        (item["strategy_id"], item["strategy_version"]) for item in second.json()["items"]
    )

    response = client.get(
        root + "/predictions",
        params={"lottery_type": "BIG_LOTTO", "period": "ALL", "limit": 3},
    )
    assert response.status_code == 200
    prediction_payload = response.json()
    collected = list(prediction_payload["items"])
    while prediction_payload["next_cursor"] is not None:
        page = client.get(
            root + "/predictions",
            params={
                "lottery_type": "BIG_LOTTO",
                "period": "ALL",
                "limit": 3,
                "cursor": prediction_payload["next_cursor"],
            },
        )
        prediction_payload = page.json()
        collected.extend(prediction_payload["items"])
    assert len(collected) == prediction_payload["total_count"] == 12
    assert len({item["target_draw_number"] for item in collected}) == 12
    assert collected[-1]["predicted_tickets"][0]["ticket_position"] == 1
    assert collected[-1]["actual_main_numbers"] == list(engine.draws[-1].main_numbers)
    assert collected[-1]["training"]["training_status"] == "UNKNOWN"

    coverage = client.get(root + "/coverage", params={"lottery_type": "BIG_LOTTO"})
    assert coverage.status_code == 200
    assert coverage.json()["expected_cell_count"] == 12
    assert coverage.json()["completed_cell_count"] == 10
    assert coverage.json()["closed_cell_count"] == 2
    assert coverage.json()["missing_strategy_ids"] == ["two-tickets"]

    summary = client.get(root + "/coverage/summary", params={"lottery_type": "BIG_LOTTO"})
    assert summary.status_code == 200
    assert summary.json()["run_id"] == coverage.json()["run_id"]
    assert summary.json()["expected_cell_count"] == coverage.json()["expected_cell_count"]
    assert summary.json()["expected_target_count"] == coverage.json()["expected_target_count"]
    assert "completed_cell_count" not in summary.json()

    one_strategy = client.get(
        root + "/coverage/summary",
        params={"lottery_type": "BIG_LOTTO", "strategy_id": "two-tickets", "period": "50"},
    )
    assert one_strategy.status_code == 200
    assert one_strategy.json()["expected_strategy_count"] == 1
    assert one_strategy.json()["expected_target_count"] == 12
    assert one_strategy.json()["expected_cell_count"] == 12

    scoped_coverage = client.get(
        root + "/coverage",
        params={"lottery_type": "BIG_LOTTO", "strategy_id": "two-tickets", "period": "50"},
    )
    assert scoped_coverage.status_code == 200
    assert scoped_coverage.json()["expected_cell_count"] == 12


def test_missing_database_is_not_created_by_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing.sqlite3"
    monkeypatch.setenv("LOTTOLAB_REPLAY_BACKFILL_DB", str(missing))
    app = create_app()
    app.openapi()
    assert not missing.exists()
    response = cast(httpx.Client, TestClient(app)).get("/api/v1/replay-backfill/results")
    assert response.status_code == 503
    assert str(missing) not in response.text
    assert not missing.exists()


def test_existing_foreign_schema_and_completed_overwrite_rejected(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign.sqlite3"
    with sqlite3.connect(foreign) as connection:
        connection.execute("CREATE TABLE draws(id INTEGER)")
    engine, _, _ = worker(tmp_path, store=SQLiteBackfillStore(foreign))
    with pytest.raises(ValueError, match="standalone"):
        engine.execute(BackfillSelection(latest=2))
    with sqlite3.connect(foreign) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall() == [("draws",)]
    engine, _, store = worker(tmp_path)
    result = engine.execute(BackfillSelection(latest=2))
    row = store.query(limit=1)["items"][0]
    corrupt = {**row, "error_reason": "changed"}
    corrupt["result_identity"] = identity(
        {k: v for k, v in corrupt.items() if k != "result_identity"}
    )
    with pytest.raises(ValueError, match="CONFLICT"):
        store.save(result["run_id"], corrupt)
    assert store.query(limit=1)["items"][0] == row


def test_legacy_backfill_schema_migrates_without_losing_cells(tmp_path: Path) -> None:
    database = tmp_path / "legacy-replay.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            """
            CREATE TABLE replay_backfill_schema (
                version INTEGER PRIMARY KEY CHECK(version = 1), checksum TEXT NOT NULL
            );
            CREATE TABLE replay_backfill_runs (
                run_id TEXT PRIMARY KEY, manifest_json TEXT NOT NULL,
                expected_cells INTEGER NOT NULL CHECK(expected_cells > 0),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            );
            CREATE TABLE replay_backfill_cells (
                cell_identity TEXT PRIMARY KEY,
                lottery_type TEXT NOT NULL, strategy_id TEXT NOT NULL,
                strategy_version TEXT NOT NULL,
                execution_version TEXT NOT NULL, dataset_identity TEXT NOT NULL,
                target_draw_id TEXT NOT NULL, target_draw_date TEXT NOT NULL,
                execution_status TEXT NOT NULL CHECK(execution_status IN
                    ('COMPLETE','FAILED','NOT_ELIGIBLE','TYPED_CLOSURE','MISSING','PARTIAL')),
                result_identity TEXT NOT NULL, payload_json TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 1 CHECK(attempts > 0),
                UNIQUE(lottery_type,strategy_id,strategy_version,execution_version,dataset_identity,target_draw_id)
            );
            CREATE TABLE replay_backfill_run_cells (
                run_id TEXT NOT NULL REFERENCES replay_backfill_runs(run_id),
                cell_identity TEXT NOT NULL REFERENCES replay_backfill_cells(cell_identity),
                PRIMARY KEY(run_id,cell_identity)
            );
            CREATE INDEX replay_backfill_filter ON replay_backfill_cells
                (lottery_type,strategy_id,target_draw_date,target_draw_id);
            CREATE INDEX replay_backfill_status ON replay_backfill_cells(execution_status);
            """
        )
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES(1,?)",
            ("87659eafeb6be707bf711e0951cf9695bfce30748ddc218213c5cb799f33f16c",),
        )
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES(?,?,?)",
            ("old-run", "{}", 1),
        )
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "old-cell",
                "BIG_LOTTO",
                "approved-strategy",
                "v1",
                "old-execution",
                "old-dataset",
                "100000001",
                "2020-01-01",
                "COMPLETE",
                "old-result",
                "{}",
                1,
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells VALUES(?,?)", ("old-run", "old-cell")
        )

    SQLiteBackfillStore(database).prepare(
        {
            "run_id": "new-run",
            "expected_cells": 1,
            "lottery_type": "BIG_LOTTO",
            "dataset_identity": "new-dataset",
            "strategies": [],
            "targets": [],
        }
    )

    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT version,checksum FROM replay_backfill_schema"
        ).fetchone() == (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        assert connection.execute(
            "SELECT cell_identity,strategy_id,strategy_version,target_draw_id,attempts "
            "FROM replay_backfill_cells"
        ).fetchall() == [("old-cell", "approved-strategy", "v1", "100000001", 1)]
        assert connection.execute(
            "SELECT run_id,cell_identity FROM replay_backfill_run_cells"
        ).fetchall() == [("old-run", "old-cell")]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("lottery", list(LotteryType))
def test_inventory_accounts_for_native_and_current_catalog(lottery: LotteryType) -> None:
    bindings, accounts = native_strategy_inventory(lottery)
    assert bindings
    assert not [a for a in accounts.values() if a["status"] == "BLOCKED"]
    assert {b.strategy.strategy_id for b in bindings} == {
        sid for sid, account in accounts.items() if account["status"] == "EXECUTABLE"
    }
    for binding in bindings:
        assert binding.strategy.native_ticket_count > 0


def test_cli_default_target_respects_writable_registry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse_unregistered_target(database: Path) -> None:
        raise PermissionError("target is not registered in writable_databases")

    monkeypatch.setattr(
        replay_backfill_cli, "require_project_database_write_ready", refuse_unregistered_target
    )
    assert main(
        [
            "--lottery-type",
            "BIG_LOTTO",
            "--latest",
            "1500",
            "--strategy-id",
            "legacy_biglotto__optimize_moderate_selection__7e2c3a0ab92f",
        ]
    ) == 1
    assert "writable_databases" in capsys.readouterr().err
    assert main(["--schema"]) == 0
    assert "UNIQUE" in capsys.readouterr().out


def test_cli_full_source_worker_storage_chain(
    tmp_path: Path,
    test_only_external_database_root: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paths = resolve_local_data_paths(environ={"LOTTOLAB_DATA_DIR": str(tmp_path / "draw-source")})
    document = parse_draw_csv(
        "lottery_type,draw_number,draw_date,main_numbers,special_numbers,source\n"
        + "\n".join(
            f"BIG_LOTTO,{100000001 + n},2020-01-{n + 1:02d},1|2|3|4|5|6,7,synthetic"
            for n in range(12)
        )
        + "\n",
        filename="synthetic.csv",
    )
    assert document.is_valid
    SQLiteDrawDataRepository(paths).apply_valid_import(document)
    source_digest = hashlib.sha256(paths.database.read_bytes()).hexdigest()
    output = test_only_external_database_root / "cli-results.sqlite3"
    args = [
        "--lottery-type",
        "BIG_LOTTO",
        "--source-database",
        str(paths.database),
        "--database",
        str(output),
        "--strategy-id",
        "biglotto_social_wisdom_anti_popularity",
        "--latest",
        "5",
        "--batch-size",
        "2",
    ]
    assert (
        main(
            [*args, "--max-cells", "2"],
            test_only_external_database_root=test_only_external_database_root,
        )
        == 2
    )
    partial_output = capsys.readouterr()
    assert json.loads(partial_output.out)["valid_result_cells"] == 2
    assert main(args, test_only_external_database_root=test_only_external_database_root) == 0
    completed_output = capsys.readouterr()
    completed = json.loads(completed_output.out)
    assert completed["valid_result_cells"] == 5
    assert completed["newly_calculated_count"] == 3
    assert "已存在跳過 2、新算 3、失敗 0" in completed_output.err
    assert SQLiteBackfillStore(output, read_only=True).query()["total_count"] == 5
    assert hashlib.sha256(paths.database.read_bytes()).hexdigest() == source_digest


def _source_database_for_provenance(tmp_path: Path) -> Path:
    paths = resolve_local_data_paths(
        environ={"LOTTOLAB_DATA_DIR": str(tmp_path / "provenance-source")}
    )
    document = parse_draw_csv(
        "lottery_type,draw_number,draw_date,main_numbers,special_numbers,source\n"
        + "\n".join(
            f"BIG_LOTTO,{100000001 + n},2020-01-{n + 1:02d},1|2|3|4|5|6,7,synthetic"
            for n in range(12)
        )
        + "\n",
        filename="synthetic.csv",
    )
    assert document.is_valid
    SQLiteDrawDataRepository(paths).apply_valid_import(document)
    return paths.database


def _run_provenance_cli(
    source_database: Path,
    output_database: Path,
    test_only_external_database_root: Path,
) -> int:
    return main(
        [
            "--lottery-type",
            "BIG_LOTTO",
            "--source-database",
            str(source_database),
            "--database",
            str(output_database),
            "--strategy-id",
            "biglotto_social_wisdom_anti_popularity",
            "--latest",
            "1",
        ],
        test_only_external_database_root=test_only_external_database_root,
    )


def test_cli_verified_source_history_provenance_is_saved_and_read_back(
    tmp_path: Path,
    test_only_external_database_root: Path,
) -> None:
    source_database = _source_database_for_provenance(tmp_path)
    source_database_sha256 = hashlib.sha256(source_database.read_bytes()).hexdigest()
    output_database = test_only_external_database_root / "verified-provenance.sqlite3"
    assert (
        _run_provenance_cli(source_database, output_database, test_only_external_database_root) == 0
    )

    store = SQLiteBackfillStore(output_database, read_only=True)
    run_id = store.latest_run_id(LotteryType.BIG_LOTTO.value)
    assert run_id is not None
    manifest = store.run_manifest(run_id)
    provenance = manifest["strategy_sources"]["biglotto_social_wisdom_anti_popularity"][
        "source_history_provenance"
    ]
    assert provenance["rule_name"] == "RULE_B_RECORD_HASH_V1"
    assert provenance["status"] == "VERIFIED"
    assert provenance["checked_record_count"] == 12
    assert provenance["hash_mismatch_count"] == 0
    assert provenance["missing_field_record_count"] == 0
    assert provenance["source_database_sha256"] == source_database_sha256
    result = store.query(run_id=run_id)["items"][0]
    assert result["source_history_provenance_status"] == "VERIFIED"

    app = FastAPI()
    app.include_router(create_replay_backfill_router(store))
    with cast(httpx.Client, TestClient(app)) as client:
        results = client.get("/api/v1/replay-backfill/results", params={"run_id": run_id})
        predictions = client.get(
            "/api/v1/replay-backfill/predictions",
            params={
                "lottery_type": cast(str, LotteryType.BIG_LOTTO.value),
                "run_id": run_id,
                "strategy_id": "biglotto_social_wisdom_anti_popularity",
                "period": "ALL",
            },
        )
    assert results.status_code == 200
    assert results.json()["items"][0]["source_history_provenance_status"] == "VERIFIED"
    assert predictions.status_code == 200
    assert predictions.json()["items"][0]["source_history_provenance_status"] == "VERIFIED"


def test_cli_hash_mismatch_marks_source_history_unverified(
    tmp_path: Path,
    test_only_external_database_root: Path,
) -> None:
    source_database = _source_database_for_provenance(tmp_path)
    with sqlite3.connect(source_database) as connection:
        connection.execute(
            "UPDATE draws SET main_numbers_json=? WHERE lottery_type=? AND draw_number=?",
            ("[1,2,3,4,5,8]", LotteryType.BIG_LOTTO.value, "100000001"),
        )
    output_database = test_only_external_database_root / "mismatched-provenance.sqlite3"
    assert (
        _run_provenance_cli(source_database, output_database, test_only_external_database_root) == 0
    )

    store = SQLiteBackfillStore(output_database, read_only=True)
    run_id = store.latest_run_id(LotteryType.BIG_LOTTO.value)
    assert run_id is not None
    manifest = store.run_manifest(run_id)
    provenance = manifest["strategy_sources"]["biglotto_social_wisdom_anti_popularity"][
        "source_history_provenance"
    ]
    assert provenance["status"] == "UNVERIFIED"
    assert provenance["checked_record_count"] == 12
    assert provenance["hash_mismatch_count"] == 1
    assert provenance["missing_field_record_count"] == 0
    assert store.query(run_id=run_id)["items"][0]["source_history_provenance_status"] == (
        "UNVERIFIED"
    )


def test_cli_missing_source_reference_makes_history_unknown(
    tmp_path: Path,
    test_only_external_database_root: Path,
) -> None:
    source_database = _source_database_for_provenance(tmp_path)
    with sqlite3.connect(source_database) as connection:
        connection.execute(
            "UPDATE draws SET source_reference=NULL WHERE lottery_type=? AND draw_number=?",
            (LotteryType.BIG_LOTTO.value, "100000001"),
        )
    output_database = test_only_external_database_root / "missing-reference-provenance.sqlite3"
    assert (
        _run_provenance_cli(source_database, output_database, test_only_external_database_root) == 0
    )

    store = SQLiteBackfillStore(output_database, read_only=True)
    run_id = store.latest_run_id(LotteryType.BIG_LOTTO.value)
    assert run_id is not None
    manifest = store.run_manifest(run_id)
    provenance = manifest["strategy_sources"]["biglotto_social_wisdom_anti_popularity"][
        "source_history_provenance"
    ]
    assert provenance["status"] == "UNKNOWN"
    assert provenance["checked_record_count"] == 12
    assert provenance["hash_mismatch_count"] == 0
    assert provenance["missing_field_record_count"] == 1
    assert store.query(run_id=run_id)["items"][0]["source_history_provenance_status"] == ("UNKNOWN")


def test_resume_empty_initialization_and_reject_unsafe_paths(tmp_path: Path) -> None:
    empty = tmp_path / "empty.sqlite3"
    empty.touch(mode=0o600)
    engine, _, _ = worker(tmp_path, store=SQLiteBackfillStore(empty))
    assert engine.execute(BackfillSelection(latest=2))["valid_result_cells"] == 2
    linked = tmp_path / "linked.sqlite3"
    linked.symlink_to(empty)
    engine, _, _ = worker(tmp_path, store=SQLiteBackfillStore(linked))
    with pytest.raises(ValueError, match="symlinks"):
        engine.execute(BackfillSelection(latest=2))
    engine, _, _ = worker(tmp_path, store=SQLiteBackfillStore(Path("relative.sqlite3")))
    with pytest.raises(ValueError, match="absolute"):
        engine.execute(BackfillSelection(latest=2))


def test_registry_default_and_allowed_explicit_backfill_targets(
    test_only_external_database_root: Path,
) -> None:
    registered = Path(project_database_environment({})["LOTTOLAB_REPLAY_BACKFILL_DB"])
    assert registered == (
        project_database_paths.PROJECT_ROOT / "data" / "databases" / "replay-backfill.sqlite3"
    )
    assert replay_backfill_cli.resolve_output_database(None) == registered
    assert replay_backfill_cli.resolve_output_database(registered) == registered
    scratch = (
        canonical_project_root()
        / ".task-data"
        / "_scratch"
        / "replay-backfill-stage"
        / "stage.sqlite3"
    )
    assert replay_backfill_cli.resolve_output_database(scratch) == scratch
    test_database = test_only_external_database_root / "pytest-only.sqlite3"
    assert (
        replay_backfill_cli.resolve_output_database(
            test_database,
            test_only_external_database_root=test_only_external_database_root,
        )
        == test_database
    )


@pytest.mark.parametrize(
    "relative_path",
    [
        "data/databases/legacy/old.sqlite3",
        "data/databases/backups/backup.sqlite3",
        "data/databases/imported/import.sqlite3",
        "data/replay/reference/reference.sqlite3",
        "data/replay/active/active.sqlite3",
        ".task-data/receipt.sqlite3",
    ],
)
def test_rejects_protected_project_targets(relative_path: str) -> None:
    target = canonical_project_root() / relative_path
    with pytest.raises(ValueError):
        replay_backfill_cli.resolve_output_database(target)


def test_rejects_library_and_project_external_targets(tmp_path: Path) -> None:
    library_target = (
        Path.home() / "Library" / "Application Support" / "LottoLab" / "backfill.sqlite3"
    )
    with pytest.raises(ValueError):
        replay_backfill_cli.resolve_output_database(library_target)
    with pytest.raises(ValueError):
        replay_backfill_cli.resolve_output_database(tmp_path / "outside.sqlite3")


def test_normal_cli_call_rejects_external_database_and_hides_test_injection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        main(
            [
                "--lottery-type",
                "BIG_LOTTO",
                "--database",
                str(tmp_path / "outside.sqlite3"),
                "--strategy-id",
                "biglotto_social_wisdom_anti_popularity",
                "--latest",
                "1",
            ]
        )
        == 1
    )
    assert "explicit database must be" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["--help"])
    help_text = capsys.readouterr().out
    assert "LOTTOLAB_REPLAY_BACKFILL_DB" in help_text
    assert "test_only_external_database_root" not in help_text


def test_main_cli_registers_replay_backfill_command() -> None:
    result = CliRunner().invoke(app, ["replay-backfill", "--schema"])
    assert result.exit_code == 0, result.output
    assert "UNIQUE" in result.output


def _create_empty_backfill_database(database: Path) -> None:
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )


def _replay_table_counts(database: Path) -> dict[str, int]:
    tables = (
        "replay_backfill_runs",
        "replay_backfill_targets",
        "replay_backfill_strategy_inventory",
        "replay_backfill_sources",
        "replay_backfill_cells",
        "replay_backfill_run_cells",
        "replay_backfill_tickets",
        "replay_backfill_training",
    )
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
        return {
            table: int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            for table in tables
        }


def _create_two_run_stage(test_only_root: Path) -> Path:
    source = test_only_root / "multi-run-stage.sqlite3"
    store = SQLiteBackfillStore(source)
    for run_index, target_count in ((1, 2), (2, 3)):
        draws = tuple(
            ReplayDraw(
                LotteryType.BIG_LOTTO,
                str(run_index * 100000000 + 100000001 + n),
                date(2020, 1, 1) + timedelta(days=n),
                (1, 2, 3, 4, 5, 6),
                7,
            )
            for n in range(12)
        )
        engine, _, _ = worker(test_only_root, draws=draws, store=store)
        engine.source_identity = f"synthetic-source-{run_index}"
        engine.source_hash = hashlib.sha256(f"source-{run_index}".encode()).hexdigest()
        engine.dataset_identity = hashlib.sha256(f"dataset-{run_index}".encode()).hexdigest()
        engine.execution_version = f"synthetic-execution-{run_index}"
        engine.execute(BackfillSelection(latest=target_count))
    return source


def _export_test_stage_manifest(
    source: Path,
    test_only_root: Path,
    *,
    capsys: pytest.CaptureFixture[str],
) -> Path:
    manifest = source.parent / "MERGE_PENDING.json"
    result = main(
        [
            "export-stage-manifest",
            "--source",
            str(source),
            "--task-id",
            "SYNTHETIC_STAGE_MANIFEST_TEST",
            "--store-commit",
            "a" * 40,
            "--created-at",
            "2026-12-05T00:00:00Z",
        ],
        test_only_external_database_root=test_only_root,
    )
    captured = capsys.readouterr()
    assert result == 0, captured.err
    json.loads(captured.out)
    return manifest


@pytest.mark.synthetic
def test_export_and_import_stage_manifest_binds_each_run_and_reads_back(
    test_only_external_database_root: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _create_two_run_stage(test_only_external_database_root)
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest_path = _export_test_stage_manifest(
        source, test_only_external_database_root, capsys=capsys
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 2
    assert manifest["db_sha256"] == source_hash
    assert len(manifest["runs"]) == 2
    runs = {record["execution_version"]: record for record in manifest["runs"]}
    first = runs["synthetic-execution-1"]
    second = runs["synthetic-execution-2"]
    assert first["run_id"] != second["run_id"]
    assert first["target_draw_range"]["target_count"] == 2
    assert second["target_draw_range"]["target_count"] == 3
    assert first["source_identity"] != second["source_identity"]
    assert first["source_hash"] != second["source_hash"]
    assert first["dataset_identity"] != second["dataset_identity"]
    assert first["expected_counts"] == {"cells": 2, "strategies": 1, "targets": 2}
    assert first["observed_counts"]["cells"] == 2
    assert second["observed_counts"]["cells"] == 3

    target = test_only_external_database_root / "multi-run-target.sqlite3"
    _create_empty_backfill_database(target)
    result = main(
        [
            "import-stage",
            "--source",
            str(source),
            "--database",
            str(target),
            "--manifest",
            str(manifest_path),
        ],
        test_only_external_database_root=test_only_external_database_root,
    )
    captured = capsys.readouterr()
    assert result == 0, captured.err
    imported = json.loads(captured.out)
    assert imported["validated_stage_manifest_version"] == 2
    assert imported["added_rows"]["replay_backfill_runs"] == 2
    assert imported["added_rows"]["replay_backfill_cells"] == 5
    assert _replay_table_counts(target)["replay_backfill_runs"] == 2
    assert _replay_table_counts(target)["replay_backfill_cells"] == 5
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash


@pytest.mark.synthetic
def test_import_stage_rejects_multi_run_stage_without_manifest_before_write(
    test_only_external_database_root: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = _create_two_run_stage(test_only_external_database_root)
    target = test_only_external_database_root / "unmapped-multi-run-target.sqlite3"
    _create_empty_backfill_database(target)
    before = _replay_table_counts(target)

    result = main(
        [
            "import-stage",
            "--source",
            str(source),
            "--database",
            str(target),
        ],
        test_only_external_database_root=test_only_external_database_root,
    )
    assert result == 1
    assert "requires a versioned per-run MERGE_PENDING manifest" in capsys.readouterr().err
    assert _replay_table_counts(target) == before


@pytest.mark.synthetic
@pytest.mark.parametrize(
    "mutation", ["missing_run", "duplicate_run", "source_hash", "observed_count"]
)
def test_import_stage_rejects_incomplete_or_inconsistent_per_run_mapping_before_write(
    test_only_external_database_root: Path,
    capsys: pytest.CaptureFixture[str],
    mutation: str,
) -> None:
    source = _create_two_run_stage(test_only_external_database_root)
    manifest_path = _export_test_stage_manifest(
        source, test_only_external_database_root, capsys=capsys
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if mutation == "missing_run":
        manifest["runs"].pop()
    elif mutation == "duplicate_run":
        manifest["runs"][1] = manifest["runs"][0]
    elif mutation == "source_hash":
        manifest["runs"][1]["source_hash"] = "f" * 64
    else:
        manifest["runs"][1]["observed_counts"]["cells"] += 1
    manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    target = test_only_external_database_root / f"invalid-{mutation}-target.sqlite3"
    _create_empty_backfill_database(target)
    before = _replay_table_counts(target)

    result = main(
        [
            "import-stage",
            "--source",
            str(source),
            "--database",
            str(target),
            "--manifest",
            str(manifest_path),
        ],
        test_only_external_database_root=test_only_external_database_root,
    )
    assert result == 1
    assert "stage manifest" in capsys.readouterr().err
    assert _replay_table_counts(target) == before


@pytest.mark.synthetic
def test_import_stage_accepts_legacy_single_run_manifest(
    test_only_external_database_root: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = test_only_external_database_root / "legacy-stage.sqlite3"
    engine, _, _ = worker(
        test_only_external_database_root,
        store=SQLiteBackfillStore(source),
    )
    engine.execute(BackfillSelection(latest=2))
    manifest_path = _export_test_stage_manifest(
        source, test_only_external_database_root, capsys=capsys
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("manifest_version")
    manifest.pop("runs")
    manifest.pop("schema_checksum")
    manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    target = test_only_external_database_root / "legacy-target.sqlite3"
    _create_empty_backfill_database(target)

    result = main(
        [
            "import-stage",
            "--source",
            str(source),
            "--database",
            str(target),
            "--manifest",
            str(manifest_path),
        ],
        test_only_external_database_root=test_only_external_database_root,
    )
    captured = capsys.readouterr()
    assert result == 0, captured.err
    imported = json.loads(captured.out)
    assert imported["validated_stage_manifest_version"] is None
    assert imported["added_rows"]["replay_backfill_runs"] == 1
    assert imported["added_rows"]["replay_backfill_cells"] == 2


@pytest.mark.synthetic
def test_import_stage_merges_read_only_and_duplicate_import_is_idempotent(
    test_only_external_database_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = test_only_external_database_root / "stage.sqlite3"
    engine, _, _ = worker(test_only_external_database_root, store=SQLiteBackfillStore(source))
    engine.execute(BackfillSelection(latest=3))
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    target = test_only_external_database_root / "target.sqlite3"
    _create_empty_backfill_database(target)

    args = ["import-stage", "--source", str(source), "--database", str(target)]
    assert main(args, test_only_external_database_root=test_only_external_database_root) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["schema_version"] == SCHEMA_VERSION
    assert first["added_rows"]["replay_backfill_runs"] == 1
    assert first["added_rows"]["replay_backfill_cells"] == 3
    assert first["target_after_rows"]["replay_backfill_tickets"] > 0
    assert first["source_rows"] == first["target_after_rows"]
    counts_after_first = _replay_table_counts(target)

    assert main(args, test_only_external_database_root=test_only_external_database_root) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["added_total"] == 0
    assert second["skipped_total"] > 0
    assert second["target_before_rows"] == second["target_after_rows"]
    assert _replay_table_counts(target) == counts_after_first
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash


@pytest.mark.synthetic
def test_import_stage_rejects_schema_version_mismatch_before_writing(
    test_only_external_database_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = test_only_external_database_root / "wrong-version.sqlite3"
    _create_empty_backfill_database(source)
    with sqlite3.connect(source) as connection:
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute("UPDATE replay_backfill_schema SET version=?", (SCHEMA_VERSION - 1,))
    target = test_only_external_database_root / "target.sqlite3"
    _create_empty_backfill_database(target)

    assert (
        main(
            ["import-stage", "--source", str(source), "--database", str(target)],
            test_only_external_database_root=test_only_external_database_root,
        )
        == 1
    )
    assert "schema version or checksum" in capsys.readouterr().err
    assert _replay_table_counts(target) == {key: 0 for key in _replay_table_counts(target)}


_IMPORT_STAGE_TABLES_FOR_CONFLICT_TESTS = (
    "replay_backfill_runs",
    "replay_backfill_targets",
    "replay_backfill_strategy_inventory",
    "replay_backfill_sources",
    "replay_backfill_cells",
    "replay_backfill_run_cells",
    "replay_backfill_tickets",
    "replay_backfill_training",
)


def _make_test_only_stage_and_target(test_only_root: Path) -> tuple[Path, Path]:
    source = test_only_root / "stage-test-only.sqlite3"
    engine, _, _ = worker(test_only_root, store=SQLiteBackfillStore(source))
    engine.execute(BackfillSelection(latest=3))
    with sqlite3.connect(source) as connection:
        run_row = connection.execute(
            "SELECT run_id,manifest_json FROM replay_backfill_runs"
        ).fetchone()
        assert run_row is not None
        manifest = json.loads(str(run_row[1]))
        manifest["synthetic_scope"] = "TEST_ONLY"
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=? WHERE run_id=?",
            (json.dumps(manifest, sort_keys=True, separators=(",", ":")), run_row[0]),
        )
    target = test_only_root / "target-test-only.sqlite3"
    target.write_bytes(source.read_bytes())
    return source, target


def _import_stage_snapshot(database: Path) -> dict[str, tuple[tuple[Any, ...], ...]]:
    with sqlite3.connect(database) as connection:
        return {
            table: tuple(
                tuple(row) for row in connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
            )
            for table in _IMPORT_STAGE_TABLES_FOR_CONFLICT_TESTS
        }


def _give_stage_a_new_test_run_id(database: Path) -> None:
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        run_row = connection.execute(
            "SELECT run_id,manifest_json FROM replay_backfill_runs"
        ).fetchone()
        assert run_row is not None
        old_run_id = str(run_row[0])
        new_run_id = f"TEST_ONLY_SECOND_RUN:{old_run_id}"
        manifest = json.loads(str(run_row[1]))
        manifest["synthetic_run"] = "TEST_ONLY_SECOND_RUN"
        manifest["run_id"] = new_run_id
        connection.execute(
            "UPDATE replay_backfill_runs SET run_id=?,manifest_json=? WHERE run_id=?",
            (
                new_run_id,
                json.dumps(manifest, sort_keys=True, separators=(",", ":")),
                old_run_id,
            ),
        )
        for table in (
            "replay_backfill_targets",
            "replay_backfill_strategy_inventory",
            "replay_backfill_sources",
            "replay_backfill_run_cells",
        ):
            connection.execute(
                f'UPDATE "{table}" SET run_id=? WHERE run_id=?',
                (new_run_id, old_run_id),
            )


def _mutate_stage_cell_for_test_conflict(database: Path, field: str) -> None:
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT cell_identity,result_identity,execution_status,payload_json "
            "FROM replay_backfill_cells ORDER BY cell_identity LIMIT 1"
        ).fetchone()
        assert row is not None
        cell_identity = str(row[0])
        if field == "result_identity":
            connection.execute(
                "UPDATE replay_backfill_cells SET result_identity=? WHERE cell_identity=?",
                ("TEST_ONLY_DIFFERENT_RESULT_IDENTITY", cell_identity),
            )
        elif field == "payload_json":
            payload = json.loads(str(row[3]))
            payload["synthetic_conflict"] = "TEST_ONLY_DIFFERENT_PAYLOAD"
            connection.execute(
                "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")), cell_identity),
            )
        elif field == "execution_status":
            status = "FAILED" if str(row[2]) != "FAILED" else "COMPLETE"
            connection.execute(
                "UPDATE replay_backfill_cells SET execution_status=? WHERE cell_identity=?",
                (status, cell_identity),
            )
        else:
            raise AssertionError(f"unsupported synthetic conflict field: {field}")


def _ensure_test_only_training_row(database: Path) -> None:
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT cell_identity FROM replay_backfill_cells ORDER BY cell_identity LIMIT 1"
        ).fetchone()
        assert row is not None
        cell_identity = str(row[0])
        connection.execute(
            "INSERT OR IGNORE INTO replay_backfill_training "
            "(cell_identity,training_status,model_version,training_cutoff,training_artifact_id,"
            "input_source_hash,trainer_identity,training_artifact_hash) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (cell_identity, "TEST_ONLY", None, None, None, None, None, None),
        )


@pytest.mark.synthetic
def test_import_stage_reuses_matching_result_with_remapped_cell_identity_and_is_idempotent(
    test_only_external_database_root: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source, target = _make_test_only_stage_and_target(test_only_external_database_root)
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        row = connection.execute(
            "SELECT cell_identity FROM replay_backfill_cells ORDER BY cell_identity LIMIT 1"
        ).fetchone()
        assert row is not None
        source_identity = str(row[0])
        target_identity = f"TEST_ONLY_TARGET_IDENTITY:{source_identity}"
        connection.execute(
            "UPDATE replay_backfill_cells SET cell_identity=? WHERE cell_identity=?",
            (target_identity, source_identity),
        )
        for table in (
            "replay_backfill_run_cells",
            "replay_backfill_tickets",
            "replay_backfill_training",
        ):
            connection.execute(
                f'UPDATE "{table}" SET cell_identity=? WHERE cell_identity=?',
                (target_identity, source_identity),
            )
    before = _import_stage_snapshot(target)
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    args = ["import-stage", "--source", str(source), "--database", str(target)]

    assert (
        main(
            args,
            test_only_external_database_root=test_only_external_database_root,
        )
        == 0
    )
    first = json.loads(capsys.readouterr().out)
    assert first["added_total"] == 0
    assert first["target_before_rows"] == first["target_after_rows"]
    assert _import_stage_snapshot(target) == before
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash
    with sqlite3.connect(target) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM replay_backfill_run_cells WHERE cell_identity=?",
                (target_identity,),
            ).fetchone()
            is not None
        )
        assert (
            connection.execute(
                "SELECT 1 FROM replay_backfill_cells WHERE cell_identity=?",
                (source_identity,),
            ).fetchone()
            is None
        )

    assert (
        main(
            args,
            test_only_external_database_root=test_only_external_database_root,
        )
        == 0
    )
    second = json.loads(capsys.readouterr().out)
    assert second["added_total"] == 0
    assert second["target_before_rows"] == second["target_after_rows"]
    assert _import_stage_snapshot(target) == before
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash


@pytest.mark.parametrize("field", ["result_identity", "payload_json", "execution_status"])
@pytest.mark.synthetic
def test_import_stage_rejects_cell_result_conflicts_and_rolls_back_new_run(
    test_only_external_database_root: Path,
    capsys: pytest.CaptureFixture[str],
    field: str,
) -> None:
    source, target = _make_test_only_stage_and_target(test_only_external_database_root)
    _give_stage_a_new_test_run_id(source)
    _mutate_stage_cell_for_test_conflict(source, field)
    manifest_path = _export_test_stage_manifest(
        source, test_only_external_database_root, capsys=capsys
    )
    before = _import_stage_snapshot(target)
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    args = [
        "import-stage",
        "--source",
        str(source),
        "--database",
        str(target),
        "--manifest",
        str(manifest_path),
    ]

    assert (
        main(
            args,
            test_only_external_database_root=test_only_external_database_root,
        )
        == 1
    )
    assert "stage cell conflicts with an existing natural key" in capsys.readouterr().err
    assert _import_stage_snapshot(target) == before
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash
    with sqlite3.connect(target) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM replay_backfill_runs WHERE run_id LIKE 'TEST_ONLY_SECOND_RUN:%'"
            ).fetchone()
            is None
        )
        assert (
            connection.execute(
                "SELECT 1 FROM replay_backfill_run_cells WHERE run_id LIKE 'TEST_ONLY_SECOND_RUN:%'"
            ).fetchone()
            is None
        )


@pytest.mark.parametrize("table", ["replay_backfill_tickets", "replay_backfill_training"])
@pytest.mark.synthetic
def test_import_stage_rejects_conflicting_child_rows_and_rolls_back(
    test_only_external_database_root: Path,
    capsys: pytest.CaptureFixture[str],
    table: str,
) -> None:
    source, target = _make_test_only_stage_and_target(test_only_external_database_root)
    _give_stage_a_new_test_run_id(source)
    if table == "replay_backfill_training":
        _ensure_test_only_training_row(source)
        _ensure_test_only_training_row(target)
    manifest_path = _export_test_stage_manifest(
        source, test_only_external_database_root, capsys=capsys
    )
    with sqlite3.connect(target) as connection:
        if table == "replay_backfill_tickets":
            connection.execute(
                "UPDATE replay_backfill_tickets SET prize_tier='TEST_ONLY_CHILD_CONFLICT' "
                "WHERE rowid=(SELECT rowid FROM replay_backfill_tickets ORDER BY rowid LIMIT 1)"
            )
        else:
            connection.execute(
                "UPDATE replay_backfill_training SET training_artifact_hash=? "
                "WHERE rowid=(SELECT rowid FROM replay_backfill_training ORDER BY rowid LIMIT 1)",
                ("TEST_ONLY_CHILD_CONFLICT",),
            )
    before = _import_stage_snapshot(target)
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    args = [
        "import-stage",
        "--source",
        str(source),
        "--database",
        str(target),
        "--manifest",
        str(manifest_path),
    ]

    assert (
        main(
            args,
            test_only_external_database_root=test_only_external_database_root,
        )
        == 1
    )
    assert f"stage row conflicts with an existing identity: {table}" in capsys.readouterr().err
    assert _import_stage_snapshot(target) == before
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash
    with sqlite3.connect(target) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM replay_backfill_runs WHERE run_id LIKE 'TEST_ONLY_SECOND_RUN:%'"
            ).fetchone()
            is None
        )
        assert (
            connection.execute(
                "SELECT 1 FROM replay_backfill_run_cells WHERE run_id LIKE 'TEST_ONLY_SECOND_RUN:%'"
            ).fetchone()
            is None
        )


@pytest.mark.synthetic
def test_import_stage_rejects_conflicting_manifest_and_rolls_back(
    test_only_external_database_root: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source, target = _make_test_only_stage_and_target(test_only_external_database_root)
    with sqlite3.connect(target) as connection:
        connection.execute(
            "UPDATE replay_backfill_runs SET manifest_json=?",
            (json.dumps({"synthetic_scope": "TEST_ONLY_TARGET_CONFLICT"}),),
        )
    before = _import_stage_snapshot(target)
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    args = ["import-stage", "--source", str(source), "--database", str(target)]

    assert (
        main(
            args,
            test_only_external_database_root=test_only_external_database_root,
        )
        == 1
    )
    assert "stage run ID conflicts with an existing target manifest" in capsys.readouterr().err
    assert _import_stage_snapshot(target) == before
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash


def test_replay_backfill_strategies_api_includes_k30_geometry_and_random(
    tmp_path: Path,
) -> None:
    engine, _, store = worker(
        tmp_path,
        store=SQLiteBackfillStore(_test_database_path(tmp_path, "k30-zone-strategies.sqlite3")),
    )
    engine.execute(BackfillSelection(all_draws=True))
    app = FastAPI()
    app.include_router(
        create_replay_backfill_router(SQLiteBackfillStore(store.database, read_only=True))
    )
    client = cast(httpx.Client, TestClient(app))

    expected_static_rows = (
        (
            "research_biglotto__zone_momentum_complete_v1",
            "v1",
            "Zone Momentum Complete",
        ),
        (
            "evolution_h12_k30_geometry_completion",
            "v0.1",
            "K30 Geometry (歷史研究策略)",
        ),
        (
            "evolution_h12_k30_matched_random_completion",
            "v0.1",
            "K30 Matched Random (隨機補票對照組)",
        ),
    )
    for strategy_id, strategy_version, display_name in expected_static_rows:
        resp = client.get(
            "/api/v1/replay-backfill/strategies",
            params={"lottery_type": "BIG_LOTTO", "q": strategy_id},
        )
        assert resp.status_code == 200
        items = resp.json()["items"]
        is_zone_successor = strategy_id == "research_biglotto__zone_momentum_complete_v1"
        expected = {(strategy_id, strategy_version)}
        if is_zone_successor:
            expected.add((strategy_id + "_layout", strategy_version + "+layout_v1"))
        assert len(items) == len(expected)
        assert {(row["strategy_id"], row["strategy_version"]) for row in items} == expected
        item = next(row for row in items if row["strategy_id"] == strategy_id)
        assert item["display_name"] == display_name
        expected_status = "REBUILDABLE" if is_zone_successor else "NO_HISTORY"
        assert item["data_status"] == expected_status
        assert item["inventory_data_status"] == expected_status
        assert item["history_status"] == (
            "NOT_CALCULATED" if item["default_run_id"] else "NO_HISTORY"
        )
        assert item["history_counts"] is None
        assert item["available_target_count"] is None
        assert item["executable"] is is_zone_successor
        assert item["backfill_native_binding"] is is_zone_successor
        assert item["backfill_runnable"] is is_zone_successor

    # Synthetic SQLite overlay for Zone + Geometry only (Matched Random only has mismatched v0.2)
    # and POWER_LOTTO rows; provenance remains UNKNOWN.
    overlay_db = _test_database_path(tmp_path, "k30-zone-overlay.sqlite3")
    _create_empty_backfill_database(overlay_db)
    run_id = "synthetic-three-identity-overlay-run"
    manifest = {
        "run_id": run_id,
        "lottery_type": "BIG_LOTTO",
        "dataset_identity": "synthetic-overlay-dataset",
        "execution_version": "synthetic-v1",
        "targets": ["100000001"],
        "strategies": [
            {
                "strategy_id": "research_biglotto__zone_momentum_complete_v1",
                "strategy_version": "v1",
            },
            {
                "strategy_id": "evolution_h12_k30_geometry_completion",
                "strategy_version": "v0.1",
            },
        ],
    }
    with sqlite3.connect(overlay_db) as connection:
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells,created_at) "
            "VALUES (?,?,?,?)",
            (run_id, json.dumps(manifest), 2, "2026-11-13T00:00:00Z"),
        )
        connection.execute(
            "INSERT INTO replay_backfill_targets("
            "run_id,lottery_type,target_draw_id,target_draw_date,"
            "actual_main_numbers_json,actual_special_numbers_json,source_identity"
            ") VALUES (?,?,?,?,?,?,?)",
            (run_id, "BIG_LOTTO", "100000001", "2020-01-01", "[1,2,3,4,5,6]", "[7]", "syn"),
        )
        inventory_inserts = [
            (
                run_id,
                "BIG_LOTTO",
                "research_biglotto__zone_momentum_complete_v1",
                "v1",
                "Zone Momentum Complete",
                "UNREGISTERED_IDENTIFIED",
                "HAS_HISTORY",
                "REPLAY_BACKFILL_IMPORTED_RESULT",
                0,
                1,
                "NOT_REQUIRED",
                "synthetic-zone",
            ),
            (
                run_id,
                "BIG_LOTTO",
                "evolution_h12_k30_geometry_completion",
                "v0.1",
                "K30 Geometry (歷史研究策略)",
                "UNREGISTERED_IDENTIFIED",
                "HAS_HISTORY",
                "REPLAY_BACKFILL_IMPORTED_RESULT",
                0,
                1,
                "NOT_TRAINABLE",
                "synthetic-k30-geo",
            ),
            (
                run_id,
                "BIG_LOTTO",
                "evolution_h12_k30_matched_random_completion",
                "v0.2",
                "K30 Matched Random v0.2",
                "UNREGISTERED_IDENTIFIED",
                "HAS_HISTORY",
                "REPLAY_BACKFILL_IMPORTED_RESULT",
                0,
                1,
                "NOT_TRAINABLE",
                "synthetic-k30-rand-mismatch",
            ),
            (
                run_id,
                "POWER_LOTTO",
                "evolution_h12_k30_matched_random_completion",
                "v0.1",
                "K30 Matched Random POWER_LOTTO",
                "UNREGISTERED_IDENTIFIED",
                "HAS_HISTORY",
                "REPLAY_BACKFILL_IMPORTED_RESULT",
                0,
                1,
                "NOT_TRAINABLE",
                "synthetic-k30-rand-power",
            ),
        ]
        connection.executemany(
            "INSERT INTO replay_backfill_strategy_inventory("
            "run_id,lottery_type,strategy_id,strategy_version,display_name,"
            "lifecycle_status,data_status,source_kind,executable,available_target_count,"
            "training_status,source_identity) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            inventory_inserts,
        )
        for index, sid, ver in (
            ("zone", "research_biglotto__zone_momentum_complete_v1", "v1"),
            ("geo", "evolution_h12_k30_geometry_completion", "v0.1"),
        ):
            cell_id = f"synthetic-cell-{index}"
            payload = {
                "lottery_type": "BIG_LOTTO",
                "strategy_id": sid,
                "strategy_version": ver,
                "target_draw_id": "100000001",
                "source_history_provenance_status": "UNKNOWN",
            }
            payload["result_identity"] = identity(payload)
            connection.execute(
                "INSERT INTO replay_backfill_cells("
                "cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
                "dataset_identity,target_draw_id,target_draw_date,execution_status,"
                "result_identity,payload_json,attempts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cell_id,
                    "BIG_LOTTO",
                    sid,
                    ver,
                    "synthetic-v1",
                    "synthetic-overlay-dataset",
                    "100000001",
                    "2020-01-01",
                    "COMPLETE",
                    payload["result_identity"],
                    json.dumps(payload, sort_keys=True, separators=(",", ":")),
                    1,
                ),
            )
            connection.execute(
                "INSERT INTO replay_backfill_run_cells(run_id,cell_identity) VALUES (?,?)",
                (run_id, cell_id),
            )
            connection.execute(
                "INSERT INTO replay_backfill_tickets("
                "cell_identity,ticket_position,main_numbers_json,special_numbers_json,"
                "main_hit_count,special_hit,prize_tier) VALUES (?,?,?,?,?,?,?)",
                (cell_id, 1, "[1,2,3,4,5,6]", "[7]", 6, 1, "JACKPOT"),
            )

    overlay_app = FastAPI()
    overlay_app.include_router(
        create_replay_backfill_router(SQLiteBackfillStore(overlay_db, read_only=True))
    )
    overlay_client = cast(httpx.Client, TestClient(overlay_app))

    for sid, ver in (
        ("research_biglotto__zone_momentum_complete_v1", "v1"),
        ("evolution_h12_k30_geometry_completion", "v0.1"),
    ):
        resp = overlay_client.get(
            "/api/v1/replay-backfill/strategies",
            params={"lottery_type": "BIG_LOTTO", "q": sid},
        )
        assert resp.status_code == 200
        items = resp.json()["items"]
        item = next(row for row in items if row["strategy_id"] == sid)
        if sid == "research_biglotto__zone_momentum_complete_v1":
            layout = next(row for row in items if row["strategy_id"] == sid + "_layout")
            assert layout["history_counts"] is None
            assert layout["data_status"] == "REBUILDABLE"
        assert item["strategy_version"] == ver
        assert item["data_status"] == "HAS_HISTORY"
        is_zone_successor = sid == "research_biglotto__zone_momentum_complete_v1"
        expected_inventory_status = "REBUILDABLE" if is_zone_successor else "NO_HISTORY"
        assert item["inventory_data_status"] == expected_inventory_status
        assert item["history_status"] == "NOT_CALCULATED"
        assert item["default_run_id"] == run_id
        assert item["history_counts"] is None
        assert item["available_target_count"] is None
        assert item["executable"] is False
        assert item["backfill_native_binding"] is is_zone_successor
        assert item["backfill_runnable"] is is_zone_successor
        counts_resp = overlay_client.get(
            "/api/v1/replay-backfill/strategies",
            params={
                "lottery_type": "BIG_LOTTO",
                "run_id": run_id,
                "strategy_id": sid,
                "strategy_version": ver,
            },
        )
        assert counts_resp.status_code == 200
        counts = counts_resp.json()["strategy_history_counts"]
        assert counts["evaluated_target_count"] == 1
        assert counts["persisted_cell_count"] == 1
        assert counts["saved_ticket_count"] == 1
        assert counts["execution_status_counts"] == {"COMPLETE": 1}
        unlisted = overlay_client.get(
            "/api/v1/replay-backfill/strategies",
            params={
                "lottery_type": "BIG_LOTTO",
                "run_id": run_id,
                "strategy_id": sid,
                "strategy_version": "not-in-this-run",
            },
        )
        assert unlisted.status_code == 404

    mismatch_resp = overlay_client.get(
        "/api/v1/replay-backfill/strategies",
        params={
            "lottery_type": "BIG_LOTTO",
            "q": "evolution_h12_k30_matched_random_completion",
        },
    )
    assert mismatch_resp.status_code == 200
    mismatch_item = mismatch_resp.json()["items"][0]
    assert mismatch_item["strategy_version"] == "v0.1"
    assert mismatch_item["data_status"] == "NO_HISTORY"
    assert mismatch_item["inventory_data_status"] == "NO_HISTORY"
    assert mismatch_item["history_status"] == "NO_HISTORY"
    assert mismatch_item["available_target_count"] is None
    assert mismatch_item["executable"] is False
    assert mismatch_item["backfill_native_binding"] is False
    assert mismatch_item["backfill_runnable"] is False

    results_resp = overlay_client.get(
        "/api/v1/replay-backfill/results",
        params={"run_id": run_id},
    )
    assert results_resp.status_code == 200
    assert all(
        row["source_history_provenance_status"] == "UNKNOWN" for row in results_resp.json()["items"]
    )


def test_biglotto_layout_pairs_survive_selection_replay_and_sqlite_readback(
    tmp_path: Path, test_only_external_database_root: Path
) -> None:
    from contextlib import closing
    from fractions import Fraction
    from math import comb

    from lottolab.application.biglotto_layout_catalog import (
        OFFICIAL_ANY_PRIZE,
        best_known_layout,
        remap_to_best_known_layout,
    )
    from lottolab.application.replay_official_ranking import score_period
    from lottolab.research.b649_any_prize_fast_dp import covered_outcomes

    parents = {
        "biglotto_social_wisdom_anti_popularity": 1,
        "legacy_biglotto__biglotto_2bet_final__7eaedb330a07": 2,
        "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor": 3,
        "legacy_biglotto__predict_biglotto_115000002_zone_balance__8febca575f5d": 5,
        "legacy_biglotto__high_prize_trend_optimizer__0fc72409150e": 7,
    }
    source = _source_database_for_provenance(tmp_path)
    output = test_only_external_database_root / "layout-pairs.sqlite3"
    args = [
        "--lottery-type",
        "BIG_LOTTO",
        "--source-database",
        str(source),
        "--database",
        str(output),
        "--read-mode",
        "experiment",
        "--latest",
        "11",
    ]
    for sid in parents:
        args.extend(["--strategy-id", sid, "--strategy-id", sid + "_layout"])
    assert main(args, test_only_external_database_root=test_only_external_database_root) == 0

    with closing(sqlite3.connect(output.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute(
            "SELECT strategy_id, target_draw_id, payload_json FROM replay_backfill_cells "
            "WHERE execution_status = 'COMPLETE'"
        ).fetchall()
        tickets = {
            (sid, draw): tuple(
                tuple(t["main_numbers"]) for t in json.loads(raw)["predicted_tickets"]
            )
            for sid, draw, raw in rows
        }
        assert len(tickets) == len(rows) == 110
        for sid, k in parents.items():
            choice = best_known_layout(k, OFFICIAL_ANY_PRIZE)
            assert choice is not None
            for number in range(100000002, 100000013):
                original = tickets[sid, str(number)]
                layout = tickets[sid + "_layout", str(number)]
                assert len(original) == len(layout) == k
                assert layout == remap_to_best_known_layout(original, OFFICIAL_ANY_PRIZE)
                assert Fraction(covered_outcomes(layout), comb(49, 6) * 43) == choice.probability

        # Recount from normalized ticket rows alone. These synthetic draws all
        # have mains 1..6 and special 7, including the early-era tier-seven case.
        sql_wins = {
            (sid, draw): bool(won)
            for sid, draw, won in db.execute(
                """
                SELECT c.strategy_id, c.target_draw_id, MAX((
                    SELECT COUNT(*) FROM json_each(t.main_numbers_json)
                    WHERE value BETWEEN 1 AND 7
                ) >= 3)
                FROM replay_backfill_cells c JOIN replay_backfill_tickets t USING(cell_identity)
                GROUP BY c.strategy_id, c.target_draw_id
                """
            )
        }
        assert sql_wins == {
            key: score_period("BIG_LOTTO", portfolio, (1, 2, 3, 4, 5, 6), 7)
            for key, portfolio in tickets.items()
        }
