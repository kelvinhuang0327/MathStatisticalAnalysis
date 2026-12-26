# pyright: reportPrivateUsage=false
"""Leftover atomic previews: signal safety, stale verdicts and guarded cleanup."""

from __future__ import annotations

import fcntl
import hashlib
import io
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import tools.msa_merge as merge
from tests.msa_tool_version_support import stub_official_tool_version
from tests.unit.test_msa_merge_atomic_activate import FLAG, _Terminal, _world

from lottolab.infrastructure.persistence import replay_backfill_store

DATABASE = "replay-backfill.sqlite3"
CLEAN = "--clean-stale-previews"


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, merge)


def _legacy_name(token: str = "a" * 32) -> str:
    return f".{DATABASE}.atomic-preview-{token}.sqlite3"


def _stamped_name(pid: int, start: int, token: str = "b" * 32) -> str:
    return f".{DATABASE}.atomic-preview-pid{pid}-start{start}-{token}.sqlite3"


def _finished_pid() -> int:
    child = subprocess.Popen([sys.executable, "-B", "-c", ""])
    child.wait()
    return child.pid


class _Databases:
    """A synthetic ``data/databases`` with a formal database, a backup and a lock."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.path = root / "data" / "databases"
        (self.path / "locks").mkdir(parents=True)
        (self.path / "backups").mkdir()
        self.formal = self.path / DATABASE
        self.formal.write_bytes(b"formal database")
        (self.path / "backups" / f"{DATABASE}.20261222T000000Z.{'c' * 32}.sqlite3").write_bytes(
            b"backup"
        )
        (self.path / f"{DATABASE}.notes").write_bytes(b"other")
        self.lock = self.path / "locks" / f"{DATABASE}.writer.lock"
        self.lock.touch()
        self.open_names: frozenset[str] | None = frozenset()
        self.processes: list[int] | None = []

        def project_root() -> Path:
            return root

        def database_directory() -> Path:
            return self.path

        def registered() -> Path:
            return self.formal

        def open_names() -> frozenset[str] | None:
            return self.open_names

        def processes() -> list[int] | None:
            return self.processes

        def fresh(*_args: object) -> int:
            return 0

        monkeypatch.setattr(merge, "canonical_project_root", project_root)
        monkeypatch.setattr(merge, "_registered_backfill_database", registered)
        monkeypatch.setattr(replay_backfill_store, "project_database_directory", database_directory)
        monkeypatch.setattr(merge, "_open_file_names", open_names)
        monkeypatch.setattr(merge, "_other_merge_processes", processes)
        monkeypatch.setattr(merge, "check_main_freshness", fresh)

    def add(self, name: str) -> list[Path]:
        made = [self.path / f"{name}{suffix}" for suffix in ("", "-journal")]
        for path in made:
            path.write_bytes(b"preview")
        return made

    def others(self) -> dict[str, str]:
        """SHA-256 of everything that is not a preview file."""
        return {
            str(path.relative_to(self.path)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in self.path.rglob("*")
            if path.is_file()
            and not path.is_symlink()
            and merge._PREVIEW_NAME.fullmatch(path.name) is None
        }


def _age(monkeypatch: pytest.MonkeyPatch, databases: _Databases, hours: float) -> None:
    """Stop the tool's clock ``hours`` after the files were made; ctime cannot be set."""
    later = databases.formal.stat().st_ctime + hours * 3600

    def fixed() -> float:
        return later

    monkeypatch.setattr(merge, "time", SimpleNamespace(time=fixed))


def _verdicts(databases: _Databases) -> dict[str, tuple[bool, str]]:
    return {
        found.path.name: (found.stale, found.reason)
        for found in merge._inspect_previews(databases.path)
    }


def _confirm(monkeypatch: pytest.MonkeyPatch, answer: Callable[[], str]) -> None:
    def typed(_prompt: str = "") -> str:
        return answer()

    monkeypatch.setattr("sys.stdin", _Terminal())
    monkeypatch.setattr("builtins.input", typed)


def _yes() -> str:
    return "y"


def _preview_files(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.glob(".*.atomic-preview-*"))


def test_recovery_marker_protects_interrupted_promotion_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    names = databases.add(_stamped_name(_finished_pid(), 1))
    marker = merge._promotion_recovery_marker(databases.formal)
    marker.parent.mkdir(parents=True)
    marker.write_text("{}", encoding="utf-8")
    verdicts = _verdicts(databases)
    for item in names:
        assert verdicts[item.name][0] is False
        assert "recovery marker exists" in verdicts[item.name][1]


@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM, signal.SIGINT])
def test_termination_signal_during_first_preview_removes_clone_and_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    signum: signal.Signals,
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    target_before = target.read_bytes()
    original_copy = merge._copy_stage_rows
    seen: list[str] = []
    escaped: list[int] = []

    def copy_then_terminate(*args: Any) -> tuple[int, int]:
        counts = original_copy(*args)
        if counts[0] and not seen:
            seen.extend(_preview_files(target.parent))
            # The preview runs with the journal off; plant a sidecar so that
            # cleanup of one is still checked.
            (target.parent / f"{seen[0]}-journal").write_bytes(b"sidecar")
            os.kill(os.getpid(), signum)
        return counts

    def outside_handler(signum: int, _frame: object) -> None:
        escaped.append(signum)

    monkeypatch.setattr(merge, "_copy_stage_rows", copy_then_terminate)
    previous = signal.signal(signum, outside_handler)
    try:
        rc = merge.main(["--source", str(source), FLAG, "--clone-target", str(target)])
        assert signal.getsignal(signum) is outside_handler
    finally:
        signal.signal(signum, previous)

    assert rc == 1
    assert f"interrupted by {signum.name}" in capsys.readouterr().err
    assert not escaped
    assert [name.endswith("-journal") for name in seen] == [False]
    created = merge._PREVIEW_NAME.fullmatch(seen[0])
    assert created is not None and created["pid"] == str(os.getpid())
    assert not _preview_files(target.parent)
    assert target.read_bytes() == target_before


def test_sigterm_during_cleanup_still_removes_every_preview_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target, source = _world(tmp_path, monkeypatch)
    original_clone = merge._clonefile
    original_unlink = Path.unlink
    sent: list[str] = []

    def clone_with_sidecar(origin: Path, destination: Path) -> None:
        original_clone(origin, destination)
        Path(f"{destination}-shm").write_bytes(b"sidecar")

    def terminate_then_unlink(path: Path, missing_ok: bool = False) -> None:
        if ".atomic-preview-" in path.name and not sent:
            sent.append(path.name)
            signal.pthread_kill(threading.get_ident(), signal.SIGTERM)
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(merge, "_clonefile", clone_with_sidecar)
    monkeypatch.setattr(Path, "unlink", terminate_then_unlink)

    rc = merge.main(["--source", str(source), FLAG, "--clone-target", str(target)])

    assert rc == 1
    assert sent
    assert "interrupted by SIGTERM" in capsys.readouterr().err
    assert not _preview_files(target.parent)


def test_preview_name_records_this_process_and_falls_back_without_a_start_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = merge._process_start(os.getpid())
    assert started is not None
    stamped = merge._PREVIEW_NAME.fullmatch(merge._atomic_preview_name(DATABASE))
    assert stamped is not None
    assert (stamped["database"], stamped["pid"], stamped["start"]) == (
        DATABASE,
        str(os.getpid()),
        str(started),
    )

    def unreadable(_pid: int) -> int | None:
        return None

    monkeypatch.setattr(merge, "_process_start", unreadable)
    plain = merge._PREVIEW_NAME.fullmatch(merge._atomic_preview_name(DATABASE))
    assert plain is not None and plain["pid"] is None


def test_stamped_preview_follows_its_creator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    started = merge._process_start(os.getpid())
    assert started is not None
    running = _stamped_name(os.getpid(), started, "1" * 32)
    reused = _stamped_name(os.getpid(), started + 1, "2" * 32)
    gone = _stamped_name(_finished_pid(), 1, "3" * 32)
    for name in (running, reused, gone):
        databases.add(name)

    verdicts = _verdicts(databases)

    for suffix in ("", "-journal"):
        assert verdicts[running + suffix] == (
            False,
            f"creator pid {os.getpid()} is still running",
        )
        assert verdicts[reused + suffix][0]
        assert verdicts[gone + suffix][0]

    databases.open_names = frozenset({gone + "-journal"})
    assert _verdicts(databases)[gone] == (False, "a process has it open")
    databases.open_names = None
    assert not any(stale for stale, _ in _verdicts(databases).values())

    databases.open_names = frozenset()

    def unreadable(_pid: int) -> int | None:
        return None

    monkeypatch.setattr(merge, "_process_start", unreadable)
    assert "cannot read the start time" in _verdicts(databases)[reused][1]


def test_new_unopened_clone_with_an_old_mtime_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    old_mtime = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
    os.utime(databases.formal, (old_mtime, old_mtime))
    preview = databases.path / _legacy_name()
    if sys.platform == "darwin":
        merge._clonefile(databases.formal, preview)
    else:
        shutil.copy2(databases.formal, preview)
    assert preview.stat().st_mtime == old_mtime

    assert _verdicts(databases) == {
        preview.name: (False, "old-style name changed 0.0 h ago (must be over 24 h)")
    }


@pytest.mark.parametrize(
    ("hours", "processes", "open_name", "reason"),
    [
        (25, [], "", None),
        (23, [], "", "changed 23.0 h ago"),
        (25, [4321], "", "msa_merge is running (pid 4321)"),
        (25, [], _legacy_name() + "-journal", "a process has it open"),
        (25, [], f"{DATABASE}.writer.lock", "writer lock may be held"),
        (25, None, "", "cannot list processes"),
        (25, [], None, "lsof could not prove which files are open"),
    ],
)
def test_old_style_preview_needs_every_condition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hours: float,
    processes: list[int] | None,
    open_name: str | None,
    reason: str | None,
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    databases.add(_legacy_name())
    databases.processes = processes
    databases.open_names = None if open_name is None else frozenset({open_name})
    _age(monkeypatch, databases, hours)

    verdicts = _verdicts(databases)

    assert len(verdicts) == 2
    for stale, explanation in verdicts.values():
        assert stale is (reason is None)
        if reason is not None:
            assert reason in explanation


def test_only_exact_preview_names_are_considered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    token = "d" * 32
    for name in (
        f"{DATABASE}-journal",
        f"{DATABASE}.atomic-preview-{token}.sqlite3",
        f".{DATABASE}.atomic-preview-{token[:-1]}.sqlite3",
        f".{DATABASE}.atomic-preview-{token}.sqlite3.bak",
        f".{DATABASE}.atomic-preview-pid-start1-{token}.sqlite3",
        f".{DATABASE}.atomic-preview-{token}.sqlite3-other",
    ):
        (databases.path / name).write_bytes(b"lookalike")
    _age(monkeypatch, databases, 48)

    assert merge._inspect_previews(databases.path) == []


def test_links_with_a_preview_name_are_never_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    symlink = databases.path / _legacy_name("e" * 32)
    symlink.symlink_to(databases.formal)
    hardlink = databases.path / _legacy_name("f" * 32)
    os.link(databases.formal, hardlink)
    _age(monkeypatch, databases, 48)
    _confirm(monkeypatch, _yes)

    for stale, reason in _verdicts(databases).values():
        assert not stale
        assert "not a single-link regular file" in reason
    assert merge.main([CLEAN, "--execute"]) == 0
    assert symlink.is_symlink() and hardlink.exists()
    assert databases.formal.read_bytes() == b"formal database"


def test_without_execute_nothing_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    made = databases.add(_legacy_name())
    _age(monkeypatch, databases, 25)

    def no_freshness(*_args: object) -> int:
        raise AssertionError("a read-only listing must not be refused as a write")

    monkeypatch.setattr(merge, "check_main_freshness", no_freshness)

    assert merge.main([CLEAN]) == 0

    output = capsys.readouterr().out
    assert output.count("STALE ") == 2
    assert "Preview only; nothing was deleted." in output
    assert all(path.exists() for path in made)


def test_execute_deletes_only_stale_previews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    started = merge._process_start(os.getpid())
    assert started is not None
    legacy = databases.add(_legacy_name())
    orphaned = databases.add(_stamped_name(_finished_pid(), 1))
    running = databases.add(_stamped_name(os.getpid(), started, "9" * 32))
    before = databases.others()
    _age(monkeypatch, databases, 25)
    _confirm(monkeypatch, _yes)

    assert merge.main([CLEAN, "--execute"]) == 0

    output = capsys.readouterr().out
    assert output.count("DELETED ") == 4
    assert not any(path.exists() for path in (*legacy, *orphaned))
    assert all(path.exists() for path in running)
    assert databases.others() == before


def test_execute_refuses_without_a_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    made = databases.add(_legacy_name())
    _age(monkeypatch, databases, 25)

    def never(_prompt: str = "") -> str:
        raise AssertionError("must refuse before asking")

    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    monkeypatch.setattr("builtins.input", never)

    assert merge.main([CLEAN, "--execute"]) == 1

    assert "interactive terminal confirmation is required" in capsys.readouterr().err
    assert all(path.exists() for path in made)


@pytest.mark.parametrize("answer", ["", "n", "Y", "yes"])
def test_execute_needs_a_lowercase_y(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    made = databases.add(_legacy_name())
    _age(monkeypatch, databases, 25)

    def typed() -> str:
        return answer

    _confirm(monkeypatch, typed)

    assert merge.main([CLEAN, "--execute"]) == 1
    assert all(path.exists() for path in made)


def test_execute_verifies_each_file_again_after_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    opened = databases.add(_legacy_name("1" * 32))
    replaced = databases.add(_legacy_name("2" * 32))
    _age(monkeypatch, databases, 25)

    def change_then_confirm() -> str:
        databases.open_names = frozenset({opened[0].name})
        substitute = databases.path / "substitute"
        substitute.write_bytes(b"new file")
        os.replace(substitute, replaced[0])
        return "y"

    _confirm(monkeypatch, change_then_confirm)

    assert merge.main([CLEAN, "--execute"]) == 1

    output = capsys.readouterr().out
    assert all(path.exists() for path in (*opened, replaced[0]))
    assert output.count("a process has it open") == 2
    assert f"SKIPPED {replaced[0]}: replaced after confirmation" in output
    assert not replaced[1].exists()


def test_execute_deletes_nothing_while_the_writer_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    databases = _Databases(tmp_path, monkeypatch)
    made = databases.add(_stamped_name(_finished_pid(), 1))
    _confirm(monkeypatch, _yes)

    with databases.lock.open("a+b") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert merge.main([CLEAN, "--execute"]) == 1

    assert capsys.readouterr().out.count("writer lock is held") == 2
    assert all(path.exists() for path in made)


def test_clone_target_cleans_the_directory_beside_the_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Databases(tmp_path, monkeypatch)
    scratch = tmp_path / ".task-data" / "_scratch" / "clone"
    scratch.mkdir(parents=True)
    clone = scratch / "target.sqlite3"
    clone.write_bytes(b"clone")
    leftover = scratch / f".target.sqlite3.atomic-preview-pid{_finished_pid()}-start1-{'7' * 32}"
    leftover = leftover.with_name(leftover.name + ".sqlite3")
    leftover.write_bytes(b"preview")

    def inside_scratch(_path: Path, _root: Path) -> bool:
        return True

    monkeypatch.setattr(merge, "is_project_scratch_database_boundary", inside_scratch)
    _confirm(monkeypatch, _yes)

    assert merge.main([CLEAN, "--execute", "--clone-target", str(clone)]) == 0
    assert not leftover.exists()
    assert clone.read_bytes() == b"clone"


def test_check_cannot_be_combined_with_cleanup() -> None:
    with pytest.raises(SystemExit):
        merge.main([CLEAN, "--check"])


def test_a_run_warns_about_leftovers_and_keeps_its_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    databases = _Databases(tmp_path, monkeypatch)

    assert merge.main(["--recover-check"], warn_stale_previews=True) == 0
    assert "WARN" not in capsys.readouterr().err

    made = databases.add(_legacy_name())
    _age(monkeypatch, databases, 25)

    assert merge.main(["--recover-check"], warn_stale_previews=True) == 0

    error = capsys.readouterr().err
    assert "msa_merge: WARN 2 leftover preview files (14 bytes)" in error
    assert f"cd {tmp_path} && " in error
    assert "tools/msa_merge.py --clean-stale-previews" in error
    assert all(path.exists() for path in made)


def test_a_failing_leftover_check_does_not_change_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _Databases(tmp_path, monkeypatch)

    def broken(_directory: Path) -> list[object]:
        raise RuntimeError("synthetic detection failure")

    monkeypatch.setattr(merge, "_inspect_previews", broken)

    assert merge.main(["--recover-check"], warn_stale_previews=True) == 0

    captured = capsys.readouterr()
    assert "leftover preview check failed: synthetic detection failure" in captured.err
    assert "Recovery guidance" in captured.out


def test_open_files_are_unknown_unless_lsof_saw_the_sentinel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def listing(returncode: int, stderr: str, *, sentinel: bool) -> None:
        def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            names = ["p1", "n/somewhere/else"]
            if sentinel:
                prefix = "msa-merge-sentinel-"
                made = Path(merge.tempfile.gettempdir()).glob(f"{prefix}*")
                names += [f"n{path}" for path in made]
            return subprocess.CompletedProcess(command, returncode, "\n".join(names), stderr)

        monkeypatch.setattr(merge.subprocess, "run", run)

    listing(0, "", sentinel=False)
    assert merge._open_file_names() is None
    listing(1, "", sentinel=True)
    assert merge._open_file_names() is None
    listing(0, "lsof: WARNING", sentinel=True)
    assert merge._open_file_names() is None
    listing(0, "", sentinel=True)
    names = merge._open_file_names()
    assert names is not None and "else" in names


def test_real_lsof_reports_a_file_this_process_holds(tmp_path: Path) -> None:
    held = tmp_path / _legacy_name()
    with held.open("wb"):
        names = merge._open_file_names()
    if names is None:
        pytest.skip("lsof is missing or cannot list this user's open files here")
    assert held.name in names


def test_real_ps_reports_another_merge_process() -> None:
    zsh = Path("/bin/zsh")
    if not zsh.is_file():
        pytest.skip("/bin/zsh is unavailable here")
    shell = subprocess.Popen(
        [
            str(zsh),
            "-c",
            "# python tools/msa_merge.py\nsleep 60 & wait",
        ]
    )
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", "import time; time.sleep(60)", "tools/msa_merge.py"]
    )
    try:
        processes = merge._other_merge_processes()
    finally:
        child.terminate()
        child.wait()
        shell.terminate()
        shell.wait()
    if processes is None:
        pytest.skip("ps cannot list processes here")
    assert child.pid in processes
    assert shell.pid not in processes
    assert os.getpid() not in processes


def test_process_list_ignores_own_shells_editors_and_other_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = os.getpid()
    rows = [
        f"{own} 50 /venv/bin/python tools/msa_merge.py --clean-stale-previews",
        "50 1 /bin/zsh -c "
        "'printf \"%s\\n\" \"only while no msa_merge process/journal exists; "
        "python tools/msa_merge.py\"; sleep 60'",
        "51 1 /bin/sh -c 'python tools/msa_merge.py'",
        "52 1 /bin/bash -c 'python tools/msa_merge.py'",
        "53 1 -zsh -c 'python tools/msa_merge.py'",
        "54 1 /bin/dash -c 'python tools/msa_merge.py'",
        "55 1 /usr/bin/ksh -c 'python tools/msa_merge.py'",
        "56 1 /usr/local/bin/fish -c 'python tools/msa_merge.py'",
        "60 1 /Library/Python.app/Contents/MacOS/Python -B tools/msa_merge.py --source x",
        "61 1 /venv/bin/python -m tools.msa_merge --check",
        "62 1 /venv/bin/python -B tools/msa_merge.py --clean-stale-previews",
        "63 1 /usr/bin/timeout 30 /venv/bin/python tools/msa_merge.py --check",
        "64 1 /usr/bin/nohup /venv/bin/python tools/msa_merge.py --check",
        "65 1 /usr/bin/caffeinate -i /venv/bin/python -m tools.msa_merge --check",
        "66 1 '/Applications/Python Builds/Python.app/Contents/MacOS/Python' -B tools/msa_merge.py",
        "67 1",
        "68 1 /usr/local/bin/zsh-helper python tools/msa_merge.py",
        "69 1 vim tools/msa_merge.py",
        "70 1 /venv/bin/python -m pytest tests/unit/test_msa_merge_stale_preview.py",
        "71 1 /venv/bin/python tools/msa_merge_safety.py",
        "72 1 /bin/csh -c 'python tools/msa_merge.py'",
        "73 1 /bin/tcsh -c 'python tools/msa_merge.py'",
        "74 1 /bin/ash -c 'python tools/msa_merge.py'",
        "75 1 /usr/local/bin/mksh -c 'python tools/msa_merge.py'",
        "76 1 /usr/local/bin/yash -c 'python tools/msa_merge.py'",
        "77 1 /opt/homebrew/bin/nu -c 'python tools/msa_merge.py'",
        "78 1 /usr/local/bin/elvish -c 'python tools/msa_merge.py'",
        "79 1 /usr/local/bin/xonsh -c 'python tools/msa_merge.py'",
        "80 1 /bin/zsh -c 'python tools/msa_merge.py",
    ]

    def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, "\n".join(rows) + "\n", "")

    monkeypatch.setattr(merge.subprocess, "run", run)

    assert merge._other_merge_processes() == [
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
        68,
        80,
    ]

    rows.pop(0)  # a listing without this process cannot be trusted
    assert merge._other_merge_processes() is None
