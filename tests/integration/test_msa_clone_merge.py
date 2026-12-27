from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tools import msa_merge

from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    ReplayStrategyBinding,
)
from lottolab.application.use_cases.replay_backfill import BackfillSelection, ReplayBackfill
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior, ReplayDraw, ReplayStrategy
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    verify_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    SQLiteBackfillStore,
)
from lottolab.interfaces.cli.replay_backfill import write_stage_merge_manifest
from lottolab.strategies.adapters.base import CausalDrawRow


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, msa_merge)


class _Producer:
    strategy_id = "clone-test"

    def get_bets(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        return ((1, 2, 3, 4, 5, 6),)


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _empty_database(database: Path) -> None:
    with sqlite3.connect(database) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )


def test_scoped_run_list_does_not_decode_unrelated_manifests(tmp_path: Path) -> None:
    database = tmp_path / "target.sqlite3"
    _empty_database(database)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO replay_backfill_runs VALUES (?,?,1,'2026-01-01')",
            ("selected", json.dumps({"run_id": "selected", "lottery_type": "BIG_LOTTO"})),
        )
        connection.execute(
            "INSERT INTO replay_backfill_runs VALUES ('unrelated','invalid',1,'2025-12-01')"
        )
    store = SQLiteBackfillStore(database, read_only=True)
    assert store.list_runs(run_ids=()) == []
    assert [row["run_id"] for row in store.list_runs(run_ids=("selected",))] == ["selected"]
    with pytest.raises(json.JSONDecodeError):
        store.list_runs()


def test_clone_merge_and_lineage_leave_formal_and_stage_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage_dir = tmp_path / "stage"
    stage_dir.mkdir()
    stage = stage_dir / "stage.sqlite3"
    clone = tmp_path / "clone.sqlite3"
    formal = tmp_path / "formal.sqlite3"
    _empty_database(clone)
    _empty_database(formal)
    formal_before = formal.read_bytes()
    strategy = ReplayStrategy("clone-test", "clone-test", "v1", ReplayBehavior.DETERMINISTIC, 1, 1)
    adapter = BigLottoReplayAdapter((ReplayStrategyBinding(strategy, _Producer()),))
    draws = tuple(
        ReplayDraw(LotteryType.BIG_LOTTO, str(114000001 + index), date(2025, 1, index + 1),
                   (1, 2, 3, 4, 5, 6), 7)
        for index in range(2)
    )
    worker = ReplayBackfill(
        adapter=adapter,
        strategies=(strategy,),
        draws=draws,
        source_identity="synthetic",
        source_hash="a" * 64,
        store=SQLiteBackfillStore(stage),
        execution_version="synthetic-execution",
        source_history_provenance_status="VERIFIED",
    )
    run_id = worker.execute(BackfillSelection(latest=1))["run_id"]
    manifest = stage_dir / "MERGE_PENDING.json"
    write_stage_merge_manifest(stage, manifest, task_id="clone-test", store_commit="a" * 40)
    stage_before = stage.read_bytes()
    manifest_before = manifest.read_bytes()
    def resolve_source(path: Path) -> Path:
        return path

    def is_scratch(path: Path, root: Path) -> bool:
        return path.is_relative_to(root)

    def freshness(*args: Any) -> int:
        return 0

    def verify_commit(commit: str) -> None:
        return None

    def registry(root: Path) -> SimpleNamespace:
        return SimpleNamespace(status="OK", registry_sha256="x")

    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(msa_merge, "_registered_backfill_database", lambda: formal)
    monkeypatch.setattr(msa_merge, "_resolve_stage_source", resolve_source)
    monkeypatch.setattr(msa_merge, "is_project_scratch_database_boundary", is_scratch)
    monkeypatch.setattr(msa_merge, "check_main_freshness", freshness)
    monkeypatch.setattr(msa_merge, "_verify_store_commit", verify_commit)
    monkeypatch.setattr(msa_merge, "verify_registry", registry)

    # Matching progress alone is insufficient if the imported run is absent
    # from the API's run list. Check rollback and the exact clone read scope.
    scopes: list[tuple[str, ...] | None] = []

    def missing_run(
        store: SQLiteBackfillStore, *, run_ids: tuple[str, ...] | None = None
    ) -> list[dict[str, Any]]:
        assert store.database == clone
        scopes.append(run_ids)
        return []

    clone_before = clone.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(SQLiteBackfillStore, "list_runs", missing_run)
        patch.setattr(sys, "stdin", _Terminal("y\n"))
        assert msa_merge.main(["--source", str(stage), "--clone-target", str(clone)]) == 1
    assert scopes == [(run_id,)]
    assert clone.read_bytes() == clone_before
    assert stage.read_bytes() == stage_before and manifest.read_bytes() == manifest_before
    assert formal.read_bytes() == formal_before

    monkeypatch.setattr(sys, "stdin", _Terminal("y\n"))
    assert msa_merge.main(["--source", str(stage), "--clone-target", str(clone)]) == 0
    assert stage.read_bytes() == stage_before and manifest.read_bytes() == manifest_before
    assert formal.read_bytes() == formal_before
    assert SQLiteBackfillStore(clone, read_only=True).list_runs()
    after_merge_hash = hashlib.sha256(clone.read_bytes()).hexdigest()
    clone_log = clone.parent / "clone-merge-changelog.jsonl"
    merge_record = json.loads(clone_log.read_text(encoding="utf-8").splitlines()[0])
    assert merge_record["before_sha256"] == hashlib.sha256(clone_before).hexdigest()
    assert merge_record["after_sha256"] == after_merge_hash

    monkeypatch.setattr(sys, "stdin", _Terminal("y\n"))
    assert msa_merge.main(["--install-lineage-schema", "--clone-target", str(clone)]) == 0
    with sqlite3.connect(clone) as connection:
        verify_execution_lineage_schema(connection)
    lineage_hash = hashlib.sha256(clone.read_bytes()).hexdigest()
    clone_records = [json.loads(line) for line in clone_log.read_text().splitlines()]
    assert clone_records[1]["operation"] == "install_lineage_schema"
    assert clone_records[1]["before_sha256"] == after_merge_hash
    assert clone_records[1]["after_sha256"] == lineage_hash
    assert formal.read_bytes() == formal_before
    assert stage.read_bytes() == stage_before and manifest.read_bytes() == manifest_before
