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

    with (
        pytest.raises(msa_merge_space.SpaceEstimateError, match="ACTIVE other-task"),
        msa_merge_space.import_space_lease(_estimate(), root),
    ):
        pytest.fail("the lease must be refused")
    assert [path.name for path in root.glob("*.json")] == ["other-task.json"]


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
