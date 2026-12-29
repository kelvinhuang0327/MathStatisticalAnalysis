from __future__ import annotations

import fcntl
import hashlib
import json
import multiprocessing
import os
import platform
import plistlib
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple, cast
from zoneinfo import ZoneInfo

import pytest
from tools import msa_scratch_clone_guard as guard

_TEST_NOW = datetime(2026, 12, 15, 16, 30, tzinfo=UTC)


class _FakeDiskUsage(NamedTuple):
    total: int
    used: int
    free: int


def _make_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE sample (value TEXT NOT NULL)")
        connection.execute("INSERT INTO sample VALUES ('synthetic test row')")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_identity(path: Path) -> tuple[int, int]:
    metadata = path.stat()
    return metadata.st_dev, metadata.st_ino


def _copy_clone(source: Path, destination: Path) -> None:
    shutil.copyfile(source, destination)


def _synthetic_extent_reader(file_descriptor: int, file_size: int) -> list[tuple[int, int]]:
    digest = hashlib.sha256(os.pread(file_descriptor, file_size, 0)).digest()
    return [(int.from_bytes(digest[:8], "big"), file_size)]


def _clone_verification_process(
    source: Path,
    scratch_dir: Path,
    barrier: Any,
    results: Any,
) -> None:
    barrier.wait(timeout=10)
    clone = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with clone:
        results.put(clone.verification_mode)


def _crash_with_verification_lock(lock_path: Path, ready: Any) -> None:
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    ready.set()
    os._exit(0)


def _write_holder_clone(
    source: Path,
    clone: Path,
    *,
    holder: str,
    pid: int,
    owner_pid: int | None = None,
    created_at: str | None = None,
    released: bool = False,
) -> Path:
    shutil.copyfile(source, clone)
    record = guard._holder_record(source, holder, None)  # pyright: ignore[reportPrivateUsage]
    record["pid"] = pid
    if created_at is None:
        created_at = (_TEST_NOW - timedelta(hours=48)).isoformat()
    if owner_pid is not None:
        record["owner_pid"] = owner_pid
    record["created_at"] = created_at
    if released:
        record["released_at"] = "2026-12-15T00:00:00Z"
    sidecar = guard._holder_sidecar(clone)  # pyright: ignore[reportPrivateUsage]
    guard._atomic_write_json(sidecar, record)  # pyright: ignore[reportPrivateUsage]
    return sidecar


def _scratch_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    project_root = tmp_path / "project"
    scratch_dir = project_root / ".task-data" / "_scratch" / "clone-tests"
    scratch_dir.mkdir(parents=True)
    monkeypatch.setattr(guard, "_canonical_project_root", lambda: project_root)
    return project_root, scratch_dir


def _tree_snapshot(root: Path) -> dict[str, tuple[object, ...]]:
    snapshot: dict[str, tuple[object, ...]] = {}
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        directory_paths = [current_path / name for name in directories]
        directories[:] = [name for name in directories if not (current_path / name).is_symlink()]
        candidates = [current_path, *directory_paths]
        candidates.extend(current_path / name for name in files)
        for path in candidates:
            metadata = path.lstat()
            content: str | None = None
            link_target: str | None = None
            if stat.S_ISREG(metadata.st_mode):
                content = hashlib.sha256(path.read_bytes()).hexdigest()
            elif stat.S_ISLNK(metadata.st_mode):
                link_target = os.readlink(path)
            snapshot[str(path.relative_to(root))] = (
                metadata.st_mode,
                metadata.st_size,
                metadata.st_mtime_ns,
                content,
                link_target,
            )
    return snapshot


def _observe_write_events(root: Path, action: Callable[[], object]) -> tuple[object, list[str]]:
    active = True
    events: list[str] = []
    root_path = Path(os.path.abspath(root))
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND | os.O_EXCL

    def is_under_root(value: object) -> bool:
        if isinstance(value, Path):
            raw_path = str(value)
        elif isinstance(value, (str, bytes)):
            raw_path = os.fsdecode(value)
        else:
            return False
        path = Path(os.path.abspath(raw_path))
        return path == root_path or path.is_relative_to(root_path)

    def audit(event: str, arguments: tuple[object, ...]) -> None:
        if not active:
            return
        if event == "open" and arguments:
            path = arguments[0]
            mode = arguments[1] if len(arguments) > 1 else None
            flags = arguments[2] if len(arguments) > 2 else None
            mode_writes = isinstance(mode, str) and any(token in mode for token in "wax+")
            flags_write = isinstance(flags, int) and bool(flags & write_flags)
            if (
                is_under_root(path)
                and isinstance(path, (str, bytes))
                and (mode_writes or flags_write)
            ):
                events.append(f"open:{os.fsdecode(path)}")
            return
        if event in {
            "os.mkdir",
            "os.remove",
            "os.rename",
            "os.rmdir",
            "os.chmod",
            "os.link",
            "os.symlink",
            "os.truncate",
            "os.utime",
        } and any(is_under_root(argument) for argument in arguments[:2]):
            events.append(event)

    sys.addaudithook(audit)
    try:
        result = action()
    finally:
        active = False
    return result, events


def _allow_space(monkeypatch: pytest.MonkeyPatch, free_bytes: int = 1_000_000) -> None:
    def fake_disk_usage(_path: str | os.PathLike[str]) -> _FakeDiskUsage:
        return _FakeDiskUsage(free_bytes, 0, free_bytes)

    monkeypatch.setattr(
        guard.shutil,
        "disk_usage",
        fake_disk_usage,
    )


def test_holder_liveness_guard_recognizes_live_run_guard_after_clone_pid_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    holder = "run-guard-holder"
    created_at = (
        (_TEST_NOW - timedelta(minutes=31)).isoformat(timespec="seconds").replace("+00:00", "Z")
    )
    clone = scratch_dir / "run-guarded.sqlite3"
    sidecar = _write_holder_clone(source, clone, holder=holder, pid=111, created_at=created_at)
    guard_day = _TEST_NOW.astimezone(ZoneInfo("Asia/Taipei"))
    guard_dir = project_root / ".task-data" / "_scratch" / f"run-guard-{guard_day:%Y%m%d}" / holder
    guard_dir.mkdir(parents=True)
    (guard_dir / "owner.json").write_text(json.dumps({"code": holder}), encoding="utf-8")
    lsof_calls: list[Path] = []

    shared_liveness = guard.holder_liveness(
        sidecar,
        pid_checker=lambda _pid: False,
        run_guard_root=project_root / ".task-data" / "_scratch",
        space_lease_root=project_root / ".task-data" / "_scratch" / "space-leases",
        now=_TEST_NOW,
    )

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_checker=lambda path: lsof_calls.append(path) or (True, None),
        lsof_status_checker=lambda paths, _output_dir: {path: (False, None) for path in paths},
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert shared_liveness.status == item["status"] == "ACTIVE"
    assert list(shared_liveness.evidence) == item["liveness_evidence"]
    assert item["status"] == "ACTIVE"
    assert any(evidence.get("source") == "run_guard" for evidence in item["liveness_evidence"])
    assert report["delete_list"] == []
    assert lsof_calls == []
    assert clone.exists() and sidecar.exists()


def test_holder_liveness_guard_does_not_guess_a_date_suffixed_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    holder = "task-holder-20261216"
    guard_code = "task-holder"
    created_at = _TEST_NOW.isoformat(timespec="seconds").replace("+00:00", "Z")
    clone = scratch_dir / "date-suffixed.sqlite3"
    sidecar = _write_holder_clone(source, clone, holder=holder, pid=116, created_at=created_at)
    guard_day = _TEST_NOW.astimezone(ZoneInfo("Asia/Taipei"))
    guard_dir = (
        project_root / ".task-data" / "_scratch" / f"run-guard-{guard_day:%Y%m%d}" / guard_code
    )
    guard_dir.mkdir(parents=True)
    (guard_dir / "owner.json").write_text(json.dumps({"code": guard_code}), encoding="utf-8")

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_checker=lambda _path: (True, None),
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["status"] == "ORPHAN"
    assert item["owner_match"] == "none"
    assert not any(evidence.get("source") == "run_guard" for evidence in item["liveness_evidence"])
    assert report["delete_list"] == []
    assert clone.exists() and sidecar.exists()


def test_holder_liveness_guard_matches_unique_output_root_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    holder = "short-holder"
    output_root = scratch_dir / "registered-output"
    clone = output_root / "clone.sqlite3"
    output_root.mkdir()
    sidecar = _write_holder_clone(source, clone, holder=holder, pid=117)
    guard_day = _TEST_NOW.astimezone(ZoneInfo("Asia/Taipei"))
    guard_dir = (
        project_root
        / ".task-data"
        / "_scratch"
        / f"run-guard-{guard_day:%Y%m%d}"
        / "registered-task"
    )
    guard_dir.mkdir(parents=True)
    (guard_dir / "owner.json").write_text(
        json.dumps(
            {
                "code": "registered-task",
                "created_at": _TEST_NOW.isoformat(),
                "output_root_path": str(output_root),
            }
        ),
        encoding="utf-8",
    )

    report = guard.scan_holders(
        scratch_dir,
        pid_checker=lambda _pid: False,
        now=_TEST_NOW,
        report_only=True,
    )

    item = report["items"][0]
    assert item["status"] == "ACTIVE"
    assert item["owner_code"] == "registered-task"
    assert item["owner_match"] == "output_root_path"
    assert any(
        evidence.get("source") == "run_guard"
        and evidence.get("holder_code") == "registered-task"
        and evidence.get("match_method") == "output_root_path"
        for evidence in item["liveness_evidence"]
    )
    assert report["delete_list"] == []
    assert clone.exists() and sidecar.exists()


def test_holder_liveness_guard_does_not_keep_continued_task_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "continued-task.sqlite3"
    sidecar = _write_holder_clone(source, clone, holder="old-task", pid=115)
    guard_root = project_root / ".task-data" / "_scratch"
    day_root = guard_root / f"run-guard-{_TEST_NOW.astimezone(ZoneInfo('Asia/Taipei')):%Y%m%d}"
    old_owner = day_root / "old-task"
    new_owner = day_root / "new-task"
    old_owner.mkdir(parents=True)
    new_owner.mkdir(parents=True)
    (old_owner / "owner.json").write_text(
        json.dumps({"code": "old-task", "created_at": _TEST_NOW.isoformat()}),
        encoding="utf-8",
    )
    (new_owner / "owner.json").write_text(
        json.dumps(
            {
                "code": "new-task",
                "continued_from": "old-task",
                "created_at": _TEST_NOW.isoformat(),
            }
        ),
        encoding="utf-8",
    )

    report = guard.scan_holders(
        scratch_dir,
        pid_checker=lambda _pid: False,
        now=_TEST_NOW,
        report_only=True,
    )

    item = report["items"][0]
    assert item["status"] == "ORPHAN"
    assert item["owner_code"] == "old-task"
    assert item["owner_match"] == "code"
    assert not any(evidence.get("source") == "run_guard" for evidence in item["liveness_evidence"])
    assert sidecar.exists()


def test_clone_cli_warns_and_suggests_registered_holder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project_root, _scratch_dir = _scratch_project(tmp_path, monkeypatch)
    output_root = project_root / ".task-data" / "_scratch" / "registered-output"
    output_root.mkdir()
    guard_day = _TEST_NOW.astimezone(ZoneInfo("Asia/Taipei"))
    guard_dir = (
        project_root
        / ".task-data"
        / "_scratch"
        / f"run-guard-{guard_day:%Y%m%d}"
        / "registered-task"
    )
    guard_dir.mkdir(parents=True)
    (guard_dir / "owner.json").write_text(
        json.dumps({"code": "registered-task", "output_root_path": str(output_root)}),
        encoding="utf-8",
    )
    def fake_persistent_clone(
        _source: Path,
        _destination: Path,
        *,
        holder: str,
        purpose: str | None,
        owner_pid: int | None = None,
        clone_file: Callable[[Path, Path], None] | None = None,
        full_verify: bool = False,
    ) -> dict[str, object]:
        del holder, purpose, owner_pid, clone_file, full_verify
        return {"path": str(_destination)}

    monkeypatch.setattr(guard, "_persistent_apfs_clone", fake_persistent_clone)

    result = guard._clone_cli(  # pyright: ignore[reportPrivateUsage]
        tmp_path / "source.sqlite3",
        output_root / "clone.sqlite3",
        "short-holder",
        None,
        now=_TEST_NOW,
    )

    captured = capsys.readouterr()
    assert result == 0
    assert "use --holder registered-task" in captured.err


def test_holder_liveness_guard_recognizes_active_space_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    holder = "lease-holder"
    clone = scratch_dir / "leased.sqlite3"
    sidecar = _write_holder_clone(source, clone, holder=holder, pid=112)
    lease_root = project_root / ".task-data" / "_scratch" / "space-leases"
    lease_root.mkdir()
    now = _TEST_NOW
    (lease_root / f"{holder}.json").write_text(
        json.dumps(
            {
                "code": holder,
                "need_gib": 1,
                "pid": None,
                "created_at": now.isoformat(),
                "expires_at": (now + timedelta(hours=1)).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_checker=lambda _path: (True, None),
        lsof_status_checker=lambda paths, _output_dir: {path: (False, None) for path in paths},
        now=now,
    )

    item = report["items"][0]
    assert item["status"] == "ACTIVE"
    assert any(evidence.get("source") == "space_lease" for evidence in item["liveness_evidence"])
    assert report["delete_list"] == []
    assert clone.exists() and sidecar.exists()


def test_holder_liveness_guard_checks_owner_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "owner-pid.sqlite3"
    sidecar = _write_holder_clone(source, clone, holder="owner-pid-holder", pid=113, owner_pid=613)

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda pid: pid == 613,
        lsof_checker=lambda _path: (True, None),
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["status"] == "ACTIVE"
    assert any(
        evidence.get("source") == "owner_pid" and evidence.get("pid") == 613
        for evidence in item["liveness_evidence"]
    )
    assert report["delete_list"] == []
    assert clone.exists() and sidecar.exists()


def test_recent_orphan_is_not_written_to_delete_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "recent-orphan.sqlite3"
    sidecar = _write_holder_clone(
        source,
        clone,
        holder="recent-orphan",
        pid=114,
        created_at=(_TEST_NOW - timedelta(hours=23)).isoformat(),
    )
    lsof_calls: list[Path] = []

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_checker=lambda path: lsof_calls.append(path) or (True, None),
        lsof_status_checker=lambda paths, _output_dir: {path: (False, None) for path in paths},
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["status"] == "ORPHAN"
    assert item["delete_candidate"] is False
    assert report["delete_list"] == []
    assert lsof_calls == []
    assert clone.exists() and sidecar.exists()


def test_orphan_exactly_24_hours_old_is_not_written_to_delete_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "exactly-24-hours-old.sqlite3"
    sidecar = _write_holder_clone(
        source,
        clone,
        holder="exactly-24-hours-old",
        pid=117,
        created_at=(_TEST_NOW - timedelta(hours=24)).isoformat(),
    )
    lsof_calls: list[Path] = []

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_checker=lambda path: lsof_calls.append(path) or (True, None),
        lsof_status_checker=lambda paths, _output_dir: {path: (False, None) for path in paths},
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["status"] == "ORPHAN"
    assert item["delete_candidate"] is False
    assert report["delete_list"] == []
    assert lsof_calls == []
    assert clone.exists() and sidecar.exists()


def test_old_orphan_is_listed_only_after_reliable_closed_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "old-orphan.sqlite3"
    sidecar = _write_holder_clone(
        source,
        clone,
        holder="old-orphan",
        pid=115,
        created_at=(_TEST_NOW - timedelta(hours=25)).isoformat(),
    )

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_checker=lambda _path: (True, None),
        lsof_status_checker=lambda paths, _output_dir: {path: (False, None) for path in paths},
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["status"] == "ORPHAN"
    assert item["delete_candidate"] is True
    assert report["delete_list"] == sorted([str(clone), str(sidecar)])


def test_clone_cli_accepts_owner_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, int | None] = {}

    def fake_persistent_clone(
        _source: Path,
        _destination: Path,
        *,
        holder: str,
        purpose: str | None,
        owner_pid: int | None = None,
    ) -> dict[str, object]:
        del holder, purpose
        captured["owner_pid"] = owner_pid
        return {"path": str(tmp_path / "clone.sqlite3")}

    monkeypatch.setattr(guard, "_canonical_project_root", lambda: tmp_path / "project")
    monkeypatch.setattr(guard, "_persistent_apfs_clone", fake_persistent_clone)

    code = guard.main(
        [
            "clone",
            "--source",
            str(tmp_path / "source.sqlite3"),
            "--dest",
            str(tmp_path / "clone.sqlite3"),
            "--holder",
            "cli-holder",
            "--owner-pid",
            "613",
        ]
    )

    assert code == 0
    assert captured["owner_pid"] == 613
    assert json.loads(capsys.readouterr().out)["created"] is True


def test_insufficient_headroom_fails_before_creating_any_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    source_bytes = source.stat().st_size
    required_bytes = source_bytes * 2 + 123
    _allow_space(monkeypatch, required_bytes - 1)
    before = set(scratch_dir.iterdir())

    with (
        pytest.raises(guard.InsufficientScratchSpaceError) as raised,
        guard.TemporaryScratchDbClone(
            source,
            scratch_dir,
            min_reserve_bytes=123,
        ),
    ):
        pytest.fail("clone context must not be entered")

    error = raised.value
    assert error.source_bytes == source_bytes
    assert error.required_bytes == required_bytes
    assert error.free_bytes == required_bytes - 1
    assert error.shortfall_bytes == 1
    assert set(scratch_dir.iterdir()) == before


def test_normal_exit_removes_clone_and_preserves_report_and_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    original_hash = _sha256(source)
    report = scratch_dir / "summary.json"
    report.write_text('{"status":"complete"}\n', encoding="utf-8")
    report_bytes = report.read_bytes()
    _allow_space(monkeypatch)

    clone_context = guard.TemporaryScratchDbClone(source, scratch_dir, min_reserve_bytes=1)
    with clone_context as clone_path:
        assert clone_path.is_file()
        assert stat.S_IMODE(clone_path.stat().st_mode) == 0o444
        with sqlite3.connect(f"file:{clone_path}?mode=ro", uri=True) as connection:
            assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert connection.execute("SELECT value FROM sample").fetchone() == (
                "synthetic test row",
            )

    assert not clone_path.exists()
    assert not Path(f"{clone_path}{guard._HOLDER_SUFFIX}").exists()  # pyright: ignore[reportPrivateUsage]
    assert report.read_bytes() == report_bytes
    assert _sha256(source) == original_hash


def test_exception_exit_removes_clone_and_sqlite_sidecars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    _allow_space(monkeypatch)

    clone_context = guard.TemporaryScratchDbClone(source, scratch_dir, min_reserve_bytes=1)
    with pytest.raises(RuntimeError, match="synthetic failure"), clone_context as clone_path:
        for suffix in ("-wal", "-shm", "-journal"):
            Path(f"{clone_path}{suffix}").write_bytes(b"synthetic sidecar")
        raise RuntimeError("synthetic failure")

    assert not clone_path.exists()
    assert not Path(f"{clone_path}{guard._HOLDER_SUFFIX}").exists()  # pyright: ignore[reportPrivateUsage]
    assert all(
        not Path(f"{clone_path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")
    )


def test_apfs_readonly_clone_uses_reserve_only_and_removes_its_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    monkeypatch.delenv("MSA_TASK_CODE", raising=False)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    original_hash = _sha256(source)
    reserve_bytes = 123
    _allow_space(monkeypatch, reserve_bytes)
    report = guard.assert_apfs_clone_headroom(
        source,
        scratch_dir,
        min_reserve_bytes=reserve_bytes,
    )
    assert report.source_bytes == source.stat().st_size
    assert report.required_bytes == reserve_bytes
    assert report.shortfall_bytes == 0
    _allow_space(monkeypatch, reserve_bytes - 1)
    with pytest.raises(guard.InsufficientScratchSpaceError) as insufficient:
        guard.assert_apfs_clone_headroom(
            source,
            scratch_dir,
            min_reserve_bytes=reserve_bytes,
        )
    assert insufficient.value.shortfall_bytes == 1
    _allow_space(monkeypatch, reserve_bytes)

    clone_context = guard.TemporaryApfsReadonlyScratchDbClone(
        source,
        scratch_dir,
        min_reserve_bytes=reserve_bytes,
        clone_file=_copy_clone,
    )
    with clone_context as clone_path:
        assert clone_path.is_file()
        holder_path = Path(f"{clone_path}{guard._HOLDER_SUFFIX}")  # pyright: ignore[reportPrivateUsage]
        holder = json.loads(holder_path.read_text(encoding="utf-8"))
        assert holder["holder"] == "UNKNOWN"
        assert holder["pid"] == os.getpid()
        assert stat.S_IMODE(clone_path.stat().st_mode) == 0o444
        assert clone_context.uri == f"{clone_path.as_uri()}?mode=ro&immutable=1"
        assert _sha256(clone_path) == original_hash
        with sqlite3.connect(clone_context.uri, uri=True) as connection:
            assert connection.execute("SELECT value FROM sample").fetchone() == (
                "synthetic test row",
            )

    assert not clone_path.exists()
    assert not Path(f"{clone_path}{guard._HOLDER_SUFFIX}").exists()  # pyright: ignore[reportPrivateUsage]
    assert not clone_path.parent.exists()
    assert _sha256(source) == original_hash


def test_apfs_readonly_clone_rejects_nonempty_wal_before_cloning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    Path(f"{source}-wal").write_bytes(b"pending write")
    _allow_space(monkeypatch)
    clone_attempts = 0

    def clone_file(source_path: Path, destination: Path) -> None:
        nonlocal clone_attempts
        clone_attempts += 1
        shutil.copyfile(source_path, destination)

    with (
        pytest.raises(guard.ActiveSQLiteWalError, match="wait until all writers have finished"),
        guard.TemporaryApfsReadonlyScratchDbClone(
            source,
            scratch_dir,
            min_reserve_bytes=1,
            clone_file=clone_file,
        ),
    ):
        pytest.fail("a source with a non-empty WAL must be rejected")

    assert clone_attempts == 0
    assert list(scratch_dir.iterdir()) == []


def test_apfs_readonly_clone_rejects_existing_formal_merge_lease_without_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    locks = tmp_path / "locks"
    locks.mkdir()
    lease = locks / f"{source.name}.lease.json"
    lease.write_text('{"mode":"WRITE"}\n', encoding="utf-8")
    _allow_space(monkeypatch)
    clone_attempts = 0

    def clone_file(source_path: Path, destination: Path) -> None:
        nonlocal clone_attempts
        clone_attempts += 1
        shutil.copyfile(source_path, destination)

    with (
        pytest.raises(guard.ActiveMergeWriteError, match="formal merge lease exists"),
        guard.TemporaryApfsReadonlyScratchDbClone(
            source,
            scratch_dir,
            min_reserve_bytes=1,
            clone_file=clone_file,
        ),
    ):
        pytest.fail("a formal merge lease must block APFS cloning")

    assert clone_attempts == 0
    assert list(scratch_dir.iterdir()) == []
    assert lease.is_file()


def test_apfs_readonly_clone_rejects_symlink_formal_merge_lease_without_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    locks = tmp_path / "locks"
    locks.mkdir()
    lease = locks / f"{source.name}.lease.json"
    lease.symlink_to(tmp_path / "missing-lease-target")
    _allow_space(monkeypatch)
    clone_attempts = 0

    def clone_file(source_path: Path, destination: Path) -> None:
        nonlocal clone_attempts
        clone_attempts += 1
        shutil.copyfile(source_path, destination)

    with (
        pytest.raises(
            guard.ActiveMergeWriteError,
            match="formal merge lease is a symlink",
        ),
        guard.TemporaryApfsReadonlyScratchDbClone(
            source,
            scratch_dir,
            min_reserve_bytes=1,
            clone_file=clone_file,
        ),
    ):
        pytest.fail("a symlink formal merge lease must block APFS cloning")

    assert clone_attempts == 0
    assert list(scratch_dir.iterdir()) == []
    assert lease.is_symlink()


def test_apfs_readonly_clone_rejects_held_formal_merge_writer_lock_without_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    locks = tmp_path / "locks"
    locks.mkdir()
    writer_lock = locks / f"{source.name}.writer.lock"
    with writer_lock.open("wb") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _allow_space(monkeypatch)
        clone_attempts = 0

        def clone_file(source_path: Path, destination: Path) -> None:
            nonlocal clone_attempts
            clone_attempts += 1
            shutil.copyfile(source_path, destination)

        with (
            pytest.raises(
                guard.ActiveMergeWriteError,
                match="formal merge writer lock is held",
            ),
            guard.TemporaryApfsReadonlyScratchDbClone(
                source,
                scratch_dir,
                min_reserve_bytes=1,
                clone_file=clone_file,
            ),
        ):
            pytest.fail("a held formal merge writer lock must block APFS cloning")

        assert clone_attempts == 0
        assert list(scratch_dir.iterdir()) == []


def test_apfs_readonly_clone_fails_closed_when_formal_writer_lock_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    locks = tmp_path / "locks"
    locks.mkdir()
    writer_lock = locks / f"{source.name}.writer.lock"
    writer_lock.touch()
    original_open: Any = Path.open
    _allow_space(monkeypatch)

    def deny_writer_lock_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == writer_lock:
            raise PermissionError("synthetic writer lock denial")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_writer_lock_open)
    clone_attempts = 0

    def clone_file(source_path: Path, destination: Path) -> None:
        nonlocal clone_attempts
        clone_attempts += 1
        shutil.copyfile(source_path, destination)

    with (
        pytest.raises(
            guard.ActiveMergeWriteError,
            match="formal merge writer lock could not be read",
        ),
        guard.TemporaryApfsReadonlyScratchDbClone(
            source,
            scratch_dir,
            min_reserve_bytes=1,
            clone_file=clone_file,
        ),
    ):
        pytest.fail("an unreadable formal writer lock must block APFS cloning")

    assert clone_attempts == 0
    assert list(scratch_dir.iterdir()) == []


def test_apfs_readonly_clone_accepts_empty_rollback_journal_and_preserves_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    journal = Path(f"{source}-journal")
    journal.write_bytes(b"")
    source_bytes = source.read_bytes()
    journal_bytes = journal.read_bytes()
    _allow_space(monkeypatch)

    clone_context = guard.TemporaryApfsReadonlyScratchDbClone(
        source,
        scratch_dir,
        min_reserve_bytes=1,
        clone_file=_copy_clone,
    )
    with clone_context as clone_path, sqlite3.connect(clone_context.uri, uri=True) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)

    assert not clone_path.exists()
    assert not clone_path.parent.exists()
    assert source.read_bytes() == source_bytes
    assert journal.read_bytes() == journal_bytes


def test_apfs_readonly_clone_rejects_nonempty_rollback_journal_before_cloning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    journal = Path(f"{source}-journal")
    journal.write_bytes(b"pending rollback data")
    source_bytes = source.read_bytes()
    journal_bytes = journal.read_bytes()
    _allow_space(monkeypatch)
    clone_attempts = 0

    def clone_file(source_path: Path, destination: Path) -> None:
        nonlocal clone_attempts
        clone_attempts += 1
        shutil.copyfile(source_path, destination)

    with (
        pytest.raises(guard.ActiveSQLiteJournalError, match="contains data"),
        guard.TemporaryApfsReadonlyScratchDbClone(
            source,
            scratch_dir,
            min_reserve_bytes=1,
            clone_file=clone_file,
        ),
    ):
        pytest.fail("a source with a non-empty rollback journal must be rejected")

    assert clone_attempts == 0
    assert list(scratch_dir.iterdir()) == []
    assert source.read_bytes() == source_bytes
    assert journal.read_bytes() == journal_bytes


def test_apfs_readonly_clone_rejects_nonregular_rollback_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    source_bytes = source.read_bytes()
    journal = Path(f"{source}-journal")
    journal.mkdir()
    _allow_space(monkeypatch)
    clone_attempts = 0

    def clone_file(source_path: Path, destination: Path) -> None:
        nonlocal clone_attempts
        clone_attempts += 1
        shutil.copyfile(source_path, destination)

    with (
        pytest.raises(guard.ActiveSQLiteJournalError, match="not a regular file"),
        guard.TemporaryApfsReadonlyScratchDbClone(
            source,
            scratch_dir,
            min_reserve_bytes=1,
            clone_file=clone_file,
        ),
    ):
        pytest.fail("a non-regular rollback journal must be rejected")

    assert clone_attempts == 0
    assert list(scratch_dir.iterdir()) == []
    assert source.read_bytes() == source_bytes
    assert journal.is_dir()


def test_apfs_readonly_clone_rejects_unreadable_rollback_journal_and_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    journal = Path(f"{source}-journal")
    original_lstat = Path.lstat

    def fail_journal_stat(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if path == journal:
            raise PermissionError("synthetic stat denial")
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", fail_journal_stat)
    _allow_space(monkeypatch, 20 * 1024**3)
    clone_attempts = 0

    def clone_file(source_path: Path, destination: Path) -> None:
        nonlocal clone_attempts
        clone_attempts += 1
        shutil.copyfile(source_path, destination)

    with (
        pytest.raises(guard.ActiveSQLiteJournalError, match="could not be checked"),
        guard.TemporaryApfsReadonlyScratchDbClone(
            source,
            scratch_dir,
            min_reserve_bytes=1,
            clone_file=clone_file,
        ),
    ):
        pytest.fail("an unreadable rollback journal must fail closed")
    assert clone_attempts == 0

    exit_code = guard.main(["check", "--source", str(source), "--dest", str(scratch_dir)])
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert payload["allowed"] is False
    assert payload["modes"]["apfs_readonly"]["allowed"] is False
    assert "could not be checked" in payload["modes"]["apfs_readonly"]["error"]
    assert list(scratch_dir.iterdir()) == []


def test_apfs_readonly_clone_rejects_rollback_journal_created_during_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    source_bytes = source.read_bytes()
    journal = Path(f"{source}-journal")
    journal_bytes = b"appeared while cloning"
    _allow_space(monkeypatch)

    def clone_then_create_journal(source_path: Path, destination: Path) -> None:
        shutil.copyfile(source_path, destination)
        journal.write_bytes(journal_bytes)

    clone_context = guard.TemporaryApfsReadonlyScratchDbClone(
        source,
        scratch_dir,
        min_reserve_bytes=1,
        clone_file=clone_then_create_journal,
    )
    with pytest.raises(guard.ActiveSQLiteJournalError, match="contains data"), clone_context:
        pytest.fail("a journal created during clone must be detected")

    assert clone_context.clone_path is not None
    assert not clone_context.clone_path.exists()
    assert not clone_context.clone_path.parent.exists()
    assert source.read_bytes() == source_bytes
    assert journal.read_bytes() == journal_bytes


def test_apfs_readonly_clone_rejects_source_replaced_during_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    source_bytes = source.read_bytes()
    source_identity = _file_identity(source)
    replaced_source = source.with_name("source-replaced.sqlite3")
    _allow_space(monkeypatch)

    def clone_then_replace_source(source_path: Path, destination: Path) -> None:
        shutil.copyfile(source_path, destination)
        source_path.replace(replaced_source)
        _make_database(source_path)

    clone_context = guard.TemporaryApfsReadonlyScratchDbClone(
        source,
        scratch_dir,
        min_reserve_bytes=1,
        clone_file=clone_then_replace_source,
    )
    with pytest.raises(ValueError, match="source changed during APFS clone"), clone_context:
        pytest.fail("a replaced SQLite source must not produce a clone")

    assert clone_context.clone_path is not None
    assert not clone_context.clone_path.exists()
    assert not clone_context.clone_path.parent.exists()
    assert _file_identity(source) != source_identity
    assert replaced_source.read_bytes() == source_bytes
    with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as connection:
        assert connection.execute("PRAGMA quick_check").fetchone() == ("ok",)
    connection.close()


def test_apfs_readonly_clone_rejects_identical_malformed_sqlite_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    source_bytes = b"synthetic malformed SQLite snapshot".ljust(128, b"!")
    source.write_bytes(source_bytes)
    source_digest = hashlib.sha256(source_bytes).hexdigest()
    _allow_space(monkeypatch)

    def clone_identical_bytes(source_path: Path, destination: Path) -> None:
        shutil.copyfile(source_path, destination)
        assert destination.stat().st_size == len(source_bytes)
        assert _sha256(destination) == source_digest

    clone_context = guard.TemporaryApfsReadonlyScratchDbClone(
        source,
        scratch_dir,
        min_reserve_bytes=1,
        clone_file=clone_identical_bytes,
    )
    with pytest.raises(ValueError, match="quick_check failed"), clone_context:
        pytest.fail("byte equality must not make a malformed SQLite file acceptable")

    assert clone_context.clone_path is not None
    assert not clone_context.clone_path.exists()
    assert not clone_context.clone_path.parent.exists()
    assert source.read_bytes() == source_bytes


def test_apfs_clone_verification_reuses_authenticated_source_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)

    first = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with first:
        assert first.verification_mode == "FULL"
        assert first.verification_record_time is not None

    record_path = next((project_root / ".task-data/_scratch/clone-source-verified").glob("*.json"))
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert stat.S_IMODE(record_path.stat().st_mode) == 0o600
    assert record["quick_check"] == "ok"
    assert record["record_sha256"] == guard._source_verification_digest(record)  # pyright: ignore[reportPrivateUsage]

    second = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with second:
        assert second.verification_mode == "REUSED"
        assert second.verification_record_time == first.verification_record_time

    forced = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone, full_verify=True
    )
    with forced:
        assert forced.verification_mode == "FULL"


def test_apfs_clone_verification_reuses_record_after_device_number_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)
    with guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    ):
        pass
    record_path = next((project_root / ".task-data/_scratch/clone-source-verified").glob("*.json"))
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["device"] += 1
    record["record_sha256"] = guard._source_verification_digest(record)  # pyright: ignore[reportPrivateUsage]
    record_path.write_text(json.dumps(record), encoding="utf-8")

    second = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with second:
        assert second.verification_mode == "REUSED"


@pytest.mark.parametrize("record_state", ["tampered", "truncated", "symlink"])
def test_apfs_clone_verification_falls_back_for_unsafe_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_state: str
) -> None:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)

    first = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with first:
        assert first.verification_mode == "FULL"
    record_path = next((project_root / ".task-data/_scratch/clone-source-verified").glob("*.json"))
    if record_state == "tampered":
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record["sha256"] = "0" * 64
        record_path.write_text(json.dumps(record), encoding="utf-8")
    elif record_state == "truncated":
        record_path.write_text('{"source_path":', encoding="utf-8")
    else:
        target = tmp_path / "record-target.json"
        target.write_text(record_path.read_text(encoding="utf-8"), encoding="utf-8")
        record_path.unlink()
        record_path.symlink_to(target)

    second = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    if record_state == "symlink":
        with pytest.raises(ValueError, match="non-symlink"):
            second.__enter__()
    else:
        with second:
            assert second.verification_mode == "FULL"


@pytest.mark.parametrize("source_change", ["content", "same-size-mtime", "inode", "counter"])
def test_apfs_clone_verification_falls_back_when_source_version_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_change: str
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)
    first = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with first:
        assert first.verification_mode == "FULL"
    old_stat = source.stat()
    if source_change in {"content", "same-size-mtime"}:
        with sqlite3.connect(source) as connection:
            value = (
                "updated test entry"
                if source_change == "same-size-mtime"
                else "changed test row"
            )
            connection.execute("UPDATE sample SET value=?", (value,))
        if source_change == "same-size-mtime":
            os.utime(source, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    elif source_change == "inode":
        replacement = tmp_path / "replacement.sqlite3"
        shutil.copyfile(source, replacement)
        replacement.replace(source)
    else:
        with sqlite3.connect(source) as connection:
            connection.execute("PRAGMA user_version=1")

    second = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with second:
        assert second.verification_mode == "FULL"


def test_apfs_clone_verification_rejects_modified_clone_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)

    def modify_clone(source_path: Path, destination: Path) -> None:
        shutil.copyfile(source_path, destination)
        with destination.open("r+b") as stream:
            stream.seek(-1, os.SEEK_END)
            final_byte = stream.read(1)
            stream.seek(-1, os.SEEK_END)
            stream.write(bytes([final_byte[0] ^ 1]))

    first = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with first:
        assert first.verification_mode == "FULL"
    changed = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=modify_clone
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"), changed:
        pytest.fail("a page-modified clone must fail the full verification fallback")


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="fork required")
def test_apfs_clone_verification_serializes_three_processes_and_recovers_dead_lock_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)
    context = multiprocessing.get_context("fork")
    barrier = context.Barrier(3)
    results = context.Queue()
    workers = [
        context.Process(
            target=_clone_verification_process,
            args=(source, scratch_dir, barrier, results),
        )
        for _ in range(3)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)
        assert worker.exitcode == 0
    modes = sorted(results.get(timeout=2) for _ in workers)
    assert modes == ["FULL", "REUSED", "REUSED"]

    record_path, lock_path = guard._source_verification_paths(source)  # pyright: ignore[reportPrivateUsage]
    record_path.unlink()
    ready = context.Event()
    dead_holder = context.Process(
        target=_crash_with_verification_lock, args=(lock_path, ready)
    )
    dead_holder.start()
    assert ready.wait(timeout=5)
    dead_holder.join(timeout=5)
    assert dead_holder.exitcode == 0
    successor = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with successor:
        assert successor.verification_mode == "FULL"


def test_apfs_readonly_clone_rejects_truncated_snapshot_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    source_bytes = source.read_bytes()
    _allow_space(monkeypatch)

    def truncate_clone(source_path: Path, destination: Path) -> None:
        destination.write_bytes(source_path.read_bytes()[:-1])

    clone_context = guard.TemporaryApfsReadonlyScratchDbClone(
        source,
        scratch_dir,
        min_reserve_bytes=1,
        clone_file=truncate_clone,
    )
    with pytest.raises(ValueError, match="size mismatch"), clone_context:
        pytest.fail("a truncated APFS clone must be rejected")

    assert clone_context.clone_path is not None
    assert not clone_context.clone_path.exists()
    assert not clone_context.clone_path.parent.exists()
    assert source.read_bytes() == source_bytes


def test_apfs_readonly_clone_rejects_sha_mismatch_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)

    def clone_with_corruption(source_path: Path, destination: Path) -> None:
        contents = bytearray(source_path.read_bytes())
        contents[-1] ^= 1
        destination.write_bytes(contents)

    _allow_space(monkeypatch)
    clone_context = guard.TemporaryApfsReadonlyScratchDbClone(
        source,
        scratch_dir,
        min_reserve_bytes=1,
        clone_file=clone_with_corruption,
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"), clone_context:
        pytest.fail("a byte-different APFS clone must be rejected")

    assert clone_context.clone_path is not None
    assert not clone_context.clone_path.exists()
    assert not clone_context.clone_path.parent.exists()


@pytest.mark.skipif(platform.system() != "Darwin", reason="clonefile integration requires macOS")
def test_real_clonefile_is_used_only_when_tmp_is_apfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    filesystem = subprocess.run(
        ["df", "-P", str(tmp_path)],
        capture_output=True,
        check=False,
        text=True,
    )
    if filesystem.returncode != 0:
        pytest.skip("df could not identify the pytest temporary filesystem")
    mountpoint = filesystem.stdout.splitlines()[-1].split()[-1]
    disk_info = subprocess.run(
        ["diskutil", "info", "-plist", mountpoint],
        capture_output=True,
        check=False,
    )
    if disk_info.returncode != 0:
        pytest.skip(f"diskutil could not identify temporary mount {mountpoint} as APFS")
    details = plistlib.loads(disk_info.stdout)
    filesystem_values = " ".join(str(value) for value in details.values()).casefold()
    if "apfs" not in filesystem_values:
        pytest.skip("pytest temporary directory is not on an APFS volume")

    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    original_hash = _sha256(source)
    _allow_space(monkeypatch)
    clone_context = guard.TemporaryApfsReadonlyScratchDbClone(
        source,
        scratch_dir,
        min_reserve_bytes=1,
    )
    with clone_context as clone_path:
        assert _sha256(clone_path) == original_hash
    assert clone_context.clone_path is not None
    assert not clone_context.clone_path.exists()


def test_symlink_scratch_directory_is_rejected_without_touching_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    outside = tmp_path / "outside"
    outside.mkdir()
    symlink_dir = scratch_dir / "redirect"
    symlink_dir.symlink_to(outside, target_is_directory=True)
    _allow_space(monkeypatch)

    with (
        pytest.raises(ValueError, match="symlinks"),
        guard.TemporaryScratchDbClone(source, symlink_dir, min_reserve_bytes=1),
    ):
        pytest.fail("symlink destination must be rejected")

    assert list(outside.iterdir()) == []
    assert project_root.joinpath(".task-data", "_scratch", "clone-tests", "redirect").is_symlink()


@pytest.mark.parametrize(
    ("free_bytes", "expected_code", "expected_allowed"),
    [(20 * 1024**3, 0, True), (1, 1, False)],
)
def test_cli_check_reports_json_and_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    free_bytes: int,
    expected_code: int,
    expected_allowed: bool,
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    _allow_space(monkeypatch, free_bytes)

    exit_code = guard.main(["check", "--source", str(source), "--dest", str(scratch_dir)])

    output = capsys.readouterr().out
    payload = json.loads(output)
    assert set(payload) == {
        "allowed",
        "suggested_mode",
        "free_bytes",
        "source_bytes",
        "required_bytes",
        "shortfall_bytes",
        "modes",
    }
    assert payload["allowed"] is expected_allowed
    assert payload["suggested_mode"] == "apfs_readonly"
    assert payload["required_bytes"] == guard.DEFAULT_APFS_MIN_RESERVE_BYTES
    assert payload["modes"]["apfs_readonly"]["allowed"] is expected_allowed
    assert payload["modes"]["apfs_readonly"]["required_bytes"] == (
        guard.DEFAULT_APFS_MIN_RESERVE_BYTES
    )
    assert payload["modes"]["backup"]["required_bytes"] == (
        source.stat().st_size * 2 + guard.DEFAULT_MIN_RESERVE_BYTES
    )
    assert exit_code == expected_code


def test_holder_record_is_atomic_and_create_does_not_replace_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    target = scratch_dir / "clone.sqlite3.holder.json"
    original_link = guard.os.link
    observed: list[bool] = []
    payload: dict[str, object] = {"holder": "atomic-test", "pid": 101}

    def observe_link(
        source_path: str | os.PathLike[str], destination: str | os.PathLike[str]
    ) -> None:
        temporary = Path(source_path)
        final = Path(destination)
        assert not final.exists()
        assert json.loads(temporary.read_text(encoding="utf-8")) == payload
        observed.append(True)
        original_link(source_path, destination)

    monkeypatch.setattr(guard.os, "link", observe_link)
    identity = guard._atomic_write_json(target, payload)  # pyright: ignore[reportPrivateUsage]
    assert observed == [True]
    assert _file_identity(target) == identity
    original_bytes = target.read_bytes()
    monkeypatch.setattr(guard.os, "link", original_link)
    with pytest.raises(FileExistsError):
        guard._atomic_write_json(target, {"holder": "must-not-replace"})  # pyright: ignore[reportPrivateUsage]
    assert target.read_bytes() == original_bytes
    assert project_root.is_dir()


def test_holder_record_contains_source_header_and_removes_on_context_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    _allow_space(monkeypatch)
    monkeypatch.setenv("MSA_TASK_CODE", "from-env")
    clone_context = guard.TemporaryScratchDbClone(source, scratch_dir, min_reserve_bytes=1)

    with clone_context as clone_path:
        sidecar = Path(f"{clone_path}{guard._HOLDER_SUFFIX}")  # pyright: ignore[reportPrivateUsage]
        record = json.loads(sidecar.read_text(encoding="utf-8"))
        counter, pages, source_bytes = guard._sqlite_header_version(source)  # pyright: ignore[reportPrivateUsage]
        assert record["holder"] == "from-env"
        assert record["pid"] == os.getpid()
        assert record["source_path"] == str(source.resolve())
        assert record["source_change_counter"] == counter
        assert record["source_page_count"] == pages
        assert record["source_size_bytes"] == source_bytes
        assert record["created_at"].endswith("Z")
        assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600

    assert not clone_path.exists()
    assert not sidecar.exists()


def test_holders_groups_lifecycle_versions_and_only_lists_closed_or_released_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)

    active_clone = scratch_dir / "active.sqlite3"
    orphan_clone = scratch_dir / "orphan.sqlite3"
    released_clone = scratch_dir / "released.sqlite3"
    open_clone = scratch_dir / "open.sqlite3"
    active_sidecar = _write_holder_clone(source, active_clone, holder="active", pid=101)
    orphan_sidecar = _write_holder_clone(source, orphan_clone, holder="orphan", pid=202)
    released_sidecar = _write_holder_clone(
        source,
        released_clone,
        holder="released",
        pid=303,
        created_at=_TEST_NOW.isoformat(),
        released=True,
    )
    open_sidecar = _write_holder_clone(
        source,
        open_clone,
        holder="open",
        pid=404,
        created_at=_TEST_NOW.isoformat(),
        released=True,
    )

    with sqlite3.connect(source) as connection:
        connection.execute("INSERT INTO sample VALUES ('later source version')")
    current_clone = scratch_dir / "current.sqlite3"
    current_sidecar = _write_holder_clone(source, current_clone, holder="current", pid=505)

    legacy_directory = scratch_dir / ".msa-apfs-clone-no-record"
    legacy_directory.mkdir()
    _make_database(legacy_directory / "snapshot.sqlite3")

    def pid_checker(pid: int) -> bool | None:
        return {101: True, 202: False, 303: False, 404: True, 505: True}.get(pid)

    def lsof_checker(path: Path) -> tuple[bool, str | None]:
        if path in {open_clone, open_sidecar}:
            return False, "synthetic open file"
        return True, None

    observation_calls: list[tuple[tuple[Path, ...], Path]] = []

    def lsof_status_checker(
        paths: Sequence[Path], output_dir: Path
    ) -> dict[Path, tuple[bool | None, str | None]]:
        observation_calls.append((tuple(paths), output_dir))
        return {path: (False, None) for path in paths}

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=pid_checker,
        lsof_checker=lsof_checker,
        lsof_status_checker=lsof_status_checker,
        now=_TEST_NOW,
    )
    items = {Path(item["path"]).name: item for item in report["items"]}
    assert items["active.sqlite3"]["status"] == "ACTIVE"
    assert items["orphan.sqlite3"]["status"] == "ORPHAN"
    assert items["orphan.sqlite3"]["version_status"] == "OLD_VERSION"
    assert items["released.sqlite3"]["status"] == "RELEASED"
    assert items["open.sqlite3"]["status"] == "RELEASED"
    assert items["open.sqlite3"]["open_state"] == "NOT_CONFIRMED"
    assert items["current.sqlite3"]["version_status"] == "CURRENT_VERSION"
    assert items[legacy_directory.name]["status"] == "UNKNOWN"
    assert items[legacy_directory.name]["source_version"]["source_path"] is None
    assert items[legacy_directory.name]["source_version"]["page_count"] > 0
    assert report["version_counts"]["OLD_VERSION"] >= 1
    assert report["groups"]
    assert active_sidecar.exists() and orphan_sidecar.exists() and released_sidecar.exists()
    assert current_sidecar.exists()
    assert report["delete_list"] == sorted(
        [str(orphan_clone), str(orphan_sidecar), str(released_clone), str(released_sidecar)]
    )
    assert str(open_clone) not in report["delete_list"]
    assert str(legacy_directory) not in report["delete_list"]
    assert (
        Path(report["delete_list_path"]).read_text(encoding="utf-8").splitlines()
        == report["delete_list"]
    )
    assert len(observation_calls) == 1
    observed_paths, output_dir = observation_calls[0]
    assert output_dir == scratch_dir
    assert set(observed_paths) == {orphan_clone, orphan_sidecar, released_clone, released_sidecar}


def test_report_only_does_not_create_default_list_or_probe_clone_assets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "synthetic-source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "released.sqlite3"
    sidecar = _write_holder_clone(
        source, clone, holder="released-report-only", pid=818, released=True
    )
    before = _tree_snapshot(scratch_dir)

    def forbidden_probe(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("report-only mode called a clone/probe/write helper")

    for helper_name in (
        "_atomic_write_json",
        "_atomic_write_text",
        "_clone_size",
        "_extra_sqlite_sidecar_error",
        "_header_version_or_none",
        "_lsof_clear",
        "_observed_directory_versions",
        "_regular_file_snapshot",
        "_safe_asset",
        "_sqlite_header_version",
        "lsof_status",
    ):
        monkeypatch.setattr(guard, helper_name, forbidden_probe)

    result, write_events = _observe_write_events(
        scratch_dir,
        lambda: guard.scan_holders(
            scratch_dir,
            now=_TEST_NOW,
            pid_checker=lambda _pid: False,
            report_only=True,
        ),
    )
    report = result
    assert isinstance(report, dict)
    safe_report = cast(dict[str, Any], json.loads(json.dumps(report)))
    item = safe_report["items"][0]

    assert safe_report["report_only"] is True
    assert safe_report["scan_complete"] is True
    assert safe_report["output_list_path"] is None
    assert safe_report["delete_list_path"] is None
    assert safe_report["delete_list"] == []
    assert safe_report["delete_candidate_count"] == 0
    assert safe_report["process_clear"] == "NOT_CHECKED"
    assert item["path"] == str(clone)
    assert item["holder_path"] == str(sidecar)
    assert item["status"] == "RELEASED"
    assert item["version_status"] == "UNKNOWN"
    assert item["clone_exists"] is None
    assert item["clone_size_bytes"] is None
    assert item["open_state"] == item["process_clear"] == "NOT_CHECKED"
    assert item["delete_candidate"] is False
    assert item["delete_assets"] == []
    table = guard._holders_table(safe_report)  # pyright: ignore[reportPrivateUsage]
    assert "OUTPUT_LIST none (report-only; no file created)" in table
    assert "DELETE_CANDIDATES 0" in table
    assert "PROCESS_CLEAR NOT_CHECKED" in table
    assert "DELETE_LIST " not in table
    assert not (scratch_dir / ".msa-holder-delete-list.txt").exists()
    assert _tree_snapshot(scratch_dir) == before
    assert write_events == []

    cli_result, cli_write_events = _observe_write_events(
        scratch_dir,
        lambda: guard.main(["holders", "--root", str(scratch_dir), "--report-only"]),
    )
    captured = capsys.readouterr()
    assert cli_result == 0
    cli_json = captured.out.partition("JSON\n")[2].partition("\nTABLE\n")[0]
    cli_report = cast(dict[str, Any], json.loads(cli_json))
    assert cli_report["report_only"] is True
    assert cli_report["output_list_path"] is None
    assert cli_report["delete_list"] == []
    assert cli_report["process_clear"] == "NOT_CHECKED"
    assert "OUTPUT_LIST none (report-only; no file created)" in captured.out
    assert "DELETE_CANDIDATES 0" in captured.out
    assert "PROCESS_CLEAR NOT_CHECKED" in captured.out
    assert _tree_snapshot(scratch_dir) == before
    assert cli_write_events == []


def test_report_only_preserves_existing_list_and_reports_legacy_malformed_and_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "synthetic-source.sqlite3"
    _make_database(source)
    released_clone = scratch_dir / "released.sqlite3"
    _write_holder_clone(
        source, released_clone, holder="released-existing-list", pid=919, released=True
    )
    malformed_sidecar = scratch_dir / "malformed.sqlite3.holder.json"
    malformed_sidecar.write_text("{invalid json", encoding="utf-8")
    outside_record = tmp_path / "outside-holder.json"
    outside_record.write_text('{"holder":"must-not-be-read"}', encoding="utf-8")
    linked_sidecar = scratch_dir / "linked.sqlite3.holder.json"
    linked_sidecar.symlink_to(outside_record)
    legacy_directory = scratch_dir / ".msa-apfs-clone-legacy-without-holder"
    legacy_directory.mkdir()
    (legacy_directory / "snapshot.sqlite3").write_bytes(b"synthetic clone bytes")
    outside_directory = tmp_path / "outside-clone-directory"
    outside_directory.mkdir()
    (outside_directory / "outside.sqlite3.holder.json").write_text(
        '{"holder":"must-not-be-walked"}', encoding="utf-8"
    )
    linked_directory = scratch_dir / ".msa-apfs-clone-linked-directory"
    linked_directory.symlink_to(outside_directory, target_is_directory=True)
    delete_list = scratch_dir / ".msa-holder-delete-list.txt"
    delete_list.write_text("preserve this old list\n", encoding="utf-8")
    before = _tree_snapshot(scratch_dir)

    def forbidden_probe(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("report-only mode called a clone/probe/write helper")

    for helper_name in (
        "_atomic_write_json",
        "_atomic_write_text",
        "_clone_size",
        "_extra_sqlite_sidecar_error",
        "_header_version_or_none",
        "_lsof_clear",
        "_observed_directory_versions",
        "_regular_file_snapshot",
        "_safe_asset",
        "_sqlite_header_version",
        "lsof_status",
    ):
        monkeypatch.setattr(guard, helper_name, forbidden_probe)

    result, write_events = _observe_write_events(
        scratch_dir,
        lambda: guard.scan_holders(
            scratch_dir,
            now=_TEST_NOW,
            pid_checker=lambda _pid: False,
            report_only=True,
        ),
    )
    report = cast(dict[str, Any], result)
    assert isinstance(report, dict)
    report_items = cast(list[dict[str, Any]], report["items"])
    items: dict[str, dict[str, Any]] = {Path(str(item["path"])).name: item for item in report_items}
    assert items["released.sqlite3"]["status"] == "RELEASED"
    assert items["malformed.sqlite3"]["status"] == "UNKNOWN"
    malformed_errors = cast(list[str], items["malformed.sqlite3"]["errors"])
    assert any(
        "not a JSON object" in error or "cannot be read" in error for error in malformed_errors
    )
    assert items["linked.sqlite3"]["status"] == "UNKNOWN"
    linked_errors = cast(list[str], items["linked.sqlite3"]["errors"])
    assert any("non-symlink" in error for error in linked_errors)
    assert items[legacy_directory.name]["status"] == "UNKNOWN"
    assert items[legacy_directory.name]["version_status"] == "UNKNOWN"
    assert items[legacy_directory.name]["source_version"] is None
    assert items[legacy_directory.name]["clone_size_bytes"] is None
    assert linked_directory.name not in items
    assert report["delete_list_path"] is None
    assert report["delete_list"] == []
    assert all(item["delete_candidate"] is False for item in report_items)
    assert all(item["delete_assets"] == [] for item in report_items)
    assert delete_list.read_text(encoding="utf-8") == "preserve this old list\n"
    assert _tree_snapshot(scratch_dir) == before
    assert write_events == []


def test_report_only_rejects_delete_list_for_function_and_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    delete_list = scratch_dir / "existing-delete-list.txt"
    delete_list.write_text("preserved\n", encoding="utf-8")
    before = _tree_snapshot(scratch_dir)

    with pytest.raises(ValueError, match="cannot be combined"):
        guard.scan_holders(scratch_dir, delete_list_path=delete_list, report_only=True)

    exit_code = guard.main(
        [
            "holders",
            "--root",
            str(scratch_dir),
            "--delete-list",
            str(delete_list),
            "--report-only",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "cannot be combined" in captured.err
    assert _tree_snapshot(scratch_dir) == before
    assert delete_list.read_text(encoding="utf-8") == "preserved\n"


@pytest.mark.parametrize(
    ("observation_case", "expected_candidate", "reason_text"),
    [
        ("closed", True, None),
        ("missing", False, "缺漏"),
        ("clone-open", False, "仍開啟"),
        ("holder-open", False, "仍開啟"),
        ("unknown", False, "sentinel missing"),
        ("warning", False, "warning"),
        ("exception", False, "觀察失敗"),
    ],
)
def test_holder_candidates_require_complete_sentinel_observation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    observation_case: str,
    expected_candidate: bool,
    reason_text: str | None,
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "candidate.sqlite3"
    holder = _write_holder_clone(source, clone, holder="candidate", pid=909)
    calls: list[tuple[Path, ...]] = []

    def lsof_status_checker(
        paths: Sequence[Path], output_dir: Path
    ) -> dict[Path, tuple[bool | None, str | None]]:
        assert output_dir == scratch_dir
        calls.append(tuple(paths))
        if observation_case == "exception":
            raise RuntimeError("synthetic lsof failure")
        if observation_case == "missing":
            return {}
        if observation_case == "clone-open":
            return {clone: (True, "321"), holder: (False, None)}
        if observation_case == "holder-open":
            return {clone: (False, None), holder: (True, "321")}
        if observation_case == "unknown":
            return {clone: (None, "sentinel missing"), holder: (False, None)}
        if observation_case == "warning":
            return {clone: (False, "warning from lsof"), holder: (False, None)}
        return {path: (False, None) for path in paths}

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_checker=lambda _path: (True, None),
        lsof_status_checker=lsof_status_checker,
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["delete_candidate"] is expected_candidate
    assert report["delete_list"] == (
        sorted([str(clone), str(holder)]) if expected_candidate else []
    )
    assert len(calls) == 1
    assert set(calls[0]) == {clone, holder}
    if reason_text is not None:
        assert any(reason_text in error for error in item["errors"])


def test_holder_candidate_does_not_trust_rc1_empty_low_level_lsof_without_sentinel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "candidate.sqlite3"
    holder = _write_holder_clone(source, clone, holder="candidate", pid=909)

    def rc_one_empty(
        args: list[str], *, capture_output: bool, text: bool, timeout: int, check: bool
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, timeout, check
        return subprocess.CompletedProcess(args, 1, "", "")

    def fake_which(_name: str) -> str:
        return "/usr/bin/lsof"

    monkeypatch.setattr(guard.shutil, "which", fake_which)
    monkeypatch.setattr(guard.subprocess, "run", rc_one_empty)
    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_status_checker=lambda _paths, _output_dir: {},
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["delete_candidate"] is False
    assert report["delete_list"] == []
    assert any("缺漏" in error for error in item["errors"])
    assert clone.exists() and holder.exists()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_holder_candidate_is_blocked_by_any_extra_sqlite_sidecar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "candidate.sqlite3"
    holder = _write_holder_clone(source, clone, holder="candidate", pid=909)
    extra = Path(f"{clone}{suffix}")
    extra.write_bytes(b"synthetic sqlite sidecar")
    observation_calls: list[tuple[Path, ...]] = []

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_checker=lambda _path: (True, None),
        lsof_status_checker=lambda paths, _output_dir: (
            observation_calls.append(tuple(paths)) or {path: (False, None) for path in paths}
        ),
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["delete_candidate"] is False
    assert report["delete_list"] == []
    assert any("額外 SQLite sidecar" in error for error in item["errors"])
    assert observation_calls == []
    assert clone.exists() and holder.exists() and extra.exists()


@pytest.mark.parametrize(
    "mutation", ["replace-clone", "replace-holder", "symlink-clone", "add-wal"]
)
def test_holder_candidate_is_blocked_when_observation_changes_the_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "candidate.sqlite3"
    holder = _write_holder_clone(source, clone, holder="candidate", pid=909)

    def lsof_status_checker(
        paths: Sequence[Path], _output_dir: Path
    ) -> dict[Path, tuple[bool | None, str | None]]:
        if mutation == "replace-clone":
            replacement = scratch_dir / "replacement.tmp"
            replacement.write_bytes(clone.read_bytes())
            replacement.replace(clone)
        elif mutation == "replace-holder":
            replacement = scratch_dir / "holder-replacement.tmp"
            replacement.write_bytes(holder.read_bytes())
            replacement.replace(holder)
        elif mutation == "symlink-clone":
            clone.unlink()
            clone.symlink_to(source)
        else:
            Path(f"{clone}-wal").write_bytes(b"new wal")
        return {path: (False, None) for path in paths}

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_checker=lambda _path: (True, None),
        lsof_status_checker=lsof_status_checker,
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["delete_candidate"] is False
    assert report["delete_list"] == []
    assert any("整組保留" in error for error in item["errors"])
    assert clone.exists() and holder.exists()


def test_holder_candidate_is_blocked_when_pid_status_changes_during_observation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "candidate.sqlite3"
    holder = _write_holder_clone(source, clone, holder="candidate", pid=909)
    pid_checks = 0

    def pid_checker(_pid: int) -> bool:
        nonlocal pid_checks
        pid_checks += 1
        return pid_checks > 1

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=pid_checker,
        lsof_checker=lambda _path: (True, None),
        lsof_status_checker=lambda paths, _output_dir: {path: (False, None) for path in paths},
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["delete_candidate"] is False
    assert report["delete_list"] == []
    assert pid_checks == 2
    assert any("狀態在觀察前後不同" in error for error in item["errors"])
    assert clone.exists() and holder.exists()


def test_holder_candidate_rejects_unsupported_clone_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    clone = scratch_dir / "candidate.sqlite3"
    holder = _write_holder_clone(source, clone, holder="candidate", pid=909)
    clone.unlink()
    clone.mkdir()
    observation_calls: list[tuple[Path, ...]] = []

    report = guard.scan_holders(  # pyright: ignore[reportPrivateUsage]
        scratch_dir,
        pid_checker=lambda _pid: False,
        lsof_status_checker=lambda paths, _output_dir: (
            observation_calls.append(tuple(paths)) or {path: (False, None) for path in paths}
        ),
        now=_TEST_NOW,
    )

    item = report["items"][0]
    assert item["delete_candidate"] is False
    assert report["delete_list"] == []
    assert any("類型不支援" in error for error in item["errors"])
    assert observation_calls == []
    assert clone.is_dir() and holder.exists()


def test_persistent_clone_and_release_rejects_wrong_holder_without_deleting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    _allow_space(monkeypatch, 4 * 1024**3)
    destination = scratch_dir / "persistent.sqlite3"

    result = guard._persistent_apfs_clone(  # pyright: ignore[reportPrivateUsage]
        source,
        destination,
        holder="task-code",
        purpose="unit-test",
        owner_pid=613,
        clone_file=_copy_clone,
    )
    sidecar = Path(str(destination) + guard._HOLDER_SUFFIX)  # pyright: ignore[reportPrivateUsage]
    writer_lock = Path(f"{destination}.writer.lock")
    assert result["path"] == str(destination)
    assert result["writer_lock_path"] == str(writer_lock)
    assert destination.is_file() and sidecar.is_file()
    assert writer_lock.is_file()
    assert stat.S_IMODE(destination.stat().st_mode) == 0o444
    holder_record = json.loads(sidecar.read_text(encoding="utf-8"))
    assert holder_record["owner_pid"] == 613
    assert holder_record["writer_lock_identity"] == {
        "device": writer_lock.stat().st_dev,
        "inode": writer_lock.stat().st_ino,
    }
    original_record = sidecar.read_bytes()

    wrong_holder_code = guard._release_cli(destination, "different-task")  # pyright: ignore[reportPrivateUsage]
    assert wrong_holder_code == 2
    assert sidecar.read_bytes() == original_record
    assert destination.exists()

    release_code = guard._release_cli(destination, "task-code", keep=True)  # pyright: ignore[reportPrivateUsage]
    output = capsys.readouterr()
    assert release_code == 0
    assert "RELEASED" in output.out
    assert str(destination) in output.out
    assert str(sidecar) in output.out
    record = json.loads(sidecar.read_text(encoding="utf-8"))
    assert record["released_at"].endswith("Z")
    assert destination.exists() and sidecar.exists()
    assert "KEPT" not in output.out


@pytest.mark.parametrize(
    ("returncode", "stdout", "stderr", "expected"),
    [
        (0, "", "", True),
        (1, "", "", True),
        (0, "open file\n", "", False),
        (1, "", "warning", False),
    ],
)
def test_lsof_requires_empty_streams_and_expected_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    stdout: str,
    stderr: str,
    expected: bool,
) -> None:
    path = tmp_path / "clone.sqlite3"
    path.write_bytes(b"clone")

    def fake_which(_name: str) -> str | None:
        return "/fake/lsof"

    def fake_run(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(guard.shutil, "which", fake_which)
    monkeypatch.setattr(
        guard.subprocess,
        "run",
        fake_run,
    )
    is_clear, _ = guard._lsof_clear(path)  # pyright: ignore[reportPrivateUsage]
    assert is_clear is expected


_SOURCE_MTIME_NS = 1_600_000_000 * 10**9
_LATER_MTIME_NS = 4_100_000_000 * 10**9


class _ReleaseCase(NamedTuple):
    source: Path
    clone: Path
    lock: Path
    holder: Path


def _clone_keeping_mtime(source: Path, destination: Path) -> None:
    shutil.copy2(source, destination)  # clonefile also keeps the source mtime


def _release_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _ReleaseCase:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    os.utime(source, ns=(_SOURCE_MTIME_NS, _SOURCE_MTIME_NS))
    _allow_space(monkeypatch, 4 * 1024**3)
    clone = scratch_dir / "persistent.sqlite3"
    guard._persistent_apfs_clone(  # pyright: ignore[reportPrivateUsage]
        source, clone, holder="task-code", purpose=None, clone_file=_clone_keeping_mtime
    )
    return _ReleaseCase(
        source,
        clone,
        Path(f"{clone}.writer.lock"),
        guard._holder_sidecar(clone),  # pyright: ignore[reportPrivateUsage]
    )


def _lsof_says(opened: bool | None, detail: str | None = None) -> guard.LsofStatusChecker:
    def check(
        paths: Sequence[Path], _output_dir: Path
    ) -> dict[Path, tuple[bool | None, str | None]]:
        return {path: (opened, detail) for path in paths}

    return check


def _source_state(source: Path) -> tuple[str, int, int]:
    metadata = source.stat()
    return _sha256(source), metadata.st_size, metadata.st_mtime_ns


def _release(case: _ReleaseCase, checker: guard.LsofStatusChecker | None = None) -> int:
    return guard._release_cli(  # pyright: ignore[reportPrivateUsage]
        case.clone, "task-code", lsof_status_checker=checker or _lsof_says(False)
    )


def _assert_kept(case: _ReleaseCase, output: str, reason: str) -> None:
    assert all(os.path.lexists(path) for path in (case.clone, case.lock, case.holder))
    assert json.loads(case.holder.read_text(encoding="utf-8"))["released_at"].endswith("Z")
    assert output.count("msa_delete.py") == 3
    kept = [line for line in output.splitlines() if line.startswith("KEPT: ")]
    assert len(kept) == 1 and reason in kept[0]


def test_release_removes_only_the_three_files_of_an_unmodified_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    case = _release_case(tmp_path, monkeypatch)
    neighbour = case.clone.with_name("neighbour.sqlite3")
    shutil.copy2(case.source, neighbour)
    before = _source_state(case.source)
    observed: list[tuple[tuple[Path, ...], Path]] = []

    def record_probe(
        paths: Sequence[Path], output_dir: Path
    ) -> dict[Path, tuple[bool | None, str | None]]:
        observed.append((tuple(paths), output_dir))
        return {path: (False, None) for path in paths}

    assert _release(case, record_probe) == 0

    assert not any(os.path.lexists(path) for path in (case.clone, case.lock, case.holder))
    assert list(case.clone.parent.iterdir()) == [neighbour]
    assert _source_state(case.source) == before
    assert observed == [((case.clone, case.lock, case.holder), case.clone.parent)]
    output = capsys.readouterr().out
    assert "removed the unmodified clone" in output
    assert "KEPT" not in output and "msa_delete" not in output


def _write_row(case: _ReleaseCase) -> None:
    case.clone.chmod(0o644)
    with sqlite3.connect(case.clone) as connection:
        connection.execute("INSERT INTO sample VALUES ('written after clone')")


def _grow(case: _ReleaseCase) -> None:
    case.clone.chmod(0o644)
    with case.clone.open("ab") as stream:
        stream.write(b"\0")
    os.utime(case.clone, ns=(_SOURCE_MTIME_NS, _SOURCE_MTIME_NS))


def _touch_later(case: _ReleaseCase) -> None:
    os.utime(case.clone, ns=(_LATER_MTIME_NS, _LATER_MTIME_NS))


def _add_sqlite_file(suffix: str) -> Callable[[_ReleaseCase], None]:
    def add(case: _ReleaseCase) -> None:
        Path(f"{case.clone}{suffix}").write_bytes(b"")

    return add


def _replace_lock(case: _ReleaseCase) -> None:
    replacement = case.lock.with_name("replacement.lock")
    replacement.write_bytes(b"")
    os.replace(replacement, case.lock)


def _turn_into_link(case: _ReleaseCase) -> None:
    target = case.clone.with_name("target.sqlite3")
    case.clone.rename(target)
    case.clone.symlink_to(target)


def _add_hard_link(case: _ReleaseCase) -> None:
    os.link(case.clone, case.clone.with_name("second-name.sqlite3"))


def _drop_lock_identity(case: _ReleaseCase) -> None:
    record = json.loads(case.holder.read_text(encoding="utf-8"))
    del record["writer_lock_identity"]
    case.holder.write_text(json.dumps(record), encoding="utf-8")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_write_row, "differs from the recorded source version"),
        (_grow, "differs from the recorded source version"),
        (_touch_later, "modified after it was created"),
        (_add_sqlite_file("-journal"), "SQLite -journal file"),
        (_add_sqlite_file("-wal"), "SQLite -wal file"),
        (_add_sqlite_file("-shm"), "SQLite -shm file"),
        (_replace_lock, "writer lock was replaced"),
        (_turn_into_link, "not a regular file"),
        (_add_hard_link, "more than one hard link"),
        (_drop_lock_identity, "no writer_lock_identity"),
    ],
    ids=[
        "written",
        "size",
        "mtime-only",
        "journal",
        "wal",
        "shm",
        "lock-replaced",
        "symlink",
        "hard-link",
        "record-field-missing",
    ],
)
def test_release_keeps_a_clone_that_is_not_provably_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: Callable[[_ReleaseCase], None],
    reason: str,
) -> None:
    case = _release_case(tmp_path, monkeypatch)
    change(case)

    assert _release(case) == 0

    _assert_kept(case, capsys.readouterr().out, reason)


@pytest.mark.parametrize(
    ("opened", "detail", "reason"),
    [
        (True, "4242", "is open in process 4242"),
        (None, "lsof stderr", "could not check open files: lsof stderr"),
    ],
)
def test_release_keeps_a_clone_that_is_open_or_cannot_be_checked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    opened: bool | None,
    detail: str,
    reason: str,
) -> None:
    case = _release_case(tmp_path, monkeypatch)

    assert _release(case, _lsof_says(opened, detail)) == 0

    _assert_kept(case, capsys.readouterr().out, reason)


def test_release_keeps_a_clone_whose_writer_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    case = _release_case(tmp_path, monkeypatch)

    with case.lock.open("rb") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        assert _release(case) == 0

    _assert_kept(case, capsys.readouterr().out, "writer lock is held")


@pytest.mark.parametrize(
    "change",
    [_touch_later, _add_sqlite_file("-journal"), _replace_lock, _add_hard_link],
    ids=["mtime", "journal", "lock", "hard-link"],
)
def test_release_keeps_a_clone_that_changes_just_before_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: Callable[[_ReleaseCase], None],
) -> None:
    case = _release_case(tmp_path, monkeypatch)

    def change_during_probe(
        paths: Sequence[Path], _output_dir: Path
    ) -> dict[Path, tuple[bool | None, str | None]]:
        change(case)
        return {path: (False, None) for path in paths}

    assert _release(case, change_during_probe) == 0

    _assert_kept(case, capsys.readouterr().out, "changed while being checked")


def test_release_keep_option_only_marks_the_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    case = _release_case(tmp_path, monkeypatch)

    def unexpected_probe(
        _paths: Sequence[Path], _output_dir: Path
    ) -> dict[Path, tuple[bool | None, str | None]]:
        raise AssertionError("--keep must not probe")

    monkeypatch.setattr(guard, "lsof_status", unexpected_probe)

    code = guard.main(["release", "--clone", str(case.clone), "--holder", "task-code", "--keep"])

    assert code == 0
    assert case.clone.is_file() and case.lock.is_file() and case.holder.is_file()
    output = capsys.readouterr().out
    assert output.splitlines()[0] == "RELEASED; files were not deleted."
    assert output.count("msa_delete.py") == 3 and "KEPT" not in output


def test_second_release_never_removes_what_later_sits_at_the_same_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    case = _release_case(tmp_path, monkeypatch)
    assert _release(case) == 0

    assert _release(case) == 2
    assert "an earlier release may have removed it" in capsys.readouterr().err

    shutil.copy2(case.source, case.clone)
    assert _release(case) == 2
    assert "holder record cannot be read" in capsys.readouterr().err
    assert case.clone.read_bytes() == case.source.read_bytes()


def test_release_never_removes_a_previously_released_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    case = _release_case(tmp_path, monkeypatch)
    assert _release(case, _lsof_says(True, "4242")) == 0
    capsys.readouterr()

    assert _release(case) == 0

    _assert_kept(case, capsys.readouterr().out, "already released earlier")


def test_release_reports_what_is_left_when_removal_fails_part_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    case = _release_case(tmp_path, monkeypatch)
    real_unlink = Path.unlink

    def refuse_lock(path: Path, missing_ok: bool = False) -> None:
        if path == case.lock:
            raise PermissionError("refused")
        real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse_lock)

    assert _release(case) == 0

    assert not case.clone.exists() and case.lock.exists() and case.holder.exists()
    output = capsys.readouterr().out
    assert "RELEASED; removal stopped part-way." in output
    assert f"KEPT: could not remove {case.lock.name} (refused); already removed: " in output
    assert output.count("msa_delete.py") == 3


def test_release_refuses_an_invalid_holder_record_without_changing_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _release_case(tmp_path, monkeypatch)
    record = json.loads(case.holder.read_text(encoding="utf-8"))
    del record["source_change_counter"]
    case.holder.write_text(json.dumps(record), encoding="utf-8")
    original = case.holder.read_bytes()

    assert _release(case) == 2

    assert case.holder.read_bytes() == original
    assert case.clone.is_file() and case.lock.is_file()


def _fake_birth_times(monkeypatch: pytest.MonkeyPatch) -> dict[int, float]:
    """Give creation times by inode, so these cases also run where stat has none."""
    times: dict[int, float] = {}

    def birth_time(metadata: os.stat_result) -> float | None:
        return times.setdefault(metadata.st_ino, 1_600_000_000.0)

    monkeypatch.setattr(guard, "_birth_time", birth_time)
    return times


def _edit_record(case: _ReleaseCase, change: Callable[[dict[str, Any]], None]) -> None:
    record = json.loads(case.holder.read_text(encoding="utf-8"))
    change(record)
    case.holder.write_text(json.dumps(record), encoding="utf-8")


def _set_lock_birth_time_from_record(
    case: _ReleaseCase, birth_times: dict[int, float], seconds_after_record: float
) -> None:
    record = json.loads(case.holder.read_text(encoding="utf-8"))
    created_at = datetime.fromisoformat(str(record["created_at"]).replace("Z", "+00:00"))
    birth_times[case.lock.stat().st_ino] = created_at.timestamp() + seconds_after_record


def _renumber_device(record: dict[str, Any]) -> None:
    record["writer_lock_identity"]["device"] += 1  # what a reboot does to st_dev


def _as_old_record(record: dict[str, Any]) -> None:
    del record["writer_lock_birthtime"]


@pytest.mark.parametrize(
    ("old_record", "device_changed"),
    [(False, False), (False, True), (True, False), (True, True)],
    ids=[
        "current-same-device",
        "current-rebooted",
        "old-same-device-valid-time",
        "old-rebooted-valid-time",
    ],
)
def test_release_removes_a_clone_with_a_valid_writer_lock_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_record: bool,
    device_changed: bool,
) -> None:
    birth_times = _fake_birth_times(monkeypatch)
    case = _release_case(tmp_path, monkeypatch)
    if device_changed:
        _edit_record(case, _renumber_device)
    if old_record:
        _edit_record(case, _as_old_record)
        _set_lock_birth_time_from_record(case, birth_times, 1.0)

    assert _release(case) == 0

    assert not any(os.path.lexists(path) for path in (case.clone, case.lock, case.holder))


@pytest.mark.parametrize("old_record", [False, True], ids=["current", "old"])
@pytest.mark.parametrize("device_changed", [False, True], ids=["same-boot", "rebooted"])
def test_release_keeps_a_clone_whose_writer_lock_is_another_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    device_changed: bool,
    old_record: bool,
) -> None:
    _fake_birth_times(monkeypatch)
    case = _release_case(tmp_path, monkeypatch)
    if device_changed:
        _edit_record(case, _renumber_device)
    if old_record:
        _edit_record(case, _as_old_record)
    _replace_lock(case)

    assert _release(case) == 0

    _assert_kept(case, capsys.readouterr().out, "writer lock was replaced")


@pytest.mark.parametrize(
    ("old_record", "device_changed", "seconds_later"),
    [
        (False, False, 1.0),
        (False, True, 1.0),
        (True, False, 3600.0),
        (True, True, 3600.0),
        (True, False, -3600.0),
        (True, True, -3600.0),
    ],
    ids=[
        "current",
        "current-rebooted",
        "old-same-device-made-later",
        "old-rebooted-made-later",
        "old-same-device-made-earlier",
        "old-rebooted-made-earlier",
    ],
)
def test_release_keeps_a_rebuilt_writer_lock_that_reuses_the_inode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    old_record: bool,
    device_changed: bool,
    seconds_later: float,
) -> None:
    birth_times = _fake_birth_times(monkeypatch)
    case = _release_case(tmp_path, monkeypatch)
    if device_changed:
        _edit_record(case, _renumber_device)
    if old_record:
        _edit_record(case, _as_old_record)
    _set_lock_birth_time_from_record(case, birth_times, seconds_later)

    assert _release(case) == 0

    _assert_kept(case, capsys.readouterr().out, "writer lock was replaced")


def test_release_without_creation_times_keeps_a_clone_after_a_device_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_birth_time(_metadata: os.stat_result) -> float | None:
        return None

    monkeypatch.setattr(guard, "_birth_time", no_birth_time)
    case = _release_case(tmp_path, monkeypatch)
    _edit_record(case, _renumber_device)

    assert _release(case) == 0

    _assert_kept(case, capsys.readouterr().out, "writer lock was replaced")


def test_release_without_creation_times_removes_a_clone_with_matching_device_and_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_birth_time(_metadata: os.stat_result) -> float | None:
        return None

    monkeypatch.setattr(guard, "_birth_time", no_birth_time)
    case = _release_case(tmp_path, monkeypatch)

    assert _release(case) == 0

    assert not any(os.path.lexists(path) for path in (case.clone, case.lock, case.holder))


def test_release_keeps_a_clone_when_record_and_filesystem_lack_birth_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_birth_times(monkeypatch)
    case = _release_case(tmp_path, monkeypatch)
    _edit_record(case, lambda record: record.__setitem__("writer_lock_birthtime", None))
    _edit_record(case, _renumber_device)

    def no_birth_time(_metadata: os.stat_result) -> float | None:
        return None

    monkeypatch.setattr(guard, "_birth_time", no_birth_time)

    assert _release(case) == 0

    _assert_kept(case, capsys.readouterr().out, "writer lock was replaced")


@pytest.mark.skipif(sys.platform != "darwin", reason="stat has no creation time here")
def test_release_after_a_device_change_uses_the_real_creation_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _release_case(tmp_path, monkeypatch)
    birth_time = guard._birth_time(case.lock.stat())  # pyright: ignore[reportPrivateUsage]
    assert birth_time is not None
    record = json.loads(case.holder.read_text(encoding="utf-8"))
    assert record["writer_lock_birthtime"] == birth_time
    _edit_record(case, _renumber_device)
    _edit_record(case, _as_old_record)

    assert _release(case) == 0

    assert not any(os.path.lexists(path) for path in (case.clone, case.lock, case.holder))


@pytest.mark.skipif(shutil.which("lsof") is None, reason="lsof is not installed")
def test_release_with_real_lsof_keeps_an_open_clone_and_removes_a_closed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    opened_case = _release_case(tmp_path / "opened", monkeypatch)
    script = "import sys; f = open(sys.argv[1], 'rb'); print('ready', flush=True); sys.stdin.read()"
    with subprocess.Popen(
        [sys.executable, "-B", "-c", script, str(opened_case.clone)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder_process:
        assert holder_process.stdout is not None and holder_process.stdin is not None
        assert holder_process.stdout.readline() == "ready\n"
        code = guard._release_cli(opened_case.clone, "task-code")  # pyright: ignore[reportPrivateUsage]
        holder_process.stdin.close()

    assert code == 0
    _assert_kept(opened_case, capsys.readouterr().out, f"is open in process {holder_process.pid}")

    closed_case = _release_case(tmp_path / "closed", monkeypatch)
    assert guard._release_cli(closed_case.clone, "task-code") == 0  # pyright: ignore[reportPrivateUsage]
    assert list(closed_case.clone.parent.iterdir()) == []


@pytest.mark.parametrize("busy", [False, True])
def test_holder_batch_requires_clear_low_level_and_sentinel_for_every_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, busy: bool
) -> None:
    _, scratch = _scratch_project(tmp_path, monkeypatch)
    source = tmp_path / "source.sqlite3"
    _make_database(source)
    paths: list[Path] = []
    for index in range(3):
        clone = scratch / f"test {index}.sqlite3"
        sidecar = _write_holder_clone(
            source, clone, holder=f"batch-{index}", pid=808, released=True
        )
        paths.extend([clone, sidecar])
    probes: list[list[str]] = []
    sentinel: list[Path] = []

    def low(args: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        probes.append(args)
        return subprocess.CompletedProcess(args, 0 if busy else 1, "open" if busy else "", "")

    def observe(
        files: Sequence[Path], _root: Path
    ) -> dict[Path, tuple[bool | None, str | None]]:
        sentinel.extend(files)
        return {f: (f == paths[-1], None) for f in files}

    def test_lsof(_name: str) -> str:
        return "/test/lsof"

    monkeypatch.setattr(guard.shutil, "which", test_lsof)
    monkeypatch.setattr(guard.subprocess, "run", low)
    report = guard.scan_holders(scratch, lsof_status_checker=observe, now=_TEST_NOW)
    assert probes == [["/test/lsof", "-nPw", "--", *map(str, paths)]]
    assert sentinel == ([] if busy else paths)
    assert report["delete_list"] == ([] if busy else sorted(map(str, paths[:-2])))
    assert all(asset.exists() for asset in paths)


def _formal_db_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, rows: int = 1
) -> tuple[Path, Path, Path, Path]:
    project_root, scratch_dir = _scratch_project(tmp_path, monkeypatch)
    formal_dir = project_root / "data" / "databases"
    formal_dir.mkdir(parents=True, exist_ok=True)
    formal_db = formal_dir / "replay-backfill.sqlite3"
    with sqlite3.connect(formal_db) as connection:
        connection.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
        connection.executemany(
            "INSERT INTO sample (value) VALUES (?)",
            [(f"synthetic row {index:04d} " + ("x" * 120),) for index in range(rows)],
        )
    changelog_path = formal_dir / "MERGE_CHANGELOG.jsonl"
    return project_root, scratch_dir, formal_db, changelog_path


def _real_format_merge_changelog_entry(
    target: Path, after_sha256: str, *, task_id: str = "synthetic-import"
) -> dict[str, Any]:
    return {
        "activated_cohorts": 8,
        "activation_skipped_cohorts": 1437,
        "added_rows": {"replay_backfill_cells": 10},
        "after_sha256": after_sha256,
        "authorization": "interactive terminal confirmation",
        "backup": str(target.parent / "backups" / "replay-backfill.sqlite3.bak.sqlite3"),
        "backup_kind": "apfs_clone",
        "before_sha256": "1" * 64,
        "counts": {"added_total": 10, "schema_version": 2},
        "manifest": str(target.parent / "stage" / "MERGE_PENDING.json"),
        "manifest_sha256": "2" * 64,
        "manifest_size": 1234,
        "multi_version_cohorts_not_activated": 230,
        "operation": "merge_and_activate_single_version_cohorts",
        "overlap_summary": "no overlapping cell keys",
        "run_ids": ["3" * 64],
        "skipped_rows": {"replay_backfill_cells": 0},
        "source_parity_allowed": [],
        "source_parity_skipped": [],
        "stage": str(target.parent / "stage" / "stage.sqlite3"),
        "stage_sha256": "4" * 64,
        "stage_size": 5678,
        "target": str(target.resolve(strict=True)),
        "task_id": task_id,
        "time_utc": "2026-12-28T14:59:27.673877+00:00",
    }


def _spy_quick_check(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real_connect = sqlite3.connect

    class _SpyConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = ()) -> sqlite3.Cursor:
            if "quick_check" in sql.casefold():
                calls.append(sql)
            return super().execute(sql, parameters)

    def _connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        kwargs.setdefault("factory", _SpyConnection)
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(guard.sqlite3, "connect", _connect)
    return calls


def _spy_sha256_file(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    hashed: list[Path] = []
    real_sha256_file = guard._sha256_file  # pyright: ignore[reportPrivateUsage]

    def _wrapped(path: Path) -> str:
        hashed.append(path)
        return real_sha256_file(path)

    monkeypatch.setattr(guard, "_sha256_file", _wrapped)
    return hashed


def _concurrent_post_import_worker(
    source: Path,
    scratch_dir: Path,
    dest: Path,
    verification_dir: Path,
    barrier: Any,
    results: Any,
    hash_counter: Any,
    expected_rows: int,
) -> None:
    real_sha256_file = guard._sha256_file  # pyright: ignore[reportPrivateUsage]

    def _counting_sha256(path: Path) -> str:
        with hash_counter.get_lock():
            hash_counter.value += 1
        return real_sha256_file(path)

    guard._sha256_file = _counting_sha256  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]
    barrier.wait(timeout=10)
    try:
        result = guard._persistent_apfs_clone(  # pyright: ignore[reportPrivateUsage]
            source,
            dest,
            holder="cvr1-concurrent-test",
            purpose="k6",
            clone_file=_copy_clone,
            verification_dir=verification_dir,
        )
        with sqlite3.connect(f"{dest.as_uri()}?mode=ro&immutable=1", uri=True) as conn:
            row_count = int(conn.execute("SELECT COUNT(*) FROM sample").fetchone()[0])
        assert row_count == expected_rows
        results.put((result["verification_mode"], row_count))
    finally:
        guard._sha256_file = real_sha256_file  # type: ignore[assignment]  # pyright: ignore[reportPrivateUsage]


def test_post_import_changelog_reuses_real_format_and_propagates_to_subsequent_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir, formal_db, changelog_path = _formal_db_fixture(
        tmp_path, monkeypatch
    )
    _allow_space(monkeypatch, free_bytes=10 * 1024**3)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)
    source_sha = _sha256(formal_db)
    changelog_entry = _real_format_merge_changelog_entry(
        formal_db, source_sha, task_id="ehl2-eight-layout-gaps"
    )
    changelog_path.write_text(json.dumps(changelog_entry) + "\n", encoding="utf-8")

    quick_checks = _spy_quick_check(monkeypatch)
    hashed_paths = _spy_sha256_file(monkeypatch)
    first_dest = scratch_dir / "first.sqlite3"
    first = guard._persistent_apfs_clone(  # pyright: ignore[reportPrivateUsage]
        formal_db,
        first_dest,
        holder="cvr1-test",
        purpose="first",
        clone_file=_copy_clone,
    )
    assert first["verification_mode"] == "REUSED_IMPORT_CHECK"
    assert first["verification_skipped_checks"] == ["clone_sha256", "quick_check"]
    assert first["verification_clone_proof"] == "same_physical_blocks"
    assert quick_checks == []
    assert hashed_paths == [formal_db]
    expected_summary = {
        "changelog_path": str(changelog_path.resolve(strict=True)),
        "entry_index": 1,
        "operation": "merge_and_activate_single_version_cohorts",
        "time_utc": changelog_entry["time_utc"],
        "after_sha256": source_sha,
        "integrity_check": "post_write_integrity_check",
        "task_id": "ehl2-eight-layout-gaps",
    }
    assert first["verification_changelog_record"] == expected_summary

    holder = json.loads(Path(f"{first_dest}.holder.json").read_text(encoding="utf-8"))
    assert holder["verification_mode"] == "REUSED_IMPORT_CHECK"
    assert holder["verification_skipped_checks"] == ["clone_sha256", "quick_check"]
    assert holder["verification_clone_proof"] == "same_physical_blocks"
    assert holder["verification_changelog_record"] == expected_summary

    cache_path = next((project_root / ".task-data/_scratch/clone-source-verified").glob("*.json"))
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cache["quick_check"] == "skipped"
    assert cache["integrity_check"] == "ok"
    assert cache["skipped_checks"] == ["clone_sha256", "quick_check"]
    assert cache["clone_proof"] == "same_physical_blocks"
    assert cache["import_changelog_record"] == expected_summary
    assert cache["record_sha256"] == guard._source_verification_digest(cache)  # pyright: ignore[reportPrivateUsage]

    hashed_paths.clear()
    second_dest = scratch_dir / "second.sqlite3"
    second = guard._persistent_apfs_clone(  # pyright: ignore[reportPrivateUsage]
        formal_db,
        second_dest,
        holder="cvr1-test",
        purpose="second",
        clone_file=_copy_clone,
    )
    assert second["verification_mode"] == "REUSED"
    assert second["verification_skipped_checks"] == [
        "source_sha256",
        "clone_sha256",
        "quick_check",
    ]
    assert second["verification_changelog_record"] == expected_summary
    assert hashed_paths == []
    assert quick_checks == []


def test_post_import_changelog_reuses_queue_batch_integrity_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir, formal_db, changelog_path = _formal_db_fixture(tmp_path, monkeypatch)
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)
    source_sha = _sha256(formal_db)
    deferred_entry = _real_format_merge_changelog_entry(formal_db, "a" * 64, task_id="item-1")
    deferred_entry["integrity_check"] = "deferred"
    deferred_entry["foreign_key_check"] = "inserted_rows_only"
    deferred_entry["batch_integrity_check"] = "pending"
    deferred_entry["batch_run_id"] = "batch-1"
    batch_ok_entry = {
        "time_utc": "2026-12-29T02:55:00+00:00",
        "task_id": "batch-1",
        "operation": "import_queue_batch_integrity_check",
        "target": str(formal_db.resolve(strict=True)),
        "before_sha256": source_sha,
        "after_sha256": source_sha,
        "batch_before_sha256": "1" * 64,
        "batch_backup": str(formal_db.parent / "backups" / "batch.sqlite3"),
        "latest_backup": str(formal_db.parent / "backups" / "latest.sqlite3"),
        "integrity_check": "ok",
        "foreign_key_check": "ok",
        "batch_run_id": "batch-1",
        "sources": [str(tmp_path / "stage.sqlite3")],
    }
    changelog_path.write_text(
        json.dumps(deferred_entry) + "\n" + json.dumps(batch_ok_entry) + "\n",
        encoding="utf-8",
    )
    quick_checks = _spy_quick_check(monkeypatch)
    clone = guard.TemporaryApfsReadonlyScratchDbClone(
        formal_db, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with clone:
        assert clone.verification_mode == "REUSED_IMPORT_CHECK"
        assert clone.verification_changelog_record is not None
        assert clone.verification_changelog_record["entry_index"] == 2
        assert clone.verification_changelog_record["operation"] == (
            "import_queue_batch_integrity_check"
        )
        assert clone.verification_changelog_record["batch_run_id"] == "batch-1"
        assert clone.verification_changelog_record["integrity_check"] == "ok"
    assert quick_checks == []


def test_post_import_changelog_falls_back_to_clone_sha256_without_physical_extents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir, formal_db, changelog_path = _formal_db_fixture(tmp_path, monkeypatch)
    _allow_space(monkeypatch)

    def _no_extents(_fd: int, _size: int) -> list[tuple[int, int]]:
        raise OSError("extents unavailable")

    monkeypatch.setattr(guard, "read_file_physical_extents", _no_extents)
    changelog_path.write_text(
        json.dumps(_real_format_merge_changelog_entry(formal_db, _sha256(formal_db))) + "\n",
        encoding="utf-8",
    )
    quick_checks = _spy_quick_check(monkeypatch)
    hashed_paths = _spy_sha256_file(monkeypatch)
    clone = guard.TemporaryApfsReadonlyScratchDbClone(
        formal_db, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with clone:
        assert clone.verification_mode == "REUSED_IMPORT_CHECK"
        assert clone.verification_clone_proof == "clone_sha256"
        assert clone.verification_skipped_checks == ("quick_check",)
    assert quick_checks == []
    assert len(hashed_paths) == 2
    assert hashed_paths[0] == formal_db


def test_post_import_changelog_rejects_corrupted_clone_without_physical_extents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir, formal_db, changelog_path = _formal_db_fixture(tmp_path, monkeypatch)
    _allow_space(monkeypatch)

    def _no_extents(_fd: int, _size: int) -> list[tuple[int, int]]:
        raise OSError("extents unavailable")

    def _corrupt_clone(source_path: Path, destination: Path) -> None:
        shutil.copyfile(source_path, destination)
        with destination.open("r+b") as stream:
            stream.seek(-1, os.SEEK_END)
            last = stream.read(1)
            stream.seek(-1, os.SEEK_END)
            stream.write(bytes([last[0] ^ 1]))

    monkeypatch.setattr(guard, "read_file_physical_extents", _no_extents)
    changelog_path.write_text(
        json.dumps(_real_format_merge_changelog_entry(formal_db, _sha256(formal_db))) + "\n",
        encoding="utf-8",
    )
    clone = guard.TemporaryApfsReadonlyScratchDbClone(
        formal_db, scratch_dir, min_reserve_bytes=1, clone_file=_corrupt_clone
    )
    with pytest.raises(ValueError, match="SHA-256 mismatch"), clone:
        pytest.fail("corrupted clone must be rejected")


def test_post_import_changelog_full_verify_always_runs_quick_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir, formal_db, changelog_path = _formal_db_fixture(
        tmp_path, monkeypatch
    )
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)
    changelog_path.write_text(
        json.dumps(_real_format_merge_changelog_entry(formal_db, _sha256(formal_db))) + "\n",
        encoding="utf-8",
    )
    quick_checks = _spy_quick_check(monkeypatch)
    clone = guard.TemporaryApfsReadonlyScratchDbClone(
        formal_db, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone, full_verify=True
    )
    with clone:
        assert clone.verification_mode == "FULL"
        assert clone.verification_skipped_checks == ()
        assert clone.verification_changelog_record is None
    assert len(quick_checks) == 1
    cache_path = next((project_root / ".task-data/_scratch/clone-source-verified").glob("*.json"))
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cache["quick_check"] == "ok"


@pytest.mark.parametrize(
    "case",
    [
        "hash_mismatch",
        "deferred",
        "batch_check_failed",
        "pending_batch_marker_scratch",
        "pending_batch_marker_sidecar",
        "rollback_record",
        "restore_operation",
        "unknown_operation",
        "plain_merge_missing_operation",
        "activate_only_operation",
        "truncated_no_newline",
        "truncated_json",
        "duplicate_json_keys",
        "non_formal_source_tmp",
        "non_formal_source_backup",
    ],
)
def test_post_import_changelog_counterexamples_fall_back_to_full_verify(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    project_root, scratch_dir, formal_db, changelog_path = _formal_db_fixture(
        tmp_path, monkeypatch
    )
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)
    source = formal_db
    source_sha = _sha256(source)
    entry = _real_format_merge_changelog_entry(source, source_sha)

    if case == "hash_mismatch":
        entry["after_sha256"] = "0" * 64
        changelog_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    elif case == "deferred":
        entry["integrity_check"] = "deferred"
        entry["foreign_key_check"] = "inserted_rows_only"
        entry["batch_integrity_check"] = "pending"
        changelog_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    elif case == "batch_check_failed":
        failed = {
            "time_utc": "2026-12-29T02:55:00+00:00",
            "operation": "import_queue_batch_integrity_check",
            "target": str(source.resolve(strict=True)),
            "before_sha256": source_sha,
            "after_sha256": source_sha,
            "integrity_check": "failed",
            "foreign_key_check": "failed",
        }
        changelog_path.write_text(json.dumps(failed) + "\n", encoding="utf-8")
    elif case == "pending_batch_marker_scratch":
        changelog_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
        marker_dir = project_root / ".task-data" / "_scratch" / "msa-merge-batch-integrity"
        marker_dir.mkdir(parents=True, exist_ok=True)
        (marker_dir / f".{source.name}.pending-batch-check.json").write_text(
            '{"status":"PENDING_BATCH_CHECK"}\n', encoding="utf-8"
        )
    elif case == "pending_batch_marker_sidecar":
        changelog_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
        (source.parent / f".{source.name}.pending-batch-check.json").write_text(
            '{"status":"PENDING_BATCH_CHECK"}\n', encoding="utf-8"
        )
    elif case == "rollback_record":
        rollback = {
            "time_utc": "2026-12-29T02:55:00+00:00",
            "operation": "import_queue_batch_rollback",
            "target": str(source.resolve(strict=True)),
            "before_sha256": "9" * 64,
            "after_sha256": source_sha,
            "restored_from_backup": str(source.parent / "backups" / "backup.sqlite3"),
            "integrity_check": "failed",
        }
        changelog_path.write_text(json.dumps(rollback) + "\n", encoding="utf-8")
    elif case == "restore_operation":
        entry["operation"] = "restore_backup"
        entry["restored_from_backup"] = str(source.parent / "backups" / "backup.sqlite3")
        changelog_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    elif case == "unknown_operation":
        entry["operation"] = "unknown_operation"
        changelog_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    elif case == "plain_merge_missing_operation":
        entry.pop("operation", None)
        changelog_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    elif case == "activate_only_operation":
        entry["operation"] = "activate_single_version_cohorts"
        changelog_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    elif case == "truncated_no_newline":
        changelog_path.write_text(json.dumps(entry), encoding="utf-8")
    elif case == "truncated_json":
        changelog_path.write_text('{"operation": "merge_and_activate', encoding="utf-8")
    elif case == "duplicate_json_keys":
        raw = json.dumps(entry)
        raw = raw[:-1] + f', "after_sha256": "{source_sha}"}}'
        changelog_path.write_text(raw + "\n", encoding="utf-8")
    elif case in {"non_formal_source_tmp", "non_formal_source_backup"}:
        if case == "non_formal_source_tmp":
            source = tmp_path / "other" / "replay-backfill.sqlite3"
        else:
            source = project_root / "data" / "databases" / "backups" / "replay-backfill.sqlite3"
        _make_database(source)
        other_log = source.parent / "MERGE_CHANGELOG.jsonl"
        other_log.write_text(
            json.dumps(_real_format_merge_changelog_entry(source, _sha256(source))) + "\n",
            encoding="utf-8",
        )
    else:  # pragma: no cover
        raise AssertionError(case)

    quick_checks = _spy_quick_check(monkeypatch)
    clone = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with clone:
        assert clone.verification_mode == "FULL", f"case {case} must fall back to FULL"
        assert clone.verification_skipped_checks == ()
        assert clone.verification_changelog_record is None
    assert len(quick_checks) == 1, f"case {case} must actually run PRAGMA quick_check"


def test_post_import_changelog_corrupted_page_and_hash_mismatch_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir, formal_db, changelog_path = _formal_db_fixture(
        tmp_path, monkeypatch, rows=200
    )
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)
    original_sha = _sha256(formal_db)
    changelog_path.write_text(
        json.dumps(_real_format_merge_changelog_entry(formal_db, original_sha)) + "\n",
        encoding="utf-8",
    )
    # Corrupt page 2 (bytes 4096..8192) while keeping the 100-byte SQLite header intact.
    content = bytearray(formal_db.read_bytes())
    assert len(content) >= 16384
    for offset in range(4096, 8192):
        content[offset] ^= 0xFF
    formal_db.write_bytes(content)
    assert _sha256(formal_db) != original_sha

    clone = guard.TemporaryApfsReadonlyScratchDbClone(
        formal_db, scratch_dir, min_reserve_bytes=1, clone_file=_copy_clone
    )
    with pytest.raises(ValueError, match="quick_check"), clone:
        pytest.fail("corrupted database must fail full verification")
    assert clone.clone_path is not None
    assert not clone.clone_path.exists()
    cache_dir = project_root / ".task-data/_scratch/clone-source-verified"
    assert list(cache_dir.glob("*.json")) == []


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(), reason="fork required")
def test_post_import_changelog_two_concurrent_processes_verify_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir, formal_db, changelog_path = _formal_db_fixture(
        tmp_path, monkeypatch, rows=5
    )
    _allow_space(monkeypatch, free_bytes=10 * 1024**3)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)
    changelog_path.write_text(
        json.dumps(_real_format_merge_changelog_entry(formal_db, _sha256(formal_db))) + "\n",
        encoding="utf-8",
    )
    verification_dir = scratch_dir / "custom-verify"
    verification_dir.mkdir()
    context = multiprocessing.get_context("fork")
    barrier = context.Barrier(2)
    results = context.Queue()
    hash_counter = context.Value("i", 0)
    dests = [scratch_dir / "p1.sqlite3", scratch_dir / "p2.sqlite3"]
    workers = [
        context.Process(
            target=_concurrent_post_import_worker,
            args=(
                formal_db,
                scratch_dir,
                dest,
                verification_dir,
                barrier,
                results,
                hash_counter,
                5,
            ),
        )
        for dest in dests
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)
        assert worker.exitcode == 0
    outcomes = [results.get(timeout=2) for _ in workers]
    assert sorted(mode for mode, _ in outcomes) == ["REUSED", "REUSED_IMPORT_CHECK"]
    assert all(count == 5 for _, count in outcomes)
    assert hash_counter.value == 1
    assert all(dest.is_file() for dest in dests)


def test_verification_dir_override_writes_outside_default_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root, scratch_dir, formal_db, changelog_path = _formal_db_fixture(
        tmp_path, monkeypatch
    )
    _allow_space(monkeypatch)
    monkeypatch.setattr(guard, "read_file_physical_extents", _synthetic_extent_reader)
    changelog_path.write_text(
        json.dumps(_real_format_merge_changelog_entry(formal_db, _sha256(formal_db))) + "\n",
        encoding="utf-8",
    )
    custom_dir = scratch_dir / "isolated-verify"
    custom_dir.mkdir()
    clone = guard.TemporaryApfsReadonlyScratchDbClone(
        formal_db,
        scratch_dir,
        min_reserve_bytes=1,
        clone_file=_copy_clone,
        verification_dir=custom_dir,
    )
    with clone:
        assert clone.verification_mode == "REUSED_IMPORT_CHECK"
    assert len(list(custom_dir.glob("*.json"))) == 1
    default_dir = project_root / ".task-data/_scratch/clone-source-verified"
    assert not default_dir.exists() or list(default_dir.glob("*.json")) == []
