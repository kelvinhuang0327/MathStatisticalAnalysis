from __future__ import annotations

import ctypes
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import tools.msa_clone_group_reclaim as reclaim
from tools import msa_backup_retention, msa_scratch_clone_guard
from tools.msa_backup_retention import Plan as BackupPlan
from tools.msa_backup_retention import Runtime as BackupRuntime


def _file(
    path: str, device: int, extents: tuple[tuple[int, int], ...] | None
) -> reclaim.ExtentFile:
    return reclaim.ExtentFile(path, device, 100, extents)


def test_extent_union_and_group_reclaim_respect_shared_blocks() -> None:
    files = [
        _file("formal", 1, ((0, 100),)),
        _file("preview", 1, ((50, 150),)),
        _file("backup", 1, ((125, 175),)),
    ]
    candidates = [
        reclaim.Candidate(Path("formal"), "formal_database", "KEEP", "formal"),
        reclaim.Candidate(Path("preview"), "expired_preview", "DELETE", "old preview"),
        reclaim.Candidate(Path("backup"), "old_backup", "DELETE", "old backup"),
    ]

    report = reclaim.build_report(candidates, files, observed_at="fixed")

    totals = report["totals"]
    assert isinstance(totals, dict)
    assert totals["physical_extent_union_bytes"] == 175
    assert totals["formal_database_extent_union_bytes"] == 100
    assert totals["old_files_additional_occupancy_bytes"] == 75
    assert totals["immediately_reclaimable_group_bytes"] == 75
    groups = report["groups"]
    assert isinstance(groups, dict)
    assert groups["expired_preview"]["reclaim_if_this_group_alone_is_deleted_bytes"] == 25
    assert groups["old_backup"]["reclaim_if_this_group_alone_is_deleted_bytes"] == 25


def test_held_clone_reports_only_its_marginal_reclaim() -> None:
    files = [
        _file("formal", 1, ((0, 100),)),
        _file("preview", 1, ((50, 150),)),
        _file("held-clone", 1, ((140, 190),)),
        _file("held-clone.holder.json", 1, ((300, 310),)),
    ]
    candidates = [
        reclaim.Candidate(Path("formal"), "formal_database", "KEEP", "formal"),
        reclaim.Candidate(Path("preview"), "expired_preview", "DELETE", "expired"),
        reclaim.Candidate(
            Path("held-clone"), "held_copy", "HELD", "active", "L8B1", "ACTIVE", "held-clone"
        ),
        reclaim.Candidate(
            Path("held-clone.holder.json"),
            "held_copy",
            "HELD",
            "active",
            "L8B1",
            "ACTIVE",
            "held-clone",
        ),
    ]

    report = reclaim.build_report(candidates, files, observed_at="fixed")

    held = report["held_copies"]
    assert held == [
        {
            "path": "held-clone",
            "holder": "L8B1",
            "holder_status": "ACTIVE",
            "additional_reclaim_if_released_bytes": 60,
            "candidate_paths": ["held-clone", "held-clone.holder.json"],
        }
    ]


def test_unknown_files_are_not_counted_as_zero() -> None:
    files = [
        _file("formal", 1, ((0, 100),)),
        _file("old-clone", 1, None),
    ]
    candidates = [
        reclaim.Candidate(Path("formal"), "formal_database", "KEEP", "formal"),
        reclaim.Candidate(Path("old-clone"), "unknown_copy", "UNKNOWN", "extent unavailable"),
    ]

    report = reclaim.build_report(candidates, files, observed_at="fixed")

    totals = report["totals"]
    assert isinstance(totals, dict)
    assert totals["physical_extent_union_bytes"] is None
    assert totals["known_extent_union_lower_bound_bytes"] == 100
    assert totals["old_files_additional_occupancy_bytes"] is None
    assert totals["unknown_file_count"] == 1
    assert reclaim.exact_reclaim_bytes(files, {"old-clone"}) is None


def test_empty_reclaim_list_reports_zero_without_a_delete_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "project"
    scratch = root / ".task-data" / "_scratch"
    scratch.mkdir(parents=True)
    output_dir = scratch / "empty-report"

    def empty_run(_root: Path, _destination: Path) -> dict[str, object]:
        return reclaim.build_report([], [], observed_at="fixed")

    monkeypatch.setattr(reclaim, "run", empty_run)

    result = reclaim.main(["--root", str(root), "--output-dir", str(output_dir)])

    assert result == 0
    output = capsys.readouterr().out
    assert "目前可回收 0.00 GiB" in output
    assert "msa_delete" not in output


def test_missing_released_clone_does_not_enter_the_delete_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    scratch = root / ".task-data" / "_scratch" / "task"
    database_dir = root / "data" / "databases"
    scratch.mkdir(parents=True)
    database_dir.mkdir(parents=True)
    formal = database_dir / "replay-backfill.sqlite3"
    formal.write_bytes(b"")
    clone = scratch / "replay-backfill.sqlite3"
    sidecar = Path(f"{clone}.holder.json")
    sidecar.write_text(
        json.dumps(
            {
                "holder": "test-holder",
                "pid": 123,
                "created_at": "2026-12-23T00:00:00Z",
                "released_at": "2026-12-23T00:01:00Z",
                "source_path": str(formal.resolve()),
                "source_change_counter": 1,
                "source_page_count": 1,
                "source_size_bytes": 0,
            }
        ),
        encoding="utf-8",
    )

    runtime = BackupRuntime(
        root=root,
        private_size=lambda _path: 0,
        open_check=lambda _path: None,
        freshness=lambda _arguments: 0,
        free_bytes=lambda _path: 0,
        now=lambda: datetime(2026, 12, 23, tzinfo=UTC),
    )
    monkeypatch.setattr(msa_backup_retention, "default_runtime", lambda: runtime)

    def empty_backup_plan(active_runtime: BackupRuntime, keep: int) -> BackupPlan:
        return BackupPlan(active_runtime.backups_dir, keep, 0, ())

    monkeypatch.setattr(
        msa_backup_retention,
        "build_plan",
        empty_backup_plan,
    )

    def released_holder(
        _path: str | os.PathLike[str], **_kwargs: object
    ) -> msa_scratch_clone_guard.HolderLiveness:
        return msa_scratch_clone_guard.HolderLiveness("test-holder", "RELEASED")

    monkeypatch.setattr(
        msa_scratch_clone_guard,
        "holder_liveness",
        released_holder,
    )

    candidates, _metadata = reclaim.discover_candidates(root, tmp_path / "output")

    candidate_paths = {str(candidate.path) for candidate in candidates}
    assert str(clone) not in candidate_paths
    assert str(sidecar) in candidate_paths


@pytest.mark.skipif(sys.platform != "darwin", reason="F_LOG2PHYS_EXT and clonefile are macOS-only")
def test_apfs_clone_partial_rewrite_reclaim_matches_expected_under_five_percent(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.sqlite3"
    clone = tmp_path / "clone.sqlite3"
    payload = os.urandom(16 * 1024 * 1024)
    source.write_bytes(payload)
    libc = ctypes.CDLL(None, use_errno=True)
    clonefile = libc.clonefile
    clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
    clonefile.restype = ctypes.c_int
    result = clonefile(os.fsencode(source), os.fsencode(clone), 0)
    if result != 0:
        error_number = ctypes.get_errno()
        pytest.skip(f"clonefile unavailable on the test volume: {os.strerror(error_number)}")

    rewrite_bytes = 4 * 1024 * 1024
    descriptor = os.open(clone, os.O_WRONLY)
    try:
        written = os.pwrite(descriptor, os.urandom(rewrite_bytes), 4 * 1024 * 1024)
        assert written == rewrite_bytes
        os.fsync(descriptor)
    finally:
        os.close(descriptor)

    source_extent = reclaim.measure_extent_file(str(source))
    clone_extent = reclaim.measure_extent_file(str(clone))
    assert source_extent.extents is not None
    assert clone_extent.extents is not None
    actual = reclaim.exact_reclaim_bytes([source_extent, clone_extent], {str(clone)})
    assert actual is not None
    expected = rewrite_bytes
    assert abs(actual - expected) / expected < 0.05
