from __future__ import annotations

import hashlib
import json
import os
import platform
import plistlib
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path
from typing import NamedTuple

import pytest
from tools import msa_scratch_clone_guard as guard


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


def _copy_clone(source: Path, destination: Path) -> None:
    shutil.copyfile(source, destination)


def _scratch_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    project_root = tmp_path / "project"
    scratch_dir = project_root / ".task-data" / "_scratch" / "clone-tests"
    scratch_dir.mkdir(parents=True)
    monkeypatch.setattr(guard, "_canonical_project_root", lambda: project_root)
    return project_root, scratch_dir


def _allow_space(monkeypatch: pytest.MonkeyPatch, free_bytes: int = 1_000_000) -> None:
    def fake_disk_usage(_path: str | os.PathLike[str]) -> _FakeDiskUsage:
        return _FakeDiskUsage(free_bytes, 0, free_bytes)

    monkeypatch.setattr(
        guard.shutil,
        "disk_usage",
        fake_disk_usage,
    )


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
    assert all(
        not Path(f"{clone_path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")
    )


def test_apfs_readonly_clone_uses_reserve_only_and_removes_its_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, scratch_dir = _scratch_project(tmp_path, monkeypatch)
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
        assert stat.S_IMODE(clone_path.stat().st_mode) == 0o444
        assert clone_context.uri == f"{clone_path.as_uri()}?mode=ro&immutable=1"
        assert _sha256(clone_path) == original_hash
        with sqlite3.connect(clone_context.uri, uri=True) as connection:
            assert connection.execute("SELECT value FROM sample").fetchone() == (
                "synthetic test row",
            )

    assert not clone_path.exists()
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
    with (pytest.raises(ValueError, match="SHA-256 mismatch"), clone_context):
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
