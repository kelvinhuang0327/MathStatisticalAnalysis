# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from tools import msa_merge_space, msa_space_lease

GIB = 1024**3


def test_promoted_preview_does_not_reserve_a_rollback_journal() -> None:
    old = msa_merge_space.estimate_space(GIB, 100_000, 100_000, floor_bytes=0)
    promoted = msa_merge_space.estimate_space(
        GIB, 100_000, 100_000, floor_bytes=0, promote_preview=True
    )
    assert promoted.journal_bytes == 0
    assert promoted.required_bytes == promoted.preview_peak_bytes + GIB
    assert old.required_bytes - promoted.required_bytes == old.rewrite_bytes


def _other_lease(root: Path, need_gib: float) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "other-task.json").write_text(
        json.dumps(
            {
                "code": "other-task",
                "need_gib": need_gib,
                "pid": os.getpid(),
                "created_at": "2000-01-01T00:00:00+00:00",
                "expires_at": "2999-01-01T00:00:00+00:00",
            }
        )
    )


def _estimate() -> msa_merge_space.SpaceEstimate:
    return msa_merge_space.estimate_space(GIB, 1000, 1000, floor_bytes=4 * GIB)


@pytest.mark.parametrize(
    ("stage_bytes", "cells", "tickets", "measured_gib", "label"),
    [
        (742_203_392, 83_720, 380_445, 1.70, "L8G5"),
        (2_137_575_424, 265_811, 861_452, 5.25, "D127"),
        (1_777_250_304, 128_362, 2_039_878, 4.61, "UNI5"),
    ],
)
def test_estimate_covers_measured_rewrite_within_25_percent(
    stage_bytes: int, cells: int, tickets: int, measured_gib: float, label: str
) -> None:
    estimate = msa_merge_space.estimate_space(
        stage_bytes, cells, tickets, floor_bytes=2 * stage_bytes + 2 * GIB
    )

    rewrite_gib = estimate.rewrite_bytes / GIB
    assert measured_gib <= rewrite_gib <= measured_gib * 1.25, label
    assert estimate.required_bytes >= estimate.write_peak_bytes + GIB


def test_many_tickets_per_cell_are_costed_by_tickets() -> None:
    few = msa_merge_space.estimate_space(GIB, 36_215, 36_215, floor_bytes=0)
    many = msa_merge_space.estimate_space(GIB, 36_215, 620_709, floor_bytes=0)

    assert many.rewrite_bytes > 2 * few.rewrite_bytes


def test_requirement_never_below_previous_formula_and_rewrite_capped_by_target() -> None:
    floor = 9 * GIB
    small = msa_merge_space.estimate_space(GIB, 1, 1, floor_bytes=floor)
    capped = msa_merge_space.estimate_space(
        GIB, 1_000_000_000, 0, floor_bytes=0, target_bytes=3 * GIB
    )

    assert small.required_bytes == floor
    assert capped.rewrite_bytes == 3 * GIB
    with pytest.raises(msa_merge_space.SpaceEstimateError):
        msa_merge_space.estimate_space(-1, 1, 1, floor_bytes=0)


def test_unreadable_counts_are_refused(tmp_path: Path) -> None:
    stage = tmp_path / "stage.sqlite3"
    with sqlite3.connect(stage) as connection:
        connection.execute("CREATE TABLE unrelated (value TEXT)")

    with pytest.raises(msa_merge_space.SpaceEstimateError, match="refusing to import"):
        msa_merge_space.read_stage_counts(stage)


def test_other_reservation_blocks_and_is_listed(tmp_path: Path) -> None:
    root = tmp_path / "leases"
    estimate = _estimate()
    free = 10 * GIB

    assert "short 0 bytes" in msa_merge_space.require_space(estimate, free, root, label="x")
    _other_lease(root, 8)
    with pytest.raises(msa_merge_space.SpaceEstimateError, match="RESERVED_BY other-task"):
        msa_merge_space.require_space(estimate, free, root, label="x")


def test_unreadable_reservations_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "leases"
    root.mkdir()
    (root / "broken.json").write_text("{")

    with pytest.raises(msa_merge_space.SpaceEstimateError, match="other space reservations"):
        msa_merge_space.require_space(_estimate(), 100 * GIB, root, label="x")


def test_read_only_check_writes_nothing_to_the_lease_directory(tmp_path: Path) -> None:
    root = tmp_path / "leases"
    _other_lease(root, 1)
    before = (root.stat().st_mtime_ns, sorted(p.name for p in root.iterdir()))

    msa_merge_space.require_space(_estimate(), 100 * GIB, root, label="x")

    assert (root.stat().st_mtime_ns, sorted(p.name for p in root.iterdir())) == before
    absent = tmp_path / "absent"
    msa_merge_space.require_space(_estimate(), 100 * GIB, absent, label="x")
    assert not absent.exists()


@pytest.mark.parametrize("failure", [None, RuntimeError, KeyboardInterrupt])
def test_lease_is_released_on_success_failure_and_interrupt(
    tmp_path: Path, failure: type[BaseException] | None
) -> None:
    root = tmp_path / "leases"
    held: list[str] = []

    def run() -> None:
        with msa_merge_space.import_space_lease(_estimate(), root) as code:
            held.append(code)
            assert (root / f"{code}.json").exists()
            if failure is not None:
                raise failure

    if failure is None:
        run()
    else:
        with pytest.raises(failure):
            run()

    assert held
    assert not list(root.glob("*.json"))


def test_lease_refusal_lists_the_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "leases"
    _other_lease(root, 8)
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: 10 * GIB)
    run_lease_command = msa_merge_space._run_lease_command

    def timeout_wait(root_path: Path, arguments: list[str]) -> tuple[int, str]:
        if arguments[0] == "wait":
            assert "--max-minutes" in arguments
            assert arguments[arguments.index("--max-minutes") + 1] == "60"
            assert "--poll-seconds" in arguments
            assert arguments[arguments.index("--poll-seconds") + 1] == "60"
            assert "--report-seconds" in arguments
            assert arguments[arguments.index("--report-seconds") + 1] == "60"
            return 4, "WAIT_TIMEOUT import waited_minutes=60.00"
        return run_lease_command(root_path, arguments)

    monkeypatch.setattr(msa_merge_space, "_run_lease_command", timeout_wait)

    with (
        pytest.raises(msa_merge_space.SpaceEstimateError, match="preview has not started"),
        msa_merge_space.import_space_lease(_estimate(), root, wait_on_capacity=True),
    ):
        pytest.fail("the lease must be refused")
    assert [path.name for path in root.glob("*.json")] == ["other-task.json"]


def test_preview_usage_reduces_the_other_tasks_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "leases"
    preview = tmp_path / "preview.sqlite3"
    used_bytes = GIB // 2

    def private_size(_path: str | os.PathLike[str]) -> int:
        return used_bytes

    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))
    monkeypatch.setattr(msa_space_lease, "private_size_for_path", private_size)
    monkeypatch.setattr(msa_space_lease, "_read_available_bytes", lambda: 10 * GIB)

    with msa_merge_space.import_space_lease(_estimate(), root, paths=(preview,)):
        preview.write_bytes(b"preview copy")
        reserved, _holders = msa_merge_space.reserved_by_others(root, 10 * GIB)

    expected = _estimate().required_bytes - used_bytes
    assert abs(reserved - expected) <= expected * 0.01


def test_formal_replay_import_paths_are_accepted_under_the_real_path_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The three paths a formal import reserves must pass the unwidened path rules."""
    scratch = tmp_path / ".task-data" / "_scratch"
    database = tmp_path / "data" / "databases" / "replay-backfill.sqlite3"
    backup = database.parent / "backups" / f"{database.name}.20261228T000000Z.{'a' * 32}.sqlite3"
    preview = scratch / f".{database.name}.atomic-preview-pid1.sqlite3"
    for folder in (scratch, backup.parent):
        folder.mkdir(parents=True)
    monkeypatch.setattr(msa_space_lease, "_PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (scratch,))
    estimate = _estimate()
    root = scratch / "space-leases"

    with msa_merge_space.import_space_lease(
        estimate, root, paths=(preview, backup, Path(f"{database}-journal"))
    ) as own_code:
        preview.write_bytes(b"preview copy")
        backup.write_bytes(b"backup copy")
        report = msa_merge_space.require_space(
            estimate, 10 * GIB, root, label="formal import", own_code=own_code
        )

    assert "short 0 bytes" in report
    assert not list(root.glob("msa-merge-import-*.json"))


def test_import_recheck_subtracts_its_own_tracked_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "leases"
    preview = tmp_path / "preview.sqlite3"
    estimate = _estimate()
    used_bytes = GIB // 2
    monkeypatch.setattr(msa_space_lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))

    def private_size(_path: str | os.PathLike[str]) -> int:
        return used_bytes

    monkeypatch.setattr(msa_space_lease, "private_size_for_path", private_size)
    monkeypatch.setattr(
        msa_space_lease, "_read_available_bytes", lambda: estimate.required_bytes
    )
    with msa_merge_space.import_space_lease(estimate, root, paths=(preview,)) as own_code:
        preview.write_bytes(b"preview copy")
        report = msa_merge_space.require_space(
            estimate,
            estimate.required_bytes - used_bytes,
            root,
            label="test import",
            own_code=own_code,
        )

    assert "remaining requirement" in report
    assert "short 0 bytes" in report


def test_import_wait_rechecks_without_repeating_preview_and_reports_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "leases"
    estimate = _estimate()
    available = iter((3 * GIB, 10 * GIB))
    calls: list[list[str]] = []

    def ready_wait(root_path: Path, arguments: list[str]) -> tuple[int, str]:
        assert root_path == root
        calls.append(arguments)
        return 0, "READY import waited_minutes=0.02"

    monkeypatch.setattr(msa_merge_space, "_run_lease_command", ready_wait)
    report = msa_merge_space.ensure_import_space(
        estimate,
        root,
        label="test import",
        own_code="import",
        available_bytes=lambda: next(available),
        preview_passed=True,
    )

    assert "short 0 bytes" in report
    assert len(calls) == 1
    assert calls[0][0] == "wait"
    assert calls[0][calls[0].index("--max-minutes") + 1] == "60"
    assert calls[0][calls[0].index("--poll-seconds") + 1] == "60"
    assert calls[0][calls[0].index("--report-seconds") + 1] == "60"

    def timeout_wait(_root: Path, _arguments: list[str]) -> tuple[int, str]:
        return 4, "WAIT_TIMEOUT import waited_minutes=60.00"

    monkeypatch.setattr(msa_merge_space, "_run_lease_command", timeout_wait)
    with pytest.raises(
        msa_merge_space.SpaceEstimateError, match="預覽已通過，只差空間"  # noqa: RUF001
    ):
        msa_merge_space.ensure_import_space(
            estimate,
            root,
            label="test import",
            own_code="import",
            available_bytes=lambda: 3 * GIB,
            preview_passed=True,
        )


def test_wait_lease_progress_is_written_while_the_wait_is_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def report_wait(_arguments: list[str]) -> int:
        print("WAITING import shortfall_bytes=123 holders=other-task:2.000GiB")
        return 4

    monkeypatch.setattr(msa_space_lease, "main", report_wait)

    status, output = msa_merge_space._run_lease_command(tmp_path, ["wait"])

    assert status == 4
    assert output == ""
    assert "shortfall_bytes=123" in capsys.readouterr().out


def test_reservation_of_a_killed_import_stops_counting(tmp_path: Path) -> None:
    root = tmp_path / "leases"
    child = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            """
import sys, time
from pathlib import Path
from tools import msa_merge_space as space, msa_space_lease as lease
root = Path(sys.argv[1])
lease._read_available_bytes = lambda: 1 << 50
lease.DEFAULT_ROOT = root
estimate = space.estimate_space(1 << 30, 1000, 1000, floor_bytes=4 << 30)
with space.import_space_lease(estimate, root):
    (root / "held").write_text("ready")
    time.sleep(60)
""",
            str(root),
        ],
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not (root / "held").exists():
            assert child.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        reserved, _ = msa_merge_space.reserved_by_others(root, 100 * GIB)
        assert reserved == 4 * GIB
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=15)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=15)

    assert list(root.glob("msa-merge-import-*.json"))  # the file is left behind
    assert msa_merge_space.reserved_by_others(root, 100 * GIB) == (0, [])
