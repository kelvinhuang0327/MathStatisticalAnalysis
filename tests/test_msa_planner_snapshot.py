from __future__ import annotations

import importlib.util
import json
import multiprocessing as mp
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


def load_tool() -> ModuleType:
    script = Path(__file__).resolve().parents[1] / "tools" / "msa_planner_snapshot.py"
    spec = importlib.util.spec_from_file_location("msa_planner_snapshot", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cache_rejects_old_and_changed_main() -> None:
    tool = load_tool()
    now = datetime.now(UTC)
    snapshot = {"created_at": now.isoformat(), "main_commit": "one"}
    assert tool.valid(snapshot, "one", 600)
    assert not tool.valid(snapshot, "two", 600)
    snapshot["created_at"] = (now - timedelta(seconds=601)).isoformat()
    assert not tool.valid(snapshot, "one", 600)


def test_corrupt_claims_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = load_tool()
    root = tmp_path / "planner-claims"
    root.mkdir()
    (root / "bad.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(tool, "SCRATCH", tmp_path)
    with pytest.raises(json.JSONDecodeError):
        tool.collect_claims()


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
        return {"created_at": tool.stamp(), "main_commit": commit, "fields": {}}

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
        return {"created_at": tool.stamp(), "main_commit": commit, "fields": {}}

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
