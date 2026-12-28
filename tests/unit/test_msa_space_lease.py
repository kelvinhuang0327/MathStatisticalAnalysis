from __future__ import annotations

import datetime as dt
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TextIO, cast

import pytest
import tools.msa_space_lease as lease


@pytest.fixture(autouse=True)
def isolated_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(tmp_path))
    guard_scratch = tmp_path.parent / f"{tmp_path.name}-guard-scratch"
    guard_scratch.mkdir()
    monkeypatch.setattr(lease, "DEFAULT_ROOT", guard_scratch / "space-leases")
    request.addfinalizer(lambda: shutil.rmtree(guard_scratch, ignore_errors=True))
    allowed_root = tmp_path.parent / f"{tmp_path.name}-allowed-paths"
    scratch_root = allowed_root / "scratch"
    worktree_root = allowed_root / "worktrees"
    scratch_root.mkdir(parents=True)
    worktree_root.mkdir(parents=True)
    monkeypatch.setattr(lease, "_ALLOWED_PATH_ROOTS", (scratch_root, worktree_root))
    request.addfinalizer(lambda: shutil.rmtree(allowed_root))
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 10 * lease.GIB)
    monkeypatch.setattr(
        lease,
        "_now_taipei",
        lambda: dt.datetime(2026, 1, 1, tzinfo=lease.TAIPEI),
    )


def acquire(code: str, need: str = "1", *extra: str) -> int:
    return lease.main(["acquire", "--code", code, "--need-gib", need, *extra])


def preview(code: str, need: str = "1", *extra: str) -> int:
    return lease.main(["preview", "--code", code, "--need-gib", need, *extra])


def check(code: str, *extra: str) -> int:
    return lease.main(["check", "--code", code, *extra])


def allowed_scratch(tmp_path: Path) -> Path:
    return tmp_path.parent / f"{tmp_path.name}-allowed-paths" / "scratch"


def fixed_allocated_bytes(value: int) -> object:
    def measure(paths: list[str]) -> int:
        return value if paths else 0

    return measure


def write_lease(
    root: Path,
    code: str,
    need_gib: float = 1,
    *,
    pid: int | None = None,
    expires_at: str = "2030-01-01T00:00:00+08:00",
    created_at: str = "2025-01-01T00:00:00+08:00",
) -> Path:
    path = root / f"{code}.json"
    path.write_text(
        json.dumps(
            {
                "code": code,
                "need_gib": need_gib,
                "pid": pid,
                "created_at": created_at,
                "expires_at": expires_at,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def guard_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    scratch_root = tmp_path / "run-guard-scratch"
    scratch_root.mkdir()
    monkeypatch.setattr(lease, "DEFAULT_ROOT", scratch_root / "space-leases")
    root = scratch_root / "run-guard-20260101"
    root.mkdir()
    return root


def write_guard_claim(
    root: Path,
    code: str,
    created_at: dt.datetime,
    *,
    output_root: Path | None = None,
    branch: str | None = None,
) -> Path:
    claim = root / code
    claim.mkdir()
    owner: dict[str, object] = {"code": code, "created_at": created_at.isoformat()}
    if output_root is not None:
        owner["output_root_path"] = str(output_root)
    if branch is not None:
        owner["branch"] = branch
    (claim / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    return claim


def file_snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def audit_record(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, object]]:
    result = lease.main(["audit", "--json", *args])
    payload = json.loads(capsys.readouterr().out)
    return result, payload


def audit_records(payload: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], payload["records"])


def attach_paths(path: Path, paths: list[Path]) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    data["paths"] = [str(item) for item in paths]
    path.write_text(json.dumps(data), encoding="utf-8")


def install_lsof(monkeypatch: pytest.MonkeyPatch, names: list[str]) -> None:
    def run(sentinel_path: Path) -> subprocess.CompletedProcess[str]:
        output = "p123\n" + "".join(f"n{name}\n" for name in [*names, str(sentinel_path)])
        return subprocess.CompletedProcess(["lsof"], 0, stdout=output, stderr="")

    monkeypatch.setattr(lease, "_run_lsof", run)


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
    assert "reason=INSUFFICIENT_SPACE insufficient_gib=1.000" in output
    assert "ACTIVE one need_gib=7.0" in output


def test_small_leases_do_not_use_heavy_slots_and_heavy_limit_still_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_lease(tmp_path, "small-one", 2)
    write_lease(tmp_path, "small-two", 2)
    write_lease(tmp_path, "small-three", 2)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 20 * lease.GIB)

    assert acquire("heavy-one", "3") == 0
    assert acquire("heavy-two", "3") == 0
    assert acquire("heavy-three", "3") == 4

    output = capsys.readouterr().out
    assert "reason=MAX_PARALLEL insufficient_gib=0.000" in output
    assert output.count("ACTIVE small-") == 3
    assert output.count("ACTIVE heavy-") == 2


def test_two_full_heavy_slots_allow_small_request_and_report_block_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_lease(tmp_path, "heavy-one", 3)
    write_lease(tmp_path, "heavy-two", 3)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 20 * lease.GIB)

    assert acquire("small", "2") == 0
    capsys.readouterr()
    assert acquire("blocked-heavy", "3") == 4
    acquire_output = capsys.readouterr().out

    assert "reason=MAX_PARALLEL insufficient_gib=0.000" in acquire_output
    assert (
        "ACTIVE heavy-one need_gib=3 used_gib=0.000 "
        "expires_at=2030-01-01T00:00:00+08:00" in acquire_output
    )
    assert (
        "ACTIVE heavy-two need_gib=3 used_gib=0.000 "
        "expires_at=2030-01-01T00:00:00+08:00" in acquire_output
    )

    assert preview("blocked-heavy", "3") == 4
    preview_output = capsys.readouterr().out
    acquire_reason = next(part for part in acquire_output.split() if part.startswith("reason="))
    preview_reason = next(part for part in preview_output.split() if part.startswith("reason="))
    assert acquire_reason == preview_reason == "reason=MAX_PARALLEL"


def test_small_reservations_accumulate_and_can_block_another_small_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_lease(tmp_path, "small-one", 2)
    write_lease(tmp_path, "small-two", 2)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 5 * lease.GIB)

    assert acquire("small-three", "2") == 4

    output = capsys.readouterr().out
    assert "reserved_gib=4.000" in output
    assert "reason=INSUFFICIENT_SPACE insufficient_gib=1.000" in output
    assert (
        "ACTIVE small-one need_gib=2 used_gib=0.000 expires_at=2030-01-01T00:00:00+08:00" in output
    )
    assert (
        "ACTIVE small-two need_gib=2 used_gib=0.000 expires_at=2030-01-01T00:00:00+08:00" in output
    )


def test_blocked_acquire_reports_combined_space_and_heavy_limit_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_lease(tmp_path, "heavy", 3)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 5 * lease.GIB)

    assert acquire("blocked", "3", "--max-heavy", "1") == 4
    acquire_output = capsys.readouterr().out
    assert "reason=INSUFFICIENT_SPACE_AND_MAX_PARALLEL insufficient_gib=1.000" in acquire_output

    assert preview("blocked", "3", "--max-heavy", "1") == 4
    preview_output = capsys.readouterr().out
    acquire_reason = next(part for part in acquire_output.split() if part.startswith("reason="))
    preview_reason = next(part for part in preview_output.split() if part.startswith("reason="))
    assert acquire_reason == preview_reason == "reason=INSUFFICIENT_SPACE_AND_MAX_PARALLEL"


def test_realistic_small_request_with_two_active_heavy_leases_is_acquired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seven_gib_path = allowed_scratch(tmp_path) / "seven-gib"
    six_gib_path = allowed_scratch(tmp_path) / "six-gib"
    seven_gib_path.mkdir()
    six_gib_path.mkdir()
    seven_lease_path = write_lease(tmp_path, "heavy-seven", 7)
    six_lease_path = write_lease(tmp_path, "heavy-six", 6)
    attach_paths(seven_lease_path, [seven_gib_path])
    attach_paths(six_lease_path, [six_gib_path])
    used_by_path = {
        str(seven_gib_path): round(0.734 * lease.GIB),
        str(six_gib_path): round(0.004 * lease.GIB),
    }

    def allocated_bytes(paths: list[str]) -> int:
        return used_by_path[paths[0]] if paths else 0

    monkeypatch.setattr(
        lease,
        "_allocated_bytes",
        allocated_bytes,
    )
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: int(17.6 * lease.GIB))

    existing = lease._read_leases(tmp_path)  # pyright: ignore[reportPrivateUsage]
    decision = lease._reservation_decision(  # pyright: ignore[reportPrivateUsage]
        existing, int(17.6 * lease.GIB), 2, 2
    )
    assert decision.reserved_gib == pytest.approx(12.262, abs=0.000001)
    assert decision.remaining_gib == pytest.approx(5.338, abs=0.000001)
    assert acquire("small-realistic", "2") == 0


def test_duplicate_even_when_expired(tmp_path: Path) -> None:
    assert acquire("one") == 0
    p = tmp_path / "one.json"
    data = json.loads(p.read_text())
    data["created_at"] = "1999-01-01T00:00:00+08:00"
    data["expires_at"] = "2000-01-01T00:00:00+08:00"
    p.write_text(json.dumps(data))
    assert acquire("one") == 3


def test_expired_and_missing_pid_do_not_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert acquire("expired", "9") == 0
    p = tmp_path / "expired.json"
    data = json.loads(p.read_text())
    data["created_at"] = "1999-01-01T00:00:00+08:00"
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


def test_stale_official_tool_cannot_release_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_version_check(
        tool_name: str,
        args: Sequence[str] | None = None,
        *,
        tool_path: Path | None = None,
        main_checkout: Path | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        del tool_name, args, tool_path, main_checkout, stdout, stderr
        return 2

    lease_path = tmp_path / "blocked.json"
    lease_path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(tmp_path))
    monkeypatch.setattr(lease, "check_official_tool_version", refuse_version_check)

    assert lease.main(["release", "--code", "blocked"]) == 2
    assert lease_path.read_text(encoding="utf-8") == "{}\n"


def test_wait_without_existing_lease_acquires_after_two_stable_checks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lease.main(["wait", "--code", "waiting", "--need-gib", "2", "--max-minutes", "1"]) == 0
    data = json.loads((tmp_path / "waiting.json").read_text(encoding="utf-8"))
    assert data["code"] == "waiting"
    assert data["need_gib"] == 2
    wait_records = list(tmp_path.glob(".msa-wait-waiting-*.json"))
    assert len(wait_records) == 1
    assert json.loads(wait_records[0].read_text(encoding="utf-8"))["state"] == "COMPLETE"
    assert "READY waiting" in capsys.readouterr().out


def test_wait_does_not_release_on_one_eligible_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elapsed = 0.0
    available = iter((10, 2, 10, 10, 10))
    reads = 0

    def read_available() -> int:
        nonlocal reads
        reads += 1
        return next(available) * lease.GIB

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += max(seconds, 0.01)

    monkeypatch.setattr(lease, "_read_available_bytes", read_available)
    monkeypatch.setattr(lease.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(lease.time, "monotonic_ns", lambda: int(elapsed * 1_000_000_000))
    monkeypatch.setattr(lease.time, "sleep", sleep)

    assert lease.main(["wait", "--code", "stable", "--need-gib", "1"]) == 0
    assert reads == 5
    assert (tmp_path / "stable.json").exists()


def test_wait_report_includes_missing_bytes_and_active_holder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    elapsed = 0.0
    write_lease(tmp_path, "holder", 2, pid=os.getpid())

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 3 * lease.GIB)
    monkeypatch.setattr(lease.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(lease.time, "monotonic_ns", lambda: int(elapsed * 1_000_000_000))
    monkeypatch.setattr(lease.time, "sleep", sleep)

    assert (
        lease.main(
            [
                "wait",
                "--code",
                "waiter",
                "--need-gib",
                "2",
                "--floor-gib",
                "1",
                "--max-minutes",
                "0.05",
                "--poll-seconds",
                "0.01",
                "--report-seconds",
                "0.01",
            ]
        )
        == 4
    )

    output = capsys.readouterr().out
    assert "shortfall_bytes=1073741824" in output
    assert "holders=holder:2.000GiB" in output


def test_wait_rechecks_reservations_added_during_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elapsed = 0.0
    scans = 0

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += max(seconds, 0.01)

    original_states = lease._lease_states  # pyright: ignore[reportPrivateUsage]

    def add_lease_during_scan(
        leases: list[lease.Lease],
        now: dt.datetime,
        root: Path,
        wake_time: dt.datetime | None = None,
        snapshot: lease.GuardSnapshot | None = None,
    ) -> list[tuple[lease.Lease, lease.LeaseParticipation]]:
        nonlocal scans
        scans += 1
        if scans == 2:
            write_lease(root, "arrived-during-scan", 1)
        return original_states(leases, now, root, wake_time, snapshot)

    monkeypatch.setattr(lease, "_lease_states", add_lease_during_scan)
    monkeypatch.setattr(lease, "WAIT_POLL_SECONDS", 0)
    monkeypatch.setattr(lease.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(lease.time, "monotonic_ns", lambda: int(elapsed * 1_000_000_000))
    monkeypatch.setattr(lease.time, "sleep", sleep)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 5 * lease.GIB)

    assert (
        lease.main(
            [
                "wait",
                "--code",
                "late",
                "--need-gib",
                "4.5",
                "--floor-gib",
                "1",
                "--max-minutes",
                "0.05",
            ]
        )
        == 4
    )
    assert scans >= 3
    assert (tmp_path / "arrived-during-scan.json").exists()
    assert not (tmp_path / "late.json").exists()


def test_wait_rechecks_available_space_before_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    elapsed = 0.0
    available = iter((5, 5, 2, 2, 2))

    def read_available() -> int:
        return next(available, 2) * lease.GIB

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += max(seconds, 0.01)

    monkeypatch.setattr(lease, "WAIT_POLL_SECONDS", 0)
    monkeypatch.setattr(lease.time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(lease.time, "monotonic_ns", lambda: int(elapsed * 1_000_000_000))
    monkeypatch.setattr(lease.time, "sleep", sleep)
    monkeypatch.setattr(lease, "_read_available_bytes", read_available)

    assert (
        lease.main(
            [
                "wait",
                "--code",
                "shrunk",
                "--need-gib",
                "4.5",
                "--floor-gib",
                "1",
                "--max-minutes",
                "0.05",
            ]
        )
        == 4
    )
    assert not (tmp_path / "shrunk.json").exists()


def test_wait_requires_request_size_without_existing_lease(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = allowed_scratch(tmp_path) / "missing"
    path.mkdir()
    assert lease.main(["wait", "--code", "missing", "--path", str(path)]) == 1
    assert "--need-gib is required" in capsys.readouterr().err
    assert not (tmp_path / "missing.json").exists()


def test_wait_admission_uses_remaining_usage_and_restores_full_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tracked = allowed_scratch(tmp_path) / "import-preview.sqlite3"
    tracked.parent.mkdir(parents=True, exist_ok=True)
    tracked.write_bytes(b"preview")
    path = write_lease(tmp_path, "importing", 4)
    attach_paths(path, [tracked])
    monkeypatch.setattr(lease, "_ALLOWED_PATH_ROOTS", (tracked.parent,))
    monkeypatch.setattr(lease, "_allocated_bytes", fixed_allocated_bytes(2 * lease.GIB))
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: int(2.5 * lease.GIB))
    monkeypatch.setattr(lease, "WAIT_POLL_SECONDS", 0)

    def skip_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(lease.time, "sleep", skip_sleep)

    assert (
        lease.main(
            [
                "wait",
                "--code",
                "importing",
                "--floor-gib",
                "1",
                "--max-minutes",
                "1",
            ]
        )
        == 0
    )

    restored = lease._read_leases(tmp_path)  # pyright: ignore[reportPrivateUsage]
    assert len(restored) == 1
    assert restored[0]["need_gib"] == 4
    assert restored[0].get("paths") == [str(tracked)]
    decision = lease._reservation_decision(  # pyright: ignore[reportPrivateUsage]
        restored,
        int(2.5 * lease.GIB),
        0,
        2,
    )
    assert decision.reserved_bytes == 2 * lease.GIB


def test_light_wait_requires_space_but_does_not_create_a_lease(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lease.main(["wait", "--code", "light", "--floor-gib", "4", "--max-minutes", "1"]) == 0
    assert not (tmp_path / "light.json").exists()
    records = list(tmp_path.glob(".msa-wait-light-*.json"))
    assert len(records) == 1
    assert json.loads(records[0].read_text(encoding="utf-8"))["state"] == "COMPLETE"
    assert "READY light" in capsys.readouterr().out


def test_wait_ignores_a_dead_waiter_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stale = tmp_path / ".msa-wait-light-dead.json"
    stale.write_text(
        json.dumps(
            {
                "code": "light",
                "created_at": "2026-01-01T00:00:00+08:00",
                "expires_at": "2026-01-01T12:00:00+08:00",
                "need_gib": 0,
                "pid": 123,
                "state": "WAITING",
            }
        ),
        encoding="utf-8",
    )

    def gone(_pid: int) -> str:
        return "PID_GONE" if _pid == 123 else "PID_ALIVE"

    monkeypatch.setattr(lease, "_audit_pid", gone)
    assert lease.main(["wait", "--code", "light", "--max-minutes", "1"]) == 0
    assert json.loads(stale.read_text(encoding="utf-8"))["state"] == "ABANDONED"
    assert lease.main(["release", "--code", "one"]) == 0
    assert acquire("one") == 0


def test_wait_rejects_a_malformed_existing_waiter_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    malformed = tmp_path / ".msa-wait-light-old.json"
    malformed.write_text("{", encoding="utf-8")
    assert lease.main(["wait", "--code", "light", "--max-minutes", "1"]) == 1
    assert "ERROR invalid waiter record" in capsys.readouterr().err
    assert malformed.read_text(encoding="utf-8") == "{"


def test_wait_does_not_reactivate_an_expired_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_lease(
        tmp_path,
        "expired-wait",
        2,
        expires_at="2025-12-31T23:00:00+08:00",
    )
    monkeypatch.setattr(lease, "WAIT_POLL_SECONDS", 0)
    assert (
        lease.main(["wait", "--code", "expired-wait", "--floor-gib", "4", "--max-minutes", "1"])
        == 4
    )
    assert not (tmp_path / "expired-wait.json").exists()


def test_wait_timeout_after_fake_thirty_minute_sleep_abandons_waiter_and_unblocks_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    elapsed = 0.0

    def monotonic() -> float:
        return elapsed

    def sleep(seconds: float) -> None:
        nonlocal elapsed
        elapsed += max(seconds, 30 * 60)

    monkeypatch.setattr(lease.time, "monotonic", monotonic)
    monkeypatch.setattr(lease.time, "monotonic_ns", lambda: int(elapsed * 1_000_000_000))
    monkeypatch.setattr(lease.time, "sleep", sleep)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 2 * lease.GIB)

    assert lease.main(["wait", "--code", "slept", "--need-gib", "1", "--max-minutes", "30"]) == 4
    record_path = next(tmp_path.glob(".msa-wait-slept-*.json"))
    assert json.loads(record_path.read_text(encoding="utf-8"))["state"] == "ABANDONED"
    assert "WAIT_TIMEOUT slept waited_minutes=30.00" in capsys.readouterr().out

    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 10 * lease.GIB)
    assert lease.main(["wait", "--code", "next", "--need-gib", "1"]) == 0
    assert (tmp_path / "next.json").exists()


def test_two_waiting_processes_resume_serially_after_capacity_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "real-process-root"
    root.mkdir()
    available_file = tmp_path / "available-bytes"
    available_file.write_text(str(2 * lease.GIB), encoding="utf-8")
    write_lease(root, "first", 6)
    write_lease(root, "second", 6)
    child_code = (
        "from pathlib import Path; import os; import tools.msa_space_lease as m; "
        "m.check_official_tool_version=lambda *args: 0; "
        "m.WAIT_POLL_SECONDS=0.1; "
        "m._read_available_bytes=lambda: int(Path(os.environ['SPW_AVAILABLE_FILE']).read_text()); "
        "raise SystemExit(m.main(['wait','--code',os.environ['SPW_CODE'],"
        "'--floor-gib','4','--max-minutes','1']))"
    )
    env = os.environ.copy()
    env["MSA_SPACE_LEASE_ROOT"] = str(root)
    env["SPW_AVAILABLE_FILE"] = str(available_file)
    env["PYTHONPATH"] = os.getcwd()
    env["SPW_CODE"] = "first"
    first = subprocess.Popen(
        [sys.executable, "-c", child_code], env=env, text=True, stdout=subprocess.PIPE
    )
    second: subprocess.Popen[str] | None = None
    try:
        deadline = time.monotonic() + 60
        while not list(root.glob(".msa-wait-first-*.json")) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert list(root.glob(".msa-wait-first-*.json"))
        env["SPW_CODE"] = "second"
        second = subprocess.Popen(
            [sys.executable, "-c", child_code], env=env, text=True, stdout=subprocess.PIPE
        )
        deadline = time.monotonic() + 60
        while len(list(root.glob(".msa-wait-*.json"))) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        if len(list(root.glob(".msa-wait-*.json"))) < 2 and second.poll() is not None:
            output, _ = second.communicate()
            raise AssertionError(f"second waiter exited {second.returncode}: {output}")
        assert len(list(root.glob(".msa-wait-*.json"))) == 2
        deadline = time.monotonic() + 5
        while (
            ((root / "first.json").exists() or (root / "second.json").exists())
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        assert not (root / "first.json").exists()
        assert not (root / "second.json").exists()
        available_file.write_text(str(10 * lease.GIB), encoding="utf-8")
        deadline = time.monotonic() + 60
        while not (root / "first.json").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (root / "first.json").exists()
        assert not (root / "second.json").exists()
        monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(root))
        first.wait(timeout=5)
        assert lease.main(["release", "--code", "first"]) == 0
        deadline = time.monotonic() + 60
        while not (root / "second.json").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (root / "second.json").exists()
        second.wait(timeout=5)
        assert first.returncode == second.returncode == 0
    finally:
        for process in (first, second):
            if process is not None and process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def test_randomized_waiter_admission_never_oversubscribes() -> None:
    generator = random.Random(20261224)
    for _ in range(1000):
        available = generator.randint(4, 20) * lease.GIB
        requests = [generator.choice((0.5, 1.0, 2.0, 3.0, 4.0, 6.0)) for _ in range(12)]
        active: list[lease.Lease] = []
        for index, request in enumerate(requests):
            decision = lease._reservation_decision(  # pyright: ignore[reportPrivateUsage]
                active, available, request, lease.MAX_HEAVY_LEASES
            )
            if decision.allowed:
                active.append(
                    {
                        "code": f"scenario-{index}",
                        "need_gib": request,
                        "pid": None,
                        "created_at": "2026-01-01T00:00:00+08:00",
                        "expires_at": "2026-01-01T12:00:00+08:00",
                    }
                )
                reserved = sum(item["need_gib"] for item in active)
                assert reserved <= available / lease.GIB


def test_concurrent_acquisitions_cannot_oversubscribe() -> None:
    def run_job(i: int) -> int:
        return acquire(f"job-{i}", "6")

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(run_job, range(8)))
    assert results.count(0) == 1
    assert results.count(4) == 7


def test_twenty_process_acquire_check_release_never_oversubscribes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "twenty-process-root"
    root.mkdir()
    guard_root = tmp_path / "twenty-process-guard-scratch"
    guard_root.mkdir()
    gate = tmp_path / "twenty-process-release"
    child_code = """
import os
import time
from pathlib import Path
import tools.msa_space_lease as m
root = Path(os.environ["MSA_SPACE_LEASE_ROOT"])
m.DEFAULT_ROOT = Path(os.environ["MSA_GUARD_ROOT"]) / "space-leases"
m._read_available_bytes = lambda: 10 * m.GIB
code = os.environ["MSA_LEASE_CODE"]
acquire_result = m.main(["acquire", "--code", code, "--need-gib", "2"])
(root / f"{code}.result").write_text(str(acquire_result), encoding="utf-8")
deadline = time.monotonic() + 30
while not Path(os.environ["MSA_LEASE_GATE"]).exists() and time.monotonic() < deadline:
    time.sleep(0.01)
check_result = m.main(["check", "--code", code])
release_result = m.main(["release", "--code", code])
expected_check = 0 if acquire_result == 0 else 2
raise SystemExit(0 if check_result == expected_check and release_result == 0 else 1)
"""
    environment = os.environ.copy()
    environment["MSA_SPACE_LEASE_ROOT"] = str(root)
    environment["MSA_LEASE_GATE"] = str(gate)
    environment["MSA_GUARD_ROOT"] = str(guard_root)
    environment["PYTHONPATH"] = os.getcwd()
    processes: list[subprocess.Popen[str]] = []
    try:
        for index in range(20):
            process_env = dict(environment)
            process_env["MSA_LEASE_CODE"] = f"process-{index:02d}"
            processes.append(
                subprocess.Popen(
                    [sys.executable, "-B", "-c", child_code],
                    env=process_env,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            )
        deadline = time.monotonic() + 30
        while len(list(root.glob("process-*.result"))) < 20 and time.monotonic() < deadline:
            time.sleep(0.02)
        result_paths = list(root.glob("process-*.result"))
        assert len(result_paths) == 20
        acquisition_results = [int(path.read_text(encoding="utf-8")) for path in result_paths]
        assert acquisition_results.count(0) == 5
        assert acquisition_results.count(4) == 15
        leases = list(root.glob("process-*.json"))
        assert len(leases) == 5
        assert len({path.stem for path in leases}) == 5
        reserved_gib = sum(
            json.loads(path.read_text(encoding="utf-8"))["need_gib"] for path in leases
        )
        assert reserved_gib <= 10
        gate.touch()
        results = [process.communicate(timeout=10) for process in processes]
        assert all(process.returncode == 0 for process in processes), results
        assert list(root.glob("process-*.json")) == []
    finally:
        gate.touch()
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


def test_two_waiters_racing_acquire_preserve_fifo_and_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lease, "WAIT_POLL_SECONDS", 0.01)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 10 * lease.GIB)
    barrier = threading.Barrier(3)
    original_states = lease._lease_states  # pyright: ignore[reportPrivateUsage]
    calls = 0
    calls_lock = threading.Lock()

    def synchronized_states(
        leases: list[lease.Lease],
        now: dt.datetime,
        root: Path,
        wake_time: dt.datetime | None = None,
        snapshot: lease.GuardSnapshot | None = None,
    ) -> list[tuple[lease.Lease, lease.LeaseParticipation]]:
        nonlocal calls
        with calls_lock:
            calls += 1
            should_wait = calls <= 3
        if should_wait:
            barrier.wait(timeout=5)
        return original_states(leases, now, root, wake_time, snapshot)

    monkeypatch.setattr(lease, "_lease_states", synchronized_states)
    results: dict[str, int] = {}

    def run_wait(code: str) -> None:
        results[code] = lease.main(
            ["wait", "--code", code, "--need-gib", "6", "--max-minutes", "0.05"]
        )

    first = threading.Thread(target=run_wait, args=("fifo-first",))
    first.start()
    deadline = time.monotonic() + 5
    while not list(tmp_path.glob(".msa-wait-fifo-first-*.json")) and time.monotonic() < deadline:
        time.sleep(0.01)
    second = threading.Thread(target=run_wait, args=("fifo-second",))
    second.start()
    deadline = time.monotonic() + 5
    while not list(tmp_path.glob(".msa-wait-fifo-second-*.json")) and time.monotonic() < deadline:
        time.sleep(0.01)

    def run_acquire() -> None:
        results["acquire"] = acquire("racing-acquire", "6")

    acquisition = threading.Thread(target=run_acquire)
    acquisition.start()
    for thread in (first, second, acquisition):
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert results["fifo-second"] == 4
    assert results["fifo-first"] + results["acquire"] == 4
    admitted = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in tmp_path.glob("*.json")
        if not path.name.startswith(".msa-wait-")
    ]
    assert len(admitted) == 1
    assert admitted[0]["need_gib"] == 6
    assert not (tmp_path / "fifo-second.json").exists()


def test_invalid_lease_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "bad.json").write_text("{")
    assert acquire("new") == 1
    assert not (tmp_path / "new.json").exists()


@pytest.mark.parametrize(
    ("available_bytes", "expected_rc", "expected_shortfall"),
    [
        (0, 4, lease.GIB),
        (lease.GIB, 0, 0),
        (lease.GIB - 1, 4, 1),
        (lease.GIB + 1, 0, 0),
    ],
)
def test_preview_byte_boundaries_are_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    available_bytes: int,
    expected_rc: int,
    expected_shortfall: int,
) -> None:
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: available_bytes)
    before = file_snapshot(tmp_path)

    assert preview("new", "1") == expected_rc

    output = capsys.readouterr().out
    assert f"available_bytes={available_bytes}" in output
    assert f"insufficient_bytes={expected_shortfall}" in output
    assert "active_count=0 max_heavy=2" in output
    assert "snapshot=INSTANTANEOUS_NOT_RESERVED" in output
    assert file_snapshot(tmp_path) == before
    assert list(tmp_path.iterdir()) == []


def test_preview_missing_root_does_not_create_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "absent"
    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(root))

    assert preview("new", "1") == 0

    assert "active_count=0" in capsys.readouterr().out
    assert not root.exists()


def test_preview_reports_active_reservations_and_parallel_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_lease(tmp_path, "active", 3)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 10 * lease.GIB)
    before = file_snapshot(tmp_path)

    assert preview("new", "3") == 0
    output = capsys.readouterr().out
    assert f"reserved_bytes={3 * lease.GIB}" in output
    assert f"remaining_bytes={7 * lease.GIB}" in output
    assert "active_count=1 max_heavy=2 reason=AVAILABLE" in output
    assert file_snapshot(tmp_path) == before

    assert preview("new", "3", "--max-heavy", "1") == 4
    assert "reason=MAX_PARALLEL" in capsys.readouterr().out
    assert file_snapshot(tmp_path) == before


def test_preview_warns_for_expired_and_pid_gone_without_releasing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    expired = write_lease(tmp_path, "expired", expires_at="2025-12-31T23:59:59+08:00")
    gone = write_lease(tmp_path, "gone", pid=123456)

    def missing_pid(pid: int, signal: int) -> None:
        assert (pid, signal) == (123456, 0)
        raise ProcessLookupError

    monkeypatch.setattr(lease.os, "kill", missing_pid)
    before = file_snapshot(tmp_path)

    assert preview("new", "1") == 0

    output = capsys.readouterr().out
    assert "MANUAL_CONFIRMATION_REQUIRED expired state=EXPIRED" in output
    assert "MANUAL_CONFIRMATION_REQUIRED gone state=PID_GONE" in output
    assert "active_count=0 max_heavy=2 reason=AVAILABLE" in output
    assert file_snapshot(tmp_path) == before
    assert expired.exists() and gone.exists()


def test_preview_same_name_returns_duplicate_even_when_expired(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_lease(tmp_path, "same", expires_at="2025-12-31T23:59:59+08:00")
    before = file_snapshot(tmp_path)

    assert preview("same", "1") == 3

    output = capsys.readouterr().out
    assert "reason=DUPLICATE_NAME" in output
    assert "MANUAL_CONFIRMATION_REQUIRED same state=EXPIRED" in output
    assert file_snapshot(tmp_path) == before


def test_preview_corrupt_input_fails_closed_without_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bad.json"
    path.write_text("{", encoding="utf-8")
    before = file_snapshot(tmp_path)

    assert preview("new", "1") == 1
    assert check("new") == 1

    assert "ERROR" in capsys.readouterr().err
    assert file_snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "raw_lease",
    [
        '{"code":"active","need_gib":7,"pid":null,'
        '"created_at":"2025-12-31T16:00:00+00:00",'
        '"expires_at":"2030-01-01T00:00:00+08:00","need_gib":1}',
        '{"code":"active","need_gib":7,"pid":null,'
        '"created_at":"2025-12-31T16:00:00+00:00",'
        '"expires_at":"2000-01-01T00:00:00+08:00",'
        '"expires_at":"2030-01-01T00:00:00+08:00"}',
        '{"code":"other","code":"active","need_gib":7,"pid":null,'
        '"created_at":"2025-12-31T16:00:00+00:00",'
        '"expires_at":"2030-01-01T00:00:00+08:00"}',
        '{"code":"active","need_gib":7,"pid":null,'
        '"created_at":"2025-12-31T16:00:00+00:00",'
        '"expires_at":"2025-12-31T16:00:00+00:00"}',
        '{"code":"active","need_gib":7,"pid":null,'
        '"created_at":"2025-12-31T16:00:00+00:00",'
        '"expires_at":"2025-12-31T15:59:59+00:00"}',
        '{"code":"active","need_gib":7,"pid":null,'
        '"created_at":"not-a-date","expires_at":"2030-01-01T00:00:00+08:00"}',
        '{"code":"active","need_gib":7,"pid":null,'
        '"created_at":"2025-12-31T16:00:00","expires_at":"2030-01-01T00:00:00+08:00"}',
        '{"code":"active","need_gib":NaN,"pid":null,'
        '"created_at":"2025-01-01T00:00:00+08:00",'
        '"expires_at":"2030-01-01T00:00:00+08:00"}',
        '{"code":"active","need_gib":Infinity,"pid":null,'
        '"created_at":"2025-01-01T00:00:00+08:00",'
        '"expires_at":"2030-01-01T00:00:00+08:00"}',
        '{"code":"active","need_gib":1e9999,"pid":null,'
        '"created_at":"2025-01-01T00:00:00+08:00",'
        '"expires_at":"2030-01-01T00:00:00+08:00"}',
        '{"code":"active","need_gib":1e20,"pid":null,'
        '"created_at":"2025-01-01T00:00:00+08:00",'
        '"expires_at":"2030-01-01T00:00:00+08:00"}',
        '{"code":"active","need_gib":1e-9999,"pid":null,'
        '"created_at":"2025-01-01T00:00:00+08:00",'
        '"expires_at":"2030-01-01T00:00:00+08:00"}',
    ],
)
def test_ambiguous_lease_json_fails_closed_for_preview_and_acquire(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    raw_lease: str,
) -> None:
    (tmp_path / "active.json").write_text(raw_lease, encoding="utf-8")
    before = file_snapshot(tmp_path)

    assert preview("new", "4") == 1
    preview_capture = capsys.readouterr()
    assert preview_capture.out == ""
    assert "ERROR" in preview_capture.err
    assert file_snapshot(tmp_path) == before

    assert acquire("new", "4") == 1
    acquire_capture = capsys.readouterr()
    assert acquire_capture.out == ""
    assert "ERROR" in acquire_capture.err
    assert file_snapshot(tmp_path) == before


def test_lease_interval_compares_timezone_offsets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "active.json").write_text(
        '{"code":"active","need_gib":7,"pid":null,'
        '"created_at":"2026-01-01T08:00:00+08:00",'
        '"expires_at":"2026-01-01T00:00:01+00:00"}',
        encoding="utf-8",
    )

    assert preview("new", "4") == 4

    output = capsys.readouterr().out
    assert "reserved_bytes=7516192768" in output
    assert "reason=INSUFFICIENT_SPACE" in output


def test_preview_root_disappearing_during_read_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def disappear(root: Path) -> list[lease.Lease]:
        root.rmdir()
        return []

    monkeypatch.setattr(lease, "_read_leases", disappear)

    assert preview("new", "1") == 1

    assert "ERROR" in capsys.readouterr().err
    assert not tmp_path.exists()


@pytest.mark.parametrize(
    ("available_bytes", "seed_active", "seed_need", "need", "max_heavy", "expected_rc"),
    [
        (0, 0, 1, "1", 2, 4),
        (lease.GIB, 0, 1, "1", 2, 0),
        (lease.GIB - 1, 0, 1, "1", 2, 4),
        (2 * lease.GIB, 1, 1, "1", 2, 0),
        (2 * lease.GIB - 1, 1, 1, "1", 2, 4),
        (6 * lease.GIB, 1, 3, "3", 1, 4),
    ],
)
def test_preview_and_acquire_share_capacity_decisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    available_bytes: int,
    seed_active: int,
    seed_need: float,
    need: str,
    max_heavy: int,
    expected_rc: int,
) -> None:
    preview_root = tmp_path / "preview"
    acquire_root = tmp_path / "acquire"
    preview_root.mkdir()
    acquire_root.mkdir()
    for root in (preview_root, acquire_root):
        for index in range(seed_active):
            write_lease(root, f"active-{index}", seed_need)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: available_bytes)

    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(preview_root))
    preview_before = file_snapshot(preview_root)
    preview_rc = lease.main(
        ["preview", "--code", "new", "--need-gib", need, "--max-heavy", str(max_heavy)]
    )
    preview_output = capsys.readouterr().out
    assert file_snapshot(preview_root) == preview_before

    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(acquire_root))
    acquire_rc = lease.main(
        ["acquire", "--code", "new", "--need-gib", need, "--max-heavy", str(max_heavy)]
    )
    acquire_output = capsys.readouterr().out

    assert preview_rc == acquire_rc == expected_rc
    if expected_rc == 4:
        preview_reason = next(part for part in preview_output.split() if part.startswith("reason="))
        acquire_reason = next(part for part in acquire_output.split() if part.startswith("reason="))
        assert preview_reason == acquire_reason


def test_acquire_refuses_when_space_changes_after_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    available = lease.GIB
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: available)
    assert preview("new", "1") == 0
    assert "reason=AVAILABLE" in capsys.readouterr().out

    available = lease.GIB - 1
    assert acquire("new", "1") == 4
    assert not (tmp_path / "new.json").exists()
    assert "BLOCKED" in capsys.readouterr().out


def test_permission_denied_pid_is_active(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(pid: int, signal: int) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "kill", denied)
    assert acquire("one", "9", "--pid", "99") == 0
    assert acquire("two", "2") == 4


def test_acquire_records_repeatable_paths(tmp_path: Path) -> None:
    scratch_root = allowed_scratch(tmp_path)
    first = scratch_root / "task-one"
    worktree_root = tmp_path.parent / f"{tmp_path.name}-allowed-paths" / "worktrees"
    second = worktree_root / "task-two"
    first.mkdir()
    second.mkdir()

    assert acquire("with-paths", "1", "--path", str(first), "--path", str(second)) == 0

    data = json.loads((tmp_path / "with-paths.json").read_text(encoding="utf-8"))
    assert data["paths"] == [str(first), str(second)]


def test_acquire_rejects_apfs_clone_holder_and_reports_guidance(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = allowed_scratch(tmp_path) / "task-output"
    folder.mkdir()
    clone = folder / "formal.sqlite3"
    clone.write_bytes(b"clone")
    Path(f"{clone}.holder.json").write_text(
        json.dumps({"holder": "fixture", "source_path": "/formal.sqlite3"}),
        encoding="utf-8",
    )

    assert acquire("clone-path", "1", "--path", str(folder)) == 6

    output = capsys.readouterr().out
    assert f"APFS_CLONE_IN_PATH clone={clone}" in output
    assert "--path 只列本任務新增的輸出資料夾" in output
    assert "另外用 df 監看。" in output
    assert not (tmp_path / "clone-path.json").exists()


def test_preview_rejects_clone_before_capacity_check_and_matches_acquire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "task-output"
    folder.mkdir()
    clone = folder / "formal.sqlite3"
    clone.write_bytes(b"clone")
    Path(f"{clone}.holder.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 0)

    assert preview("clone-path", "9", "--path", str(folder)) == 6
    preview_output = capsys.readouterr().out
    assert f"APFS_CLONE_IN_PATH clone={clone}" in preview_output
    assert "PREVIEW snapshot=" not in preview_output
    assert not (tmp_path / "clone-path.json").exists()

    assert acquire("clone-path", "9", "--path", str(folder)) == 6
    acquire_output = capsys.readouterr().out
    assert f"APFS_CLONE_IN_PATH clone={clone}" in acquire_output
    assert not (tmp_path / "clone-path.json").exists()


@pytest.mark.parametrize(
    ("available_bytes", "expected_rc"),
    [(lease.GIB, 0), (lease.GIB - 1, 4)],
)
def test_preview_and_acquire_share_capacity_decisions_with_output_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    available_bytes: int,
    expected_rc: int,
) -> None:
    folder = allowed_scratch(tmp_path) / "task-output"
    folder.mkdir()
    (folder / "output.bin").write_bytes(b"output")
    preview_root = tmp_path / "preview-root"
    acquire_root = tmp_path / "acquire-root"
    preview_root.mkdir()
    acquire_root.mkdir()
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: available_bytes)

    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(preview_root))
    preview_rc = lease.main(["preview", "--code", "new", "--need-gib", "1", "--path", str(folder)])

    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(acquire_root))
    acquire_rc = lease.main(["acquire", "--code", "new", "--need-gib", "1", "--path", str(folder)])

    assert preview_rc == acquire_rc == expected_rc


def test_preview_duplicate_name_precedes_clone_path_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_lease(tmp_path, "same", expires_at="2025-12-31T23:59:59+08:00")
    folder = allowed_scratch(tmp_path) / "task-output"
    folder.mkdir()
    clone = folder / "formal.sqlite3"
    clone.write_bytes(b"clone")
    Path(f"{clone}.holder.json").write_text("{}\n", encoding="utf-8")

    def unexpected_clone_scan(paths: list[str]) -> list[str]:
        raise AssertionError(f"duplicate must win, received {paths}")

    monkeypatch.setattr(lease, "_find_apfs_clone_paths", unexpected_clone_scan)

    assert preview("same", "1", "--path", str(folder)) == 3

    output = capsys.readouterr().out
    assert "reason=DUPLICATE_NAME" in output
    assert "APFS_CLONE_IN_PATH" not in output
    assert (tmp_path / "same.json").is_file()


def test_preview_rejects_unreadable_path_check_without_creating_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "task-output"
    folder.mkdir()

    def unreadable(paths: list[str]) -> list[str]:
        raise PermissionError("fixture path unreadable")

    monkeypatch.setattr(lease, "_find_apfs_clone_paths", unreadable)

    assert preview("unreadable", "1", "--path", str(folder)) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "fixture path unreadable" in output.err
    assert not (tmp_path / "unreadable.json").exists()


def test_preview_path_argument_is_repeatable_and_rejects_invalid_scope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = allowed_scratch(tmp_path) / "task-output"
    folder.mkdir()
    ordinary = folder / "ordinary"
    ordinary.mkdir()
    clone = folder / "formal.sqlite3"
    clone.write_bytes(b"clone")
    Path(f"{clone}.holder.json").write_text("{}\n", encoding="utf-8")

    assert (
        preview(
            "multi-path",
            "1",
            "--path",
            str(ordinary),
            "--path",
            str(folder),
            "--path",
            str(folder),
        )
        == 6
    )
    assert f"APFS_CLONE_IN_PATH clone={clone}" in capsys.readouterr().out

    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(SystemExit) as result:
        preview("outside-path", "1", "--path", str(outside))

    assert result.value.code == 2
    assert "must be beneath" in capsys.readouterr().err
    assert not (tmp_path / "outside-path.json").exists()


@pytest.mark.parametrize("database_name", ["lottolab.db", "replay-backfill.sqlite3"])
def test_database_usage_paths_are_limited_to_formal_merge_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database_name: str
) -> None:
    monkeypatch.setattr(lease, "_PROJECT_ROOT", tmp_path)
    database_root = tmp_path / "data" / "databases"
    journal = database_root / f"{database_name}-journal"
    backup = (
        database_root
        / "backups"
        / f"{database_name}.20261227T193000Z.abcdef0123456789abcdef0123456789.sqlite3"
    )

    assert lease._validated_path(str(journal)) == journal  # pyright: ignore[reportPrivateUsage]
    assert lease._validated_path(str(backup)) == backup  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(ValueError, match="merge journal/backup"):
        lease._validated_path(  # pyright: ignore[reportPrivateUsage]
            str(database_root / "other.db-journal")
        )
    with pytest.raises(ValueError, match="merge journal/backup"):
        lease._validated_path(  # pyright: ignore[reportPrivateUsage]
            str(database_root / "backups" / "unrelated.sqlite3")
        )


def test_acquire_with_output_folder_without_clone_still_reserves(
    tmp_path: Path,
) -> None:
    folder = allowed_scratch(tmp_path) / "task-output"
    folder.mkdir()
    (folder / "new-output.bin").write_bytes(b"output")

    assert acquire("ordinary-path", "1", "--path", str(folder)) == 0

    data = json.loads((tmp_path / "ordinary-path.json").read_text(encoding="utf-8"))
    assert data["paths"] == [str(folder)]


def test_acquire_rejects_clone_when_only_clone_file_is_listed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clone = allowed_scratch(tmp_path) / "formal.sqlite3"
    clone.write_bytes(b"clone")
    Path(f"{clone}.holder.json").write_text("{}\n", encoding="utf-8")

    assert acquire("clone-file", "1", "--path", str(clone)) == 6

    assert f"APFS_CLONE_IN_PATH clone={clone}" in capsys.readouterr().out


def test_acquire_rejects_paths_outside_allowed_roots(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()

    with pytest.raises(SystemExit) as result:
        acquire("outside-path", "1", "--path", str(outside))

    assert result.value.code == 2
    assert "must be beneath" in capsys.readouterr().err
    assert not (tmp_path / "outside-path.json").exists()


def test_check_passes_within_need_and_space_floor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = allowed_scratch(tmp_path) / "measured"
    folder.mkdir()
    (folder / "small.bin").write_bytes(b"small")
    assert acquire("checked", "1", "--path", str(folder)) == 0

    assert check("checked") == 0

    output = capsys.readouterr().out
    assert "CHECK checked USED_BYTES=" in output
    assert "NEED_GIB=1.000" in output and "AVAILABLE_GIB=10.000" in output
    assert "OVERRUN" not in output and "LOW_SPACE" not in output


def test_check_reports_overrun_with_exit_code_five(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = allowed_scratch(tmp_path) / "measured"
    folder.mkdir()
    assert acquire("checked", "0.01", "--path", str(folder)) == 0
    monkeypatch.setattr(lease, "_allocated_bytes", fixed_allocated_bytes(20 * 1024**2))

    assert check("checked") == 5

    output = capsys.readouterr().out
    assert "USED_GIB=0.020" in output and "NEED_GIB=0.010" in output
    assert "OVERRUN" in output and "LOW_SPACE" not in output


def test_check_capacity_overrun_selects_only_newest_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_lease(tmp_path, "early", 1, created_at="2025-01-01T00:00:00+08:00")
    write_lease(tmp_path, "middle", 1, created_at="2025-01-02T00:00:00+08:00")
    write_lease(tmp_path, "late", 1, created_at="2025-01-03T00:00:00+08:00")
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: int(2.6 * lease.GIB))

    results = {code: check(code) for code in ("early", "middle", "late")}
    output = capsys.readouterr().out

    assert results == {"early": 0, "middle": 0, "late": 5}
    assert output.count("CAPACITY_WARN") == 2
    assert "yield_codes=late" in output
    assert output.count("REACTIVATION_BLOCKED") == 1


def test_check_yields_exact_minimum_number_when_capacity_shortfall_exceeds_newest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_lease(tmp_path, "oldest", 1, created_at="2025-01-01T00:00:00+08:00")
    write_lease(tmp_path, "middle", 1, created_at="2025-01-02T00:00:00+08:00")
    write_lease(tmp_path, "newest", 1, created_at="2025-01-03T00:00:00+08:00")
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: int(1.4 * lease.GIB))

    results = {
        code: check(code, "--floor-gib", "1") for code in ("oldest", "middle", "newest")
    }
    output = capsys.readouterr().out

    assert results == {"oldest": 0, "middle": 5, "newest": 5}
    assert "yield_codes=newest,middle" in output
    assert output.count("CAPACITY_WARN") == 1


def test_equal_created_at_yield_order_is_stable_and_check_leaves_lease_bytes_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = [write_lease(tmp_path, code, 1) for code in ("zeta", "alpha", "middle")]
    original = [path.read_bytes() for path in paths]
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: int(1.4 * lease.GIB))

    leases = lease._read_leases(tmp_path)  # pyright: ignore[reportPrivateUsage]
    observed = [
        tuple(lease._capacity_yield_codes(leases, int(1.4 * lease.GIB)))  # pyright: ignore[reportPrivateUsage]
        for _ in range(100)
    ]

    assert set(observed) == {("alpha", "middle")}
    assert [path.read_bytes() for path in paths] == original


def test_two_process_checks_choose_same_yield_set_without_changing_lease_files(
    tmp_path: Path,
) -> None:
    child_code = (
        "import os; from pathlib import Path; from tools import msa_space_lease as lease; "
        "lease.check_official_tool_version=lambda *args: 0; "
        "lease.DEFAULT_ROOT=Path(os.environ['MSA_SPACE_LEASE_ROOT']); "
        "lease._read_available_bytes=lambda: int(2.6 * lease.GIB); "
        "raise SystemExit(lease.main(['check','--code',CODE]))"
    )
    for attempt in range(20):
        root = tmp_path / f"race-{attempt}"
        root.mkdir()
        paths = [
            write_lease(root, code, 1, created_at=f"2025-01-0{day}T00:00:00+08:00")
            for day, code in enumerate(("early", "middle", "late"), start=1)
        ]
        original = [path.read_bytes() for path in paths]
        env = os.environ.copy()
        env["MSA_SPACE_LEASE_ROOT"] = str(root)
        children = [
            subprocess.Popen(
                [sys.executable, "-c", child_code.replace("CODE", repr(code))],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for code in ("early", "late")
        ]
        results = [(*child.communicate(timeout=10), child.returncode) for child in children]

        assert [result[2] for result in results] == [0, 5], f"attempt={attempt}"
        assert "CAPACITY_WARN code=early" in results[0][0], f"attempt={attempt}"
        assert "yield_codes=late" in results[0][0], f"attempt={attempt}"
        assert "REACTIVATION_BLOCKED code=late" in results[1][0], f"attempt={attempt}"
        assert results[1][0].count("WAIT_COMMAND=") == 1, f"attempt={attempt}"
        assert [path.read_bytes() for path in paths] == original, f"attempt={attempt}"


@pytest.mark.parametrize("stop_reason", ["floor", "own-overrun", "heavy-limit"])
def test_capacity_yield_does_not_weaken_other_hard_stops_for_any_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop_reason: str,
) -> None:
    codes = ("one", "two", "three")
    if stop_reason == "floor":
        for code in codes:
            write_lease(tmp_path, code, 0.4)
        monkeypatch.setattr(lease, "_read_available_bytes", lambda: lease.GIB)
    elif stop_reason == "own-overrun":
        for code in codes:
            folder = allowed_scratch(tmp_path) / code
            folder.mkdir()
            path = write_lease(tmp_path, code, 0.01)
            attach_paths(path, [folder])
        monkeypatch.setattr(lease, "_allocated_bytes", fixed_allocated_bytes(20 * 1024**2))
    else:
        for code in codes:
            write_lease(tmp_path, code, 3)
        monkeypatch.setattr(lease, "_read_available_bytes", lambda: 20 * lease.GIB)

    assert [check(code) for code in codes] == [5, 5, 5]


def test_check_identifies_apfs_clone_as_an_overrun_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "measured"
    folder.mkdir()
    clone = folder / "formal.sqlite3"
    clone.write_bytes(b"clone")
    assert acquire("checked-clone", "0.01", "--path", str(folder)) == 0
    Path(f"{clone}.holder.json").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(lease, "_allocated_bytes", fixed_allocated_bytes(20 * 1024**2))

    assert check("checked-clone") == 5

    output = capsys.readouterr().out
    assert f"APFS_CLONE_IN_PATH clone={clone}" in output
    assert "--path 只列本任務新增的輸出資料夾" in output
    assert "另外用 df 監看。" in output
    assert "OVERRUN" in output


def test_check_reports_low_space_with_exit_code_five(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert acquire("checked", "1") == 0
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: int(1.49 * lease.GIB))

    assert check("checked") == 5

    output = capsys.readouterr().out
    assert "AVAILABLE_GIB=1.490" in output
    assert "LOW_SPACE" in output and "OVERRUN" not in output


def test_allocated_bytes_prefers_private_size_for_regular_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_path = allowed_scratch(tmp_path) / "private.bin"
    file_path.write_bytes(b"payload")

    def private_size(path: str | os.PathLike[str]) -> int:
        return 1234

    monkeypatch.setattr(lease, "private_size_for_path", private_size)

    measured = lease._allocated_bytes([str(file_path)])  # pyright: ignore[reportPrivateUsage]

    assert measured == 1234
    assert measured.fallback_files == 0


def test_allocated_bytes_falls_back_to_st_blocks_and_reports_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_path = allowed_scratch(tmp_path) / "fallback.bin"
    file_path.write_bytes(b"payload")

    def unavailable(path: str | os.PathLike[str]) -> int:
        raise OSError("private size is unavailable")

    monkeypatch.setattr(lease, "private_size_for_path", unavailable)
    expected = file_path.lstat().st_blocks * 512

    measured = lease._allocated_bytes([str(file_path)])  # pyright: ignore[reportPrivateUsage]

    assert measured == expected
    assert measured.fallback_files == 1


def test_check_does_not_overrun_for_shared_clone_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "clone"
    folder.mkdir()
    (folder / "shared.bin").write_bytes(b"shared clone data")

    def shared_private_size(path: str | os.PathLike[str]) -> int:
        return 0

    monkeypatch.setattr(lease, "private_size_for_path", shared_private_size)
    assert acquire("clone", "0.01", "--path", str(folder)) == 0

    assert check("clone") == 0

    output = capsys.readouterr().out
    assert "USED_BYTES=" in output and "FALLBACK_FILES=0" in output
    assert "OVERRUN" not in output


def test_check_reports_private_size_fallback_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "fallback-output"
    folder.mkdir()
    (folder / "output.bin").write_bytes(b"output")

    def unavailable(path: str | os.PathLike[str]) -> int:
        raise OSError("private size is unavailable")

    monkeypatch.setattr(lease, "private_size_for_path", unavailable)
    assert acquire("fallback-output", "1", "--path", str(folder)) == 0

    assert check("fallback-output") == 0

    output = capsys.readouterr().out
    assert "FALLBACK_FILES=1" in output
    assert "OVERRUN" not in output and "LOW_SPACE" not in output


def test_status_does_not_measure_uncounted_lease_by_default_but_can_opt_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "expired-folder"
    folder.mkdir()
    path = write_lease(
        tmp_path,
        "expired-paths",
        expires_at="2025-12-31T00:00:00+08:00",
    )
    attach_paths(path, [folder])
    measured: list[list[str]] = []

    def record_usage(item: lease.Lease) -> tuple[int, int]:
        measured.append(item.get("paths", []))
        return 0, 0

    monkeypatch.setattr(lease, "_lease_usage", record_usage)

    assert lease.main(["status"]) == 0
    output = capsys.readouterr().out
    assert "used_gib=UNMEASURED measurement=未量" in output
    assert measured == []

    assert lease.main(["status", "--measure-untracked"]) == 0
    assert "used_gib=0.000" in capsys.readouterr().out
    assert measured == [[str(folder)]]


def test_status_path_scan_does_not_block_acquire_check_or_release(
    tmp_path: Path,
) -> None:
    folder = allowed_scratch(tmp_path) / "delayed-folder"
    folder.mkdir()
    lease_path = write_lease(tmp_path, "delayed-active", pid=os.getpid())
    attach_paths(lease_path, [folder])
    started_path = tmp_path.parent / f"{tmp_path.name}-status-scan-started"
    release_path = tmp_path.parent / f"{tmp_path.name}-status-scan-release"
    status_code = """
import os
import time
from pathlib import Path
import tools.msa_space_lease as m
root = Path(os.environ["MSA_SPACE_LEASE_ROOT"])
m.DEFAULT_ROOT = Path(os.environ["MSA_GUARD_ROOT"]) / "space-leases"
m._ALLOWED_PATH_ROOTS = (
    Path(os.environ["MSA_ALLOWED_SCRATCH_ROOT"]),
    Path(os.environ["MSA_ALLOWED_SCRATCH_ROOT"]).parent / "worktrees",
)
m.check_official_tool_version = lambda *args, **kwargs: 0
original = m._lease_usage
def blocked(item):
    Path(os.environ["MSA_SCAN_STARTED"]).touch()
    deadline = time.monotonic() + 30
    while not Path(os.environ["MSA_SCAN_RELEASE"]).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return original(item)
m._lease_usage = blocked
raise SystemExit(m.main(["status"]))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.getcwd()
    env["MSA_SPACE_LEASE_ROOT"] = str(tmp_path)
    env["MSA_ALLOWED_SCRATCH_ROOT"] = str(allowed_scratch(tmp_path))
    guard_root = tmp_path.parent / f"{tmp_path.name}-guard-scratch"
    env["MSA_GUARD_ROOT"] = str(guard_root)
    env["MSA_SCAN_STARTED"] = str(started_path)
    env["MSA_SCAN_RELEASE"] = str(release_path)
    status_started = time.monotonic()
    status_process = subprocess.Popen(
        [sys.executable, "-B", "-c", status_code],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    operations_process: subprocess.Popen[str] | None = None
    status_elapsed: float | None = None
    try:
        deadline = time.monotonic() + 15
        while (
            not started_path.exists()
            and status_process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        if not started_path.exists():
            status_out, status_err = status_process.communicate(timeout=5)
            raise AssertionError(
                "status did not reach the delayed path scan; "
                f"exit={status_process.returncode}; stdout={status_out!r}; "
                f"stderr={status_err!r}"
            )

        operations_code = """
import os
from pathlib import Path
import tools.msa_space_lease as m
m.DEFAULT_ROOT = Path(os.environ["MSA_GUARD_ROOT"]) / "space-leases"
m._ALLOWED_PATH_ROOTS = (
    Path(os.environ["MSA_ALLOWED_SCRATCH_ROOT"]),
    Path(os.environ["MSA_ALLOWED_SCRATCH_ROOT"]).parent / "worktrees",
)
m.check_official_tool_version = lambda *args, **kwargs: 0
m._read_available_bytes = lambda: 10 * m.GIB
assert m.main(["acquire", "--code", "fast", "--need-gib", "1"]) == 0
assert m.main(["check", "--code", "fast"]) == 0
assert m.main(["release", "--code", "fast"]) == 0
"""
        operations_process = subprocess.Popen(
            [sys.executable, "-B", "-c", operations_code],
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        operations_out, operations_err = operations_process.communicate(timeout=35)
        assert operations_process.returncode == 0, operations_out + operations_err
        status_out, status_err = status_process.communicate(timeout=35)
        status_elapsed = time.monotonic() - status_started
        assert status_process.returncode == 0, status_out + status_err
    finally:
        release_path.touch()
        if operations_process is not None and operations_process.poll() is None:
            operations_process.wait(timeout=5)
        if status_process.poll() is None:
            status_process.wait(timeout=5)
    assert status_process.returncode == 0, status_out + status_err
    assert status_elapsed is not None and status_elapsed >= 29


def test_acquire_rechecks_roster_after_usage_scan_changes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "measured"
    folder.mkdir()
    old_path = write_lease(tmp_path, "old", 2)
    attach_paths(old_path, [folder])
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 5 * lease.GIB)
    original_usage = lease._lease_usage  # pyright: ignore[reportPrivateUsage]
    changed = False

    def add_reservation_during_scan(item: lease.Lease) -> tuple[int, int]:
        nonlocal changed
        if not changed:
            changed = True
            write_lease(tmp_path, "arrived", 2)
        return original_usage(item)

    monkeypatch.setattr(lease, "_lease_usage", add_reservation_during_scan)

    assert acquire("new", "2") == 4
    assert changed
    output = capsys.readouterr().out
    assert "reserved_gib=4.000" in output
    assert "reason=INSUFFICIENT_SPACE" in output
    assert not (tmp_path / "new.json").exists()


def test_preview_rechecks_roster_after_usage_scan_changes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "measured-preview"
    folder.mkdir()
    old_path = write_lease(tmp_path, "old-preview", 2)
    attach_paths(old_path, [folder])
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 5 * lease.GIB)
    original_usage = lease._lease_usage  # pyright: ignore[reportPrivateUsage]
    changed = False

    def add_reservation_during_scan(item: lease.Lease) -> tuple[int, int]:
        nonlocal changed
        if not changed:
            changed = True
            write_lease(tmp_path, "arrived-preview", 2)
        return original_usage(item)

    monkeypatch.setattr(lease, "_lease_usage", add_reservation_during_scan)

    assert preview("new-preview", "3") == 4
    output = capsys.readouterr().out
    assert changed
    expected_leases = lease._read_leases(tmp_path)  # pyright: ignore[reportPrivateUsage]
    expected = lease._reservation_decision(  # pyright: ignore[reportPrivateUsage]
        expected_leases, 5 * lease.GIB, 3, lease.MAX_HEAVY_LEASES
    )
    assert f"reserved_bytes={expected.reserved_bytes}" in output
    assert f"remaining_bytes={expected.remaining_bytes}" in output
    assert "reason=INSUFFICIENT_SPACE" in output


def test_check_rechecks_roster_after_usage_scan_changes_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "measured-check"
    folder.mkdir()
    target_path = write_lease(tmp_path, "checked", 2)
    attach_paths(target_path, [folder])
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 3 * lease.GIB)
    original_usage = lease._lease_usage  # pyright: ignore[reportPrivateUsage]
    changed = False

    def add_reservation_during_scan(item: lease.Lease) -> tuple[int, int]:
        nonlocal changed
        if not changed:
            changed = True
            write_lease(
                tmp_path,
                "arrived-check",
                2,
                created_at="2024-01-01T00:00:00+08:00",
            )
        return original_usage(item)

    monkeypatch.setattr(lease, "_lease_usage", add_reservation_during_scan)

    assert check("checked") == 5
    output = capsys.readouterr().out
    assert changed
    assert "REACTIVATION_BLOCKED code=checked reason=INSUFFICIENT_SPACE" in output
    expected_leases = lease._read_leases(tmp_path)  # pyright: ignore[reportPrivateUsage]
    expected = lease._reservation_decision(  # pyright: ignore[reportPrivateUsage]
        expected_leases, 3 * lease.GIB, 0, lease.MAX_HEAVY_LEASES + 1
    )
    assert f"reserved_gib={expected.reserved_gib:.3f}" in output


def test_check_still_overruns_when_private_size_is_large(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "large-output"
    folder.mkdir()
    (folder / "large.bin").write_bytes(b"x" * (12 * 1024**2))

    def large_private_size(path: str | os.PathLike[str]) -> int:
        return 2 * lease.GIB

    monkeypatch.setattr(lease, "private_size_for_path", large_private_size)
    assert acquire("large-output", "1", "--path", str(folder)) == 0

    assert check("large-output") == 5

    output = capsys.readouterr().out
    assert "USED_GIB=2.000" in output
    assert "FALLBACK_FILES=0" in output and "OVERRUN" in output


def test_check_low_space_still_fails_with_private_size_under_need(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "low-space"
    folder.mkdir()
    (folder / "output.bin").write_bytes(b"output")

    def shared_private_size(path: str | os.PathLike[str]) -> int:
        return 0

    monkeypatch.setattr(lease, "private_size_for_path", shared_private_size)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: lease.GIB)
    assert acquire("low-space", "1", "--path", str(folder)) == 0

    assert check("low-space", "--floor-gib", "1.5") == 5

    output = capsys.readouterr().out
    assert "FALLBACK_FILES=0" in output and "LOW_SPACE" in output
    assert "OVERRUN" not in output


def test_allocated_bytes_deduplicates_hard_links_and_overlapping_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = allowed_scratch(tmp_path) / "tree"
    nested = root / "nested"
    nested.mkdir(parents=True)
    original = nested / "original.bin"
    hard_link = nested / "hard-link.bin"
    original.write_bytes(b"hard-linked data")
    os.link(original, hard_link)
    private_calls: list[str] = []

    def private_size(path: str | os.PathLike[str]) -> int:
        private_calls.append(os.fspath(path))
        return 100

    monkeypatch.setattr(lease, "private_size_for_path", private_size)
    expected_directory_bytes = sum(path.lstat().st_blocks * 512 for path in (root, nested))

    measured = lease._allocated_bytes(  # pyright: ignore[reportPrivateUsage]
        [str(root), str(nested)]
    )

    assert measured == expected_directory_bytes + 100
    assert len(private_calls) == 1
    assert measured.fallback_files == 0


def test_reservation_counts_remaining_need_for_paths_and_full_need_for_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = allowed_scratch(tmp_path) / "measured"
    folder.mkdir()
    measured_path = write_lease(tmp_path, "measured", 3)
    measured = json.loads(measured_path.read_text(encoding="utf-8"))
    measured["paths"] = [str(folder)]
    measured_path.write_text(json.dumps(measured), encoding="utf-8")
    legacy_path = write_lease(tmp_path, "legacy", 1)
    monkeypatch.setattr(lease, "_allocated_bytes", fixed_allocated_bytes(2 * lease.GIB))
    leases = lease._read_leases(tmp_path)  # pyright: ignore[reportPrivateUsage]

    decision = lease._reservation_decision(  # pyright: ignore[reportPrivateUsage]
        leases, 4 * lease.GIB, 1, 3
    )

    assert decision.reserved_gib == 2
    assert decision.remaining_gib == 2
    assert "paths" not in json.loads(legacy_path.read_text(encoding="utf-8"))


def test_status_and_preview_report_path_usage_and_overrun(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "measured"
    folder.mkdir()
    path = write_lease(tmp_path, "measured", 0.01)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["paths"] = [str(folder)]
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(lease, "_allocated_bytes", fixed_allocated_bytes(20 * 1024**2))

    assert lease.main(["status"]) == 0
    status_output = capsys.readouterr().out
    assert "measured" in status_output and "used_gib=0.020 OVERRUN" in status_output

    assert preview("new", "1") == 0
    preview_output = capsys.readouterr().out
    assert "LEASE_USAGE measured" in preview_output
    assert "used_gib=0.020 OVERRUN" in preview_output


def test_preview_measures_each_lease_once_and_reuses_same_usage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = allowed_scratch(tmp_path) / "measured"
    folder.mkdir()
    path = write_lease(tmp_path, "measured")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["paths"] = [str(folder)]
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: lease.GIB * 3 // 2)
    readings = iter([0, lease.GIB // 2])
    measured_paths: list[list[str]] = []

    def changing_allocation(paths: list[str]) -> int:
        measured_paths.append(paths)
        return next(readings)

    monkeypatch.setattr(lease, "_allocated_bytes", changing_allocation)

    assert preview("new", "0.75") == 4
    output = capsys.readouterr().out
    assert len(measured_paths) == 1
    assert "reserved_bytes=1073741824" in output
    assert "remaining_bytes=536870912" in output
    assert "insufficient_bytes=268435456" in output
    assert "LEASE_USAGE measured" in output
    assert "used_bytes=0 used_gib=0.000" in output

    assert preview("new", "0.75") == 0
    assert len(measured_paths) == 2
    second_output = capsys.readouterr().out
    assert "reserved_bytes=536870912" in second_output
    assert "used_bytes=536870912 used_gib=0.500" in second_output


def test_legacy_lease_file_remains_readable_and_status_output_is_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_lease(tmp_path, "legacy", 2)

    assert lease.main(["status"]) == 0

    assert capsys.readouterr().out == (
        "ACTIVE legacy need_gib=2 pid=None expires_at=2030-01-01T00:00:00+08:00 "
        "owner=- owner_match=none "
        "owner_reason=no_task_registration_matched_the_identifier_or_path\n"
    )


def test_path_matched_leases_apply_done_running_and_idle_rules(
    tmp_path: Path, guard_root: Path
) -> None:
    now = dt.datetime(2026, 1, 1, 0, 30, tzinfo=lease.TAIPEI)
    task_output = allowed_scratch(tmp_path) / "task-output"
    task_output.mkdir()
    cases: list[tuple[str, str, bool, str]] = []

    done_path = write_lease(tmp_path, "short-done")
    done_data = json.loads(done_path.read_text(encoding="utf-8"))
    done_data["paths"] = [str(task_output / "done-file")]
    done_path.write_text(json.dumps(done_data), encoding="utf-8")
    done_claim = write_guard_claim(
        guard_root, "registered-done", now - dt.timedelta(hours=1), output_root=task_output
    )
    (done_claim / "DONE").write_text("{}\n", encoding="utf-8")
    cases.append(("short-done", "registered-done", False, "DONE"))

    running_output = allowed_scratch(tmp_path) / "running-output"
    running_output.mkdir()
    (running_output / "recent.txt").write_text("recent", encoding="utf-8")
    running_path = write_lease(tmp_path, "short-running")
    running_data = json.loads(running_path.read_text(encoding="utf-8"))
    running_data["paths"] = [str(running_output / "recent.txt")]
    running_path.write_text(json.dumps(running_data), encoding="utf-8")
    write_guard_claim(
        guard_root, "registered-running", now - dt.timedelta(hours=1), output_root=running_output
    )
    cases.append(("short-running", "registered-running", True, "RECENT_RUN_ACTIVITY"))

    idle_output = allowed_scratch(tmp_path) / "idle-output"
    idle_output.mkdir()
    idle_path = write_lease(tmp_path, "short-idle")
    idle_data = json.loads(idle_path.read_text(encoding="utf-8"))
    idle_data["paths"] = [str(idle_output / "future-file")]
    idle_path.write_text(json.dumps(idle_data), encoding="utf-8")
    write_guard_claim(
        guard_root, "registered-idle", now - dt.timedelta(hours=1), output_root=idle_output
    )
    cases.append(("short-idle", "registered-idle", False, "IDLE_TIMEOUT_30M"))

    leases = [
        lease._read_lease(tmp_path / f"{code}.json")  # pyright: ignore[reportPrivateUsage]
        for code, _, _, _ in cases
    ]
    states = lease._lease_states(leases, now, tmp_path)  # pyright: ignore[reportPrivateUsage]

    actual = [
        (
            participation.owner_code,
            participation.match_method,
            participation.counted,
            participation.basis,
        )
        for _, participation in states
    ]
    expected = [
        (registered, "output_root_path", counted, basis)
        for _, registered, counted, basis in cases
    ]
    assert actual == expected


def test_status_displays_unique_output_root_owner(
    tmp_path: Path, guard_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_lease(tmp_path, "short-id")
    data = json.loads(path.read_text(encoding="utf-8"))
    output_root = allowed_scratch(tmp_path) / "registered-output"
    output_root.mkdir()
    data["paths"] = [str(output_root / "result.json")]
    path.write_text(json.dumps(data), encoding="utf-8")
    write_guard_claim(
        guard_root,
        "registered-task",
        dt.datetime(2026, 1, 1, 0, 0, tzinfo=lease.TAIPEI),
        output_root=output_root,
    )

    assert lease.main(["status"]) == 0

    assert "owner=registered-task owner_match=output_root_path" in capsys.readouterr().out


def test_acquire_warns_and_suggests_registered_code(
    tmp_path: Path, guard_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output_root = allowed_scratch(tmp_path) / "registered-output"
    output_root.mkdir()
    write_guard_claim(
        guard_root,
        "registered-task",
        dt.datetime(2026, 1, 1, 0, 0, tzinfo=lease.TAIPEI),
        output_root=output_root,
    )

    assert acquire("short-id", "1", "--path", str(output_root)) == 0

    assert "use --code registered-task" in capsys.readouterr().err


def test_audit_active_lease_is_held_and_reports_live_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_lease(tmp_path, "active", pid=4321)

    def alive(pid: int, signal: int) -> None:
        assert (pid, signal) == (4321, 0)

    monkeypatch.setattr(lease.os, "kill", alive)

    result, payload = audit_record(capsys)

    record = audit_records(payload)[0]
    assert result == 0
    assert record["state"] == "ACTIVE"
    assert record["pid_status"] == "PID_ALIVE"
    assert record["verdict"] == "ACTIVE_HOLD"


@pytest.mark.parametrize(
    ("pid", "pid_status"),
    [
        (1111, "PID_ALIVE"),
        (4321, "PID_EPERM"),
        (8765, "PID_GONE"),
        (None, "PID_NONE"),
        (0, "PID_INVALID"),
    ],
)
def test_audit_classifies_expired_pid_states(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pid: int | None,
    pid_status: str,
) -> None:
    write_lease(tmp_path, "expired", pid=pid, expires_at="2025-12-31T23:59:59+08:00")

    def kill(process_id: int, signal: int) -> None:
        if pid_status == "PID_ALIVE":
            return
        if pid_status == "PID_EPERM":
            raise PermissionError(process_id)
        if pid_status == "PID_GONE":
            raise ProcessLookupError(process_id)
        raise AssertionError("unexpected PID probe")

    monkeypatch.setattr(lease.os, "kill", kill)

    result, payload = audit_record(capsys)

    record = audit_records(payload)[0]
    assert record["pid_status"] == pid_status
    expected = "EXPIRED_STILL_IN_USE" if pid_status in {"PID_ALIVE", "PID_EPERM"} else "UNKNOWN"
    if pid_status in {"PID_NONE", "PID_GONE"}:
        expected = "EXPIRED_NO_TRACKED_PATHS_MANUAL_CHECK"
    assert record["verdict"] == expected
    assert result == (1 if expected == "UNKNOWN" else 0)


def test_audit_expired_path_with_lsof_match_is_still_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tracked = allowed_scratch(tmp_path) / "tracked"
    tracked.mkdir()
    opened_file = tracked / "open.db"
    opened_file.write_text("open", encoding="utf-8")
    lease_path = write_lease(tmp_path, "expired", expires_at="2025-12-31T23:59:59+08:00")
    attach_paths(lease_path, [tracked])
    install_lsof(monkeypatch, [str(opened_file)])

    result, payload = audit_record(capsys)

    record = audit_records(payload)[0]
    assert result == 0
    assert record["lsof_coverage"] == "VERIFIED"
    assert record["open_paths"] == [str(opened_file)]
    assert record["verdict"] == "EXPIRED_STILL_IN_USE"
    assert isinstance(record["private_bytes"], int)
    assert isinstance(record["fallback_files"], int)
    assert record["fallback_files"] >= 0


def test_audit_expired_path_with_verified_empty_lsof_is_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tracked = allowed_scratch(tmp_path) / "tracked"
    tracked.mkdir()
    lease_path = write_lease(tmp_path, "expired", expires_at="2025-12-31T23:59:59+08:00")
    attach_paths(lease_path, [tracked])
    install_lsof(monkeypatch, [])

    result, payload = audit_record(capsys)

    record = audit_records(payload)[0]
    assert result == 0
    assert record["lsof_coverage"] == "VERIFIED"
    assert record["open_paths"] == []
    assert record["verdict"] == "EXPIRED_RELEASE_CANDIDATE"


def test_audit_lsof_without_sentinel_is_unverified_and_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tracked = allowed_scratch(tmp_path) / "tracked"
    tracked.mkdir()
    lease_path = write_lease(tmp_path, "expired", expires_at="2025-12-31T23:59:59+08:00")
    attach_paths(lease_path, [tracked])

    def missing_sentinel(_: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            ["lsof"], 0, stdout="p123\nn/somewhere-else\n", stderr=""
        )

    monkeypatch.setattr(lease, "_run_lsof", missing_sentinel)

    result, payload = audit_record(capsys)

    record = audit_records(payload)[0]
    assert result == 1
    assert record["lsof_coverage"] == "UNVERIFIED"
    assert record["verdict"] == "UNKNOWN"
    assert "lsof output did not include the open sentinel" in cast(list[str], record["errors"])[0]


def test_audit_path_read_error_is_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tracked = allowed_scratch(tmp_path) / "tracked"
    tracked.mkdir()
    lease_path = write_lease(tmp_path, "expired", expires_at="2025-12-31T23:59:59+08:00")
    attach_paths(lease_path, [tracked])
    install_lsof(monkeypatch, [])

    def unreadable(_: list[str]) -> int:
        raise PermissionError("inaccessible tracked path")

    monkeypatch.setattr(lease, "_allocated_bytes", unreadable)

    result, payload = audit_record(capsys)

    record = audit_records(payload)[0]
    assert result == 1
    assert record["verdict"] == "UNKNOWN"
    assert "path inspection failed" in cast(list[str], record["errors"])[0]


def test_audit_expired_apfs_clone_holder_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tracked = allowed_scratch(tmp_path) / "tracked"
    tracked.mkdir()
    clone = tracked / "database.clone"
    clone.write_text("clone", encoding="utf-8")
    Path(f"{clone}.holder.json").write_text("{}", encoding="utf-8")
    lease_path = write_lease(tmp_path, "expired", expires_at="2025-12-31T23:59:59+08:00")
    attach_paths(lease_path, [tracked])
    install_lsof(monkeypatch, [])

    result, payload = audit_record(capsys)

    record = audit_records(payload)[0]
    assert result == 0
    assert record["apfs_clone_paths"] == [str(clone)]
    assert record["verdict"] == "EXPIRED_CLONE_PRESENT"


def test_audit_duplicate_key_file_is_reported_without_hiding_other_leases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "broken.json").write_text(
        '{"code":"broken","code":"broken","need_gib":1,"pid":null,'
        '"created_at":"2025-01-01T00:00:00+08:00",'
        '"expires_at":"2025-12-31T23:59:59+08:00"}',
        encoding="utf-8",
    )
    write_lease(tmp_path, "good", expires_at="2025-12-31T23:59:59+08:00")

    result, payload = audit_record(capsys)

    records = audit_records(payload)
    assert result == 1
    assert [record["verdict"] for record in records] == [
        "UNKNOWN",
        "EXPIRED_NO_TRACKED_PATHS_MANUAL_CHECK",
    ]
    assert "duplicate JSON key" in cast(str, records[0]["error"])


def test_audit_expired_only_json_roundtrip_is_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_lease(tmp_path, "active")
    write_lease(tmp_path, "expired", expires_at="2025-12-31T23:59:59+08:00")
    before = file_snapshot(tmp_path)

    result, payload = audit_record(capsys, "--expired-only")
    roundtrip = json.loads(json.dumps(payload))

    records = audit_records(roundtrip)
    assert result == 0
    assert [record["code"] for record in records] == ["expired"]
    assert records[0]["paths_status"] == "PATHS_UNSPECIFIED"
    assert records[0]["verdict"] == "EXPIRED_NO_TRACKED_PATHS_MANUAL_CHECK"
    assert file_snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "evidence",
    [
        "recent-output",
        "recent-check",
        "worktree-only",
        "long-compute",
        "bad-claim",
        "missing-claim",
    ],
)
def test_uncertain_or_recent_task_activity_stays_counted(
    tmp_path: Path,
    guard_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    evidence: str,
) -> None:
    now = dt.datetime(2026, 1, 1, 0, 30, tzinfo=lease.TAIPEI)
    code = "task"
    lease_pid = os.getpid() if evidence == "long-compute" else None
    lease_path = write_lease(tmp_path, code, pid=lease_pid)
    lease_bytes = lease_path.read_bytes()

    if evidence == "recent-output":
        output_root = guard_root.parent / "outputs"
        output_root.mkdir()
        output = output_root / "result.bin"
        output.write_bytes(b"output")
        os.utime(output, (now.timestamp() - 60, now.timestamp() - 60))
        write_guard_claim(
            guard_root,
            code,
            now - dt.timedelta(hours=1),
            output_root=output_root,
        )
    elif evidence == "recent-check":
        write_guard_claim(guard_root, code, now - dt.timedelta(hours=1))
        monkeypatch.setattr(lease, "_now_taipei", lambda: now)
        assert check(code) == 0
        capsys.readouterr()
    elif evidence == "worktree-only":
        write_guard_claim(guard_root, code, now - dt.timedelta(hours=1), branch="feature")

        def recent_worktree(branch: str, now_epoch: float, *, for_record: bool = False) -> float:
            assert branch == "feature" and now_epoch == now.timestamp() and not for_record
            return now.timestamp() - 60

        monkeypatch.setattr(lease.msa_run_guard, "_worktree_activity", recent_worktree)
    elif evidence == "bad-claim":
        claim = write_guard_claim(guard_root, code, now - dt.timedelta(hours=1))
        (claim / "owner.json").write_text("{", encoding="utf-8")
    elif evidence != "missing-claim":
        write_guard_claim(guard_root, code, now - dt.timedelta(hours=1))

    states = lease._lease_states(  # pyright: ignore[reportPrivateUsage]
        [lease._read_lease(lease_path)],  # pyright: ignore[reportPrivateUsage]
        now,
        tmp_path,  # pyright: ignore[reportPrivateUsage]
    )

    assert states[0][1].counted is True
    assert lease_path.read_bytes() == lease_bytes


def test_done_and_continued_task_leases_stop_counting_immediately(
    tmp_path: Path, guard_root: Path
) -> None:
    now = dt.datetime(2026, 1, 1, 0, 30, tzinfo=lease.TAIPEI)
    done_path = write_lease(tmp_path, "done")
    continued_path = write_lease(tmp_path, "continued")
    done_claim = write_guard_claim(guard_root, "done", now - dt.timedelta(hours=1))
    (done_claim / "DONE").write_text("{}\n", encoding="utf-8")
    write_guard_claim(guard_root, "continued", now - dt.timedelta(hours=1))
    continuation = guard_root / "continued-task"
    continuation.mkdir()
    (continuation / "owner.json").write_text(
        json.dumps({"code": "new-task", "continued_from": "continued"}), encoding="utf-8"
    )

    states = lease._lease_states(  # pyright: ignore[reportPrivateUsage]
        [lease._read_lease(done_path), lease._read_lease(continued_path)],  # pyright: ignore[reportPrivateUsage]
        now,
        tmp_path,
        now - dt.timedelta(minutes=2),
    )

    assert [participation.basis for _, participation in states] == ["DONE", "CONTINUED"]
    assert all(not participation.counted for _, participation in states)


def test_idle_timeout_boundary_uses_injected_clock(tmp_path: Path, guard_root: Path) -> None:
    created = dt.datetime(2026, 1, 1, 0, 0, tzinfo=lease.TAIPEI)
    lease_path = write_lease(tmp_path, "idle-boundary")
    write_guard_claim(guard_root, "idle-boundary", created)

    before = lease._lease_states(  # pyright: ignore[reportPrivateUsage]
        [lease._read_lease(lease_path)],  # pyright: ignore[reportPrivateUsage]
        created + dt.timedelta(minutes=29, seconds=59),
        tmp_path,
    )[0][1]
    after = lease._lease_states(  # pyright: ignore[reportPrivateUsage]
        [lease._read_lease(lease_path)],  # pyright: ignore[reportPrivateUsage]
        created + dt.timedelta(minutes=30, seconds=1),
        tmp_path,
    )[0][1]

    assert before.counted is True and before.basis == "RECENT_RUN_ACTIVITY"
    assert after.counted is False and after.basis == "IDLE_TIMEOUT_30M"


def test_recent_wake_keeps_old_task_reservation_until_idle_window_passes(
    tmp_path: Path, guard_root: Path
) -> None:
    created = dt.datetime(2025, 12, 31, 23, 39, tzinfo=lease.TAIPEI)
    wake_time = dt.datetime(2026, 1, 1, 0, 37, 47, tzinfo=lease.TAIPEI)
    before_wake_window = dt.datetime(2026, 1, 1, 0, 40, tzinfo=lease.TAIPEI)
    after_wake_window = dt.datetime(2026, 1, 1, 1, 8, tzinfo=lease.TAIPEI)
    lease_path = write_lease(tmp_path, "sleep-reservation")
    write_guard_claim(guard_root, "sleep-reservation", created)
    record = [lease._read_lease(lease_path)]  # pyright: ignore[reportPrivateUsage]

    old_version = lease._lease_states(  # pyright: ignore[reportPrivateUsage]
        record, before_wake_window, tmp_path
    )[0][1]
    after_wake = lease._lease_states(  # pyright: ignore[reportPrivateUsage]
        record, before_wake_window, tmp_path, wake_time
    )[0][1]
    after_idle_window = lease._lease_states(  # pyright: ignore[reportPrivateUsage]
        record, after_wake_window, tmp_path, wake_time
    )[0][1]

    assert old_version.counted is False and old_version.basis == "IDLE_TIMEOUT_30M"
    assert after_wake.counted is True and after_wake.basis == "RECENT_RUN_ACTIVITY"
    assert after_idle_window.counted is False and after_idle_window.basis == "IDLE_TIMEOUT_30M"


def test_recent_wake_applies_to_old_check_activity(tmp_path: Path, guard_root: Path) -> None:
    now = dt.datetime(2026, 1, 1, 0, 30, tzinfo=lease.TAIPEI)
    wake_time = dt.datetime(2026, 1, 1, 0, 27, 47, tzinfo=lease.TAIPEI)
    lease_path = write_lease(tmp_path, "sleep-check")
    write_guard_claim(guard_root, "sleep-check", now - dt.timedelta(hours=1))
    lease._write_check_activity(  # pyright: ignore[reportPrivateUsage]
        tmp_path, "sleep-check", now - dt.timedelta(hours=1)
    )

    state = lease._lease_states(  # pyright: ignore[reportPrivateUsage]
        [lease._read_lease(lease_path)],  # pyright: ignore[reportPrivateUsage]
        now,
        tmp_path,
        wake_time,  # pyright: ignore[reportPrivateUsage]
    )[0][1]

    assert state.counted is True and state.basis == "RECENT_CHECK"


@pytest.mark.parametrize("scenario", ["zero", "future", "read-failure", "timeout", "non-macos"])
def test_unavailable_wake_keeps_lease_status_output_and_exit_code(
    tmp_path: Path,
    guard_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    now = dt.datetime(2026, 1, 1, 0, 30, tzinfo=lease.TAIPEI)
    lease_path = write_lease(tmp_path, "sleep-no-wake")
    claim_path = write_guard_claim(guard_root, "sleep-no-wake", now - dt.timedelta(minutes=61))
    monkeypatch.setattr(lease, "_now_taipei", lambda: now)
    monkeypatch.setattr(
        lease.msa_run_guard.sys,
        "platform",
        "linux" if scenario == "non-macos" else "darwin",
    )
    stdout = {
        "zero": "sec = 0, usec = 0\n",
        "future": f"sec = {int(now.timestamp()) + 60}, usec = 0\n",
        "read-failure": "",
        "timeout": "",
        "non-macos": "",
    }[scenario]
    error: BaseException | None = {
        "read-failure": OSError("sysctl unavailable"),
        "timeout": subprocess.TimeoutExpired("/usr/sbin/sysctl", 2),
    }.get(scenario)

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if error is not None:
            raise error
        return subprocess.CompletedProcess(
            ["/usr/sbin/sysctl", "-n", "kern.waketime"], 0, stdout, ""
        )

    monkeypatch.setattr(lease.msa_run_guard.subprocess, "run", fake_run)
    result = lease.main(["status"])

    captured = capsys.readouterr()
    assert result == 0
    assert captured.out == (
        f"IGNORED sleep-no-wake need_gib=1 pid=None expires_at=2030-01-01T00:00:00+08:00 "
        f"owner=sleep-no-wake owner_match=code "
        f"used_bytes=UNMEASURED used_gib=UNMEASURED measurement=未量\n"
        f"IGNORED sleep-no-wake basis=IDLE_TIMEOUT_30M evidence={claim_path}\n"
    )
    assert captured.err == ""
    assert lease_path.exists()


def test_check_reads_wake_time_once_even_when_it_rechecks_leases(
    tmp_path: Path,
    guard_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = dt.datetime(2026, 12, 23, 19, 40, tzinfo=lease.TAIPEI)
    wake_time = dt.datetime(2026, 12, 23, 19, 37, 47, tzinfo=lease.TAIPEI)
    lease_path = write_lease(tmp_path, "single-wake-read")
    write_guard_claim(guard_root, "single-wake-read", now - dt.timedelta(hours=1))
    monkeypatch.setattr(lease, "_now_taipei", lambda: now)
    calls: list[dt.datetime] = []

    def read_wake_time(current: dt.datetime) -> dt.datetime:
        calls.append(current)
        return wake_time

    monkeypatch.setattr(lease.msa_run_guard, "_recent_wake_time", read_wake_time)

    result = check("single-wake-read")

    assert result == 0
    assert calls == [now]
    assert lease_path.exists()


@pytest.mark.parametrize(
    ("available_gib", "other_need", "expected_rc"), [(10, None, 0), (10, 6, 5)]
)
def test_idle_lease_check_reactivates_and_checks_capacity(
    tmp_path: Path,
    guard_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    available_gib: int,
    other_need: int | None,
    expected_rc: int,
) -> None:
    now = dt.datetime(2026, 1, 1, 0, 30, tzinfo=lease.TAIPEI)
    monkeypatch.setattr(lease, "_now_taipei", lambda: now)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: available_gib * lease.GIB)
    target_path = write_lease(tmp_path, "returned", 6 if other_need is not None else 3)
    original_lease_bytes = target_path.read_bytes()
    write_guard_claim(guard_root, "returned", now - dt.timedelta(hours=1))
    if other_need is not None:
        write_lease(tmp_path, "other-heavy", other_need)
        assert check("other-heavy") == 0

    assert check("returned") == expected_rc
    output = capsys.readouterr().out
    assert "REACTIVATED returned basis=RECENT_CHECK" in output
    if expected_rc == 0:
        assert "REACTIVATION_BLOCKED" not in output
    else:
        assert "REACTIVATION_BLOCKED code=returned reason=INSUFFICIENT_SPACE" in output
        assert output.count("WAIT_COMMAND=") == 1

    assert target_path.exists()
    assert target_path.read_bytes() == original_lease_bytes
    states = lease._lease_states(  # pyright: ignore[reportPrivateUsage]
        lease._read_leases(tmp_path),  # pyright: ignore[reportPrivateUsage]
        now,
        tmp_path,  # pyright: ignore[reportPrivateUsage]
    )
    returned = next(participation for item, participation in states if item["code"] == "returned")
    assert returned.counted and returned.basis == "RECENT_CHECK"


def test_two_process_acquisitions_contend_for_last_heavy_slot_twenty_times(
    tmp_path: Path,
) -> None:
    child_code = (
        "import os; from pathlib import Path; from tools import msa_space_lease as lease; "
        "lease.DEFAULT_ROOT = Path(os.environ['MSA_SPACE_LEASE_ROOT']) / 'guard' / 'space-leases'; "
        "lease._read_available_bytes = lambda: 10 * lease.GIB; "
        "raise SystemExit(lease.main(['acquire', '--code', CODE, '--need-gib', '3']))"
    )
    for attempt in range(20):
        root = tmp_path / f"race-{attempt}"
        root.mkdir()
        write_lease(root, "existing-heavy", 3)
        environment = os.environ.copy()
        environment["MSA_SPACE_LEASE_ROOT"] = str(root)

        def acquire_process(
            index: int,
            attempt: int = attempt,
            environment: dict[str, str] = environment,
        ) -> subprocess.CompletedProcess[str]:
            code = f"race-{attempt}-{index}"
            source = child_code.replace("CODE", repr(code))
            return subprocess.run(
                [sys.executable, "-B", "-c", source],
                env=environment,
                check=False,
                capture_output=True,
                text=True,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(acquire_process, (1, 2)))

        assert sorted(result.returncode for result in results) == [0, 4]


def _import_lease(tmp_path: Path, code: str, pid: int) -> Path:
    preview_file = allowed_scratch(tmp_path) / ".formal.atomic-preview.sqlite3"
    preview_file.write_bytes(b"x" * 8192)
    path = write_lease(tmp_path, code, 2, pid=pid, created_at="2025-01-01T00:00:00+08:00")
    attach_paths(path, [preview_file])
    return preview_file


def _record_private_size(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    measured: list[str] = []

    def private_size(path: str | os.PathLike[str]) -> int:
        measured.append(os.fspath(path))
        return lease.GIB

    monkeypatch.setattr(lease, "private_size_for_path", private_size)
    return measured


@pytest.mark.parametrize("prefix", ["msa-merge-import", "msa-import-queue"])
@pytest.mark.parametrize("command", ["check", "status", "preview", "acquire", "wait", "audit"])
def test_files_of_an_import_running_elsewhere_are_never_measured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prefix: str,
    command: str,
) -> None:
    other_pid = os.getppid()
    _import_lease(tmp_path, f"{prefix}-{other_pid}", other_pid)
    write_lease(tmp_path, "mine", 1, created_at="2025-01-02T00:00:00+08:00")
    measured = _record_private_size(monkeypatch)
    arguments = {
        "check": ["--code", "mine"],
        "status": [],
        "preview": ["--code", "new", "--need-gib", "1"],
        "acquire": ["--code", "new", "--need-gib", "1"],
        "wait": ["--code", "new", "--need-gib", "1", "--max-minutes", "1"],
        "audit": ["--json"],
    }[command]

    assert lease.main([command, *arguments]) == 0

    assert measured == []
    output = capsys.readouterr().out
    if command in {"status", "preview"}:
        assert "used_gib=UNMEASURED measurement=匯入進行中" in output


@pytest.mark.parametrize("owner", ["self", "gone", "ordinary-task"])
def test_other_leases_are_still_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str
) -> None:
    pid = os.getpid() if owner == "self" else os.getppid()
    code = "ordinary-task" if owner == "ordinary-task" else f"msa-merge-import-{pid}"
    preview_file = _import_lease(tmp_path, code, pid)
    if owner == "gone":

        def gone(_pid: object) -> str:
            return "PID_GONE"

        monkeypatch.setattr(lease, "_audit_pid", gone)
    measured = _record_private_size(monkeypatch)
    entry = lease._read_lease(tmp_path / f"{code}.json")  # pyright: ignore[reportPrivateUsage]

    assert lease._lease_usage(entry) == (lease.GIB, 0)  # pyright: ignore[reportPrivateUsage]
    assert measured == [str(preview_file)]


def test_unmeasured_import_keeps_its_whole_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    other_pid = os.getppid()
    _import_lease(tmp_path, f"msa-merge-import-{other_pid}", other_pid)
    _record_private_size(monkeypatch)
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 3 * lease.GIB)

    assert acquire("too-big", "1.5") == 4
    assert "reserved_gib=2.000" in capsys.readouterr().out
    assert acquire("fits", "1") == 0
