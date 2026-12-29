"""Exercise one-confirmation imports against small, isolated SQLite databases."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import hashlib
import io
import json
import os
import pty
import select
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.support.terminal_answers import type_answer_when_prompted
from tests.unit.test_msa_merge_atomic_activate import _seed_target_run, _stage, _world
from tools import (
    msa_backup_retention,
    msa_space_lease,
)
from tools import (
    msa_import_queue as queue,
)
from tools import (
    msa_merge as merge,
)
from tools import (
    msa_merge_lineage_decisions as decisions,
)
from tools import (
    msa_merge_lineage_takeover as takeover,
)
from tools import (
    msa_merge_space as merge_space,
)

from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.infrastructure.persistence import replay_backfill_store
from lottolab.infrastructure.persistence.replay_stage_manifest import build_stage_merge_manifest

power_guard = queue._low_battery


def _no_check(*_args: object, **_kwargs: object) -> int:
    return 0


@pytest.fixture(autouse=True)
def synthetic_boundaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def selection_end(_lottery: str, _mode: DrawReadMode) -> int:
        return 115000102

    def synthetic_database_directory() -> Path:
        return tmp_path / "data" / "databases"

    def connected_power() -> bool:
        return False

    def synthetic_available() -> int:
        return 100 * 1024**3

    class SyntheticDisk:
        total = 200 * 1024**3
        used = 100 * 1024**3
        free = 100 * 1024**3

    def synthetic_disk(_path: object) -> SyntheticDisk:
        return SyntheticDisk()

    def no_floor(_size: int) -> int:
        return 0

    def no_wake(_now: object) -> None:
        return None

    monkeypatch.setattr(queue, "draw_upper_bound", selection_end)
    monkeypatch.setattr(takeover, "draw_upper_bound", selection_end)
    monkeypatch.setattr(queue, "_low_battery", connected_power)
    monkeypatch.setattr(queue, "clone_space_requirement", no_floor)
    monkeypatch.setattr(queue.shutil, "disk_usage", synthetic_disk)
    monkeypatch.setattr(
        msa_space_lease, "DEFAULT_ROOT", tmp_path / ".task-data" / "_scratch" / "space-leases"
    )
    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", synthetic_available)
    monkeypatch.setattr(msa_space_lease.msa_run_guard, "_recent_wake_time", no_wake)
    monkeypatch.setattr(
        replay_backfill_store, "project_database_directory", synthetic_database_directory
    )


def _sources(tmp_path: Path) -> list[Path]:
    sources: list[Path] = []
    for index in range(3):
        source = _stage(tmp_path / f"stage-{index}" / "stage.sqlite3")
        with sqlite3.connect(source) as connection:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            for (table,) in tables:
                columns = connection.execute(f'PRAGMA table_info("{table}")').fetchall()
                for column in columns:
                    if str(column[2]).upper() == "TEXT":
                        name = str(column[1])
                        connection.execute(
                            f'UPDATE "{table}" SET "{name}" = replace("{name}", ?, ?)',
                            ("atomic", f"atomic{index}"),
                        )
            connection.execute(
                "INSERT INTO replay_backfill_tickets "
                "SELECT cell_identity,1,'[1,2,3,4,5]','[]',5,0,NULL "
                "FROM replay_backfill_cells"
            )
        with sqlite3.connect(source) as connection:
            manifest = build_stage_merge_manifest(
                connection, task_id=f"test-{index}", db_path=str(source),
                db_sha256=merge.source_database_hash(source), store_commit="a" * 40,
                created_at="2026-01-01T00:00:00Z", code_inventory=set(),
            )
        (source.parent / "MERGE_PENDING.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
        )
        sources.append(source)
    return sources


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _rows(path: Path) -> dict[str, list[tuple[object, ...]]]:
    with sqlite3.connect(path) as connection:
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {
            str(table): sorted(connection.execute(f'SELECT * FROM "{table}"').fetchall(), key=repr)
            for (table,) in tables
        }


def _prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, list[Path], list[queue.Item]]:
    target, _ = _world(tmp_path, monkeypatch)
    (target.parent / "clone-merge-changelog.jsonl").touch()
    sources = _sources(tmp_path)

    def no_sleep(_pid: int) -> bool:
        return True

    def no_notification(_message: str) -> None:
        return None

    def no_reclaim(_root: Path) -> None:
        return None

    monkeypatch.setattr(queue, "prevent_idle_sleep", no_sleep)
    monkeypatch.setattr(queue, "send_macos_notification", no_notification)
    monkeypatch.setattr(merge, "_post_merge_reclaim_hint", no_reclaim)
    monkeypatch.setattr(queue, "_state_path", lambda: tmp_path / "queue-state" / "latest.json")
    monkeypatch.setattr(merge, "check_official_tool_version", _no_check)
    monkeypatch.setattr(merge, "check_main_freshness", _no_check)
    monkeypatch.setattr(msa_backup_retention, "check_official_tool_version", _no_check)
    monkeypatch.setattr(msa_backup_retention, "check_main_freshness", _no_check)
    monkeypatch.setattr(msa_space_lease, "check_official_tool_version", _no_check)
    items, errors = queue._plan(sources, target, clone_target=target)
    assert not errors
    return target, sources, items


def _run_with_answer(
    monkeypatch: pytest.MonkeyPatch,
    target: Path,
    items: list[queue.Item],
    answer: bytes,
    *,
    use_cli: bool = False,
) -> int:
    master, slave = pty.openpty()
    stopped = threading.Event()

    def drain() -> None:
        output = b""
        answered = False
        rejected_extra_prompt = False
        prompt = b"Import the listed files? [y/N] "
        while not stopped.is_set():
            try:
                if select.select([master], [], [], 0.05)[0]:
                    output += os.read(master, 8192)
                    if not answered and prompt in output:
                        os.write(master, answer)
                        answered = True
                    elif answered and not rejected_extra_prompt and (
                        output.count(prompt) > 1 or b"Continue? [y/N] " in output
                    ):
                        os.write(master, b"n\n")
                        rejected_extra_prompt = True
            except OSError:
                return

    worker = threading.Thread(target=drain, daemon=True)
    worker.start()
    try:
        with (
            os.fdopen(slave, "r", encoding="utf-8") as terminal,
            os.fdopen(os.dup(slave), "w", encoding="utf-8", buffering=1) as output,
            monkeypatch.context() as patch,
        ):
            patch.setattr("sys.stdin", terminal)
            patch.setattr("sys.stdout", output)
            if use_cli:
                arguments = ["run", "--clone-target", str(target)]
                for item in items:
                    arguments.extend(["--source", str(item.source)])
                return queue.main(arguments)
            return queue._run(items, target, target)
    finally:
        stopped.set()
        worker.join(timeout=1)
        os.close(master)


def test_three_imports_match_single_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, sources, items = _prepare(tmp_path, monkeypatch)
    initial = target.read_bytes()
    # Use a fixed timestamp so every stored lineage row can be compared exactly.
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
        connection = real_connect(*args, **kwargs)
        connection.create_function("strftime", -1, fixed_sql_time)
        return connection

    monkeypatch.setattr(sqlite3, "connect", fixed_connect)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 0
    run_snapshot = queue._status_snapshot()
    assert run_snapshot["status"] == "COMPLETED"
    assert run_snapshot["current_run"]["phase"] == "COMPLETED"
    assert all(item["state"] == "完成" for item in run_snapshot["items"])
    assert run_snapshot["latest_result"]["run_id"] == run_snapshot["current_run"]["run_id"]
    queued = _rows(target)
    backups = list(target.parent.glob(f"{target.name}.*.sqlite3"))
    assert backups == [items[-1].backup_path]
    target.write_bytes(initial)
    for source in sources:
        master, slave = pty.openpty()
        type_answer_when_prompted(monkeypatch, master, b"y\n")
        try:
            with os.fdopen(slave, "r", encoding="utf-8") as terminal:
                monkeypatch.setattr("sys.stdin", terminal)
                assert merge.main([
                    "--source", str(source), "--clone-target", str(target),
                    "--and-activate-single-version-cohorts", "--execute",
                ]) == 0
        finally:
            os.close(master)
    assert _rows(target) == queued


def test_modified_second_source_stops_after_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    original = merge._merge_and_activate_single_version_cohorts
    first_hash = ""
    calls = 0
    third_hash = _hash(items[2].source)

    def intercept(*args: object, **kwargs: object) -> int:
        nonlocal calls, first_hash
        result = original(*args, **kwargs)  # type: ignore[arg-type]
        calls += 1
        if calls == 1:
            first_hash = _hash(target)
            with items[1].source.open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                byte = stream.read(1)
                stream.seek(-1, os.SEEK_END)
                stream.write(bytes([byte[0] ^ 1]))
        return result

    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", intercept)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 1
    assert calls == 1
    assert _hash(target) == first_hash
    assert _hash(items[2].source) == third_hash


def test_write_failure_rolls_back_second_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    original = decisions.record_single_version_activations
    first_hash = ""
    calls = 0

    def inject(*args: object, **kwargs: object) -> object:
        nonlocal calls, first_hash
        calls += 1
        if calls == 2:
            raise RuntimeError("injected write failure")
        result = original(*args, **kwargs)  # type: ignore[arg-type]
        return result

    real_merge = merge._merge_and_activate_single_version_cohorts

    def capture(*args: object, **kwargs: object) -> int:
        nonlocal first_hash
        result = real_merge(*args, **kwargs)  # type: ignore[arg-type]
        first_hash = _hash(target)
        return result

    monkeypatch.setattr(merge, "record_single_version_activations", inject)
    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", capture)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 1
    assert calls == 2
    assert _hash(target) == first_hash
    assert items[1].backup_path is not None and items[1].backup_path.is_file()
    failed = queue._status_snapshot()["current_run"]
    assert failed["phase"] == "FAILED"
    assert [item["state"] for item in failed["items"]] == ["完成", "停止", "未開始"]


@pytest.mark.parametrize("answer", [b"n\n", b"\n"])
def test_other_terminal_answers_do_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: bytes
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    before = _hash(target)
    assert _run_with_answer(monkeypatch, target, items, answer) == 1
    assert _hash(target) == before
    assert queue._status_snapshot()["current_run"]["phase"] == "REJECTED"
    assert not queue._state_path().exists()


def test_waiting_owner_status_is_visible_before_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    before = _hash(target)
    observed: list[str] = []

    def refuse(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        observed.append(str(queue._status_snapshot()["status"]))
        return "n"

    def no_notification(_message: str) -> None:
        return None

    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr(queue, "_low_battery", lambda: False)
    monkeypatch.setattr(queue, "send_macos_notification", no_notification)
    monkeypatch.setattr(queue, "confirm_owner_write", refuse)

    assert queue._run(items, target, target) == 1
    assert observed == ["WAITING_OWNER"]
    assert queue._status_snapshot()["current_run"]["phase"] == "REJECTED"
    assert _hash(target) == before
    assert not queue._state_path().exists()


def test_queue_lock_conflict_has_its_own_status_and_does_not_overwrite_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    previous = {"items": [{"source": "old.sqlite3", "state": "完成"}], "reason": None, "pid": 9}
    queue._write_state(previous)
    old_bytes = queue._state_path().read_bytes()
    lock_path = queue._state_path().with_name("queue.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    before = _hash(target)

    def no_notification(_message: str) -> None:
        return None

    def approve(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        return "y"

    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr(queue, "_low_battery", lambda: False)
    monkeypatch.setattr(queue, "send_macos_notification", no_notification)
    monkeypatch.setattr(queue, "confirm_owner_write", approve)

    with lock_path.open("a+b") as lock_stream:
        queue.fcntl.flock(lock_stream.fileno(), queue.fcntl.LOCK_EX | queue.fcntl.LOCK_NB)
        assert queue._run(items, target, target) == 1

    assert queue._status_snapshot()["current_run"]["phase"] == "LOCK_CONFLICT"
    assert queue._status_snapshot()["latest_result"] == previous
    assert queue._state_path().read_bytes() == old_bytes
    assert _hash(target) == before


def test_startup_lock_admits_one_of_five_callers_for_twenty_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for round_number in range(20):
        state_path = tmp_path / f"queue-{round_number}" / "latest.json"
        monkeypatch.setattr(queue, "_state_path", lambda state_path=state_path: state_path)
        barrier = threading.Barrier(5)
        results: list[tuple[int | None, dict[str, Any] | None]] = []
        result_lock = threading.Lock()

        def contender(
            barrier: threading.Barrier = barrier,
            results: list[tuple[int | None, dict[str, Any] | None]] = results,
            result_lock: threading.Lock = result_lock,
        ) -> None:
            barrier.wait()
            result = queue._acquire_queue_lock()
            with result_lock:
                results.append(result)

        threads = [threading.Thread(target=contender) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=3)
        assert all(not thread.is_alive() for thread in threads)
        winners = [fd for fd, _ in results if fd is not None]
        assert len(winners) == 1
        assert sum(fd is None for fd, _ in results) == 4
        queue._release_queue_lock(winners[0])


def test_startup_lock_conflict_reports_lock_holder_pid_and_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)
    held_fd, conflict = queue._acquire_queue_lock([Path("first.sqlite3")])
    assert held_fd is not None and conflict is None
    try:
        rejected_fd, conflict = queue._acquire_queue_lock([Path("second.sqlite3")])
        assert rejected_fd is None and conflict is not None
        queue._print_lock_conflict(conflict, [Path("second.sqlite3")])
        output = capsys.readouterr().err
        assert f"PID {os.getpid()} started {queue._process_start_token(os.getpid())}" in output
        assert "different batch" in output
        assert "original window" in output
    finally:
        queue._release_queue_lock(held_fd)


def test_early_batch_estimate_covers_exact_per_item_estimates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, sources, items = _prepare(tmp_path, monkeypatch)
    early = queue._early_batch_estimate(sources, target)
    expected = queue._batch_space_estimate([item.estimate for item in items])
    assert early.required_bytes == expected.required_bytes
    assert early.required_bytes >= max(item.estimate.required_bytes for item in items)
    assert early.required_bytes < sum(item.estimate.required_bytes for item in items)


@pytest.mark.parametrize("tight_space", [False, True])
def test_main_early_lease_uses_only_a_real_allowed_journal_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], tight_space: bool,
) -> None:
    target_parent = tmp_path / "lease-root"
    target_parent.mkdir()
    target = target_parent / "clone.sqlite3"
    sources = _sources(tmp_path)
    reached_plan: list[bool] = []

    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (target_parent,))
    def test_lease_root(_root: Path) -> Path:
        return tmp_path / "leases"

    def test_prevent_sleep(_pid: int) -> bool:
        return True

    def test_clone_target(path: Path, _root: Path) -> Path:
        return path

    def test_resolve_stage_source(path: Path) -> Path:
        return path

    def test_notification(_message: str) -> None:
        return None

    monkeypatch.setattr(queue, "lease_root", test_lease_root)
    monkeypatch.setattr(queue, "_state_path", lambda: tmp_path / "queue-state" / "latest.json")
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr(queue, "_formal_freshness", lambda: 0)
    monkeypatch.setattr(queue, "prevent_idle_sleep", test_prevent_sleep)
    monkeypatch.setattr(queue, "send_macos_notification", test_notification)
    monkeypatch.setattr(merge, "_validated_clone_target", test_clone_target)
    monkeypatch.setattr(merge, "_resolve_stage_source", test_resolve_stage_source)

    estimates = queue._early_source_estimates(sources[:2])
    batch_required = queue._batch_space_estimate(estimates).required_bytes
    single_required = max(item.required_bytes for item in estimates)
    assert batch_required > single_required
    available = single_required + (batch_required - single_required) // 2
    if tight_space:
        def limited_available() -> int:
            return available

        def limited_disk(_path: object) -> SimpleNamespace:
            return SimpleNamespace(free=available, total=available * 2, used=available)

        monkeypatch.setattr(msa_space_lease, "_read_available_bytes", limited_available)
        monkeypatch.setattr(queue.shutil, "disk_usage", limited_disk)

    def stop_after_lease(
        _sources: list[Path],
        _target: Path,
        *,
        clone_target: Path | None,
        space_lease: queue._QueueSpaceLease | None,
    ) -> tuple[list[queue.Item], list[str]]:
        del clone_target
        reached_plan.append(space_lease is not None and space_lease.held)
        assert space_lease is not None
        assert space_lease.paths == (Path(f"{target}-journal").resolve(),)
        assert msa_space_lease.validate_lease_path(str(space_lease.paths[0]))
        with pytest.raises(ValueError, match="path must be beneath"):
            msa_space_lease.validate_lease_path(str(target.parent))
        return [], ["stop after validating early lease paths"]

    monkeypatch.setattr(queue, "_plan", stop_after_lease)
    arguments = ["run", "--clone-target", str(target)]
    for source in sources[:2]:
        arguments.extend(("--source", str(source)))
    assert queue.main(arguments) == 1
    if tight_space:
        assert reached_plan == []
        output = capsys.readouterr().err
        assert f"還差 {batch_required - available} bytes" in output
        assert "建議先匯入以下來源" in output
        assert all(str(path) in output for path in queue._batch_fit_suggestion(
            sources[:2], estimates, available
        ))
    else:
        assert reached_plan == [True]


def test_run_refuses_tight_space_before_full_target_integrity_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, sources, _items = _prepare(tmp_path, monkeypatch)
    called: list[str] = []

    class EmptyDisk:
        total = 100
        used = 100
        free = 0

    def empty_disk(_path: str | os.PathLike[str]) -> EmptyDisk:
        return EmptyDisk()

    def fail_full_check(_target: Path) -> None:
        called.append("full check")

    monkeypatch.setattr(queue.shutil, "disk_usage", empty_disk)
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: 0)
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr(
        merge, "_prepare_import_target", fail_full_check
    )
    arguments = ["run", "--clone-target", str(target)]
    for source in sources:
        arguments.extend(("--source", str(source)))

    assert queue.main(arguments) == 1
    assert called == []
    capsys.readouterr()
    latest = queue._read_run_states()[0]
    assert latest["phase"] == "PREFLIGHT_FAILED"
    assert latest["reason"] == "insufficient space before full database check"


def test_run_holds_space_lease_during_full_preflight_and_releases_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, sources, _items = _prepare(tmp_path, monkeypatch)
    observed: list[bool] = []

    def inspect_preflight(
        _sources: list[Path],
        _target: Path,
        *,
        clone_target: Path | None,
        space_lease: queue._QueueSpaceLease | None,
    ) -> tuple[list[queue.Item], list[str]]:
        del clone_target
        observed.append(space_lease is not None and space_lease.held)
        return [], ["stop after proving lease is held"]

    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    monkeypatch.setattr(queue, "_plan", inspect_preflight)
    arguments = ["run", "--clone-target", str(target)]
    for source in sources:
        arguments.extend(("--source", str(source)))

    assert queue.main(arguments) == 1
    assert observed == [True]
    lease_root = merge_space.lease_root(merge.canonical_project_root())
    assert all(
        lease["code"] != f"msa-import-queue-{os.getpid()}"
        for lease in msa_space_lease._read_preview_snapshot(lease_root)
    )


def test_stop_refuses_running_phase_without_changing_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)
    run_id = "a" * 32
    state = {
        "run_id": run_id,
        "phase": "RUNNING",
        "pid": os.getpid(),
        "pid_start": queue._process_start_token(os.getpid()),
    }
    queue._write_run_state(state)
    before = queue._run_state_path(run_id).read_bytes()

    assert queue._stop_run(run_id) == 1
    assert "started writing" in capsys.readouterr().err
    assert queue._run_state_path(run_id).read_bytes() == before


@pytest.mark.parametrize("phase", ["PREFLIGHT", "WAITING_OWNER", "WAITING_SPACE"])
def test_stop_requests_interrupt_and_waits_for_cleanup(
    phase: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)

    def approve_stop(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        return "y"

    monkeypatch.setattr(queue, "confirm_owner_write", approve_stop)
    run_id = "b" * 32
    queue._write_run_state(
        {
            "run_id": run_id,
            "phase": phase,
            "pid": os.getpid(),
            "pid_start": queue._process_start_token(os.getpid()),
        }
    )
    signals: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        signals.append((pid, sig))
        if sig == queue.signal.SIGINT:
            state = queue._load_run_state(run_id)
            state["phase"] = "INTERRUPTED"
            queue._write_run_state(state)

    monkeypatch.setattr(queue.os, "kill", fake_kill)

    assert queue._stop_run(run_id) == 0
    assert signals[-1] == (os.getpid(), queue.signal.SIGINT)


@pytest.mark.parametrize("piped", [False, True])
def test_nonterminal_and_pipe_do_not_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, piped: bool
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    before = _hash(target)
    if piped:
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"y\n")
        os.close(write_fd)
        stream = os.fdopen(read_fd, "r", encoding="utf-8")
    else:
        stream = io.StringIO("y\n")
    master, slave = pty.openpty()
    try:
        with (
            stream,
            os.fdopen(slave, "w", encoding="utf-8") as output,
            monkeypatch.context() as patch,
        ):
            patch.setattr("sys.stdin", stream)
            patch.setattr("sys.stdout", output)
            arguments = ["run", "--clone-target", str(target)]
            for item in items:
                arguments.extend(["--source", str(item.source)])
            assert queue.main(arguments) == 1
    finally:
        os.close(master)
    assert _hash(target) == before
    assert queue._status_snapshot()["current_run"]["phase"] == "TERMINAL_MISMATCH"
    assert not queue._state_path().exists()


def test_overlapping_sources_are_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target, source = _world(tmp_path, monkeypatch)
    second = _stage(tmp_path / "other" / "stage.sqlite3")
    before = _hash(target)
    with pytest.raises(ValueError, match="overlapping strategies"):
        queue._inventory([source, second], target)
    assert _hash(target) == before


def test_projection_matches_preview_with_existing_other_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _ = _world(tmp_path, monkeypatch)
    (target.parent / "clone-merge-changelog.jsonl").touch()
    sources = _sources(tmp_path)
    _seed_target_run(
        target, run_id="existing-run", strategy_id="atomic0-strategy", execution_version="other"
    )
    items, errors = queue._plan(sources, target, clone_target=target)
    assert not errors
    counts = {item.source: len(item.approval["activation"]) for item in items if item.approval}
    assert counts[sources[0]] == 0
    assert counts[sources[1]] == counts[sources[2]] == 1
    for item in items:
        observed: list[dict[str, Any]] = []
        assert merge._merge_and_activate_single_version_cohorts(
            item.source,
            execute=False,
            clone_target=target,
            allow_identical_overlap=False,
            accept_activated_holds=False,
            preview_observer=observed.append,
            backup_path=item.backup_path,
        ) == 0
        assert observed == [item.approval]


def test_low_battery_stops_before_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    before = _hash(target)

    def low_power() -> bool:
        return True

    monkeypatch.setattr(queue, "_low_battery", low_power)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 1
    assert _hash(target) == before


def test_space_shortage_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    before = _hash(target)

    class Usage:
        free = 0

    def empty_disk(_path: object) -> Usage:
        return Usage()

    monkeypatch.setattr(queue.shutil, "disk_usage", empty_disk)
    errors = queue._space(items, target)
    assert errors and "insufficient space" in errors[0]
    assert _hash(target) == before


def test_low_battery_between_imports_preserves_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    original = merge._merge_and_activate_single_version_cohorts
    first_hash = ""
    calls = 0

    def low_power() -> bool:
        return calls >= 1

    def capture(*args: object, **kwargs: object) -> int:
        nonlocal calls, first_hash
        result = original(*args, **kwargs)  # type: ignore[arg-type]
        calls += 1
        first_hash = _hash(target)
        return result

    monkeypatch.setattr(queue, "_low_battery", low_power)
    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", capture)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 1
    assert calls == 1
    assert _hash(target) == first_hash


def test_space_shortage_between_imports_preserves_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    original = merge._merge_and_activate_single_version_cohorts
    remaining_hashes = [_hash(item.source) for item in items[1:]]
    first_hash = ""
    calls = 0
    now = 0.0

    class Usage:
        free = 0

    def empty_disk(_path: object) -> Usage:
        return Usage()

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def capture(*args: object, **kwargs: object) -> int:
        nonlocal calls, first_hash
        result = original(*args, **kwargs)  # type: ignore[arg-type]
        calls += 1
        first_hash = _hash(target)
        monkeypatch.setattr(queue.shutil, "disk_usage", empty_disk)
        return result

    monkeypatch.setattr(queue, "_space_wait_monotonic", fake_monotonic)
    monkeypatch.setattr(queue, "_space_wait_sleep", fake_sleep)
    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", capture)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 1
    assert calls == 1
    assert _hash(target) == first_hash
    assert [_hash(item.source) for item in items[1:]] == remaining_hashes


def test_backup_retention_refusal_stops_between_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    real_merge = merge._merge_and_activate_single_version_cohorts
    calls = 0

    def capture(*args: object, **kwargs: object) -> int:
        nonlocal calls
        calls += 1
        return real_merge(*args, **kwargs)  # type: ignore[arg-type]

    def refuse(*_args: object, **_kwargs: object) -> int:
        return 1

    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", capture)
    monkeypatch.setattr(msa_backup_retention, "execute_approved_cleanup", refuse)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 1
    assert calls == 1
    assert items[0].backup_path is not None and items[0].backup_path.is_file()


def test_estimated_permanent_growth_matches_small_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    for index, item in enumerate(items):
        with sqlite3.connect(item.source) as connection:
            (cell_identity, payload_json) = connection.execute(
                "SELECT cell_identity,payload_json FROM replay_backfill_cells"
            ).fetchone()
            payload = json.loads(payload_json)
            payload["synthetic_size_probe"] = "x" * (2 * 1024 * 1024)
            connection.execute(
                "UPDATE replay_backfill_cells SET payload_json=? WHERE cell_identity=?",
                (json.dumps(payload, separators=(",", ":")), cell_identity),
            )
        with sqlite3.connect(item.source) as connection:
            manifest = build_stage_merge_manifest(
                connection,
                task_id=f"growth-{index}",
                db_path=str(item.source),
                db_sha256=merge.source_database_hash(item.source),
                store_commit="a" * 40,
                created_at="2026-01-01T00:00:00Z",
                code_inventory=set(),
            )
        (item.source.parent / "MERGE_PENDING.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
        )
    items, errors = queue._plan([item.source for item in items], target, clone_target=target)
    assert not errors
    initial_size = target.stat().st_size
    estimated_growth = sum(item.estimate.growth_bytes for item in items)
    assert _run_with_answer(monkeypatch, target, items, b"y\n") == 0
    actual_growth = target.stat().st_size - initial_size
    assert actual_growth > 0
    assert abs(estimated_growth - actual_growth) / actual_growth <= 0.2


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ("Now drawing from 'AC Power'\n", False),
        ("Now drawing from 'Battery Power'\n -InternalBattery-0 39%; discharging", True),
        ("Now drawing from 'Battery Power'\n -InternalBattery-0 40%; discharging", False),
    ],
)
def test_power_reader_checks_actual_source(
    monkeypatch: pytest.MonkeyPatch, output: str, expected: bool
) -> None:
    def run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, output, "")

    monkeypatch.setattr(queue.sys, "platform", "darwin")
    monkeypatch.setattr(queue.subprocess, "run", run)
    assert power_guard() is expected


def test_unknown_power_source_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 1, "", "error")

    monkeypatch.setattr(queue.sys, "platform", "darwin")
    monkeypatch.setattr(queue.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="power state"):
        power_guard()


def test_status_is_read_only_without_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)

    def fail_plan(*_args: object, **_kwargs: object) -> tuple[list[queue.Item], list[str]]:
        raise AssertionError("status ran a preflight")

    monkeypatch.setattr(
        queue, "_plan", fail_plan
    )

    assert queue.main(["status"]) == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert snapshot["status"] == "IDLE"
    assert snapshot["items"] == []
    assert snapshot["latest_result"] is None
    assert not state_path.exists()
    assert not state_path.with_name("runs").exists()


def test_status_lists_overlapping_preflight_runs_without_replacing_last_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)
    previous: dict[str, Any] = {
        "items": [{"source": "prior.sqlite3", "state": "完成"}],
        "reason": None,
        "pid": 321,
    }
    queue._write_state(previous)
    old_bytes = state_path.read_bytes()

    first = queue._new_run_state([tmp_path / "one.sqlite3", tmp_path / "two.sqlite3"])
    second = queue._new_run_state([tmp_path / "three.sqlite3", tmp_path / "four.sqlite3"])
    first["phase"] = "WAITING_OWNER"
    first["items"] = [{"source": "one.sqlite3", "state": "未開始"}]
    second["phase"] = "PREFLIGHT"
    queue._write_run_state(first)
    queue._write_run_state(second)

    snapshot = queue._status_snapshot()
    assert snapshot["status"] in {"WAITING_OWNER", "PREFLIGHT"}
    assert {run["run_id"] for run in snapshot["active_runs"]} == {
        first["run_id"], second["run_id"]
    }
    assert snapshot["fields_scope"] == "current_run"
    assert snapshot["pid"] == snapshot["current_run"]["pid"]
    assert snapshot["items"] == snapshot["current_run"]["items"]
    assert snapshot["latest_result"] == previous
    assert state_path.read_bytes() == old_bytes


def test_format_status_labels_previous_result_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)
    previous = {
        "items": [{"source": "previous.sqlite3", "state": "完成"}],
        "reason": "old failure",
        "pid": 111,
    }
    queue._write_state(previous)
    current = queue._new_run_state([tmp_path / "current.sqlite3"])
    current.update(
        phase="RUNNING",
        items=[{"source": "current.sqlite3", "state": "進行中"}],
        current_item=1,
    )
    queue._write_run_state(current)

    snapshot = queue._status_snapshot()
    rendered = queue.format_queue_status(snapshot)
    assert snapshot["items"] == current["items"]
    assert snapshot["reason"] is None
    assert snapshot["pid"] == current["pid"]
    assert snapshot["fields_scope"] == "current_run"
    assert "執行中" in rendered and str(current["pid"]) in rendered
    assert "上次佇列結果" in rendered and "old failure" in rendered


def test_repeated_launch_does_not_replace_pending_batch_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _ = _world(tmp_path, monkeypatch)
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)
    active = queue._new_run_state([tmp_path / "already-written.sqlite3"])
    active.update(
        phase="RUNNING",
        items=[{"source": "already-written.sqlite3", "state": "待整批檢查"}],
    )
    queue._write_run_state(active)
    queue._write_state(active)
    saved_latest = state_path.read_bytes()
    saved_active = queue._run_state_path(active["run_id"]).read_bytes()
    marker: dict[str, Any] = {
        "run_id": active["run_id"],
        "target": str(target),
        "batch_before_sha256": "0" * 64,
        "batch_backup_path": str(tmp_path / "batch-backup.sqlite3"),
        "status": "PENDING_BATCH_CHECK", "written_items": [],
    }
    queue._write_batch_marker(target, marker)

    duplicate = queue._new_run_state(
        [tmp_path / "duplicate-a.sqlite3", tmp_path / "duplicate-b.sqlite3"]
    )
    with pytest.raises(ValueError, match="待整批檢查"):
        queue._run([], target, target, run_state=duplicate)

    assert queue._run_state_path(active["run_id"]).read_bytes() == saved_active
    assert state_path.read_bytes() == saved_latest


def test_status_marks_reused_pid_as_unknown_not_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)
    run = queue._new_run_state([])
    run.update(pid=7654321, pid_start="old process start", phase="RUNNING")
    queue._write_run_state(run)

    def alive(_pid: int) -> bool:
        return True

    def different_start(_pid: int) -> str:
        return "new process start"

    monkeypatch.setattr(queue, "_process_is_alive", alive)
    monkeypatch.setattr(queue, "_process_start_token", different_start)

    snapshot = queue._status_snapshot()
    assert snapshot["status"] == "PID_REUSED"
    assert snapshot["active_runs"] == []
    assert snapshot["uncertain_runs"][0]["observed_phase"] == "PID_REUSED"


def test_status_marks_dead_preconfirmation_process_as_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)
    run = queue._new_run_state([])
    run.update(pid=7654321, pid_start="old process start", phase="WAITING_OWNER")
    queue._write_run_state(run)

    def dead(_pid: int) -> bool:
        return False

    monkeypatch.setattr(queue, "_process_is_alive", dead)

    snapshot = queue._status_snapshot()
    assert snapshot["status"] == "INTERRUPTED"
    assert snapshot["active_runs"] == []
    assert snapshot["current_run"]["observed_phase"] == "INTERRUPTED"


def test_status_exposes_corrupt_run_state_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)
    run_id = "a" * 32
    run_path = state_path.with_name("runs") / run_id / "state.json"
    run_path.parent.mkdir(parents=True)
    run_path.write_text("{not json", encoding="utf-8")

    snapshot = queue._status_snapshot()
    assert snapshot["status"] == "UNKNOWN"
    assert snapshot["current_run"]["run_id"] == run_id
    assert snapshot["uncertain_runs"][0]["phase"] == "UNKNOWN"


@contextmanager
def _tty_stdin(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    master, slave = pty.openpty()
    try:
        with os.fdopen(slave, "r", encoding="utf-8") as terminal, monkeypatch.context() as patch:
            patch.setattr("sys.stdin", terminal)
            yield
    finally:
        os.close(master)


def _write_other_lease(
    lease_dir: Path, code: str, need_gib: float, *, pid: int | None = None
) -> Path:
    lease_dir.mkdir(parents=True, exist_ok=True)
    now = msa_space_lease._now_taipei()
    lease_path = lease_dir / f"{code}.json"
    lease_path.write_text(
        json.dumps(
            {
                "code": code,
                "need_gib": need_gib,
                "pid": os.getpid() if pid is None else pid,
                "created_at": now.isoformat(),
                "expires_at": (now + msa_space_lease.dt.timedelta(hours=2)).isoformat(),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return lease_path


def test_k1_waits_for_other_reservation_after_confirmation_and_completes_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, sources, _ = _prepare(tmp_path, monkeypatch)
    lease_dir = merge_space.lease_root(merge.canonical_project_root())
    free_bytes = 5 * 1024**3

    class TightDisk:
        total = 20 * 1024**3
        used = 15 * 1024**3
        free = free_bytes

    def tight_disk(_path: object) -> TightDisk:
        return TightDisk()

    monkeypatch.setattr(queue.shutil, "disk_usage", tight_disk)
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: free_bytes)
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)

    plan_calls = 0
    real_plan = queue._plan

    def counting_plan(*args: Any, **kwargs: Any) -> tuple[list[queue.Item], list[str]]:
        nonlocal plan_calls
        plan_calls += 1
        return real_plan(*args, **kwargs)

    other_lease: Path | None = None
    observed_during_confirm: list[dict[str, Any]] = []

    def confirm_then_block(_prompt: str, *, notification_message: str) -> str:
        nonlocal other_lease
        del notification_message
        observed_during_confirm.append(queue._status_snapshot())
        # Another task reserves 4.5 GiB right after Owner answers y.
        other_lease = _write_other_lease(lease_dir, "other-task-k1", 4.5)
        return "y"

    now = 0.0
    slept: list[float] = []
    observed_wait_snapshots: list[dict[str, Any]] = []

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        slept.append(seconds)
        observed_wait_snapshots.append(queue._status_snapshot())
        now += seconds
        if len(slept) == 2 and other_lease is not None:
            other_lease.unlink(missing_ok=True)

    monkeypatch.setattr(queue, "_plan", counting_plan)
    monkeypatch.setattr(queue, "confirm_owner_write", confirm_then_block)
    monkeypatch.setattr(queue, "_space_wait_monotonic", fake_monotonic)
    monkeypatch.setattr(queue, "_space_wait_sleep", fake_sleep)

    argv = ["run", "--clone-target", str(target)]
    for source in sources:
        argv.extend(["--source", str(source)])
    with _tty_stdin(monkeypatch):
        assert queue.main(argv) == 0

    stdout = capsys.readouterr().out
    assert plan_calls == 1
    assert slept == [60.0, 60.0]
    assert observed_during_confirm[0]["status"] == "WAITING_OWNER"
    assert observed_during_confirm[0]["status_label"] == "等 Owner"
    assert observed_wait_snapshots[0]["status"] == "WAITING_SPACE"
    assert observed_wait_snapshots[0]["status_label"] == "等空間"
    assert observed_wait_snapshots[0]["current_item"] == 1
    assert observed_wait_snapshots[0]["total_items"] == 3
    assert observed_wait_snapshots[0]["item_progress"] == "1/3"
    assert "SPACE_WAIT" in stdout
    assert "RESERVED_BY other-task-k1" in stdout

    final_snapshot = queue._status_snapshot()
    assert final_snapshot["status"] == "COMPLETED"
    assert final_snapshot["status_label"] == "完成"
    assert final_snapshot["item_progress"] == "3/3"
    assert all(item["state"] == "完成" for item in final_snapshot["items"])
    reserved, holders = merge_space.reserved_by_others(lease_dir, free_bytes)
    assert reserved == 0 and holders == []


@pytest.mark.parametrize("mutation", ["source", "manifest", "target", "backup"])
def test_k2_mutation_during_space_wait_is_rejected_with_zero_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    lease_dir = merge_space.lease_root(merge.canonical_project_root())
    free_bytes = 5 * 1024**3

    class TightDisk:
        total = 20 * 1024**3
        used = 15 * 1024**3
        free = free_bytes

    def tight_disk(_path: object) -> TightDisk:
        return TightDisk()

    monkeypatch.setattr(queue.shutil, "disk_usage", tight_disk)
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: free_bytes)
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)

    other_lease: Path | None = None
    merge_calls = 0

    def fail_if_merge_called(*_args: object, **_kwargs: object) -> int:
        nonlocal merge_calls
        merge_calls += 1
        return 0

    def confirm_then_block(_prompt: str, *, notification_message: str) -> str:
        nonlocal other_lease
        del notification_message
        other_lease = _write_other_lease(lease_dir, "other-task-k2", 4.5)
        return "y"

    now = 0.0
    post_mutation_target_hash = ""

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now, post_mutation_target_hash
        now += seconds
        if mutation == "source":
            with items[0].source.open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                byte = stream.read(1)
                stream.seek(-1, os.SEEK_END)
                stream.write(bytes([byte[0] ^ 1]))
        elif mutation == "manifest":
            manifest_path = items[0].source.parent / "MERGE_PENDING.json"
            manifest_path.write_text(
                manifest_path.read_text(encoding="utf-8") + " ", encoding="utf-8"
            )
        elif mutation == "target":
            with sqlite3.connect(target) as connection:
                connection.execute("CREATE TABLE IF NOT EXISTS k2_probe (id INTEGER)")
                connection.execute("INSERT INTO k2_probe VALUES (1)")
        elif mutation == "backup":
            extra_backup = target.parent / f"{target.name}.20260101T000001Z.{'a' * 32}.sqlite3"
            extra_backup.write_bytes(target.read_bytes())
            changelog = target.parent / "clone-merge-changelog.jsonl"
            changelog.write_text(
                json.dumps(
                    {
                        "time_utc": "2026-01-01T00:00:01Z",
                        "backup": str(extra_backup),
                        "backup_kind": "apfs_clone",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        post_mutation_target_hash = _hash(target)
        if other_lease is not None:
            other_lease.unlink(missing_ok=True)

    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", fail_if_merge_called)
    monkeypatch.setattr(queue, "confirm_owner_write", confirm_then_block)
    monkeypatch.setattr(queue, "_space_wait_monotonic", fake_monotonic)
    monkeypatch.setattr(queue, "_space_wait_sleep", fake_sleep)

    assert queue._run(items, target, target) == 1
    assert merge_calls == 0
    assert post_mutation_target_hash
    assert _hash(target) == post_mutation_target_hash
    snapshot = queue._status_snapshot()
    assert snapshot["status"] == "FAILED"
    assert snapshot["status_label"] == "失敗"
    reserved, holders = merge_space.reserved_by_others(lease_dir, free_bytes)
    assert reserved == 0 and holders == []


def test_k3_timeout_releases_lease_and_preserves_first_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    lease_dir = merge_space.lease_root(merge.canonical_project_root())
    free_bytes = 5 * 1024**3

    class TightDisk:
        total = 20 * 1024**3
        used = 15 * 1024**3
        free = free_bytes

    def tight_disk(_path: object) -> TightDisk:
        return TightDisk()

    monkeypatch.setattr(queue.shutil, "disk_usage", tight_disk)
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: free_bytes)
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    def approve_yes(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        return "y"

    monkeypatch.setattr(queue, "confirm_owner_write", approve_yes)

    real_merge = merge._merge_and_activate_single_version_cohorts
    first_hash = ""
    calls = 0

    def after_first_block(*args: object, **kwargs: object) -> int:
        nonlocal calls, first_hash
        result = real_merge(*args, **kwargs)  # type: ignore[arg-type]
        calls += 1
        first_hash = _hash(target)
        _write_other_lease(lease_dir, "other-task-k3-timeout", 4.5)
        return result

    now = 0.0
    sleep_count = 0

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now, sleep_count
        sleep_count += 1
        now += seconds

    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", after_first_block)
    monkeypatch.setattr(queue, "_space_wait_monotonic", fake_monotonic)
    monkeypatch.setattr(queue, "_space_wait_sleep", fake_sleep)

    with _tty_stdin(monkeypatch):
        assert queue._run(items, target, target) == 1
    assert calls == 1
    assert sleep_count == 60
    assert _hash(target) == first_hash
    snapshot = queue._status_snapshot()
    assert snapshot["status"] == "FAILED"
    assert [item["state"] for item in snapshot["items"]] == ["完成", "未開始", "未開始"]
    assert not (lease_dir / f"msa-import-queue-{os.getpid()}.json").exists()
    _, holders = merge_space.reserved_by_others(lease_dir, free_bytes)
    assert all("msa-import-queue-" not in holder for holder in holders)


def test_k3_ctrl_c_releases_lease_and_preserves_first_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    lease_dir = merge_space.lease_root(merge.canonical_project_root())
    free_bytes = 5 * 1024**3

    class TightDisk:
        total = 20 * 1024**3
        used = 15 * 1024**3
        free = free_bytes

    def tight_disk(_path: object) -> TightDisk:
        return TightDisk()

    monkeypatch.setattr(queue.shutil, "disk_usage", tight_disk)
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: free_bytes)
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)
    def approve_yes(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        return "y"

    monkeypatch.setattr(queue, "confirm_owner_write", approve_yes)

    real_merge = merge._merge_and_activate_single_version_cohorts
    first_hash = ""
    calls = 0

    def after_first_block(*args: object, **kwargs: object) -> int:
        nonlocal calls, first_hash
        result = real_merge(*args, **kwargs)  # type: ignore[arg-type]
        calls += 1
        first_hash = _hash(target)
        _write_other_lease(lease_dir, "other-task-k3-ctrlc", 4.5)
        return result

    def interrupt_sleep(_seconds: float) -> None:
        raise KeyboardInterrupt("simulated Ctrl-C")

    monkeypatch.setattr(merge, "_merge_and_activate_single_version_cohorts", after_first_block)
    monkeypatch.setattr(queue, "_space_wait_sleep", interrupt_sleep)

    with _tty_stdin(monkeypatch):
        assert queue._run(items, target, target) == 1
    assert calls == 1
    assert _hash(target) == first_hash
    snapshot = queue._status_snapshot()
    assert snapshot["status"] == "INTERRUPTED"
    assert snapshot["status_label"] == "中斷"
    assert [item["state"] for item in snapshot["items"]] == ["完成", "未開始", "未開始"]
    assert not (lease_dir / f"msa-import-queue-{os.getpid()}.json").exists()
    _, holders = merge_space.reserved_by_others(lease_dir, free_bytes)
    assert all("msa-import-queue-" not in holder for holder in holders)


def test_k3_sigkill_uncounts_lease_and_preserves_first_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, items = _prepare(tmp_path, monkeypatch)
    # Complete item 1 first so we can verify its committed data survives SIGKILL.
    with _tty_stdin(monkeypatch):
        assert merge._merge_and_activate_single_version_cohorts(
            items[0].source,
            execute=True,
            clone_target=target,
            allow_identical_overlap=False,
            accept_activated_holds=False,
            confirmation=lambda value: value == items[0].approval,
            backup_path=items[0].backup_path,
        ) == 0
    first_hash = _hash(target)

    lease_dir = merge_space.lease_root(merge.canonical_project_root())
    lease_dir.mkdir(parents=True, exist_ok=True)
    ready_file = tmp_path / "child-ready"
    state_path = queue._state_path()
    child_code = f"""
import json, os, time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tools import msa_import_queue as queue

pid = os.getpid()
lease_dir = Path({str(lease_dir)!r})
now = datetime.now(UTC)
(lease_dir / f"msa-import-queue-{{pid}}.json").write_text(
    json.dumps({{
        "code": f"msa-import-queue-{{pid}}",
        "need_gib": 2.0,
        "pid": pid,
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=2)).isoformat(),
    }}) + "\\n",
    encoding="utf-8",
)
queue._state_path = lambda: Path({str(state_path)!r})
run_state = queue._new_run_state([Path({str(items[0].source)!r}), Path({str(items[1].source)!r})])
run_state["phase"] = "WAITING_SPACE"
run_state["current_item"] = 2
run_state["total_items"] = 2
run_state["item_progress"] = "2/2"
run_state["items"] = [
    {{"source": {str(items[0].source)!r}, "state": "完成"}},
    {{"source": {str(items[1].source)!r}, "state": "等空間"}},
]
queue._write_run_state(run_state)
Path({str(ready_file)!r}).write_text("ready", encoding="utf-8")
time.sleep(60)
"""
    env = {
        **os.environ,
        "PYTHONPATH": (
            f"{Path(__file__).resolve().parents[2]}:"
            f"{Path(__file__).resolve().parents[2] / 'src'}"
        ),
    }
    proc = subprocess.Popen([sys.executable, "-c", child_code], env=env)
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ready_file.exists()

        free_bytes = 10 * 1024**3
        reserved_alive, holders_alive = merge_space.reserved_by_others(lease_dir, free_bytes)
        assert reserved_alive > 0
        assert any(f"msa-import-queue-{proc.pid}" in holder for holder in holders_alive)
        alive_snapshot = queue._status_snapshot()
        assert alive_snapshot["status"] == "WAITING_SPACE"
        assert alive_snapshot["status_label"] == "等空間"
        assert alive_snapshot["item_progress"] == "2/2"

        proc.kill()
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    reserved_after, holders_after = merge_space.reserved_by_others(lease_dir, free_bytes)
    assert reserved_after == 0
    assert holders_after == []
    dead_snapshot = queue._status_snapshot()
    assert dead_snapshot["status"] == "INTERRUPTED"
    assert dead_snapshot["status_label"] == "中斷"
    assert _hash(target) == first_hash


def test_preflight_holds_largest_item_lease_deducts_own_usage_and_releases_on_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, sources, _ = _prepare(tmp_path, monkeypatch)
    lease_dir = merge_space.lease_root(merge.canonical_project_root())
    free_bytes = 10 * 1024**3
    monkeypatch.setattr(queue, "_visible_terminal", lambda: True)

    observed_reserved_before_usage: list[int] = []
    observed_reserved_after_usage: list[int] = []

    def inspect_and_reject(_prompt: str, *, notification_message: str) -> str:
        del notification_message
        lease_file = lease_dir / f"msa-import-queue-{os.getpid()}.json"
        assert lease_file.is_file()
        lease_data = json.loads(lease_file.read_text(encoding="utf-8"))
        paths = [Path(p) for p in lease_data.get("paths", [])]
        assert any(p.name.endswith("-journal") for p in paths)
        reserved_before, _ = merge_space.reserved_by_others(lease_dir, free_bytes)
        observed_reserved_before_usage.append(reserved_before)
        # Simulate own written bytes on a tracked lease path; reservation must deduct it.
        journal_path = next(p for p in paths if p.name.endswith("-journal"))
        journal_path.write_bytes(b"x" * (4 * 1024 * 1024))
        reserved_after, _ = merge_space.reserved_by_others(lease_dir, free_bytes)
        observed_reserved_after_usage.append(reserved_after)
        journal_path.unlink(missing_ok=True)
        return "n"

    monkeypatch.setattr(queue, "confirm_owner_write", inspect_and_reject)
    argv = ["run", "--clone-target", str(target)]
    for source in sources:
        argv.extend(["--source", str(source)])
    assert queue.main(argv) == 1

    assert observed_reserved_before_usage and observed_reserved_after_usage
    assert observed_reserved_after_usage[0] < observed_reserved_before_usage[0]
    reserved_final, holders_final = merge_space.reserved_by_others(lease_dir, free_bytes)
    assert reserved_final == 0 and holders_final == []
    snapshot = queue._status_snapshot()
    assert snapshot["status"] == "REJECTED"
    assert snapshot["status_label"] == "拒絕"
