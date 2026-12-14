from __future__ import annotations

import datetime as dt
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import tools.msa_space_lease as lease


@pytest.fixture(autouse=True)
def isolated_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(tmp_path))
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 10 * lease.GIB)


def acquire(code: str, need: str = "1", *extra: str) -> int:
    return lease.main(["acquire", "--code", code, "--need-gib", need, *extra])


def test_enough_space_creates_lease(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert acquire("one", "2") == 0
    data = json.loads((tmp_path / "one.json").read_text())
    assert data["code"] == "one" and data["need_gib"] == 2 and data["pid"] is None
    assert dt.datetime.fromisoformat(data["created_at"]).utcoffset() == dt.timedelta(hours=8)
    assert lease.main(["status"]) == 0
    assert "ACTIVE one" in capsys.readouterr().out


def test_reserved_space_blocks(capsys: pytest.CaptureFixture[str]) -> None:
    assert acquire("one", "7") == 0
    assert acquire("two", "4") == 4
    output = capsys.readouterr().out
    assert "available_gib=10.000" in output and "reserved_gib=7.000" in output
    assert "ACTIVE one need_gib=7.0" in output


def test_active_count_blocks() -> None:
    assert acquire("one") == 0
    assert acquire("two") == 0
    assert acquire("three") == 4


def test_duplicate_even_when_expired(tmp_path: Path) -> None:
    assert acquire("one") == 0
    p = tmp_path / "one.json"
    data = json.loads(p.read_text())
    data["expires_at"] = "2000-01-01T00:00:00+08:00"
    p.write_text(json.dumps(data))
    assert acquire("one") == 3


def test_expired_and_missing_pid_do_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert acquire("expired", "9") == 0
    p = tmp_path / "expired.json"
    data = json.loads(p.read_text())
    data["expires_at"] = "2000-01-01T00:00:00+08:00"
    p.write_text(json.dumps(data))
    assert acquire("gone", "9", "--pid", "123456") == 0

    def gone(pid: int, signal: int) -> None:
        assert (pid, signal) == (123456, 0)
        raise ProcessLookupError

    monkeypatch.setattr(lease.os, "kill", gone)
    assert acquire("new", "10") == 0
    assert lease.main(["status"]) == 0
    output = capsys.readouterr().out
    assert "EXPIRED expired" in output and "PID_GONE gone" in output
    assert (tmp_path / "expired.json").exists() and (tmp_path / "gone.json").exists()


def test_release_allows_reacquire() -> None:
    assert acquire("one") == 0
    assert lease.main(["release", "--code", "one"]) == 0
    assert acquire("one") == 0


def test_concurrent_acquisitions_cannot_oversubscribe() -> None:
    def run_job(i: int) -> int:
        return acquire(f"job-{i}", "6")

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(run_job, range(8)))
    assert results.count(0) == 1
    assert results.count(4) == 7


def test_invalid_lease_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "bad.json").write_text("{")
    assert acquire("new") == 1
    assert not (tmp_path / "new.json").exists()


def test_permission_denied_pid_is_active(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(pid: int, signal: int) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "kill", denied)
    assert acquire("one", "9", "--pid", "99") == 0
    assert acquire("two", "2") == 4
