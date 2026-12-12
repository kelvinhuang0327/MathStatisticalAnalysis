from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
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
        "free_bytes",
        "source_bytes",
        "required_bytes",
        "shortfall_bytes",
    }
    assert payload["allowed"] is expected_allowed
    assert exit_code == expected_code
