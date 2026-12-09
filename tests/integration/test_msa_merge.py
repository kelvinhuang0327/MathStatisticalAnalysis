from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from dataclasses import dataclass
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lottolab.application.use_cases.replay_backfill import BackfillSelection
from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.interfaces.cli import replay_backfill as replay_cli
from lottolab.interfaces.cli.replay_backfill import write_stage_merge_manifest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "msa_merge.py"
HELPERS_LOADER = SourceFileLoader(
    "g1_replay_helpers", str(Path(__file__).with_name("test_replay_backfill.py"))
)
HELPERS_SPEC = importlib.util.spec_from_loader(HELPERS_LOADER.name, HELPERS_LOADER)
assert HELPERS_SPEC
helpers = importlib.util.module_from_spec(HELPERS_SPEC)
sys.modules[HELPERS_SPEC.name] = helpers
HELPERS_LOADER.exec_module(helpers)
LOADER = SourceFileLoader("msa_merge", str(TOOL))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC
merge = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(merge)
SCRATCH = canonical_project_root() / ".task-data" / "_scratch" / "msa-g1-tests"
pytestmark = pytest.mark.synthetic


@dataclass(frozen=True)
class MergeCase:
    root: Path
    source: Path
    target: Path
    manifest: Path
    database_dir: Path


@pytest.fixture
def case(monkeypatch: pytest.MonkeyPatch) -> Generator[MergeCase]:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="case-", dir=SCRATCH))
    try:
        stage_dir = root / "stage"
        stage_dir.mkdir()
        source = stage_dir / "stage.sqlite3"
        target = root / "target.sqlite3"
        helpers._create_empty_backfill_database(target)
        engine, _, _ = helpers.worker(
            root, store=SQLiteBackfillStore(source), source_history_provenance_status="VERIFIED"
        )
        engine.execute(BackfillSelection(latest=2))
        manifest = stage_dir / "MERGE_PENDING.json"
        write_stage_merge_manifest(source, manifest, task_id="G1_TEST", store_commit="a" * 40)
        database_dir = root / "data" / "databases"
        database_dir.mkdir(parents=True)
        monkeypatch.setattr(merge, "canonical_project_root", lambda: root)
        monkeypatch.setattr(merge, "_registered_backfill_database", lambda: target)

        def verify_commit(_commit: str) -> None:
            return None

        def verify_registry(_root: Path) -> SimpleNamespace:
            return SimpleNamespace(status="OK", registry_sha256="test")

        monkeypatch.setattr(merge, "_verify_store_commit", verify_commit)
        monkeypatch.setattr(merge, "verify_registry", verify_registry)
        yield MergeCase(root, source, target, manifest, database_dir)
    finally:
        shutil.rmtree(root)


def run_interactive(monkeypatch: pytest.MonkeyPatch, case: MergeCase, answer: str) -> int:
    master, slave = os.openpty()
    try:
        os.write(master, (answer + "\n").encode())
        with os.fdopen(slave, "r", encoding="utf-8") as terminal, monkeypatch.context() as patch:
            patch.setattr(sys, "stdin", terminal)
            return merge.main(["--source", str(case.source)])
    finally:
        os.close(master)


def test_non_tty_rejected_before_any_database_access(case: MergeCase) -> None:
    before = case.target.read_bytes()
    completed = subprocess.run(
        [sys.executable, str(TOOL), "--source", str(case.source)],
        input="y\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode != 0
    assert "interactive terminal" in completed.stderr
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()


def test_no_confirmation_no_backup(monkeypatch: pytest.MonkeyPatch, case: MergeCase) -> None:
    before = case.target.read_bytes()
    assert run_interactive(monkeypatch, case, "n") != 0
    assert case.target.read_bytes() == before
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "backups").exists()


def test_merge_backup_readback_cleanup_and_log(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    before = case.target.read_bytes()
    manifest = json.loads(case.manifest.read_text())
    original_readback = merge._readback
    observed: list[bool] = []

    def check_readback(*args: Any) -> None:
        original_readback(*args)
        observed.append(True)

    monkeypatch.setattr(merge, "_readback", check_readback)
    assert run_interactive(monkeypatch, case, "y") == 0
    backups = list((case.database_dir / "backups").iterdir())
    assert len(backups) == 2
    assert next(path for path in backups if path.suffix == ".raw").read_bytes() == before
    assert observed == [True]
    assert not case.source.exists() and not case.manifest.exists()
    lines = (case.database_dir / "MERGE_CHANGELOG.jsonl").read_text().splitlines()
    assert len(lines) == 1
    log = json.loads(lines[0])
    assert log["run_ids"] == manifest["run_ids"]
    assert log["counts"]["added_rows"]["replay_backfill_cells"] == 2
    assert (
        SQLiteBackfillStore(case.target, read_only=True).summary(manifest["run_ids"][0])[
            "processed_cells"
        ]
        == 2
    )


def test_occupied_lease_rejected_immediately(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    locks = case.database_dir / "locks"
    locks.mkdir()
    (locks / f"{case.target.name}.lease.json").write_text('{"task_id":"other"}')
    before = case.target.read_bytes()
    start = time.monotonic()
    assert run_interactive(monkeypatch, case, "y") != 0
    assert time.monotonic() - start < 2
    assert "WAITING_ON_LEASE" in capsys.readouterr().err
    assert case.target.read_bytes() == before
    assert not (case.database_dir / "backups").exists()


def test_readback_failure_restores_exact_bytes(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    before = case.target.read_bytes()

    def fail(*args: Any) -> None:
        raise ValueError("injected readback mismatch")

    monkeypatch.setattr(merge, "_readback", fail)
    assert run_interactive(monkeypatch, case, "y") != 0
    assert case.target.read_bytes() == before
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "MERGE_CHANGELOG.jsonl").exists()
    assert len(list((case.database_dir / "backups").iterdir())) == 2


def test_no_confirmation_bypass_flag(case: MergeCase) -> None:
    completed = subprocess.run(
        [sys.executable, str(TOOL), "--source", str(case.source), "--yes"],
        input="y\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode != 0
    assert "unrecognized arguments" in completed.stderr


def test_writer_lock_is_held_during_backup_and_api_readback(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    original_backup = merge._backup
    original_readback = merge._readback
    checked: list[str] = []

    def backup(*args: Any) -> str:
        with (
            pytest.raises(PermissionError, match="writer lock is held"),
            merge._acquire_writer_lock(case.target),
        ):
            pass
        checked.append("backup")
        return original_backup(*args)

    def readback(*args: Any) -> None:
        with (
            pytest.raises(PermissionError, match="writer lock is held"),
            merge._acquire_writer_lock(case.target),
        ):
            pass
        checked.append("readback")
        return original_readback(*args)

    monkeypatch.setattr(merge, "_backup", backup)
    monkeypatch.setattr(merge, "_readback", readback)
    assert run_interactive(monkeypatch, case, "y") == 0
    assert checked == ["backup", "readback"]


def test_old_cli_rejects_formal_stage_import(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase, capsys: pytest.CaptureFixture[str]
) -> None:
    formal_target = case.database_dir / "formal.sqlite3"
    monkeypatch.setattr(replay_cli, "canonical_project_root", lambda: case.root)

    def resolve_output(*_args: Any, **_kwargs: Any) -> Path:
        return formal_target

    monkeypatch.setattr(replay_cli, "resolve_output_database", resolve_output)
    assert replay_cli.main(["import-stage", "--source", str(case.source)]) != 0
    assert "must use tools/msa_merge.py" in capsys.readouterr().err


def test_overlapping_cells_are_rejected_before_backup(
    monkeypatch: pytest.MonkeyPatch, case: MergeCase
) -> None:
    replay_cli.import_stage_database(case.source, case.target, manifest_path=case.manifest)
    before = case.target.read_bytes()
    assert run_interactive(monkeypatch, case, "y") != 0
    assert case.target.read_bytes() == before
    assert case.source.exists() and case.manifest.exists()
    assert not (case.database_dir / "backups").exists()
