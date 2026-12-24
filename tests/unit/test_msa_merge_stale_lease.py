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
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.unit.test_msa_merge_activation_selection import BOUND, Terminal
from tests.unit.test_msa_merge_lineage_decisions import _connection, _seed_run
from tools import msa_merge

from lottolab.infrastructure.persistence import replay_backfill_store

# The exact shape of the lease left behind by the interrupted activation.
OLD_LEASE = (
    '{"task_id": "activate-single-version-cohorts", "mode": "WRITE", '
    '"started_at": "2026-12-22T12:31:00.000000+00:00", '
    '"expected_end_at": "2026-12-22T13:31:00.000000+00:00", '
    '"authorization_path": "interactive terminal confirmation"}'
)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _database(target: Path) -> None:
    connection = _connection()
    for name in ("alpha", "beta"):
        _seed_run(
            connection, run_id=f"run-{name}", strategy_id=name, strategy_version="v1",
            execution_version="exec",
        )
    connection.commit()
    destination = sqlite3.connect(target)
    try:
        connection.backup(destination)
    finally:
        destination.close()
        connection.close()


class Case:
    def __init__(self, root: Path) -> None:
        self.directory = root / "data" / "databases"
        self.locks = self.directory / "locks"
        self.locks.mkdir(parents=True)
        self.target = self.directory / "replay-backfill.sqlite3"
        _database(self.target)
        self.lease = self.locks / f"{self.target.name}.lease.json"
        self.lease.write_text(OLD_LEASE, encoding="utf-8")
        self.lock = self.locks / f"{self.target.name}.writer.lock"
        self.changelog = self.directory / "MERGE_CHANGELOG.jsonl"
        self.changelog.write_text(
            json.dumps({"after_sha256": "0" * 64, "task_id": "older"}) + "\n"
            + json.dumps({"after_sha256": _sha(self.target), "task_id": "newest"}) + "\n",
            encoding="utf-8",
        )
        self.record = self.directory / "lease-clearance-log.jsonl"


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    value = Case(tmp_path)

    def fresh(*_args: object, **_kwargs: object) -> int:
        return 0

    def registry(_root: Path) -> SimpleNamespace:
        return SimpleNamespace(status="OK", registry_sha256="same")

    def ready(_database: Path) -> None:
        return None

    def bound(*_args: object) -> int:
        return BOUND

    def no_space(_bytes: int) -> int:
        return 0

    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(msa_merge, "_registered_backfill_database", lambda: value.target)
    monkeypatch.setattr(
        replay_backfill_store, "project_database_directory", lambda: value.directory
    )
    monkeypatch.setattr(msa_merge, "check_main_freshness", fresh)
    monkeypatch.setattr(msa_merge, "verify_registry", registry)
    monkeypatch.setattr(msa_merge, "require_project_database_write_ready", ready)
    monkeypatch.setattr(msa_merge, "draw_upper_bound", bound)
    monkeypatch.setattr(msa_merge, "clone_space_requirement", no_space)
    monkeypatch.setattr(msa_merge, "_other_merge_processes", list)
    monkeypatch.setattr("sys.stdin", Terminal())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")
    return value


def _clear(*extra: str) -> int:
    return msa_merge.main(["--clear-stale-lease", *extra])


def test_preview_then_clear_an_old_format_lease_and_activate(
    case: Case, capsys: pytest.CaptureFixture[str]
) -> None:
    database = _sha(case.target)
    changelog = case.changelog.read_bytes()

    assert _clear() == 0
    assert "Preview only; the lease was not changed" in capsys.readouterr().out
    assert case.lease.read_text(encoding="utf-8") == OLD_LEASE
    assert not case.record.exists()

    assert _clear("--execute") == 0

    assert not case.lease.exists()
    assert _sha(case.target) == database
    assert case.changelog.read_bytes() == changelog
    record = json.loads(case.record.read_text(encoding="utf-8").splitlines()[-1])
    assert record["operation"] == "clear_stale_lease"
    assert record["time_utc"]
    assert record["evidence"]["lease_text"] == OLD_LEASE
    assert record["evidence"]["target_sha256"] == database
    assert record["evidence"]["lease_creator"] == "not recorded (old lease format)"
    assert msa_merge.main(["--activate-single-version-cohorts", "--execute"]) == 0
    last = json.loads(case.changelog.read_text(encoding="utf-8").splitlines()[-1])
    assert last["before_sha256"] == database
    assert last["activated_cohorts"] == 2


def test_no_lease_is_reported_and_nothing_is_created(
    case: Case, capsys: pytest.CaptureFixture[str]
) -> None:
    case.lease.unlink()

    assert _clear() == 0

    assert "nothing to clear" in capsys.readouterr().out
    assert not case.lock.exists()


def _journal(case: Case) -> None:
    Path(f"{case.target}-journal").write_bytes(b"journal")


def _wal(case: Case) -> None:
    Path(f"{case.target}-wal").write_bytes(b"wal")


def _shm(case: Case) -> None:
    Path(f"{case.target}-shm").write_bytes(b"shm")


def _other_hash(case: Case) -> None:
    case.changelog.write_text(json.dumps({"after_sha256": "1" * 64}) + "\n", encoding="utf-8")


def _no_changelog(case: Case) -> None:
    case.changelog.unlink()


def _broken(case: Case) -> None:
    case.lease.write_text('{"task_id": "x", "mode":', encoding="utf-8")


def _not_an_object(case: Case) -> None:
    case.lease.write_text("[]", encoding="utf-8")


def _no_expiry(case: Case) -> None:
    case.lease.write_text(
        '{"task_id": "x", "mode": "WRITE", "started_at": "2026-01-01T00:00:00+00:00"}',
        encoding="utf-8",
    )


def _live_creator(case: Case) -> None:
    data = json.loads(OLD_LEASE)
    data["creator_pid"] = os.getpid()
    data["creator_start"] = msa_merge._process_start(os.getpid())
    case.lease.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        (_journal, "SQLite sidecar exists"),
        (_wal, "SQLite sidecar exists"),
        (_shm, "SQLite sidecar exists"),
        (_other_hash, "differs from the last changelog after_sha256"),
        (_no_changelog, "changelog is missing"),
        (_broken, "lease content cannot be parsed"),
        (_not_an_object, "lease content cannot be parsed"),
        (_no_expiry, "lease content cannot be parsed"),
        (_live_creator, "is still running"),
    ],
)
@pytest.mark.parametrize("arguments", [(), ("--execute",)])
def test_refusals_leave_the_lease_untouched(
    case: Case,
    capsys: pytest.CaptureFixture[str],
    damage: Callable[[Case], None],
    reason: str,
    arguments: tuple[str, ...],
) -> None:
    damage(case)
    before = (case.lease.stat().st_ino, case.lease.read_bytes())

    assert _clear(*arguments) == 1

    assert reason in capsys.readouterr().err
    assert (case.lease.stat().st_ino, case.lease.read_bytes()) == before
    assert not case.record.exists()


def test_held_writer_lock_is_refused(case: Case, capsys: pytest.CaptureFixture[str]) -> None:
    with case.lock.open("a+b") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert _clear("--execute") == 1
    assert "writer lock is held" in capsys.readouterr().err
    assert case.lease.read_text(encoding="utf-8") == OLD_LEASE


def test_writer_lock_is_held_during_confirmation(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_second_writer(_prompt: str = "") -> str:
        with case.lock.open("a+b") as stream, pytest.raises(BlockingIOError):
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return "n"

    monkeypatch.setattr("builtins.input", refuse_second_writer)

    assert _clear("--execute") == 1
    assert case.lease.read_text(encoding="utf-8") == OLD_LEASE
    assert not case.record.exists()


def test_symlinked_lease_is_refused(case: Case, capsys: pytest.CaptureFixture[str]) -> None:
    real = case.locks / "elsewhere.json"
    case.lease.rename(real)
    case.lease.symlink_to(real)

    assert _clear("--execute") == 1

    assert "symlinks are refused" in capsys.readouterr().err
    assert case.lease.is_symlink()
    assert real.read_text(encoding="utf-8") == OLD_LEASE


def test_lease_replaced_during_confirmation_is_kept(
    case: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def replace_lease(_prompt: str = "") -> str:
        replacement = case.locks / "replacement.json"
        replacement.write_text(OLD_LEASE, encoding="utf-8")  # same bytes, another file
        os.replace(replacement, case.lease)
        return "y"

    monkeypatch.setattr("builtins.input", replace_lease)

    assert _clear("--execute") == 1

    assert "changed after confirmation" in capsys.readouterr().err
    assert case.lease.read_text(encoding="utf-8") == OLD_LEASE
    assert not case.record.exists()


@pytest.mark.parametrize(
    ("others", "reason"),
    [([4242], "another msa_merge process is running: pid 4242"), (None, "cannot list")],
)
def test_other_or_unlistable_import_processes_are_refused(
    case: Case,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    others: list[int] | None,
    reason: str,
) -> None:
    monkeypatch.setattr(msa_merge, "_other_merge_processes", lambda: others)

    assert _clear("--execute") == 1

    assert reason in capsys.readouterr().err
    assert case.lease.read_text(encoding="utf-8") == OLD_LEASE


def test_noninteractive_execute_is_refused(
    case: Case, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))

    assert _clear("--execute") == 1

    assert "interactive terminal confirmation is required" in capsys.readouterr().err
    assert case.lease.read_text(encoding="utf-8") == OLD_LEASE


def test_new_lease_records_its_creator_and_clears_once_the_creator_is_gone(
    case: Case,
) -> None:
    case.lease.unlink()
    with msa_merge._lease(case.lease, "test"):
        data = json.loads(case.lease.read_text(encoding="utf-8"))
    assert data["creator_pid"] == os.getpid()
    assert data["creator_start"] == msa_merge._process_start(os.getpid())
    assert isinstance(data["creator_start"], int)

    finished = subprocess.Popen([sys.executable, "-c", ""])
    finished.wait(timeout=30)
    data["creator_pid"] = finished.pid
    case.lease.write_text(json.dumps(data), encoding="utf-8")

    assert _clear("--execute") == 0
    assert not case.lease.exists()


CHILD = r"""
import io, sys, time
from pathlib import Path
from tools import msa_merge as m
target, kill_point = Path(sys.argv[1]), sys.argv[2]
class Terminal(io.StringIO):
    def isatty(self): return True
sys.stdin = Terminal("y\n")
m.check_main_freshness = lambda *args: 0
m.canonical_project_root = lambda: target.parent
m.is_project_scratch_database_boundary = lambda *args: True
m._registered_backfill_database = lambda: target.parent / "formal.sqlite3"
m.draw_upper_bound = lambda *args: 115000102
m.clone_space_requirement = lambda *args: 0
def stop_here():
    (target.parent / "reached").write_text("ready")
    while True: time.sleep(1)
if kill_point == "before-write":
    m._backup = lambda *args, **kwargs: stop_here()
else:
    original = m.record_single_version_activations
    def record(*args, **kwargs):
        original(*args, **kwargs)
        stop_here()
    m.record_single_version_activations = record
raise SystemExit(m.main(["--activate-single-version-cohorts", "--execute",
                         "--clone-target", str(target)]))
"""


def _kill_activation(target: Path, kill_point: str) -> None:
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", CHILD, str(target), kill_point],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not (target.parent / "reached").exists():
            if process.poll() is not None:
                assert process.stderr is not None
                pytest.fail(f"child exited early: {process.stderr.read()}")
            assert time.monotonic() < deadline, "child did not reach the kill point"
            time.sleep(0.05)
        process.send_signal(signal.SIGKILL)
        process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)
    assert process.returncode == -signal.SIGKILL


def _decisions(target: Path) -> list[tuple[str, ...]]:
    with sqlite3.connect(target) as connection:
        return connection.execute(
            "SELECT decision_id,decision_type,lottery_type,strategy_id,strategy_version,"
            "execution_version,source_sha256 FROM replay_backfill_execution_lineage "
            "ORDER BY decision_id"
        ).fetchall()


def _clone_case(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root.mkdir()
    target = root / "clone.sqlite3"
    _database(target)
    (root / "clone-merge-changelog.jsonl").write_text(
        json.dumps({"after_sha256": _sha(target)}) + "\n", encoding="utf-8"
    )

    def scratch(*_args: object) -> bool:
        return True

    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: root)
    monkeypatch.setattr(msa_merge, "is_project_scratch_database_boundary", scratch)
    monkeypatch.setattr(msa_merge, "_registered_backfill_database", lambda: root / "formal")
    return target


def test_sigkill_then_recover_check_clear_and_activate_matches_an_uninterrupted_run(
    case: Case,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    activate = ["--activate-single-version-cohorts", "--execute", "--clone-target"]
    uninterrupted = _clone_case(tmp_path / "uninterrupted", monkeypatch)
    assert msa_merge.main([*activate, str(uninterrupted)]) == 0

    target = _clone_case(tmp_path / "killed", monkeypatch)
    database = _sha(target)
    _kill_activation(target, "before-write")
    lease = target.parent / "clone.sqlite3.lease.json"
    assert lease.exists()
    assert _sha(target) == database
    assert msa_merge.main([*activate, str(target)]) == 1
    assert "--recover-check" in capsys.readouterr().err

    assert msa_merge.main(["--recover-check", "--clone-target", str(target)]) == 0
    report = capsys.readouterr().out
    assert "Lease exists: True" in report
    assert "Lease creator: pid " in report
    assert " is gone" in report
    assert _clear("--execute", "--clone-target", str(target)) == 0
    assert not lease.exists()

    assert msa_merge.main([*activate, str(target)]) == 0
    assert _decisions(target) == _decisions(uninterrupted)
    assert len(_decisions(target)) == 2


def test_sigkill_during_the_write_leaves_a_journal_that_blocks_clearing(
    case: Case,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = _clone_case(tmp_path / "killed", monkeypatch)
    database = _sha(target)
    _kill_activation(target, "during-write")
    lease = target.parent / "clone.sqlite3.lease.json"
    text = lease.read_bytes()

    assert _clear("--execute", "--clone-target", str(target)) == 1

    assert "SQLite sidecar exists" in capsys.readouterr().err
    assert lease.read_bytes() == text
    assert Path(f"{target}-journal").exists()
    assert _sha(target) == database
