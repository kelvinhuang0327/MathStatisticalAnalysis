from __future__ import annotations

import ctypes
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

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
            "last_activity": None,
            "process_open": None,
            "additional_reclaim_if_released_bytes": 60,
            "reclaim_if_this_is_the_only_blocker_bytes": 40,
            "release_command": (
                f"cd {reclaim.PROJECT_ROOT} && "
                f"{reclaim.PROJECT_ROOT}/.venv/bin/python "
                "-B tools/msa_scratch_clone_guard.py release --clone held-clone --holder L8B1"
            ),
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


def test_many_exact_reclaim_queries_match_individual_queries() -> None:
    files = [
        _file("formal", 1, ((0, 10),)),
        _file("preview", 1, ((5, 15),)),
        _file("old", 1, ((20, 25),)),
        _file("other-volume", 2, ((50, 70),)),
        _file("unknown-other-volume", 2, None),
    ]
    queries: dict[str, set[str]] = {
        "formal": {"formal"},
        "preview-and-old": {"preview", "old"},
        "empty": set(),
        "missing": {"not-in-inventory"},
        "unknown-retained-on-another-volume": {"formal"},
        "unknown-retained-on-target-volume": {"other-volume"},
        "unknown-target": {"unknown-other-volume"},
    }

    actual = reclaim.exact_reclaim_bytes_many(files, queries)

    assert actual == {
        name: reclaim.exact_reclaim_bytes(files, paths) for name, paths in queries.items()
    }
    assert actual["formal"] == 5
    assert actual["preview-and-old"] == 10
    assert actual["empty"] == 0
    assert actual["missing"] is None
    assert actual["unknown-retained-on-another-volume"] == 5
    assert actual["unknown-retained-on-target-volume"] is None
    assert actual["unknown-target"] is None


def test_report_returns_extra_reclaim_queries_from_the_shared_sweep() -> None:
    files = [_file("formal", 1, ((0, 10),)), _file("preview", 1, ((5, 15),))]
    candidates = [
        reclaim.Candidate(Path("formal"), "formal_database", "KEEP", "formal"),
        reclaim.Candidate(Path("preview"), "expired_preview", "DELETE", "expired"),
    ]

    report = reclaim.build_report(
        candidates,
        files,
        observed_at="fixed",
        extra_reclaim_queries={"preview-only": {"preview"}},
    )

    assert report["extra_reclaim_query_bytes"] == {"preview-only": 5}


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


def test_hidden_guard_clone_directory_includes_small_sqlite_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    formal = root / reclaim.FORMAL_DATABASE_RELATIVE
    scratch = root / reclaim.SCRATCH_RELATIVE
    hidden_clone_dir = scratch / ".msa-apfs-clone-small-test"
    formal.parent.mkdir(parents=True)
    hidden_clone_dir.mkdir(parents=True)
    formal.write_bytes(b"formal")
    small_clone = hidden_clone_dir / "snapshot.sqlite3"
    small_clone.write_bytes(b"clone")

    runtime = BackupRuntime(
        root=root,
        private_size=lambda _path: 0,
        open_check=lambda _path: None,
        freshness=lambda _arguments: 0,
        free_bytes=lambda _path: 0,
        now=lambda: datetime(2026, 12, 23, tzinfo=UTC),
    )
    monkeypatch.setattr(msa_backup_retention, "default_runtime", lambda: runtime)

    def empty_plan(active_runtime: BackupRuntime, keep: int) -> BackupPlan:
        return BackupPlan(active_runtime.backups_dir, keep, 0, ())

    monkeypatch.setattr(
        msa_backup_retention,
        "build_plan",
        empty_plan,
    )

    candidates, metadata = reclaim.discover_candidates(root, tmp_path / "output")

    assert any(item.path == small_clone and item.category == "unknown_copy" for item in candidates)
    assert metadata["msa_apfs_clone_directory_count"] == 1


def test_unrecorded_copy_is_deletable_only_for_exact_complete_extent_match() -> None:
    formal = _file("formal", 7, ((100, 200), (300, 400)))
    exact_copy = _file("exact-copy", 7, ((100, 200), (300, 400)))
    changed_copy = _file("changed-copy", 7, ((100, 200), (301, 401)))
    candidates = [
        reclaim.Candidate(Path("formal"), "formal_database", "KEEP", "formal"),
        reclaim.Candidate(
            Path("exact-copy"), "unknown_copy", "UNKNOWN", "unrecorded", clone_key="exact-copy"
        ),
        reclaim.Candidate(
            Path("changed-copy"),
            "unknown_copy",
            "UNKNOWN",
            "unrecorded",
            clone_key="changed-copy",
        ),
    ]

    classified = reclaim.classify_unrecorded_copies(candidates, [formal, exact_copy, changed_copy])
    by_path = {item.path: item for item in classified}

    assert by_path[Path("exact-copy")].category == "unrecorded_copy"
    assert by_path[Path("exact-copy")].disposition == "DELETE"
    assert by_path[Path("changed-copy")].category == "unknown_copy"
    assert by_path[Path("changed-copy")].disposition == "UNKNOWN"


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


@pytest.mark.skipif(sys.platform != "darwin", reason="APFS clonefile is macOS-only")
def test_minimal_group_matches_real_reclaim_after_removing_one_blocker(tmp_path: Path) -> None:
    root = tmp_path / "k1"
    root.mkdir()

    def clone(source: Path, destination: Path) -> None:
        clonefile = ctypes.CDLL(None, use_errno=True).clonefile
        clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
        clonefile.restype = ctypes.c_int
        if clonefile(os.fsencode(source), os.fsencode(destination), 0) != 0:
            error_number = ctypes.get_errno()
            pytest.skip(f"clonefile unavailable on this test volume: {os.strerror(error_number)}")

    formal = root / "formal.sqlite3"
    formal.write_bytes(os.urandom(8 * 1024 * 1024))
    newest = root / "newest-backup.sqlite3"
    clone(formal, newest)
    old_one = root / "old-backup-one.sqlite3"
    old_one.write_bytes(os.urandom(64 * 1024 * 1024))
    old_two = root / "old-backup-two.sqlite3"
    clone(old_one, old_two)
    deletable = [root / f"deletable-{index}.sqlite3" for index in range(5)]
    for path in deletable:
        clone(old_one, path)
    blocker = root / "idle-open-holder.sqlite3"
    clone(old_one, blocker)

    candidates = [
        reclaim.Candidate(formal, "formal_database", "KEEP", "formal"),
        reclaim.Candidate(newest, "kept_backup", "KEEP", "newest backup"),
        reclaim.Candidate(old_one, "old_backup", "DELETE", "old backup"),
        reclaim.Candidate(old_two, "old_backup", "DELETE", "old backup"),
        *[
            reclaim.Candidate(
                path, "released_copy", "DELETE", "released", "R", "RELEASED", str(path)
            )
            for path in deletable
        ],
        reclaim.Candidate(blocker, "held_copy", "HELD", "idle", "H", "ORPHAN", str(blocker)),
    ]
    files = reclaim.measure_extent_files([item.path for item in candidates])
    assert all(item.extents is not None for item in files)
    report = reclaim.build_report(candidates, files, observed_at="fixed")
    totals = cast(dict[str, object], report["totals"])
    immediate = totals["immediately_reclaimable_group_bytes"]
    predicted = totals["all_candidates_reclaimable_after_blockers_bytes"]
    assert immediate == 0
    assert isinstance(predicted, int) and predicted > 0
    all_candidate_paths = {
        str(item.path)
        for item in candidates
        if item.category in {"old_backup", "released_copy", "held_copy"}
    }
    assert reclaim.exact_reclaim_bytes(files, all_candidate_paths) == predicted

    before = reclaim.exact_reclaim_bytes(files, {item.path for item in files})
    assert before is not None
    for path in [*deletable, old_one, old_two]:
        path.unlink()
    after_five_and_backups = reclaim.measure_extent_files(
        [formal, newest, blocker]
    )
    after_first = reclaim.exact_reclaim_bytes(
        after_five_and_backups, {item.path for item in after_five_and_backups}
    )
    assert after_first is not None
    assert before - after_first == 0

    blocker.unlink()
    after_blocker = reclaim.measure_extent_files([formal, newest])
    after_second = reclaim.exact_reclaim_bytes(
        after_blocker, {item.path for item in after_blocker}
    )
    assert after_second is not None
    actual = before - after_second
    assert abs(actual - predicted) / predicted <= 0.01


def test_open_recent_and_unknown_clone_files_do_not_enter_delete_list(
    tmp_path: Path,
) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    opened = tmp_path / "opened.sqlite3"
    recent = tmp_path / "recent.sqlite3"
    unknown = tmp_path / "unknown.sqlite3"
    for path in (opened, recent, unknown):
        path.write_bytes(b"clone")
    candidates = [
        reclaim.Candidate(
            opened, "released_copy", "DELETE", "released", "A", "RELEASED", str(opened)
        ),
        reclaim.Candidate(
            recent, "released_copy", "DELETE", "released", "B", "RELEASED", str(recent)
        ),
        reclaim.Candidate(
            unknown, "unknown_copy", "UNKNOWN", "extent unavailable", clone_key=str(unknown)
        ),
    ]

    def open_status(
        paths: Sequence[Path], _output: Path
    ) -> dict[Path, tuple[bool | None, str | None]]:
        return {
            path: (path == opened, "PID 123" if path == opened else None)
            for path in paths
        }

    classified = reclaim.classify_copy_safety(candidates, output_dir, open_status=open_status)
    by_path = {item.path: item for item in classified}
    assert by_path[opened].category == "held_copy"
    assert by_path[opened].process_open is True
    assert by_path[recent].category == "held_copy"
    assert by_path[recent].last_activity is not None
    assert by_path[unknown].category == "unknown_copy"
    assert by_path[unknown].disposition == "UNKNOWN"
    assert not any(item.category in {"released_copy", "unrecorded_copy"} for item in classified)


def test_released_clone_with_unknown_extents_is_not_deletable(tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    clone = tmp_path / "unreadable.sqlite3"
    clone.write_bytes(b"clone")
    candidate = reclaim.Candidate(
        clone, "released_copy", "DELETE", "released holder", "D", "RELEASED", str(clone)
    )

    def closed(
        paths: Sequence[Path], _output: Path
    ) -> dict[Path, tuple[bool | None, str | None]]:
        return {path: (False, None) for path in paths}

    classified = reclaim.classify_copy_safety(
        [candidate],
        output_dir,
        extent_files=[reclaim.ExtentFile(str(clone), 1, 5, None, "extent unavailable")],
        now=datetime.now(UTC) + timedelta(hours=49),
        open_status=closed,
    )

    assert classified[0].category == "unknown_copy"
    assert classified[0].disposition == "UNKNOWN"


def test_owner_markdown_orders_release_delete_and_backup_stages(tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    blocker = Path("/scratch/idle-holder.sqlite3")
    candidates = [
        reclaim.Candidate(Path("/db/formal.sqlite3"), "formal_database", "KEEP", "formal"),
        reclaim.Candidate(Path("/db/backup.sqlite3"), "old_backup", "DELETE", "old backup"),
        reclaim.Candidate(
            Path("/scratch/clone.sqlite3"),
            "released_copy",
            "DELETE",
            "released",
            "C",
            "RELEASED",
            "/scratch/clone.sqlite3",
        ),
        reclaim.Candidate(blocker, "held_copy", "HELD", "idle", "H", "ORPHAN", str(blocker)),
    ]
    files = [
        _file("/db/formal.sqlite3", 1, ((0, 100),)),
        _file("/db/backup.sqlite3", 1, ((200, 300),)),
        _file("/scratch/clone.sqlite3", 1, ((200, 300),)),
        _file(str(blocker), 1, ((200, 300),)),
    ]
    output_dir.mkdir()
    report = reclaim.build_report(candidates, files, observed_at="fixed")
    reclaim._write_outputs(output_dir, report, candidates)  # pyright: ignore[reportPrivateUsage]
    text = (output_dir / "owner.md").read_text(encoding="utf-8")
    release_position = text.index("釋出擋路複本")
    clone_position = text.index("刪除複本")
    backup_position = text.index("清舊備份")
    assert release_position < clone_position < backup_position
    assert text.count("## ") == 3
    assert "msa_scratch_clone_guard.py release" in text
    assert "msa_delete.py --execute --from-list" in text
    assert "msa_backup_retention.py --execute" in text
