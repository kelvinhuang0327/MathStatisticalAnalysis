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


def _queue(
    root: Path,
    phase: str,
    pid: int,
    *,
    items: list[dict[str, str]] | None = None,
    total_items: int | None = None,
    run_id: str = "fixture-run",
) -> None:
    queue = root / ".task-data/_scratch/msa-import-queue"
    queue.mkdir(parents=True)
    (queue / "latest.json").write_text(
        json.dumps({
            "phase": phase,
            "pid": pid,
            "run_id": run_id,
            "items": items if items is not None else [],
            "total_items": total_items if total_items is not None else 0,
        }), encoding="utf-8"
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
    _queue(
        interrupted_without_write,
        "RUNNING",
        999_999_999,
        items=[{"state": "未開始"}, {"state": "未開始"}],
        total_items=2,
    )
    state, evidence, _ = module.assess(interrupted_without_write)
    assert state == "READ_FORMAL"
    assert any("正式庫沒有被改；已寫入 0 份，未開始 2 份" in item for item in evidence)  # noqa: RUF001

    partially_written = _root(tmp_path / "partial-written-check-passed")
    _queue(
        partially_written,
        "FAILED",
        999_999_999,
        items=[{"state": "完成"}, {"state": "未開始"}, {"state": "未開始"}],
        total_items=3,
    )
    (partially_written / "data/databases/MERGE_CHANGELOG.jsonl").write_text(
        json.dumps({
            "operation": "import_queue_batch_integrity_check",
            "batch_run_id": "fixture-run",
            "foreign_key_check": "ok",
            "integrity_check": "ok",
        }) + "\n",
        encoding="utf-8",
    )
    assert module._queue_outcome(
        partially_written, module._json(
            partially_written / ".task-data/_scratch/msa-import-queue/latest.json"
        ) or {}
    ) == "匯入佇列：已寫入 1 份，未開始 2 份；整批檢查通過"  # noqa: RUF001

    pending = _root(tmp_path / "partial-written-pending")
    _queue(
        pending,
        "FAILED",
        999_999_999,
        items=[{"state": "完成"}, {"state": "未開始"}],
        total_items=2,
    )
    _batch(pending, 1)
    assert module._queue_outcome(
        pending, module._json(
            pending / ".task-data/_scratch/msa-import-queue/latest.json"
        ) or {}
    ) == "匯入佇列：已寫入 1 份，未開始 1 份；整批檢查待整批檢查"  # noqa: RUF001

    completed = _root(tmp_path / "all-complete")
    _queue(
        completed,
        "COMPLETED",
        os.getpid(),
        items=[{"state": "完成"}, {"state": "完成"}],
        total_items=2,
    )
    (completed / "data/databases/MERGE_CHANGELOG.jsonl").write_text(
        json.dumps({
            "operation": "import_queue_batch_integrity_check",
            "batch_run_id": "fixture-run",
            "foreign_key_check": "ok",
            "integrity_check": "ok",
        }) + "\n",
        encoding="utf-8",
    )
    assert module._queue_outcome(
        completed, module._json(
            completed / ".task-data/_scratch/msa-import-queue/latest.json"
        ) or {}
    ) == "匯入佇列：全部完成 2/2 份；整批檢查通過"  # noqa: RUF001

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
