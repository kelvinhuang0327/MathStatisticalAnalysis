from __future__ import annotations

import importlib.util
import json
import multiprocessing as mp
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> FixedDateTime:
        value = cls(2026, 1, 1, tzinfo=UTC)
        return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)


def load_tool() -> ModuleType:
    script = Path(__file__).resolve().parents[1] / "tools" / "msa_planner_snapshot.py"
    spec = importlib.util.spec_from_file_location("msa_planner_snapshot", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cache_rejects_old_and_changed_main(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()
    monkeypatch.setattr(tool, "datetime", FixedDateTime)
    now = FixedDateTime(2026, 1, 1, tzinfo=UTC)
    snapshot: dict[str, Any] = {
        "schema_version": tool.SCHEMA_VERSION,
        "created_at": now.isoformat(),
        "main_commit": "one",
        "fields": {"forward_forecast": {"value": "UNKNOWN"}},
    }
    assert tool.valid(snapshot, "one", 600)
    assert not tool.valid(snapshot, "two", 600)
    snapshot["created_at"] = (now - timedelta(seconds=601)).isoformat()
    assert not tool.valid(snapshot, "one", 600)


def test_old_cache_without_forecast_source_is_invalidated() -> None:
    tool = load_tool()
    snapshot: dict[str, Any] = {
        "schema_version": tool.SCHEMA_VERSION,
        "created_at": "2026-01-01T00:00:00+00:00",
        "main_commit": "one",
        "fields": {"claims": {"value": []}},
    }

    assert not tool.valid(snapshot, "one", 600)


def test_corrupt_claims_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()
    root = tmp_path / "planner-claims"
    root.mkdir()
    (root / "bad.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(tool, "SCRATCH", tmp_path)
    with pytest.raises(tool.IncompleteSourceScan) as raised:
        tool.collect_claims()
    assert raised.value.source == "claims"
    assert raised.value.coverage["complete"] is False
    assert raised.value.coverage["files_seen"] == 1


def test_claim_scan_limit_reports_partial_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = load_tool()
    root = tmp_path / "planner-claims"
    root.mkdir()
    for name in ("one.json", "two.json"):
        (root / name).write_text('{"events": []}', encoding="utf-8")
    monkeypatch.setattr(tool, "SCRATCH", tmp_path)
    monkeypatch.setattr(tool, "CLAIM_MAX_FILES", 1)

    with pytest.raises(tool.IncompleteSourceScan) as raised:
        tool.collect_claims()

    assert raised.value.source == "claims"
    assert raised.value.coverage["complete"] is False
    assert raised.value.coverage["files_seen"] == 2
    assert raised.value.coverage["files_read"] == 0


def test_task_scan_keeps_active_and_recent_done_skips_old_done_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = load_tool()
    monkeypatch.setattr(tool, "SCRATCH", tmp_path)
    monkeypatch.setattr(tool, "datetime", FixedDateTime)
    now = FixedDateTime(2026, 1, 1, tzinfo=UTC)
    root = tmp_path / "run-guard-20261228"
    active = root / "active-task"
    recent = root / "recent-task"
    old = root / "old-task"
    released = root / "released-task"
    for directory in (active, recent, old, released):
        directory.mkdir(parents=True)
    active.joinpath("owner.json").write_text(
        json.dumps({"code": "active-task", "created_at": now.isoformat()}),
        encoding="utf-8",
    )
    recent.joinpath("DONE").write_text(
        json.dumps({"code": "recent-task", "finished_at": now.isoformat()}),
        encoding="utf-8",
    )
    old.joinpath("DONE").write_text(
        json.dumps({"code": "old-task", "finished_at": (now - timedelta(hours=25)).isoformat()}),
        encoding="utf-8",
    )
    old.joinpath("owner.json").write_text("not needed after old DONE", encoding="utf-8")
    released.joinpath("RELEASED").touch()
    released.joinpath("owner.json").write_text("not needed after RELEASED", encoding="utf-8")
    cross_date_root = tmp_path / "run-guard-20261229"
    cross_date_active = cross_date_root / "cross-date-active"
    cross_date_active.mkdir(parents=True)
    cross_date_active.joinpath("owner.json").write_text(
        json.dumps({"code": "cross-date-active", "created_at": now.isoformat()}),
        encoding="utf-8",
    )

    result = tool.collect_tasks()

    assert [row["code"] for row in result["active"]] == [
        "active-task",
        "cross-date-active",
    ]
    assert [row["code"] for row in result["finished_24h"]] == ["recent-task"]


def test_task_scan_limit_is_unknown_not_an_incomplete_empty_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = load_tool()
    monkeypatch.setattr(tool, "SCRATCH", tmp_path)
    monkeypatch.setattr(tool, "TASK_MAX_DIRECTORIES", 1)
    monkeypatch.setattr(tool, "datetime", FixedDateTime)
    now = FixedDateTime(2026, 1, 1, tzinfo=UTC)
    root = tmp_path / "run-guard-20261228"
    for name in ("one", "two"):
        directory = root / name
        directory.mkdir(parents=True)
        directory.joinpath("owner.json").write_text(
            json.dumps({"code": name, "created_at": now.isoformat()}),
            encoding="utf-8",
        )

    with pytest.raises(tool.IncompleteSourceScan) as raised:
        tool.collect_tasks()

    assert raised.value.source == "tasks"
    assert raised.value.coverage["complete"] is False
    assert raised.value.coverage["directories_seen"] == 2


def test_claims_load_from_standalone_snapshot_worker(tmp_path: Path) -> None:
    script = Path(__file__).resolve().parents[1] / "tools" / "msa_planner_snapshot.py"
    scratch = tmp_path / "scratch"
    claims = scratch / "planner-claims"
    claims.mkdir(parents=True)
    (claims / "synthetic.json").write_text(
        json.dumps(
            {
                "events": [
                    {
                        "action": "claim",
                        "code": "synthetic-l4ps1",
                        "claimant": "test",
                        "goal": "standalone source import",
                        "time": "2026-01-01T00:00:00+00:00",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    program = """
import importlib.util
import json
import pathlib
import sys
from datetime import UTC, datetime
class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        value = cls(2026, 1, 1, tzinfo=UTC)
        return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)
spec = importlib.util.spec_from_file_location('snapshot', sys.argv[1])
assert spec is not None and spec.loader is not None
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
tool.SCRATCH = pathlib.Path(sys.argv[2])
tool.datetime = FixedDateTime
print(json.dumps(tool.collect_claims()))
"""

    completed = subprocess.run(
        [sys.executable, "-I", "-c", program, str(script), str(scratch)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert len(result) == 1
    assert result[0]["code"] == "synthetic-l4ps1"
    assert result[0]["run_status"] == "not-registered"


def test_source_failures_are_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()

    class Connection:
        payload: dict[str, Any]

        def send(self, value: dict[str, Any]) -> None:
            self.payload = value

        def close(self) -> None:
            pass

    conn = Connection()

    def fail() -> None:
        raise TimeoutError("simulated timeout")

    monkeypatch.setitem(tool.SOURCES, "prs", fail)
    tool.worker("prs", conn)
    assert conn.payload["value"] == "UNKNOWN"
    assert "simulated timeout" in conn.payload["reason"]


def test_incomplete_scan_worker_reports_partial_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()

    class Connection:
        payload: dict[str, Any]

        def send(self, value: dict[str, Any]) -> None:
            self.payload = value

        def close(self) -> None:
            pass

    conn = Connection()

    def incomplete() -> None:
        raise tool.IncompleteSourceScan(
            "tasks", "test budget", {"scope": "synthetic tasks", "directories_seen": 1}
        )

    monkeypatch.setitem(tool.SOURCES, "tasks", incomplete)
    tool.worker("tasks", conn)

    assert conn.payload["value"] == "UNKNOWN"
    assert conn.payload["status"] == "PARTIAL"
    assert conn.payload["coverage"]["complete"] is False
    assert conn.payload["coverage"]["scope"] == "synthetic tasks"


def test_concurrent_refresh_single_calculation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = load_tool()
    monkeypatch.setattr(tool, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(tool, "main_commit", lambda: "commit")
    counter = tmp_path / "counter"

    def calculate(commit: str, budget: float = 30) -> dict[str, Any]:
        with counter.open("a", encoding="utf-8") as f:
            f.write("one\n")
        time.sleep(1)
        return {
            "schema_version": tool.SCHEMA_VERSION,
            "created_at": tool.stamp(),
            "main_commit": commit,
            "fields": {"forward_forecast": {"value": "UNKNOWN"}},
        }

    monkeypatch.setattr(tool, "compute", calculate)
    ctx = mp.get_context("fork")
    gate = ctx.Event()
    results = ctx.Queue()

    def run() -> None:
        gate.wait()
        results.put(tool.snapshot(600, True))

    procs = [ctx.Process(target=run) for _ in range(5)]
    for proc in procs:
        proc.start()
    gate.set()
    try:
        snapshots = [results.get(timeout=15) for _ in procs]
        for proc in procs:
            proc.join(timeout=5)
            assert proc.exitcode == 0
        assert all(row == snapshots[0] for row in snapshots)
        assert counter.read_text(encoding="utf-8").splitlines() == ["one"]
    finally:
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
                proc.join()


def test_stopped_calculator_releases_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()
    monkeypatch.setattr(tool, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(tool, "main_commit", lambda: "commit")
    ctx = mp.get_context("fork")
    entered = ctx.Event()
    count = tmp_path / "count"

    def calculate(commit: str, budget: float = 30) -> dict[str, Any]:
        first = not count.exists()
        count.write_text("started", encoding="utf-8")
        if first:
            entered.set()
            time.sleep(20)
        return {
            "schema_version": tool.SCHEMA_VERSION,
            "created_at": tool.stamp(),
            "main_commit": commit,
            "fields": {},
        }

    monkeypatch.setattr(tool, "compute", calculate)
    first = ctx.Process(target=tool.snapshot, args=(600, True))
    first.start()
    try:
        assert entered.wait(10)
        first.terminate()
        first.join(timeout=5)
        assert not first.is_alive()
        assert tool.snapshot(600, True)["main_commit"] == "commit"
    finally:
        if first.is_alive():
            first.terminate()
            first.join()


def test_independent_sources_report_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    tool = load_tool()
    root = tmp_path / "planner-claims"
    root.mkdir()
    (root / "broken.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(tool, "SCRATCH", tmp_path)

    def failing_run(*args: str, timeout: float = 15) -> str:
        if args[0] == "gh":
            raise subprocess.TimeoutExpired(args, timeout)
        if args[0] == "top":
            raise OSError("top failed")
        raise AssertionError("unexpected command")

    monkeypatch.setattr(tool, "run", failing_run)
    monkeypatch.setattr(
        tool,
        "SOURCES",
        {
            "prs": tool.collect_prs,
            "processes": tool.collect_processes,
            "claims": tool.collect_claims,
            "space": lambda: {"available_bytes": 123},
        },
    )
    result = tool.compute("commit")["fields"]
    for name in ("prs", "processes", "claims"):
        assert result[name]["value"] == "UNKNOWN"
        assert result[name]["reason"]
        assert result[name]["at"]
    assert result["space"]["value"] == {"available_bytes": 123}


def test_worker_exits_after_reader_disappears(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()
    context = mp.get_context("fork")
    entered = context.Event()

    def large_result() -> str:
        entered.set()
        time.sleep(0.5)
        return "x" * 1_000_000

    monkeypatch.setitem(tool.SOURCES, "large", large_result)
    read_end, write_end = context.Pipe(duplex=False)
    process = context.Process(target=tool.worker, args=("large", write_end, read_end))
    process.start()
    write_end.close()
    try:
        assert entered.wait(10)
        read_end.close()
        process.join(timeout=5)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
            process.join()


def _exercise_invalidation(tool: ModuleType, root: Path) -> None:
    tool.__dict__["CACHE"] = root / "cache"
    tool.__dict__["datetime"] = FixedDateTime
    current = ["first"]
    tool.__dict__["main_commit"] = lambda: current[0]
    generations: list[str] = []

    def calculate(commit: str, budget: float = 30) -> dict[str, Any]:
        generations.append(commit)
        return {
            "schema_version": tool.SCHEMA_VERSION,
            "created_at": tool.stamp(),
            "main_commit": commit,
            "generation": len(generations),
            "fields": {"forward_forecast": {"value": "UNKNOWN"}},
        }

    tool.__dict__["compute"] = calculate
    assert tool.snapshot(600, False)["generation"] == 1
    current[0] = "second"
    assert tool.snapshot(600, False)["generation"] == 2
    cache_file = tool.CACHE / "snapshot.json"
    cached = json.loads(cache_file.read_text(encoding="utf-8"))
    cached["created_at"] = (
        FixedDateTime(2026, 1, 1, tzinfo=UTC) - timedelta(seconds=601)
    ).isoformat()
    cache_file.write_text(json.dumps(cached), encoding="utf-8")
    assert tool.snapshot(600, False)["generation"] == 3


def test_cache_recomputes_after_main_or_age_change(tmp_path: Path) -> None:
    _exercise_invalidation(load_tool(), tmp_path)


@pytest.mark.parametrize("removed", ["main", "age"])
def test_invalidation_negative_controls_detect_removed_guard(tmp_path: Path, removed: str) -> None:
    tool = load_tool()
    original = tool.valid

    def without_main(snapshot: Any, commit: str, age: float) -> bool:
        if not isinstance(snapshot, dict):
            return False
        return bool(original(snapshot, snapshot["main_commit"], age))

    def without_age(snapshot: Any, commit: str, age: float) -> bool:
        return bool(original(snapshot, commit, float("inf")))

    tool.__dict__["valid"] = without_main if removed == "main" else without_age
    with pytest.raises(AssertionError):
        _exercise_invalidation(tool, tmp_path)


def test_source_launch_failure_is_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()
    real_context = mp.get_context("fork")

    class FailedProcess:
        def start(self) -> None:
            raise OSError("simulated process exhaustion")

    class Context:
        def Pipe(self, duplex: bool) -> Any:
            return real_context.Pipe(duplex)

        def Process(self, **kwargs: Any) -> Any:
            if kwargs["args"][0] == "broken":
                return FailedProcess()
            return real_context.Process(**kwargs)

    def context_for(method: str) -> Context:
        return Context()

    monkeypatch.setattr(mp, "get_context", context_for)
    monkeypatch.setattr(tool, "SOURCES", {"broken": lambda: 1, "good": lambda: 2})
    result = tool.compute("commit")["fields"]
    assert result["broken"]["value"] == "UNKNOWN"
    assert "simulated process exhaustion" in result["broken"]["reason"]
    assert result["good"]["value"] == 2


@pytest.mark.parametrize("failure", ["initial", "final", "changed"])
def test_main_failure_preserves_other_fields_without_reusing_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    tool = load_tool()
    cache = tmp_path / "cache"
    cache.mkdir()
    old = {"created_at": tool.stamp(), "main_commit": "old", "fields": {"stale": True}}
    cache_file = cache / "snapshot.json"
    cache_file.write_text(json.dumps(old), encoding="utf-8")
    before = cache_file.read_bytes()
    monkeypatch.setattr(tool, "CACHE", cache)
    calls = 0

    def read_main() -> str:
        nonlocal calls
        calls += 1
        if failure == "initial" or (failure == "final" and calls == 2):
            raise OSError("simulated git failure")
        return "different" if failure == "changed" and calls == 2 else "new"

    def collect(commit: str, budget: float = 30) -> dict[str, Any]:
        return {
            "created_at": tool.stamp(),
            "main_commit": commit,
            "fields": {"space": {"at": tool.stamp(), "value": 123}},
        }

    monkeypatch.setattr(tool, "main_commit", read_main)
    monkeypatch.setattr(tool, "compute", collect)
    result = tool.snapshot(600, False)
    assert result["main_commit"] == "UNKNOWN"
    assert result["main_commit_reason"]
    assert result["fields"]["space"]["value"] == 123
    assert cache_file.read_bytes() == before


def test_main_ref_hot_path_and_packed_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()
    monkeypatch.setattr(tool, "MAIN", tmp_path)
    gitdir = tmp_path / ".git"
    loose = gitdir / "refs" / "remotes" / "origin" / "main"
    loose.parent.mkdir(parents=True)
    first, second = "a" * 40, "b" * 40
    loose.write_text(first + "\n", encoding="ascii")
    (gitdir / "packed-refs").write_text(second + " refs/remotes/origin/main\n", encoding="ascii")
    assert tool.main_commit() == first
    loose.write_text(second + "\n", encoding="ascii")
    assert tool.main_commit() == second
    loose.unlink()
    assert tool.main_commit() == second


def test_read_only_slot_records_and_paused_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl
    import os

    tool = load_tool()
    monkeypatch.setenv("MSA_HEAVY_SLOT_DIR", str(tmp_path))
    monkeypatch.setenv("MSA_HEAVY_SLOT_COUNT", "2")
    slot = tmp_path / "slot-1.lock"
    stale = tmp_path / "slot-2.lock"
    stale.write_text('{"pid": 1}', encoding="utf-8")
    ctx = mp.get_context("fork")
    entered = ctx.Event()
    release = ctx.Event()

    def hold() -> None:
        with slot.open("w+", encoding="utf-8") as stream:
            fcntl.lockf(stream, fcntl.LOCK_EX)
            json.dump({"pid": os.getpid(), "label": "test", "ticket": 1}, stream)
            stream.flush()
            entered.set()
            release.wait(10)

    child = ctx.Process(target=hold)
    child.start()
    try:
        assert entered.wait(5)
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
        result = tool.collect_slots()
        after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
        assert before == after
        assert result["capacity"] == 2
        assert result["short_capacity"] == 1
        assert result["active"] == [
            {"slot": 1, "lane": "general", "pid": child.pid, "label": "test", "ticket": 1}
        ]
        assert result["waiting"] == []
        fields: dict[str, Any] = {
            "claims": {"value": []},
            "space": {"value": {"available_bytes": 6 * 1024**3}},
            "processes": {
                "value": {
                    "over_2_gib": [],
                    "paused": [{"pid": 123, "ancestors": [child.pid], "state": "T"}],
                }
            },
            "heavy_slots": {"value": result},
        }
        assert "暫停程序占用名額" in tool.render({"fields": fields})
    finally:
        release.set()
        child.join(timeout=5)
        if child.is_alive():
            child.terminate()
            child.join()
    assert tool.collect_slots()["active"] == []


def test_bad_locked_slot_is_partial_and_never_reports_free_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl
    import os

    tool = load_tool()
    monkeypatch.setenv("MSA_HEAVY_SLOT_DIR", str(tmp_path))
    monkeypatch.setenv("MSA_HEAVY_SLOT_COUNT", "2")
    valid_slot = tmp_path / "slot-1.lock"
    bad_slot = tmp_path / "slot-2.lock"
    ctx = mp.get_context("fork")
    entered, release = ctx.Event(), ctx.Event()

    def hold() -> None:
        with (
            valid_slot.open("w+", encoding="utf-8") as valid_stream,
            bad_slot.open("w+", encoding="utf-8") as bad_stream,
        ):
            fcntl.lockf(valid_stream, fcntl.LOCK_EX)
            json.dump({"pid": os.getpid(), "label": "valid", "ticket": 1}, valid_stream)
            valid_stream.flush()
            fcntl.lockf(bad_stream, fcntl.LOCK_EX)
            bad_stream.write("{")
            bad_stream.flush()
            entered.set()
            release.wait(10)

    child = ctx.Process(target=hold)
    child.start()
    try:
        assert entered.wait(5)
        result = tool.collect_slots()
        assert result["status"] == "PARTIAL"
        assert result["active"] == [
            {"pid": child.pid, "label": "valid", "ticket": 1, "slot": 1, "lane": "general"}
        ]
        assert result["unknown_general_slots"] == [2]
        assert result["free_general_slots"] is None
        assert result["coverage"]["general_slots_checked"] == 2
        assert result["coverage"]["complete"] is False
        assert any(error["record"] == "slot-2.lock" for error in result["errors"])
        fields: dict[str, Any] = {
            "claims": {"value": []},
            "space": {"value": {"available_bytes": 6 * 1024**3}},
            "processes": {
                "value": {
                    "over_2_gib": [],
                    "paused": [{"pid": 123, "ancestors": [999], "state": "T"}],
                }
            },
            "heavy_slots": {"value": result},
        }
        rendered = tool.render({"fields": fields})
        assert "未讀名額不視為空閒" in rendered
        assert "名額關聯不完整" in rendered
    finally:
        release.set()
        child.join(timeout=5)
        if child.is_alive():
            child.terminate()
            child.join()


def test_slot_capacity_limit_uses_unknown_range_without_expanding_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = load_tool()
    monkeypatch.setenv("MSA_HEAVY_SLOT_DIR", str(tmp_path))
    monkeypatch.setenv("MSA_HEAVY_SLOT_COUNT", "1000000000")

    result = tool.collect_slots()

    assert result["status"] == "PARTIAL"
    assert result["unknown_general_ranges"] == [
        {"first": tool.SLOT_MAX_CAPACITY + 1, "last": 1_000_000_000}
    ]
    assert result["free_general_slots"] is None
    assert result["coverage"]["general_slots_checked"] == tool.SLOT_MAX_CAPACITY


def test_old_snapshot_schema_is_not_reused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()
    monkeypatch.setattr(tool, "CACHE", tmp_path)
    cache_file = tmp_path / "snapshot.json"
    for old_version in (1, 2, 3):
        cache_file.write_text(json.dumps({"schema_version": old_version}), encoding="utf-8")
        assert tool.read_cache() is None


def test_real_ref_change_invalidates_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()
    monkeypatch.setattr(tool, "MAIN", tmp_path)
    monkeypatch.setattr(tool, "CACHE", tmp_path / "cache")
    ref = tmp_path / ".git" / "refs" / "remotes" / "origin" / "main"
    ref.parent.mkdir(parents=True)
    first, second = "a" * 40, "b" * 40
    ref.write_text(first + "\n", encoding="ascii")
    calls: list[str] = []

    def calculate(commit: str, budget: float = 30) -> dict[str, Any]:
        calls.append(commit)
        return {
            "schema_version": tool.SCHEMA_VERSION,
            "created_at": tool.stamp(),
            "main_commit": commit,
            "fields": {"forward_forecast": {"value": "UNKNOWN"}},
        }

    monkeypatch.setattr(tool, "compute", calculate)
    assert tool.snapshot(600, False)["main_commit"] == first
    assert tool.snapshot(600, False)["main_commit"] == first
    ref.write_text(second + "\n", encoding="ascii")
    assert tool.snapshot(600, False)["main_commit"] == second
    assert calls == [first, second]


def test_cleanup_group_permission_failure_preserves_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    tool = load_tool()
    monkeypatch.setattr(tool, "SOURCES", {"good": lambda: 123})

    def linger(name: str, connection: Any, read_end: Any, parent_pid: int) -> None:
        os.setsid()
        read_end.close()
        connection.send({"at": "now", "value": 123})
        time.sleep(10)

    def denied(pid: int, sig: int) -> None:
        raise PermissionError("simulated group signal denial")

    monkeypatch.setattr(tool, "worker", linger)
    monkeypatch.setattr(tool.os, "killpg", denied)
    result = tool.compute("commit")
    assert result["fields"]["good"]["value"] == 123


def test_short_lane_slot_and_waiting_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl
    import os

    tool = load_tool()
    monkeypatch.setenv("MSA_HEAVY_SLOT_DIR", str(tmp_path))
    monkeypatch.setenv("MSA_HEAVY_SLOT_COUNT", "1")
    slot = tmp_path / "short-slot-1.lock"
    later = tmp_path / "wait-short-00000000000000000002-1-abcd.lock"
    earlier = tmp_path / "wait-00000000000000000001-1-abcd.lock"
    ctx = mp.get_context("fork")
    entered, release = ctx.Event(), ctx.Event()

    def hold() -> None:
        files = [path.open("w+", encoding="utf-8") for path in (slot, later, earlier)]
        try:
            for stream, value in zip(
                files,
                (
                    {"pid": os.getpid(), "label": "short", "ticket": 2, "lane": "short"},
                    {"pid": os.getpid(), "label": "later", "ticket": 2, "lane": "short"},
                    {"pid": os.getpid(), "label": "earlier", "ticket": 1},
                ),
                strict=True,
            ):
                fcntl.lockf(stream, fcntl.LOCK_EX)
                json.dump(value, stream)
                stream.flush()
            entered.set()
            release.wait(10)
        finally:
            for stream in files:
                stream.close()

    child = ctx.Process(target=hold)
    child.start()
    try:
        assert entered.wait(5)
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
        result = tool.collect_slots()
        assert result["short_capacity"] == 1
        assert result["active"] == [
            {"pid": child.pid, "label": "short", "ticket": 2, "lane": "short", "slot": 1}
        ]
        assert [row["ticket"] for row in result["waiting"]] == [1, 2]
        assert [row["lane"] for row in result["waiting"]] == ["general", "short"]
        assert before == {
            p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()
        }
        fields: dict[str, Any] = {
            "claims": {"value": []},
            "space": {"value": {"available_bytes": 6 * 1024**3}},
            "processes": {
                "value": {
                    "over_2_gib": [],
                    "paused": [{"pid": 123, "ancestors": [child.pid], "state": "T"}],
                }
            },
            "heavy_slots": {"value": result},
        }
        assert "暫停程序占用名額" in tool.render({"fields": fields})
    finally:
        release.set()
        child.join(timeout=5)
        if child.is_alive():
            child.terminate()
            child.join()
