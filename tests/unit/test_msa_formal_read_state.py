from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "msa_formal_read_state.py"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("formal_read_state_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _root(tmp_path: Path) -> Path:
    database_dir = tmp_path / "data/databases"
    database_dir.mkdir(parents=True)
    (database_dir / "replay-backfill.sqlite3").write_bytes(b"formal-db")
    (database_dir / "MERGE_CHANGELOG.jsonl").write_text(
        json.dumps({"operation": "fixture", "after_sha256": "0" * 64}) + "\n",
        encoding="utf-8",
    )
    return tmp_path


def _queue(root: Path, phase: str, pid: int) -> None:
    queue = root / ".task-data/_scratch/msa-import-queue"
    queue.mkdir(parents=True)
    (queue / "latest.json").write_text(
        json.dumps({"phase": phase, "pid": pid}), encoding="utf-8"
    )


def _batch(root: Path, written: int) -> None:
    (root / "data/databases/replay-backfill.sqlite3.batch-integrity.json").write_text(
        json.dumps({"written_items": [{}] * written}), encoding="utf-8"
    )


def test_formal_read_state_synthetic_import_cases(tmp_path: Path) -> None:
    module = _module()
    current = _root(tmp_path / "no-import")
    assert module.assess(current)[0] == "READ_FORMAL"

    before_confirmation = _root(tmp_path / "before-y")
    _queue(before_confirmation, "PREFLIGHT", os.getpid())
    assert module.assess(before_confirmation)[0] == "WAIT"

    waiting_for_confirmation = _root(tmp_path / "waiting-y")
    _queue(waiting_for_confirmation, "WAITING_OWNER", os.getpid())
    assert module.assess(waiting_for_confirmation)[0] == "WAIT"

    writing = _root(tmp_path / "writing")
    locks = writing / "data/databases/locks"
    locks.mkdir()
    (locks / "replay-backfill.sqlite3.lease.json").write_text(
        json.dumps({"creator_pid": os.getpid(), "task_id": "fixture"}),
        encoding="utf-8",
    )
    assert module.assess(writing)[0] == "WAIT"

    final_check = _root(tmp_path / "final-check")
    _batch(final_check, 1)
    assert module.assess(final_check)[0] == "WAIT"

    interrupted_without_write = _root(tmp_path / "interrupted-empty")
    _queue(interrupted_without_write, "RUNNING", 999_999_999)
    state, evidence, _ = module.assess(interrupted_without_write)
    assert state == "READ_FORMAL"
    assert any("正式庫沒有被改" in item for item in evidence)

    interrupted_after_write = _root(tmp_path / "interrupted-written")
    _queue(interrupted_after_write, "INTERRUPTED", 999_999_999)
    _batch(interrupted_after_write, 1)
    assert module.assess(interrupted_after_write)[0] == "WAIT"

    stale_lease = _root(tmp_path / "stale-lease")
    locks = stale_lease / "data/databases/locks"
    locks.mkdir()
    (locks / "replay-backfill.sqlite3.lease.json").write_text(
        json.dumps({"creator_pid": 999_999_999, "task_id": "fixture"}), encoding="utf-8"
    )
    assert module.assess(stale_lease)[0] == "READ_FORMAL"

    malformed = _root(tmp_path / "malformed")
    queue = malformed / ".task-data/_scratch/msa-import-queue"
    queue.mkdir(parents=True)
    (queue / "latest.json").write_text("{broken", encoding="utf-8")
    assert module.assess(malformed)[0] == "UNKNOWN"
