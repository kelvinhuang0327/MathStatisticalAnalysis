# pyright: reportPrivateUsage=false

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tools import msa_merge


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, msa_merge)


def _database(target: Path) -> None:
    with sqlite3.connect(target) as connection:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('before')")


def test_sigterm_restores_target_and_removes_lease(tmp_path: Path) -> None:
    target = tmp_path / "target.sqlite3"
    source = tmp_path / "stage.sqlite3"
    _database(target)
    source.write_bytes(b"stage")
    (tmp_path / "MERGE_PENDING.json").write_text("{}")
    before = hashlib.sha256(target.read_bytes()).hexdigest()
    code = r'''
import io, sqlite3, sys, time
from pathlib import Path
from types import SimpleNamespace
from tools import msa_merge as m
from lottolab.infrastructure.persistence import replay_backfill_store as store
root, target, source = map(Path, sys.argv[1:])
class Terminal(io.StringIO):
    def isatty(self): return True
sys.stdin = Terminal("y\n")
m.check_main_freshness = lambda *args: 0
m.check_official_tool_version = lambda *args, **kwargs: 0
m.canonical_project_root = lambda: root
m._registered_backfill_database = lambda: target
m.verify_registry = lambda _: SimpleNamespace(status="OK", registry_sha256="same")
m.require_project_database_write_ready = lambda _: None
m._resolve_stage_source = lambda source: source
m._MERGE_TABLES = ("sample",)
m._stage_info = lambda *args: (
    {"task_id":"test", "store_commit":"x", "table_rows":{}, "strategies":[]},
    m.source_database_hash(source), m._sha256(root / "MERGE_PENDING.json"))
m._verify_store_commit = lambda _: None
m._check_target = lambda *args, **kwargs: None
# This test uses non-database bytes to exercise signal recovery after the write starts.
m._inspect_source_rank = lambda _: (m.StageRank(("BIG_LOTTO", "test", "v1"), True, 1, (), ()),)
# The stage here is not a database, so give the space gate fixed counts and disk figures.
m.estimate_stage = lambda source, target, *, floor_bytes: m.estimate_space(
    source.stat().st_size, 1, 1, floor_bytes=floor_bytes)
from tools import msa_space_lease
msa_space_lease._read_available_bytes = lambda: 1 << 50
msa_space_lease.DEFAULT_ROOT = root / "scratch" / "space-leases"
msa_space_lease._ALLOWED_PATH_ROOTS = (root,)
store.project_database_directory = lambda: root / "data" / "databases"
def interrupted_write(*args, **kwargs):
    with sqlite3.connect(target) as connection:
        connection.execute("PRAGMA cache_size=10")
        connection.execute("BEGIN IMMEDIATE")
        for _ in range(200):
            connection.execute("INSERT INTO sample VALUES (?)", ("x" * 4096,))
        (root / "writing").write_text("ready")
        while True: time.sleep(1)
m._import_stage_from_snapshot = interrupted_write
raise SystemExit(m.main(["--source", str(source)]))
'''
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(tmp_path), str(target), str(source)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert process.stdout is not None
    try:
        deadline = time.monotonic() + 20
        while not (tmp_path / "writing").exists():
            returncode = process.poll()
            if returncode is not None:
                stderr = process.stderr.read() if process.stderr is not None else ""
                pytest.fail(
                    "child exited before writing: "
                    f"returncode={returncode}, stderr={stderr!r}"
                )
            assert time.monotonic() < deadline, "child did not reach the write"
            time.sleep(0.05)
        assert Path(f"{target}-journal").exists()
        assert hashlib.sha256(target.read_bytes()).hexdigest() != before
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=15)
        assert process.returncode == 1
        assert "SIGTERM" in stderr
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=15)
    assert hashlib.sha256(target.read_bytes()).hexdigest() == before
    assert not Path(f"{target}-journal").exists()
    assert not (tmp_path / "data/databases/locks/target.sqlite3.lease.json").exists()
    assert not list((tmp_path / ".task-data/_scratch/space-leases").glob("*.json"))


@pytest.fixture
def recovery_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    target = tmp_path / "target.sqlite3"
    _database(target)
    dbdir = tmp_path / "data" / "databases"
    (dbdir / "locks").mkdir(parents=True)
    (dbdir / "backups").mkdir()
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(msa_merge, "_registered_backfill_database", lambda: target)
    def verify_registry(_root: Path) -> SimpleNamespace:
        return SimpleNamespace(status="OK")

    def check_freshness(_name: str, _args: object = None) -> int:
        return 0

    monkeypatch.setattr(msa_merge, "verify_registry", verify_registry)
    monkeypatch.setattr(msa_merge, "check_main_freshness", check_freshness)
    return target, dbdir


def test_recover_check_reports_journal_lease_log_backup_and_lock_without_writes(
    recovery_case: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    target, dbdir = recovery_case
    journal = Path(f"{target}-journal")
    original_size = target.stat().st_size
    subprocess.run(
        [sys.executable, "-B", "-c", """
import os, sqlite3, sys
connection = sqlite3.connect(sys.argv[1])
connection.execute('PRAGMA cache_size=10')
connection.execute('BEGIN IMMEDIATE')
for _ in range(200):
    connection.execute('INSERT INTO sample VALUES (?)', ('x' * 4096,))
os._exit(0)
""", str(target)],
        check=True,
    )
    assert journal.read_bytes()[:8] == bytes.fromhex("d9d505f920a163d7")
    lease = dbdir / "locks" / f"{target.name}.lease.json"
    lease.write_text(json.dumps({"expected_end_at": "2000-01-01T00:00:00+00:00"}))
    lock = dbdir / "locks" / f"{target.name}.writer.lock"
    lock.touch()
    backup = dbdir / "backups" / f"{target.name}.20261214.test.sqlite3"
    backup.write_bytes(b"backup")
    (dbdir / "MERGE_CHANGELOG.jsonl").write_text(json.dumps({"after_sha256": "abc"}) + "\n")
    before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in
              (target, journal, lease, lock, backup, dbdir / "MERGE_CHANGELOG.jsonl")}
    with lock.open("rb") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert msa_merge.main(["--recover-check"]) == 0
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    output = capsys.readouterr().out
    for expected in ("Journal exists: True", "Journal header valid: True",
                     f"Journal original size: {original_size} bytes", "Lease expired: True",
                     "Writer lock held: True", "after_sha256: abc", str(backup),
                     "6 bytes", "manual only", "SIGKILL"):
        assert expected in output
    assert before == {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in before}


@pytest.mark.parametrize("obstacle", ["journal", "lease"])
def test_merge_entry_blocks_recovery_obstacles(
    obstacle: str, recovery_case: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target, dbdir = recovery_case
    if obstacle == "journal":
        Path(f"{target}-journal").write_bytes(b"hot journal")
    else:
        (dbdir / "locks" / f"{target.name}.lease.json").write_text(
            '{"expected_end_at":"2000-01-01T00:00:00+00:00"}'
        )
    class Terminal:
        def isatty(self) -> bool:
            return True
    monkeypatch.setattr(sys, "stdin", Terminal())
    assert msa_merge.main(["--source", str(target.parent / "unused.sqlite3")]) == 1
    assert "--recover-check" in capsys.readouterr().err


def test_recover_check_handles_missing_and_invalid_evidence(
    recovery_case: tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    target, dbdir = recovery_case
    Path(f"{target}-journal").write_bytes(b"bad")
    (dbdir / "locks" / f"{target.name}.lease.json").write_text("broken")
    assert msa_merge.main(["--recover-check"]) == 0
    output = capsys.readouterr().out
    assert "Journal header valid: False" in output
    assert "Journal original size: unknown" in output
    assert "Lease expired: unknown" in output
    assert "Writer lock held: False (lock file absent)" in output
    assert "Latest backup: unavailable" in output


def test_signal_handlers_are_restored() -> None:
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM)}
    with (
        pytest.raises(msa_merge.MergeInterrupted, match="SIGHUP"),
        msa_merge._interrupt_to_exception(),
    ):
        os.kill(os.getpid(), signal.SIGHUP)
    assert {sig: signal.getsignal(sig) for sig in before} == before
