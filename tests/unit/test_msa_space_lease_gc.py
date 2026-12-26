from __future__ import annotations

import datetime as dt
import io
import json
import os
from pathlib import Path
from typing import cast

import pytest
import tools.msa_space_lease_gc as gc

FIXED_NOW = dt.datetime(2026, 12, 26, 20, 0, 0, tzinfo=gc.TAIPEI)


class _TtyStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


def _write_lease(
    root: Path,
    code: str,
    *,
    need_gib: float = 1.0,
    pid: int | None = None,
    created_at: str = "2026-12-20T00:00:00+08:00",
    expires_at: str = "2026-12-27T00:00:00+08:00",
    paths: list[str] | None = None,
    filename: str | None = None,
) -> Path:
    payload: dict[str, object] = {
        "code": code,
        "need_gib": need_gib,
        "pid": pid,
        "created_at": created_at,
        "expires_at": expires_at,
    }
    if paths is not None:
        payload["paths"] = paths
    target = root / (filename or f"{code}.json")
    target.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    return target


def _write_sized_dir(path: Path, size_bytes: int) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "payload.bin").write_bytes(b"x" * size_bytes)
    return path


@pytest.fixture(autouse=True)
def fix_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gc, "_now_taipei", lambda: FIXED_NOW)


def test_preview_classifies_leases_and_flags_leftover_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "leases"
    root.mkdir()
    big_dir = _write_sized_dir(tmp_path / "big-leftover", 2 * gc.MIB)
    small_dir = _write_sized_dir(tmp_path / "small-leftover", 100 * 1024)
    active_dir = _write_sized_dir(tmp_path / "active-dir", 2 * gc.MIB)

    _write_lease(
        root,
        "active-none",
        pid=None,
        expires_at="2026-12-27T00:00:00+08:00",
        paths=[str(active_dir)],
    )
    _write_lease(
        root,
        "active-alive",
        pid=12345,
        expires_at="2026-12-27T00:00:00+08:00",
    )
    _write_lease(
        root,
        "expired-big",
        pid=None,
        expires_at="2026-12-25T00:00:00+08:00",
        paths=[str(big_dir)],
    )
    _write_lease(
        root,
        "pid-gone-small",
        pid=99999,
        expires_at="2026-12-27T00:00:00+08:00",
        paths=[str(small_dir)],
    )
    # Waiter records must be ignored completely.
    (root / ".msa-wait-ignored-1-1.json").write_text('{"state":"WAITING"}\n', encoding="utf-8")

    # Duplicate-key JSON and malformed JSON must be skipped conservatively.
    (root / "dup-keys.json").write_text(
        '{"code":"dup-keys","code":"dup-keys","need_gib":1,"pid":null,'
        '"created_at":"2026-12-20T00:00:00+08:00","expires_at":"2026-12-21T00:00:00+08:00"}\n',
        encoding="utf-8",
    )
    (root / "corrupt.json").write_text("{not valid json", encoding="utf-8")

    # Make PID checks deterministic without relying on real OS PIDs.
    def fake_kill(pid: int, sig: int) -> None:
        assert sig == 0
        if pid == 99999:
            raise ProcessLookupError(pid)

    monkeypatch.setattr(os, "kill", fake_kill)

    rc = gc.main(["--root", str(root), "--min-leftover-mib", "1", "--json"])
    assert rc == 0

    data = cast(dict[str, object], json.loads(capsys.readouterr().out))
    assert data["schema_version"] == 1
    assert data["mode"] == "preview"
    assert data["execution"] is None
    summary = cast(dict[str, int | float], data["summary"])
    assert summary["total_files"] == 6
    assert summary["releasable_count"] == 2
    assert summary["releasable_expired_count"] == 1
    assert summary["releasable_pid_gone_count"] == 1
    assert summary["active_keep_count"] == 2
    assert summary["invalid_json_count"] == 2
    assert summary["leftover_dir_count"] == 1

    leases = cast(list[dict[str, object]], data["leases"])
    by_file = {str(item["file"]): str(item["status"]) for item in leases}
    assert by_file == {
        "active-alive.json": "ACTIVE_KEEP",
        "active-none.json": "ACTIVE_KEEP",
        "corrupt.json": "INVALID_JSON",
        "dup-keys.json": "INVALID_JSON",
        "expired-big.json": "RELEASABLE_EXPIRED",
        "pid-gone-small.json": "RELEASABLE_PID_GONE",
    }

    leftover_dirs = cast(list[dict[str, object]], data["leftover_dirs"])
    assert len(leftover_dirs) == 1
    assert leftover_dirs[0]["status"] == "LEFTOVER_DIR_FOR_REVIEW"
    assert leftover_dirs[0]["path"] == str(big_dir.resolve())
    assert leftover_dirs[0]["lease_codes"] == ["expired-big"]
    assert cast(int, leftover_dirs[0]["bytes"]) >= gc.MIB

    # Default preview must never remove lease files or data directories.
    assert (root / "expired-big.json").exists()
    assert (root / "pid-gone-small.json").exists()
    assert (root / "dup-keys.json").exists()
    assert (root / "corrupt.json").exists()
    assert (big_dir / "payload.bin").exists()
    assert isinstance(data["owner_command"], str)
    assert "--execute" in data["owner_command"]


def test_invalid_json_variants_are_conservatively_skipped(tmp_path: Path) -> None:
    root = tmp_path / "leases"
    root.mkdir()
    _write_lease(root, "mismatch", filename="other-name.json")
    (root / "nan-value.json").write_text(
        '{"code":"nan-value","need_gib":NaN,"pid":null,'
        '"created_at":"2026-12-20T00:00:00+08:00","expires_at":"2026-12-21T00:00:00+08:00"}\n',
        encoding="utf-8",
    )
    target = _write_lease(root, "real-target", expires_at="2026-12-21T00:00:00+08:00")
    symlink_entry = root / "link.json"
    symlink_entry.symlink_to(target)

    entries, leftover_dirs = gc._scan(root, min_leftover_mib=50.0, now=FIXED_NOW)  # pyright: ignore[reportPrivateUsage]
    by_file = {entry.file: entry.status for entry in entries}
    assert by_file["other-name.json"] == "INVALID_JSON"
    assert by_file["nan-value.json"] == "INVALID_JSON"
    assert by_file["link.json"] == "INVALID_JSON"
    assert by_file["real-target.json"] == "RELEASABLE_EXPIRED"
    assert leftover_dirs == []


def test_execute_rejects_non_interactive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "leases"
    root.mkdir()
    expired = _write_lease(root, "expired-one", expires_at="2026-12-25T00:00:00+08:00")
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    monkeypatch.setattr("sys.stdout", io.StringIO())

    rc = gc.main(["--root", str(root), "--execute"])
    assert rc == 2
    assert "interactive" in capsys.readouterr().err
    assert expired.exists()


@pytest.mark.parametrize("answer", ["Y\n", "yes\n", "n\n", "\n"])
def test_execute_rejects_non_lowercase_y(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    root = tmp_path / "leases"
    root.mkdir()
    expired = _write_lease(root, "expired-one", expires_at="2026-12-25T00:00:00+08:00")
    monkeypatch.setattr("sys.stdin", _TtyStringIO(answer))
    monkeypatch.setattr("sys.stdout", _TtyStringIO())

    rc = gc.main(["--root", str(root), "--execute"])
    assert rc == 2
    assert expired.exists()


def test_execute_releases_only_releasable_leases_and_preserves_data_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "leases"
    root.mkdir()
    data_dir = _write_sized_dir(tmp_path / "expired-data", 2 * gc.MIB)
    active = _write_lease(root, "active-one", pid=None, expires_at="2026-12-28T00:00:00+08:00")
    expired = _write_lease(
        root,
        "expired-one",
        pid=None,
        expires_at="2026-12-25T00:00:00+08:00",
        paths=[str(data_dir)],
    )
    pid_gone = _write_lease(
        root,
        "pid-gone-one",
        pid=88888,
        expires_at="2026-12-28T00:00:00+08:00",
    )
    corrupt = root / "corrupt.json"
    corrupt.write_text('{"code":"corrupt","code":"dup"}\n', encoding="utf-8")

    def fake_kill(pid: int, sig: int) -> None:
        assert sig == 0
        if pid == 88888:
            raise ProcessLookupError(pid)

    stdout = _TtyStringIO()
    monkeypatch.setattr(os, "kill", fake_kill)
    monkeypatch.setattr("sys.stdin", _TtyStringIO("y\n"))
    monkeypatch.setattr("sys.stdout", stdout)

    rc = gc.main(["--root", str(root), "--min-leftover-mib", "1", "--execute", "--json"])
    assert rc == 0

    data = cast(dict[str, object], json.loads(stdout.getvalue()))
    assert data["mode"] == "execute"
    summary = cast(dict[str, int | float], data["summary"])
    assert summary["released_count"] == 2
    assert summary["skipped_count"] == 0

    assert not expired.exists()
    assert not pid_gone.exists()
    assert active.exists()
    assert corrupt.exists()
    assert (data_dir / "payload.bin").exists()


def test_execute_rechecks_and_skips_lease_that_became_active_after_confirm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "leases"
    root.mkdir()
    flip_lease = _write_lease(root, "flip", pid=None, expires_at="2026-12-25T00:00:00+08:00")
    still_expired = _write_lease(
        root, "still-expired", pid=None, expires_at="2026-12-25T00:00:00+08:00"
    )

    def confirm_and_renew(prompt: str, *, stdin: object, output: object) -> str:
        del prompt, stdin, output
        # Simulate another process renewing ``flip`` after the user confirms.
        _write_lease(root, "flip", pid=None, expires_at="2026-12-30T00:00:00+08:00")
        return "y"

    stdout = _TtyStringIO()
    monkeypatch.setattr("sys.stdin", _TtyStringIO("y\n"))
    monkeypatch.setattr("sys.stdout", stdout)
    monkeypatch.setattr(gc, "_read_confirmation", confirm_and_renew)

    rc = gc.main(["--root", str(root), "--execute", "--json"])
    assert rc == 0

    data = cast(dict[str, object], json.loads(stdout.getvalue()))
    execution = cast(dict[str, object], data["execution"])
    results = cast(list[dict[str, object]], execution["results"])
    by_file = {str(row["file"]): str(row["action"]) for row in results}
    assert by_file == {
        "flip.json": "SKIPPED_BECAME_ACTIVE",
        "still-expired.json": "RELEASED",
    }
    assert flip_lease.exists()
    assert not still_expired.exists()
