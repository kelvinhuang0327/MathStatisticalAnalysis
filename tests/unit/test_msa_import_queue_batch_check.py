"""K1-K6 acceptance tests for batch-level integrity checks in msa_import_queue."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pty
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest
from tests.support.terminal_answers import type_answer_when_prompted
from tests.unit.test_msa_import_queue import (
    _hash,
    _prepare,
    _rows,
    _run_with_answer,
    _sources,
    _tty_stdin,
)
from tests.unit.test_msa_merge_atomic_activate import _world
from tools import msa_backup_retention, msa_space_lease
from tools import msa_import_queue as queue
from tools import msa_merge as merge
from tools import msa_merge_lineage_decisions as decisions
from tools import msa_merge_lineage_takeover as takeover

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.infrastructure.persistence import replay_backfill_store
from lottolab.infrastructure.persistence.replay_stage_manifest import build_stage_merge_manifest


def _floor_zero(_size: int) -> int:
    return 0


def _no_wake(_now: object) -> None:
    return None


@pytest.fixture(autouse=True)
def synthetic_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def selection_end(_lottery: str, _mode: DrawReadMode) -> int:
        return 115000102

    def synthetic_database_directory() -> Path:
        return tmp_path / "data" / "databases"

    class SyntheticDisk:
        total = 200 * 1024**3
        used = 100 * 1024**3
        free = 100 * 1024**3

    def synthetic_disk(_path: object) -> SyntheticDisk:
        return SyntheticDisk()

    monkeypatch.setattr(queue, "draw_upper_bound", selection_end)
    monkeypatch.setattr(takeover, "draw_upper_bound", selection_end)
    monkeypatch.setattr(queue, "_low_battery", lambda: False)
    monkeypatch.setattr(queue, "clone_space_requirement", _floor_zero)
    monkeypatch.setattr(queue.shutil, "disk_usage", synthetic_disk)
    monkeypatch.setattr(
        msa_space_lease, "DEFAULT_ROOT", tmp_path / ".task-data" / "_scratch" / "space-leases"
    )
    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: 100 * 1024**3)
    monkeypatch.setattr(msa_space_lease.msa_run_guard, "_recent_wake_time", _no_wake)
    monkeypatch.setattr(
        replay_backfill_store, "project_database_directory", synthetic_database_directory
    )


def _trace_pragmas(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts = {"integrity_check": 0, "foreign_key_check": 0}
    real_connect = sqlite3.connect

    def traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)

        def trace(statement: str) -> None:
            upper = statement.upper()
            if "PRAGMA INTEGRITY_CHECK" in upper:
                counts["integrity_check"] += 1
            if "PRAGMA FOREIGN_KEY_CHECK" in upper:
                counts["foreign_key_check"] += 1

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    monkeypatch.setattr(merge.sqlite3, "connect", traced_connect)
    return counts


def _fix_timestamps(monkeypatch: pytest.MonkeyPatch) -> None:
    real_datetime = decisions.datetime

    class FixedDateTime(real_datetime):
        @classmethod
        def now(cls, tz: object = None) -> FixedDateTime:
            del tz
            return cls(2026, 1, 1, tzinfo=decisions.UTC)

    monkeypatch.setattr(decisions, "datetime", FixedDateTime)
    real_connect = sqlite3.connect

    def fixed_sql_time(*_args: object) -> str:
        return "2026-01-01T00:00:00.000Z"

    def fixed_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        conn.create_function("strftime", -1, fixed_sql_time)
        return conn

    monkeypatch.setattr(sqlite3, "connect", fixed_connect)


def _corrupt_db_index_page(path: Path) -> None:
    """Flip bytes inside a real index page so PRAGMA integrity_check fails."""
    with closing(sqlite3.connect(path)) as conn:
        page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
        root_row = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE type='index' "
            "AND tbl_name='replay_backfill_cells' ORDER BY rootpage LIMIT 1"
        ).fetchone()
        assert root_row is not None
        rootpage = int(root_row[0])
    # Overwrite the entire btree page header (offset 0) so SQLite reliably detects corruption.
    offset = (rootpage - 1) * page_size
    data = bytearray(path.read_bytes())
    for i in range(offset, min(offset + 64, len(data))):
        data[i] ^= 0xFF
    path.write_bytes(bytes(data))
    # Confirm the corruption actually triggers integrity_check failure.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            assert row is None or row[0] != "ok"
        except sqlite3.DatabaseError:
            pass


def _inject_orphan_fk(path: Path) -> None:
    """Insert an orphan ticket row with foreign_keys OFF so foreign_key_check fails."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO replay_backfill_tickets "
            "VALUES ('orphan-cell-k2', 99, '[1,2,3,4,5]', '[]', 0, 0, NULL)"
        )
        conn.commit()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchone() is not None


def _changelog_lines(target: Path) -> list[dict[str, Any]]:
    log = target.parent / "clone-merge-changelog.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]


def test_k1_three_imports_run_one_full_check_and_match_single_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, sources, items = _prepare(tmp_path, monkeypatch)
    initial = target.read_bytes()
    _fix_timestamps(monkeypatch)

    observed_states_during_batch: list[list[str]] = []
    real_cleanup = queue._cleanup_older_backups

    def observe_cleanup(
        c_items: list[queue.Item], index: int, c_target: Path, c_clone: Path | None
    ) -> tuple[int, str, list[object] | None]:
        snap = queue._status_snapshot()
        observed_states_during_batch.append([str(x["state"]) for x in snap["items"]])
        return real_cleanup(c_items, index, c_target, c_clone)

    monkeypatch.setattr(queue, "_cleanup_older_backups", observe_cleanup)

    counts_batch = _trace_pragmas(monkeypatch)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 0
    assert counts_batch["integrity_check"] == 1
    assert counts_batch["foreign_key_check"] == 1

    # Before the final batch check passed, no item was marked 完成.
    assert observed_states_during_batch
    for snapshot_states in observed_states_during_batch:
        assert "完成" not in snapshot_states
        assert "已寫入，待整批檢查" in snapshot_states  # noqa: RUF001

    # Every per-item changelog entry marks integrity_check as deferred.
    entries = _changelog_lines(target)
    merge_entries = [
        e for e in entries if e.get("operation") == "merge_and_activate_single_version_cohorts"
    ]
    assert len(merge_entries) == 3
    for entry in merge_entries:
        assert entry["integrity_check"] == "deferred"
        assert entry["foreign_key_check"] == "inserted_rows_only"
        assert entry["batch_integrity_check"] == "pending"
    batch_entries = [
        e for e in entries if e.get("operation") == "import_queue_batch_integrity_check"
    ]
    assert len(batch_entries) == 1
    assert batch_entries[0]["integrity_check"] == "ok"
    assert batch_entries[0]["foreign_key_check"] == "ok"

    # Marker removed and all items now 完成.
    assert not os.path.lexists(merge._batch_integrity_marker(target))
    final_snapshot = queue._status_snapshot()
    assert final_snapshot["status"] == "COMPLETED"
    assert all(x["state"] == "完成" for x in final_snapshot["items"])

    queued_rows = _rows(target)

    # Compare with 3 independent single-file imports.
    target.write_bytes(initial)
    counts_single = _trace_pragmas(monkeypatch)
    for source in sources:
        master, slave = pty.openpty()
        type_answer_when_prompted(monkeypatch, master, b"y\n")
        try:
            with os.fdopen(slave, "r", encoding="utf-8") as terminal:
                monkeypatch.setattr("sys.stdin", terminal)
                assert (
                    merge.main(
                        [
                            "--source",
                            str(source),
                            "--clone-target",
                            str(target),
                            "--and-activate-single-version-cohorts",
                            "--execute",
                        ]
                    )
                    == 0
                )
        finally:
            os.close(master)
    assert counts_single["integrity_check"] == 3
    assert counts_single["foreign_key_check"] == 3
    assert _rows(target) == queued_rows


@pytest.mark.parametrize("fault", ["corrupt_page", "fk_violation"])
def test_k2_batch_check_catches_fault_and_rolls_back_entire_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    target, sources, items = _prepare(tmp_path, monkeypatch)
    before_sha = _hash(target)
    source_hashes = {s: _hash(s) for s in sources}
    manifest_hashes = {
        s.parent / "MERGE_PENDING.json": _hash(s.parent / "MERGE_PENDING.json") for s in sources
    }

    real_merge = merge._merge_and_activate_single_version_cohorts
    calls = 0

    def inject_after_second(*args: Any, **kwargs: Any) -> int:
        nonlocal calls
        rc = real_merge(*args, **kwargs)
        calls += 1
        if calls == 2:
            if fault == "corrupt_page":
                _corrupt_db_index_page(target)
            else:
                _inject_orphan_fk(target)
        return rc

    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", inject_after_second)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 1

    # Entire batch restored to exact pre-batch bytes.
    assert _hash(target) == before_sha
    # All sources and manifests remain intact.
    for path, expected in {**source_hashes, **manifest_hashes}.items():
        assert path.is_file()
        assert _hash(path) == expected
    # No item marked 完成.
    snapshot = queue._status_snapshot()
    assert snapshot["status"] == "FAILED"
    assert all(x["state"] != "完成" for x in snapshot["items"])
    # Marker cleared after verified rollback.
    assert not os.path.lexists(merge._batch_integrity_marker(target))
    # Rollback recorded in changelog.
    rollbacks = [
        e for e in _changelog_lines(target) if e.get("operation") == "import_queue_batch_rollback"
    ]
    assert len(rollbacks) == 1
    assert rollbacks[0]["after_sha256"] == before_sha
    assert rollbacks[0]["integrity_check"] == "failed"


@pytest.mark.parametrize(
    "crash_point", ["between_items", "during_final_check", "before_first_write"]
)
@pytest.mark.parametrize("recovery_outcome", ["pass", "fail"])
@pytest.mark.parametrize(
    "termination", ["SIGKILL", "SIGTERM", "SIGHUP", "SIGINT", "DOUBLE_SIGINT"]
)
def test_k3_sigkill_blocks_new_imports_and_complete_batch_check_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    crash_point: str,
    recovery_outcome: str,
    termination: str,
) -> None:
    if crash_point != "before_first_write" and termination != "SIGKILL":
        pytest.skip("signal variants are exercised at the zero-write crash point")
    if (
        crash_point == "before_first_write"
        and recovery_outcome == "fail"
        and termination != "SIGKILL"
    ):
        pytest.skip("failed-batch rollback requires an imported item")
    target, sources, _items = _prepare(tmp_path, monkeypatch)
    before_sha = _hash(target)
    source_hashes = {s: _hash(s) for s in sources}
    state_path = queue._state_path()
    ready_file = tmp_path / "child-ready"
    repo_root = Path(__file__).resolve().parents[2]

    # Run a real subprocess that writes item 1 (or all 3 items) and pauses to be SIGKILLed.
    target_stop_count = 1 if crash_point == "between_items" else 3
    child_code = f"""
import contextlib, json, os, shutil, sys, time, types
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, {str(repo_root)!r})
sys.path.insert(0, {str(repo_root / 'src')!r})

from lottolab.infrastructure.persistence import project_database_paths, replay_backfill_store
from tools import msa_backup_retention, msa_import_queue as queue, msa_merge as merge
from tools import msa_merge_lineage_takeover as takeover, msa_merge_safety as safety
from tools import msa_space_lease

tmp_root = Path({str(tmp_path)!r})
target = Path({str(target)!r})
sources = [Path(p) for p in {[str(s) for s in sources]!r}]
ok_registry = types.SimpleNamespace(status="OK", registry_sha256="0" * 64)

class Disk:
    total = 200 * 1024**3
    used = 100 * 1024**3
    free = 100 * 1024**3

def ok(*_a, **_k):
    return 0

def ok_registry_fn(*_a, **_k):
    return ok_registry

with contextlib.ExitStack() as stack:
    for obj, attr, val in (
        (queue, "draw_upper_bound", lambda *_a, **_k: 115000102),
        (takeover, "draw_upper_bound", lambda *_a, **_k: 115000102),
        (queue, "_low_battery", lambda: False),
        (queue, "clone_space_requirement", lambda _s: 0),
        (queue.shutil, "disk_usage", lambda _p: Disk()),
        (queue, "_visible_terminal", lambda: True),
        (queue, "send_macos_notification", lambda _m: None),
        (queue, "confirm_owner_write", lambda *_a, **_k: "y"),
        (queue, "_state_path", lambda: Path({str(state_path)!r})),
        (merge, "canonical_project_root", lambda: tmp_root),
        (merge, "verify_registry", ok_registry_fn),
        (merge, "_verify_store_commit", lambda _c: None),
        (merge, "require_project_database_write_ready", lambda _p: None),
        (
            merge,
            "_registered_backfill_database",
            lambda: tmp_root / "data/databases/formal.sqlite3",
        ),
        (merge, "_resolve_stage_source", lambda p: p),
        (merge, "validate_database_path", lambda p: p),
        (merge, "_validated_clone_target", lambda p, _r: p),
        (merge, "_clonefile", lambda src, dst: shutil.copy2(src, dst)),
        (safety, "_clonefile", lambda src, dst: shutil.copy2(src, dst)),
        (merge, "check_official_tool_version", ok),
        (merge, "check_main_freshness", ok),
        (merge, "_post_merge_reclaim_hint", lambda _r: None),
        (project_database_paths, "canonical_project_root", lambda: tmp_root),
        (project_database_paths, "require_project_database_write_ready", lambda _p: None),
        (replay_backfill_store, "require_project_database_write_ready", lambda _p: None),
        (msa_backup_retention, "check_official_tool_version", ok),
        (msa_backup_retention, "check_main_freshness", ok),
        (msa_space_lease, "check_official_tool_version", ok),
        (msa_space_lease, "DEFAULT_ROOT", tmp_root / ".task-data/_scratch/space-leases"),
        (msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_root,)),
        (msa_space_lease, "_read_available_bytes", lambda: 100 * 1024**3),
        (msa_space_lease.msa_run_guard, "_recent_wake_time", lambda _n: None),
        (replay_backfill_store, "project_database_directory", lambda: tmp_root / "data/databases"),
    ):
        stack.enter_context(patch.object(obj, attr, val))

    items, errors = queue._plan(sources, target, clone_target=target)
    assert not errors, f"plan errors: {{errors}}"
    real_merge = merge._merge_and_activate_single_version_cohorts
    real_verify = merge._verify_target_integrity
    real_cleanup = queue._cleanup_older_backups
    count = 0

    def pause_merge(*args, **kwargs):
        global count
        if {crash_point!r} == "before_first_write" and count == 0:
            Path({str(ready_file)!r}).write_text("ready", encoding="utf-8")
            time.sleep(60)
        rc = real_merge(*args, **kwargs)
        count += 1
        return rc

    def pause_cleanup(c_items, idx, c_target, c_clone):
        if {crash_point!r} == "between_items" and count >= {target_stop_count}:
            Path({str(ready_file)!r}).write_text("ready", encoding="utf-8")
            time.sleep(60)
        return real_cleanup(c_items, idx, c_target, c_clone)

    def pause_verify(t):
        if {crash_point!r} == "during_final_check":
            Path({str(ready_file)!r}).write_text("ready", encoding="utf-8")
            time.sleep(60)
        return real_verify(t)

    stack.enter_context(
        patch.object(merge, "_merge_and_activate_single_version_cohorts", pause_merge)
    )
    stack.enter_context(patch.object(queue, "_cleanup_older_backups", pause_cleanup))
    stack.enter_context(patch.object(merge, "_verify_target_integrity", pause_verify))
    stack.enter_context(
        patch.object(merge.sys, "stdin", types.SimpleNamespace(isatty=lambda: True))
    )
    rc = queue._run(items, target, target)
    raise SystemExit(rc)
"""
    env = {
        **os.environ,
        "PYTHONPATH": f"{repo_root}:{repo_root / 'src'}",
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code],
        env=env,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 60.0
        while not ready_file.exists() and time.monotonic() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read() if proc.stderr else ""
                raise AssertionError(f"child exited early with {proc.returncode}: {err}")
            time.sleep(0.05)
        assert ready_file.exists(), "child did not reach crash point"
        if termination == "DOUBLE_SIGINT":
            proc.send_signal(signal.SIGINT)
            time.sleep(0.001)
            proc.send_signal(signal.SIGINT)
        else:
            proc.send_signal(getattr(signal, termination))
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    # Forced kills leave the marker; handled signals run the queue's cleanup path.
    marker = merge._batch_integrity_marker(target)
    if termination == "SIGKILL":
        assert marker.is_file()
    elif termination != "DOUBLE_SIGINT":
        assert not marker.exists()

    if marker.exists():
        # Read-only checks still refuse and retain the marker after SIGKILL.
        with pytest.raises(merge.PendingBatchIntegrityCheckError, match="complete-batch-check"):
            queue._plan(sources, target, clone_target=target)
        with pytest.raises(merge.PendingBatchIntegrityCheckError, match="complete-batch-check"):
            merge._check_recovery_needed(target)
    else:
        queue._plan(sources, target, clone_target=target)
        merge._check_recovery_needed(target)

    if crash_point == "before_first_write":
        monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
        monkeypatch.setattr(queue, "_low_battery", lambda: False)

        def confirm_yes(*_args: object, **_kwargs: object) -> str:
            return "y"

        def ignore_notification(_message: str) -> None:
            return None

        monkeypatch.setattr(
            queue,
            "confirm_owner_write",
            cast(Any, confirm_yes),
        )
        monkeypatch.setattr(
            queue, "send_macos_notification", cast(Any, ignore_notification)
        )

        class Lease:
            held = True

            def release(self) -> None:
                return None

        assert queue._run([], target, target, space_lease=cast(Any, Lease())) == 0
        assert not marker.exists()
        assert _hash(target) == before_sha
        return

    if recovery_outcome == "fail":
        _inject_orphan_fk(target)

    rc = queue.main(["complete-batch-check", "--clone-target", str(target)])
    if recovery_outcome == "pass":
        assert rc == 0
        assert not os.path.lexists(marker)
        snapshot = queue._status_snapshot()
        expected_done = target_stop_count
        done_items = [x for x in snapshot["items"] if x["state"] == "完成"]
        assert len(done_items) == expected_done
        if crash_point == "during_final_check":
            # Only the newest backup remains after passing.
            backups = list(target.parent.glob(f"{target.name}.*.sqlite3"))
            assert len(backups) == 1
    else:
        assert rc == 1
        assert not os.path.lexists(marker)
        assert _hash(target) == before_sha
        for src, expected in source_hashes.items():
            assert src.is_file() and _hash(src) == expected
        snapshot = queue._status_snapshot()
        assert all(x["state"] != "完成" for x in snapshot["items"])

    # After recovery, normal recovery check passes again.
    merge._check_recovery_needed(target)


def test_zero_write_batch_marker_is_recovered_after_full_hash_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _sources_list, items = _prepare(tmp_path, monkeypatch)
    before = _hash(target)
    marker = queue._write_batch_marker(
        target,
        {
            "run_id": "0" * 32,
            "status": "PENDING_BATCH_CHECK",
            "target": str(target),
            "batch_before_sha256": before,
            "batch_backup_path": str(items[0].backup_path),
            "written_items": [],
        },
    )
    assert queue._recover_zero_write_batch_marker(target)
    assert _hash(target) == before
    assert not marker.exists()


def test_next_run_recovers_zero_write_marker_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, _sources_list, items = _prepare(tmp_path, monkeypatch)
    before = _hash(target)
    marker = queue._write_batch_marker(
        target,
        {
            "run_id": "3" * 32,
            "status": "PENDING_BATCH_CHECK",
            "target": str(target),
            "batch_before_sha256": before,
            "batch_backup_path": str(items[0].backup_path),
            "planned_sources": [],
            "written_items": [],
        },
    )
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr(queue, "_low_battery", lambda: False)
    def confirm_yes(*_args: object, **_kwargs: object) -> str:
        return "y"

    def ignore_notification(_message: str) -> None:
        return None

    monkeypatch.setattr(
        queue, "confirm_owner_write", cast(Any, confirm_yes)
    )
    monkeypatch.setattr(
        queue, "send_macos_notification", cast(Any, ignore_notification)
    )

    class Lease:
        held = True

        def release(self) -> None:
            return None

    assert queue._run([], target, target, space_lease=cast(Any, Lease())) == 0
    assert not marker.exists()
    assert _hash(target) == before
    assert "解除殘留標記並繼續匯入" in capsys.readouterr().out


def test_queue_lock_allows_only_one_run_to_remove_zero_write_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _sources_list, items = _prepare(tmp_path, monkeypatch)
    marker = queue._write_batch_marker(
        target,
        {
            "run_id": "4" * 32,
            "status": "PENDING_BATCH_CHECK",
            "target": str(target),
            "batch_before_sha256": _hash(target),
            "batch_backup_path": str(items[0].backup_path),
            "planned_sources": [],
            "written_items": [],
        },
    )
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr(queue, "_low_battery", lambda: False)

    def confirm_yes(*_args: object, **_kwargs: object) -> str:
        return "y"

    def ignore_notification(_message: str) -> None:
        return None

    monkeypatch.setattr(queue, "confirm_owner_write", cast(Any, confirm_yes))
    monkeypatch.setattr(queue, "send_macos_notification", cast(Any, ignore_notification))

    class Lease:
        held = True

        def release(self) -> None:
            return None

    lock = queue._state_path().with_name("queue.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert queue._run([], target, target, space_lease=cast(Any, Lease())) == 1
        assert marker.exists()
    finally:
        os.close(lock_fd)
    assert queue._run([], target, target, space_lease=cast(Any, Lease())) == 0
    assert not marker.exists()


@pytest.mark.parametrize("marker_state", ["zero", "written", "corrupt"])
def test_status_describes_pending_batch_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker_state: str,
) -> None:
    target, _sources_list, items = _prepare(tmp_path, monkeypatch)
    monkeypatch.setattr(merge, "_registered_backfill_database", lambda: target)
    monkeypatch.setattr(queue, "_state_path", lambda: tmp_path / "queue-state.json")
    marker = merge._batch_integrity_marker(target)
    if marker_state == "corrupt":
        marker.write_text("[invalid", encoding="utf-8")
    else:
        queue._write_batch_marker(
            target,
            {
                "run_id": "2" * 32,
                "status": "PENDING_BATCH_CHECK",
                "target": str(target),
                "batch_before_sha256": _hash(target),
                "batch_backup_path": str(items[0].backup_path),
                "planned_sources": [str(source) for source in _sources_list],
                "written_items": (
                    [{"source": "already-written"}] if marker_state == "written" else []
                ),
            },
        )
    recovery = queue._status_snapshot()["batch_recovery"]
    expected_written = None if marker_state == "corrupt" else marker_state == "written"
    assert recovery["written"] is expected_written
    assert recovery["blocks_import"] is (marker_state != "zero")
    if marker_state == "corrupt":
        assert "損壞或無法解析" in recovery["reason"]
    elif marker_state == "written":
        assert recovery["reason"] == "已有寫入，需先完成整批檢查"  # noqa: RUF001
    else:
        assert recovery["reason"].startswith("零寫入")
        assert recovery["hash_matches"] is True
    expected_command = "run --source" if marker_state == "zero" else "complete-batch-check"
    assert expected_command in recovery["command"]


@pytest.mark.parametrize("written", [False, True])
def test_readonly_merge_check_distinguishes_zero_and_written_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: bool
) -> None:
    target, _sources_list, items = _prepare(tmp_path, monkeypatch)
    marker = queue._write_batch_marker(
        target,
        {
            "run_id": "5" * 32,
            "status": "PENDING_BATCH_CHECK",
            "target": str(target),
            "batch_before_sha256": _hash(target),
            "batch_backup_path": str(items[0].backup_path),
            "written_items": [{"source": "committed"}] if written else [],
        },
    )
    expected = "已有寫入" if written else "零寫入"
    with pytest.raises(merge.PendingBatchIntegrityCheckError, match=expected):
        merge._check_batch_integrity_pending(target)
    assert marker.exists()


@pytest.mark.parametrize("failure", ["written", "changed", "corrupt", "sidecar", "alive"])
def test_zero_write_marker_recovery_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    target, _sources_list, items = _prepare(tmp_path, monkeypatch)
    before = _hash(target)
    run_id = "1" * 32
    marker = queue._write_batch_marker(
        target,
        {
            "run_id": run_id,
            "status": "PENDING_BATCH_CHECK",
            "target": str(target),
            "batch_before_sha256": before,
            "batch_backup_path": str(items[0].backup_path),
            "written_items": [{"source": "already-written"}] if failure == "written" else [],
        },
    )
    if failure == "changed":
        target.write_bytes(target.read_bytes() + b"changed")
    elif failure == "corrupt":
        marker.write_text("{bad json", encoding="utf-8")
    elif failure == "sidecar":
        Path(f"{target}-wal").write_bytes(b"wal")
    elif failure == "alive":
        state = queue._new_run_state([])
        state["run_id"] = run_id
        queue._write_run_state(state)
    with pytest.raises((ValueError, merge.PendingBatchIntegrityCheckError)):
        queue._recover_zero_write_batch_marker(target)
    assert marker.exists()


def test_k4_single_file_merge_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, sources, _ = _prepare(tmp_path, monkeypatch)
    counts = _trace_pragmas(monkeypatch)
    with _tty_stdin(monkeypatch):
        master, slave = pty.openpty()
        type_answer_when_prompted(monkeypatch, master, b"y\n")
        try:
            # A nested context restores sys.stdin before the terminal closes.
            with (
                os.fdopen(slave, "r", encoding="utf-8") as terminal,
                monkeypatch.context() as patch,
            ):
                patch.setattr("sys.stdin", terminal)
                assert (
                    merge.main(
                        [
                            "--source",
                            str(sources[0]),
                            "--clone-target",
                            str(target),
                            "--and-activate-single-version-cohorts",
                            "--execute",
                        ]
                    )
                    == 0
                )
        finally:
            os.close(master)
    assert counts["integrity_check"] == 1
    assert counts["foreign_key_check"] == 1
    entries = _changelog_lines(target)
    assert len(entries) == 1
    assert "integrity_check" not in entries[0]
    assert "batch_integrity_check" not in entries[0]

    # Guard rejects unsafe deferred flags without required parameters.
    with pytest.raises(ValueError, match="deferred batch integrity check"):
        merge._merge_and_activate_single_version_cohorts(
            sources[1],
            execute=False,
            clone_target=target,
            allow_identical_overlap=False,
            accept_activated_holds=False,
            defer_full_integrity_check=True,
        )


def test_k5_per_item_inserted_row_fk_check_catches_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _ = _world(tmp_path, monkeypatch)
    sources = _sources(tmp_path)
    bad_source = sources[0]
    with closing(sqlite3.connect(bad_source)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO replay_backfill_tickets "
            "VALUES ('orphan-in-stage', 77, '[1,2,3,4,5]', '[]', 0, 0, NULL)"
        )
        conn.commit()
    with pytest.raises(ValueError, match="foreign-key violations"):
        merge._verify_inserted_rows_foreign_keys(bad_source, target)


def test_k5_readback_catches_row_count_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, sources, items = _prepare(tmp_path, monkeypatch)
    with _tty_stdin(monkeypatch):
        assert (
            merge._merge_and_activate_single_version_cohorts(
                sources[0],
                execute=True,
                clone_target=target,
                allow_identical_overlap=False,
                accept_activated_holds=False,
                confirmation=lambda value: value == items[0].approval,
                backup_path=items[0].backup_path,
                defer_full_integrity_check=True,
                defer_source_cleanup=True,
                batch_run_id="r" * 32,
            )
            == 0
        )
    # Build a mismatched result dict and verify _readback rejects it.
    bad_result: dict[str, Any] = {
        "source_rows": {t: 1 for t in merge._MERGE_TABLES},
        "added_rows": {t: 0 for t in merge._MERGE_TABLES},
        "skipped_rows": {t: 0 for t in merge._MERGE_TABLES},
        "target_before_rows": {t: 0 for t in merge._MERGE_TABLES},
        "target_after_rows": {t: 0 for t in merge._MERGE_TABLES},
    }
    manifest = json.loads((sources[0].parent / "MERGE_PENDING.json").read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="row increment mismatch"):
        merge._readback(sources[0], target, manifest, bad_result, clone_only=True)


def test_k5_readback_catches_row_value_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, sources, items = _prepare(tmp_path, monkeypatch)
    with _tty_stdin(monkeypatch):
        assert (
            merge._merge_and_activate_single_version_cohorts(
                sources[0],
                execute=True,
                clone_target=target,
                allow_identical_overlap=False,
                accept_activated_holds=False,
                confirmation=lambda value: value == items[0].approval,
                backup_path=items[0].backup_path,
                defer_full_integrity_check=True,
                defer_source_cleanup=True,
                batch_run_id="e" * 32,
            )
            == 0
        )
    with closing(sqlite3.connect(sources[0])) as conn:
        source_rows = {t: merge._table_count(conn, t) for t in merge._MERGE_TABLES}
        cell_id = str(
            conn.execute("SELECT cell_identity FROM replay_backfill_cells LIMIT 1").fetchone()[0]
        )
    with closing(sqlite3.connect(target)) as conn:
        conn.execute(
            "UPDATE replay_backfill_cells SET payload_json = payload_json || ' ' "
            "WHERE cell_identity = ?",
            (cell_id,),
        )
        conn.commit()
    result: dict[str, Any] = {
        "source_rows": source_rows,
        "added_rows": source_rows,
        "skipped_rows": {t: 0 for t in merge._MERGE_TABLES},
        "target_before_rows": {t: 0 for t in merge._MERGE_TABLES},
        "target_after_rows": source_rows,
    }
    manifest = json.loads((sources[0].parent / "MERGE_PENDING.json").read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="readback rows differ"):
        merge._readback(sources[0], target, manifest, result, clone_only=True)


def test_k5_changelog_records_before_and_after_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    before = _hash(target)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 0
    after = _hash(target)
    entries = [
        e
        for e in _changelog_lines(target)
        if e.get("operation") == "merge_and_activate_single_version_cohorts"
    ]
    assert len(entries) == 3
    assert entries[0]["before_sha256"] == before
    assert entries[0]["after_sha256"] == entries[1]["before_sha256"]
    assert entries[1]["after_sha256"] == entries[2]["before_sha256"]
    assert entries[2]["after_sha256"] == after


def test_k6_space_accounts_for_pre_batch_backup_before_y(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    # Force rewrite estimates so legacy 1-backup fits, but keeping B_0 + B_1 does not.
    unit = 1024 * 1024 * 1024
    for item in items:
        item.estimate = queue.estimate_space(0, 1000, 0, floor_bytes=0)
        # rewrite_bytes ~ 0.0156 GiB; use a tight disk where step 3 needs B_0 + B_1 + peak.
    r0 = items[0].estimate.rewrite_bytes
    r1 = items[1].estimate.rewrite_bytes
    g0 = items[0].estimate.growth_bytes
    g1 = items[1].estimate.growth_bytes
    peak2 = items[2].estimate.required_bytes
    # Legacy free needed at step 3 = g0 + g1 + r1 + peak2.
    # New free needed at step 3    = g0 + g1 + r0 + r1 + peak2.
    tight_free = g0 + g1 + r1 + peak2 + (r0 // 2)
    assert tight_free < 2 * unit

    class TightDisk:
        total = 10 * unit
        used = total - tight_free
        free = tight_free

    def tight_disk(_path: object) -> TightDisk:
        return TightDisk()

    monkeypatch.setattr(queue.shutil, "disk_usage", tight_disk)
    errors = queue._space(items, target)
    assert errors
    assert "整批前備份" in errors[0]

    # When _plan reports space error, main() must fail before calling confirm_owner_write.
    confirm_calls = 0

    def fail_confirm(*_a: object, **_k: object) -> str:
        nonlocal confirm_calls
        confirm_calls += 1
        return "y"

    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr(queue, "confirm_owner_write", fail_confirm)

    def fixed_estimate(*_a: object, **_k: object) -> Any:
        return items[0].estimate

    monkeypatch.setattr(queue, "estimate_space", fixed_estimate)
    argv = ["run", "--clone-target", str(target)]
    for item in items:
        argv.extend(["--source", str(item.source)])
    assert queue.main(argv) == 1
    assert confirm_calls == 0


def test_k6_retention_protects_pre_batch_backup_while_marker_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    b0 = items[0].backup_path
    b1 = items[1].backup_path
    assert b0 is not None and b1 is not None
    b0.write_bytes(target.read_bytes())
    b1.write_bytes(target.read_bytes())
    (target.parent / "clone-merge-changelog.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "time_utc": "2026-01-01T00:00:01Z",
                        "backup": str(b0),
                        "backup_kind": "apfs_clone",
                    }
                ),
                json.dumps(
                    {
                        "time_utc": "2026-01-01T00:00:02Z",
                        "backup": str(b1),
                        "backup_kind": "apfs_clone",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    queue._write_batch_marker(
        target,
        {
            "run_id": "a" * 32,
            "status": "PENDING_BATCH_CHECK",
            "target": str(target),
            "batch_before_sha256": _hash(target),
            "batch_backup_path": str(b0),
            "latest_backup_path": str(b1),
            "written_items": [],
        },
    )
    plan = msa_backup_retention.build_plan(queue._retention_runtime(target, target), keep=1)
    assert {str(r.path) for r in plan.kept} == {str(b0), str(b1)}
    assert not plan.deletions
    queue._remove_batch_marker(target)
    plan_after = msa_backup_retention.build_plan(queue._retention_runtime(target, target), keep=1)
    assert [str(r.path) for r in plan_after.kept] == [str(b1)]
    assert [str(r.path) for r in plan_after.deletions] == [str(b0)]


def test_k6_final_pass_leaves_only_newest_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 0
    backups = list(target.parent.glob(f"{target.name}.*.sqlite3"))
    assert backups == [items[-1].backup_path]


# Unused imports kept clean via direct helpers.
_ = (build_stage_merge_manifest, hashlib)


@pytest.mark.parametrize("outcome", ["fail", "pass"])
def test_k2_formal_mode_defers_source_cleanup_until_batch_check_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    target, sources, items = _prepare(tmp_path, monkeypatch)
    before_sha = _hash(target)
    backups_dir = tmp_path / "data" / "databases" / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    formal_target = tmp_path / "data" / "databases" / "replay-backfill.sqlite3"
    formal_target.write_bytes(target.read_bytes())
    (formal_target.parent / "MERGE_CHANGELOG.jsonl").touch()

    def fake_runtime(_t: Path, _c: Path | None) -> msa_backup_retention.Runtime:
        return msa_backup_retention.Runtime(
            root=tmp_path,
            private_size=msa_backup_retention.private_size_for_path,
            open_check=lambda _p: None,
            freshness=lambda _a: 0,
            free_bytes=lambda _p: 100 * 1024**3,
            now=lambda: decisions.datetime(2026, 1, 1, tzinfo=decisions.UTC),
            lock_check=lambda _r: None,
            backups_override=backups_dir,
            changelog_override=formal_target.parent / "MERGE_CHANGELOG.jsonl",
            log_override=tmp_path / "retention.jsonl",
        )

    monkeypatch.setattr(merge, "_registered_backfill_database", lambda: formal_target)
    monkeypatch.setattr(queue, "_retention_runtime", fake_runtime)

    items, errors = queue._plan(sources, formal_target, clone_target=None)
    assert not errors
    for idx, item in enumerate(items):
        item.backup_path = backups_dir / (
            f"{formal_target.name}.20260101T00000{idx}Z.{idx:032x}.sqlite3"
        )
        assert item.approval is not None
        item.approval["backup_path"] = str(item.backup_path)

    real_merge = merge._merge_and_activate_single_version_cohorts
    calls = 0

    def maybe_corrupt(*args: Any, **kwargs: Any) -> int:
        nonlocal calls
        rc = real_merge(*args, **kwargs)
        calls += 1
        for src in sources:
            assert src.is_file()
            assert (src.parent / "MERGE_PENDING.json").is_file()
        if outcome == "fail" and calls == 2:
            _inject_orphan_fk(formal_target)
        return rc

    def approve_yes(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        return "y"

    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", maybe_corrupt)
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr(queue, "confirm_owner_write", approve_yes)
    expected_rc = 0 if outcome == "pass" else 1
    with _tty_stdin(monkeypatch):
        assert queue._run(items, formal_target, None) == expected_rc
    if outcome == "pass":
        for src in sources:
            assert not src.exists()
            assert not (src.parent / "MERGE_PENDING.json").exists()
    else:
        assert _hash(formal_target) == before_sha
        for src in sources:
            assert src.is_file()
            assert (src.parent / "MERGE_PENDING.json").is_file()


def test_k4_plain_single_source_merge_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, sources, _ = _prepare(tmp_path, monkeypatch)
    counts = _trace_pragmas(monkeypatch)
    master, slave = pty.openpty()
    type_answer_when_prompted(monkeypatch, master, b"y\n")
    try:
        with os.fdopen(slave, "r", encoding="utf-8") as terminal:
            monkeypatch.setattr("sys.stdin", terminal)
            assert (
                merge.main(["--source", str(sources[0]), "--clone-target", str(target)]) == 0
            )
    finally:
        os.close(master)
    assert counts["integrity_check"] == 0
    assert counts["foreign_key_check"] == 0
    entries = _changelog_lines(target)
    assert len(entries) == 1
    assert "batch_integrity_check" not in entries[0]
    assert "integrity_check" not in entries[0]


def test_k5_batch_mode_invokes_all_seven_per_item_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    calls = {
        "preview": 0,
        "backup": 0,
        "write": 0,
        "readback": 0,
        "inserted_fk": 0,
    }
    real_preview = merge._preview_atomic_import
    real_backup = merge._backup
    real_write = merge._import_stage_from_snapshot
    real_readback = merge._readback
    real_fk = merge._verify_inserted_rows_foreign_keys

    def wrap_preview(*args: Any, **kwargs: Any) -> Any:
        calls["preview"] += 1
        return real_preview(*args, **kwargs)

    def wrap_backup(*args: Any, **kwargs: Any) -> Any:
        calls["backup"] += 1
        return real_backup(*args, **kwargs)

    def wrap_write(*args: Any, **kwargs: Any) -> Any:
        calls["write"] += 1
        return real_write(*args, **kwargs)

    def wrap_readback(*args: Any, **kwargs: Any) -> Any:
        calls["readback"] += 1
        return real_readback(*args, **kwargs)

    def wrap_fk(*args: Any, **kwargs: Any) -> Any:
        calls["inserted_fk"] += 1
        return real_fk(*args, **kwargs)

    monkeypatch.setattr(merge, "_preview_atomic_import", wrap_preview)
    monkeypatch.setattr(merge, "_backup", wrap_backup)
    monkeypatch.setattr(merge, "_import_stage_from_snapshot", wrap_write)
    monkeypatch.setattr(merge, "_readback", wrap_readback)
    monkeypatch.setattr(merge, "_verify_inserted_rows_foreign_keys", wrap_fk)

    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 0
    assert calls["preview"] >= 3
    assert calls["backup"] == 3
    assert calls["write"] == 3
    assert calls["readback"] == 3
    assert calls["inserted_fk"] == 3


def test_k5_deferred_per_item_fk_failure_triggers_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, sources, items = _prepare(tmp_path, monkeypatch)
    before = _hash(target)
    run_id = "f" * 32
    queue._write_batch_marker(
        target,
        {
            "run_id": run_id,
            "status": "PENDING_BATCH_CHECK",
            "target": str(target),
            "batch_before_sha256": before,
            "batch_backup_path": str(items[0].backup_path),
            "latest_backup_path": str(items[0].backup_path),
            "written_items": [],
        },
    )

    def fail_fk(_source: Path, _target: Path) -> None:
        raise ValueError("injected inserted-row fk violation")

    monkeypatch.setattr(merge, "_verify_inserted_rows_foreign_keys", fail_fk)
    with _tty_stdin(monkeypatch), pytest.raises(
        ValueError, match="injected inserted-row fk violation"
    ):
        merge._merge_and_activate_single_version_cohorts(
            sources[0],
            execute=True,
            clone_target=target,
            allow_identical_overlap=False,
            accept_activated_holds=False,
            confirmation=lambda value: value == items[0].approval,
            backup_path=items[0].backup_path,
            defer_full_integrity_check=True,
            defer_source_cleanup=True,
            batch_run_id=run_id,
        )
    assert _hash(target) == before


def _import_one(monkeypatch: pytest.MonkeyPatch, source: Path, target: Path) -> None:
    master, slave = pty.openpty()
    type_answer_when_prompted(monkeypatch, master, b"y\n")
    try:
        with os.fdopen(slave, "r", encoding="utf-8") as terminal:
            monkeypatch.setattr("sys.stdin", terminal)
            code = merge.main(
                [
                    "--source",
                    str(source),
                    "--clone-target",
                    str(target),
                    "--and-activate-single-version-cohorts",
                    "--execute",
                ]
            )
    finally:
        os.close(master)
    assert code == 0


def _prepare_with_old_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int = 1
) -> tuple[Path, list[Path], list[queue.Item]]:
    """Leave the backups of earlier imports in place, as every real batch finds them."""
    target, sources, _ = _prepare(tmp_path, monkeypatch)
    for source in sources[:count]:
        _import_one(monkeypatch, source, target)
    items, errors = queue._plan(sources[count:], target, clone_target=target)
    assert not errors
    assert len(items) == 3 - count
    old_backups = list(items[0].initial_backup_paths)
    assert len(old_backups) == count
    return target, old_backups, items


@pytest.mark.parametrize("count", [1, 2])
def test_batch_finishes_when_earlier_backups_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    target, old_backups, items = _prepare_with_old_backups(tmp_path, monkeypatch, count)
    assert all(path.exists() for path in old_backups)

    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 0

    snapshot = queue._status_snapshot()
    assert snapshot["status"] == "COMPLETED"
    assert [entry["state"] for entry in snapshot["items"]] == ["完成"] * len(items)
    assert not any(path.exists() for path in old_backups)
    assert not os.path.lexists(merge._batch_integrity_marker(target))


@pytest.mark.parametrize("change", ["modified", "extra"])
def test_changed_backup_set_is_still_refused_and_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    target, (old_backup,), items = _prepare_with_old_backups(tmp_path, monkeypatch)
    real_cleanup = queue._cleanup_older_backups
    results: list[tuple[int, str, list[object] | None]] = []

    def change_then_clean(
        c_items: list[queue.Item], index: int, c_target: Path, c_clone: Path | None
    ) -> tuple[int, str, list[object] | None]:
        if change == "modified":
            info = old_backup.stat()
            os.utime(old_backup, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000_000))
        else:
            c_items[index].initial_backup_paths = ()
        results.append(real_cleanup(c_items, index, c_target, c_clone))
        return results[-1]

    monkeypatch.setattr(queue, "_cleanup_older_backups", change_then_clean)

    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 1
    assert len(results) == 1
    assert results[0][0] != 0
    assert "signature" not in results[0][1]
    assert old_backup.exists()
