# pyright: reportPrivateUsage=false, reportUnusedFunction=false, reportUnknownLambdaType=false, reportUnknownArgumentType=false, reportUnknownMemberType=false, reportUnknownVariableType=false

from __future__ import annotations

import fcntl
import os
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from tools import msa_ranking_warm_cache as warm

import lottolab.interfaces.api.local_app as local_app_module
import lottolab.interfaces.api.replay_backfill as replay_api_module
from lottolab.application.replay_official_ranking import EXACT_EXPECTATION_SCHEMA
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionLineageDecision,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    record_execution_lineage_decision,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)


def test_active_import_checks_processes_without_calling_lease_list(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(
        warm.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, "python tools/msa_import_queue.py run --source stage.sqlite3\n", ""
        ),
    )

    assert warm._active_import(tmp_path) is True


def test_active_formal_lease_skips_process_scan(tmp_path: Path, monkeypatch: Any) -> None:
    lock_dir = tmp_path / "data" / "databases" / "locks"
    lock_dir.mkdir(parents=True)
    (lock_dir / "replay-backfill.lease.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        warm.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected process scan")),
    )

    assert warm._active_import(tmp_path) is True


def test_second_warm_process_skips_when_shared_lock_is_held(
    tmp_path: Path, monkeypatch: Any
) -> None:
    cache_dir = tmp_path / ".task-data" / "_scratch" / "official-ranking-result-cache"
    cache_dir.mkdir(parents=True)
    with (cache_dir / ".warm.lock").open("a", encoding="utf-8") as held_lock:
        fcntl.flock(held_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(warm, "project_database_environment", lambda _: {})

        def app_must_not_start() -> FastAPI:
            raise AssertionError("a concurrent warm must not start another app")

        assert (
            warm._warm_pages(
                tmp_path,
                app_factory=app_must_not_start,
                active_import=lambda _: False,
                available_bytes=lambda _: 4 * 1024**3,
                preflight=lambda *_: True,
            )
            == 0
        )


def test_warm_pages_uses_local_app_and_injected_project_database_environment(
    tmp_path: Path, monkeypatch: Any
) -> None:
    observed: list[tuple[str | None, str | None]] = []
    app = FastAPI()

    @app.get("/api/v1/replay-backfill/official-ranking")
    def ranking(lottery_type: str, window: str) -> dict[str, str]:
        observed.append((lottery_type, window))
        return {"lottery_type": lottery_type, "window": window}

    def app_factory() -> FastAPI:
        assert os.environ["LOTTOLAB_REPLAY_BACKFILL_DB"] == "/synthetic/replay.sqlite3"
        assert os.environ["LOTTOLAB_EXACT_EXPECTATION_CACHE_DB"] == "/synthetic/exact.sqlite3"
        return app

    monkeypatch.setattr(
        warm,
        "project_database_environment",
        lambda environment: {
            **environment,
            "LOTTOLAB_REPLAY_BACKFILL_DB": "/synthetic/replay.sqlite3",
            "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": "/synthetic/exact.sqlite3",
        },
    )

    assert (
        warm._warm_pages(
            tmp_path,
            app_factory=app_factory,
            active_import=lambda _: False,
            available_bytes=lambda _: 4 * 1024**3,
            preflight=lambda *_: True,
        )
        == 0
    )
    assert len(observed) == 12
    assert observed[0] == ("BIG_LOTTO", "FULL")
    assert observed[-1] == ("POWER_LOTTO", "RECENT_50")
    assert "LOTTOLAB_REPLAY_BACKFILL_DB" not in os.environ
    assert "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB" not in os.environ


def test_import_starting_mid_warm_stops_after_current_page(tmp_path: Path) -> None:
    app = FastAPI()
    calls = 0

    @app.get("/api/v1/replay-backfill/official-ranking")
    def ranking(lottery_type: str, window: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {"lottery_type": lottery_type, "window": window}

    checks = 0

    def active_import(_: Path) -> bool:
        nonlocal checks
        checks += 1
        return checks >= 4

    assert (
        warm._warm_pages(
            tmp_path,
            app_factory=lambda: app,
            active_import=active_import,
            available_bytes=lambda _: 4 * 1024**3,
            preflight=lambda *_: True,
        )
        == 0
    )
    assert calls == 1


def test_failed_page_is_reported_and_remaining_pages_are_attempted(tmp_path: Path) -> None:
    app = FastAPI()
    calls = 0

    @app.get("/api/v1/replay-backfill/official-ranking")
    def ranking(lottery_type: str, window: str) -> dict[str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("synthetic page failure")
        return {"lottery_type": lottery_type, "window": window}

    assert (
        warm._warm_pages(
            tmp_path,
            app_factory=lambda: app,
            active_import=lambda _: False,
            available_bytes=lambda _: 4 * 1024**3,
            preflight=lambda *_: True,
        )
        == 1
    )
    assert calls == 12


def test_low_space_skips_before_resolving_database_environment(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def unexpected_environment(_: object) -> dict[str, str]:
        raise AssertionError("must not resolve database configuration while space is low")

    monkeypatch.setattr(warm, "project_database_environment", unexpected_environment)
    assert (
        warm._warm_pages(
            tmp_path,
            active_import=lambda _: False,
            available_bytes=lambda _: 2 * 1024**3,
        )
        == 0
    )


def test_exact_expectation_preflight_requires_explicit_slow_run_approval(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(
        warm,
        "project_database_environment",
        lambda _: {"LOTTOLAB_REPLAY_BACKFILL_DB": "/synthetic/data/databases/replay.sqlite3"},
    )
    monkeypatch.setattr(
        warm.subprocess,
        "run",
        lambda arguments, **_kwargs: subprocess.CompletedProcess(
            arguments,
            0,
            "尚需計算鍵數: 40\n實測鍵數: 20\n剩餘估計秒數: 1200.0\n",
            "",
        ),
    )

    assert warm._exact_expectation_preflight(tmp_path, allow_slow=False) is False
    assert warm._exact_expectation_preflight(tmp_path, allow_slow=True) is True


def test_main_uses_canonical_project_root_for_cache_and_import_guards(
    tmp_path: Path, monkeypatch: Any
) -> None:
    observed: list[tuple[Path, bool]] = []

    def run(root: Path, *, allow_slow_expectations: bool = False) -> int:
        observed.append((root, allow_slow_expectations))
        return 0

    monkeypatch.setattr(warm, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(warm, "_warm_pages", run)
    monkeypatch.setattr(warm.sys, "argv", ["msa_ranking_warm_cache.py"])

    assert warm.main() == 0
    assert observed == [(tmp_path, False)]


def test_warm_result_is_reused_by_local_app_and_invalidated_by_input_identity(
    tmp_path: Path, monkeypatch: Any
) -> None:
    replay_database = tmp_path / "replay.sqlite3"
    exact_database = tmp_path / "exact.sqlite3"
    with sqlite3.connect(replay_database) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema VALUES (?,?)", (SCHEMA_VERSION, SCHEMA_CHECKSUM)
        )
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        install_cell_lineage_schema(connection)
        install_execution_lineage_schema(connection)
    with sqlite3.connect(exact_database) as connection:
        connection.executescript(EXACT_EXPECTATION_SCHEMA)
    configured = {
        "LOTTOLAB_REPLAY_BACKFILL_DB": str(replay_database),
        "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": str(exact_database),
    }
    for key, value in configured.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(warm, "project_database_environment", lambda _: configured)
    monkeypatch.setattr(local_app_module, "project_database_environment", lambda _: configured)
    monkeypatch.setattr(replay_api_module, "project_database_environment", lambda _: configured)
    monkeypatch.setattr(replay_api_module, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(replay_api_module, "_official_ranking_cache", None)
    monkeypatch.setattr(
        replay_api_module,
        "load_replay_strategy_inventory",
        lambda: SimpleNamespace(items=[]),
    )
    monkeypatch.setattr(
        replay_api_module,
        "load_strategy_parameter_sources",
        lambda: SimpleNamespace(available=True, failure_reason=None),
    )
    monkeypatch.setattr(replay_api_module, "load_strategy_source_parity", lambda: None)

    assert (
        warm._warm_pages(
            tmp_path,
            app_factory=local_app_module.create_local_app,
            active_import=lambda _: False,
            available_bytes=lambda _: 4 * 1024**3,
            preflight=lambda *_: True,
        )
        == 0
    )
    cache_dir = tmp_path / ".task-data" / "_scratch" / "official-ranking-result-cache"
    cached_files = {path.name for path in cache_dir.glob("rsc1-*.json")}
    assert len(cached_files) == 12
    with TestClient(local_app_module.create_local_app()) as client:
        first = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
        )
    assert first.status_code == 200
    assert {path.name for path in cache_dir.glob("rsc1-*.json")} == cached_files

    with sqlite3.connect(replay_database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        record_execution_lineage_decision(
            connection,
            ExecutionLineageDecision(
                decision_id="synthetic-revision",
                decision_type="ACTIVATE",
                lottery_type="BIG_LOTTO",
                strategy_id="synthetic-revision",
                strategy_version="v1",
                execution_version="v1",
                replacement_execution_version=None,
                decision_actor="synthetic-test",
                decision_basis="cache identity mutation",
                source_locator="synthetic://revision",
                source_sha256="a" * 64,
            ),
        )
    with TestClient(local_app_module.create_local_app()) as client:
        changed_formal = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
        )
    assert changed_formal.status_code == 200
    formal_changed_files = {path.name for path in cache_dir.glob("rsc1-*.json")}
    assert len(formal_changed_files) == 1
    assert formal_changed_files.isdisjoint(cached_files)

    with sqlite3.connect(exact_database) as connection:
        connection.execute(
            "INSERT INTO exact_any_prize_expectation VALUES (?,?,?,?,?)",
            (1, "fixture", "1/2", "1/3", "fixture"),
        )
    with TestClient(local_app_module.create_local_app()) as client:
        changed_exact = client.get(
            "/api/v1/replay-backfill/official-ranking",
            params={"lottery_type": "BIG_LOTTO", "window": "FULL"},
        )
    assert changed_exact.status_code == 200
    exact_changed_files = {path.name for path in cache_dir.glob("rsc1-*.json")}
    assert len(exact_changed_files) == 1
    assert exact_changed_files.isdisjoint(formal_changed_files)
