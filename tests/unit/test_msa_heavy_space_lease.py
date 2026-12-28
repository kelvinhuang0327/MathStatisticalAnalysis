"""Start-time space reservation for heavy jobs (HRQ1 step 2)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tools import msa_heavy_conditions as conditions
from tools import msa_heavy_slot as heavy_slot
from tools import msa_heavy_submit as submit
from tools import msa_space_lease as lease

GIB = 1024**3
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def space(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    root = tmp_path / "leases"
    root.mkdir()
    state: dict[str, Any] = {"available": 4 * GIB, "root": root}
    monkeypatch.setenv("MSA_SPACE_LEASE_ROOT", str(root))
    monkeypatch.setattr(lease, "DEFAULT_ROOT", tmp_path / "guard" / "space-leases")
    monkeypatch.setattr(lease, "_ALLOWED_PATH_ROOTS", (tmp_path,))
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: state["available"])
    def _active_states(
        leases: list[lease.Lease],
        now: object,
        lease_root: Path,
        wake: object = None,
        snapshot: object = None,
    ) -> list[tuple[lease.Lease, lease.LeaseParticipation]]:
        del now, lease_root, wake, snapshot
        return [(item, lease.LeaseParticipation(True, "TEST", "ACTIVE")) for item in leases]

    monkeypatch.setattr(lease, "_lease_states", _active_states)
    return state


def _spec(root: Path, code: str, need: float) -> conditions.SpaceLeaseSpec:
    return conditions.SpaceLeaseSpec(code=code, need_gib=need, root=root)


def _fake_launchctl(action: str, *_args: str) -> subprocess.CompletedProcess[str]:
    if action == "print":
        return subprocess.CompletedProcess(["launchctl", action], 113, "", "")
    return subprocess.CompletedProcess(["launchctl", action], 0, "", "")


def _record(
    directory: Path,
    root: Path,
    state: str = "running",
    *,
    submitted_at: str | None = None,
    started_at: str | None = None,
    resumable: bool = False,
    paths: list[str] | None = None,
) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "task_id": "t",
        "name": "n",
        "label": "com.msa.heavyjob.t.n",
        "command": [sys.executable, "-c", "pass"],
        "cwd": str(ROOT),
        "environment_names": ["PATH"],
        "state": state,
        "submitted_at": submitted_at or "2026-12-28T10:00:00+00:00",
        "started_at": started_at,
        "resumable": resumable,
        "space_lease": {
            "code": "hj-t.n",
            "need_gib": 3.0,
            "paths": paths if paths is not None else [],
            "root": str(root),
        },
    }
    (directory / "job.json").write_text(json.dumps(record), encoding="utf-8")
    return record


def test_k3_queued_job_holds_no_space_so_import_starts_first(
    space: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root: Path = space["root"]
    jobs = tmp_path / "jobs"
    locks = tmp_path / "locks"
    locks.mkdir()
    out_dir = tmp_path / "job-a-out"
    out_dir.mkdir()
    monkeypatch.setattr(submit, "_launchctl", _fake_launchctl)

    rc = submit.main(
        [
            "--state-root",
            str(jobs),
            "submit",
            "--task-id",
            "job-a",
            "--name",
            "write",
            "--lock-directory",
            str(locks),
            "--reserve-space-gib",
            "3",
            "--reserve-space-path",
            str(out_dir),
            "--",
            sys.executable,
            "-c",
            "pass",
        ]
    )
    assert rc == 0
    # Queued: nothing reserved, so the 2.3 GiB import is granted at once.
    assert not list(root.glob("hj-job-a*.json"))
    assert lease.acquire_lease(root, code="import-b", need_gib=2.3) == (True, "ACQUIRED")

    spec = conditions.load_job_space_lease(jobs / "job-a" / "write")
    assert spec is not None
    assert spec.need_gib == 3.0
    assert spec.paths == (str(out_dir.resolve()),)

    # The job's turn arrives while the import still holds space: it yields.
    assert spec.acquire()[0] is False
    assert lease.release_lease(root, code="import-b")

    # Import finished: job A acquires its 3.0 GiB lease when it starts.
    assert spec.acquire() == (True, "ACQUIRED")
    assert (root / "hj-job-a.write.json").exists()

    # Invariant: a running job's reservation cannot be taken away by another importer.
    assert lease.acquire_lease(root, code="import-c", need_gib=2.3)[0] is False

    assert spec.release() is True
    assert not (root / "hj-job-a.write.json").exists()


def test_k3_before_change_import_would_wait(space: dict[str, Any]) -> None:
    root: Path = space["root"]
    # Old behaviour: reserve before queueing, so the import is blocked.
    assert _spec(root, "hj-a.job", 3.0).acquire()[0] is True
    assert lease.acquire_lease(root, code="import-b", need_gib=2.3) == (
        False,
        "INSUFFICIENT_SPACE",
    )


def test_k4_yield_keeps_original_ticket_then_resumes(tmp_path: Path) -> None:
    queue = tmp_path / "queue"
    counters = {"try": 0, "can": 0}
    messages: list[str] = []

    def try_acquire() -> tuple[bool, str]:
        counters["try"] += 1
        if counters["can"] >= 2:
            return True, "ACQUIRED"
        return False, "INSUFFICIENT_SPACE"

    def can_acquire() -> tuple[bool, str]:
        counters["can"] += 1
        if counters["can"] >= 2:
            return True, "AVAILABLE"
        return False, "INSUFFICIENT_SPACE"

    got = heavy_slot.wait_for_slot(
        "yielding",
        directory=queue,
        capacity=1,
        wait_seconds=None,
        poll_seconds=0.005,
        emit=messages.append,
        space_lease_try_acquire=try_acquire,
        space_lease_can_acquire=can_acquire,
        space_poll_seconds=0.005,
    )
    assert got is not None
    assert counters["try"] >= 2
    assert counters["can"] >= 2
    assert any("SPACE_LEASE_YIELD" in line for line in messages)
    assert any("SPACE_LEASE_READY" in line for line in messages)
    slot = json.loads((queue / "slot-1.lock").read_text(encoding="utf-8"))
    assert slot["ticket"] == 1  # the original ticket, not a new one
    got.close()


def _wait_until(predicate: Any, timeout: float = 5.0, message: str = "timed out") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(message)


def test_k4_yielding_job_does_not_block_later_waiters_and_keeps_fifo_order(
    tmp_path: Path,
) -> None:
    queue = tmp_path / "queue"
    queue.mkdir()
    allow_a = tmp_path / "allow-a"
    a_yielded = tmp_path / "a-yielded"
    b_ran = tmp_path / "b-ran"
    release_blocker = tmp_path / "release-blocker"
    blocker_ready = tmp_path / "blocker-ready"
    order_log = tmp_path / "order.log"

    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}

    script_a = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from tools import msa_heavy_slot as hs\n"
        "queue, allow_a, yielded, order_log = map(Path, sys.argv[1:5])\n"
        "def emit(msg):\n"
        "    if 'SPACE_LEASE_YIELD' in msg:\n"
        "        yielded.touch()\n"
        "def check():\n"
        "    return (allow_a.exists(), 'ACQUIRED' if allow_a.exists() else 'INSUFFICIENT_SPACE')\n"
        "lease = hs.wait_for_slot(\n"
        "    'job-a', directory=queue, capacity=1, wait_seconds=None,\n"
        "    poll_seconds=0.01, emit=emit,\n"
        "    space_lease_try_acquire=check, space_lease_can_acquire=check,\n"
        "    space_poll_seconds=0.01,\n"
        ")\n"
        "assert lease is not None\n"
        "with order_log.open('a', encoding='utf-8') as f: f.write('A\\n')\n"
        "time.sleep(0.05)\n"
        "lease.close()\n"
    )
    script_b = (
        "import sys\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from tools import msa_heavy_slot as hs\n"
        "queue, b_ran = map(Path, sys.argv[1:3])\n"
        "lease = hs.wait_for_slot(\n"
        "    'job-b', directory=queue, capacity=1, wait_seconds=None,\n"
        "    poll_seconds=0.01, emit=lambda _m: None,\n"
        ")\n"
        "assert lease is not None\n"
        "b_ran.touch()\n"
        "lease.close()\n"
    )
    script_blocker = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from tools import msa_heavy_slot as hs\n"
        "queue, ready, release = map(Path, sys.argv[1:4])\n"
        "lease = hs.wait_for_slot(\n"
        "    'blocker', directory=queue, capacity=1, wait_seconds=None,\n"
        "    poll_seconds=0.01, emit=lambda _m: None,\n"
        ")\n"
        "assert lease is not None\n"
        "ready.touch()\n"
        "while not release.exists(): time.sleep(0.01)\n"
        "lease.close()\n"
    )
    script_c = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        "from tools import msa_heavy_slot as hs\n"
        "queue, order_log = map(Path, sys.argv[1:3])\n"
        "lease = hs.wait_for_slot(\n"
        "    'job-c', directory=queue, capacity=1, wait_seconds=None,\n"
        "    poll_seconds=0.01, emit=lambda _m: None,\n"
        ")\n"
        "assert lease is not None\n"
        "with order_log.open('a', encoding='utf-8') as f: f.write('C\\n')\n"
        "time.sleep(0.05)\n"
        "lease.close()\n"
    )

    proc_a = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            script_a,
            str(queue),
            str(allow_a),
            str(a_yielded),
            str(order_log),
        ],
        env=env,
    )
    try:
        _wait_until(a_yielded.exists, message="job A did not yield")

        # While A is yielding, B (ticket 2) acquires slot 1 immediately.
        proc_b = subprocess.run(
            [sys.executable, "-B", "-c", script_b, str(queue), str(b_ran)],
            env=env,
            check=False,
            timeout=5,
        )
        assert proc_b.returncode == 0
        assert b_ran.exists()
        assert not allow_a.exists()

        # Hold slot 1 with blocker so C (ticket 4) queues behind A (ticket 1).
        proc_blocker = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                script_blocker,
                str(queue),
                str(blocker_ready),
                str(release_blocker),
            ],
            env=env,
        )
        try:
            _wait_until(blocker_ready.exists, message="blocker did not acquire slot 1")
            proc_c = subprocess.Popen(
                [sys.executable, "-B", "-c", script_c, str(queue), str(order_log)],
                env=env,
            )
            try:
                _wait_until(
                    lambda: len(list(queue.glob("wait-*.lock"))) >= 2,
                    message="job C did not register waiter",
                )
                # Now space becomes available for A; wait until A marks itself eligible.
                allow_a.touch()

                def _a_eligible() -> bool:
                    for path in queue.glob("wait-*.lock"):
                        try:
                            data = json.loads(path.read_text(encoding="utf-8"))
                        except (OSError, json.JSONDecodeError):
                            continue
                        if data.get("label") == "job-a" and data.get("eligible") is True:
                            return True
                    return False

                _wait_until(_a_eligible, message="job A did not become eligible again")
                release_blocker.touch()
                assert proc_blocker.wait(timeout=5) == 0
                assert proc_a.wait(timeout=5) == 0
                assert proc_c.wait(timeout=5) == 0
            finally:
                if proc_c.poll() is None:
                    proc_c.kill()
        finally:
            release_blocker.touch()
            if proc_blocker.poll() is None:
                proc_blocker.kill()
    finally:
        allow_a.touch()
        if proc_a.poll() is None:
            proc_a.kill()

    order = order_log.read_text(encoding="utf-8").splitlines()
    assert order == ["A", "C"], order


def _run(on_cleanup: Any, argv: list[str]) -> int:
    saved_stdin, saved_stdout, saved_stderr = sys.stdin, sys.stdout, sys.stderr
    with (
        open(os.devnull, encoding="utf-8") as devnull_in,
        open(os.devnull, "w", encoding="utf-8") as devnull_out,
    ):
        sys.stdin, sys.stdout, sys.stderr = devnull_in, devnull_out, devnull_out
        try:
            return heavy_slot._run_supervised(  # pyright: ignore[reportPrivateUsage]
                argv,
                None,
                label="t",
                max_minutes=None,
                resumable=False,
                min_free_gib=None,
                min_free_memory_percent=None,
                on_cleanup=on_cleanup,
            )
        finally:
            sys.stdin, sys.stdout, sys.stderr = saved_stdin, saved_stdout, saved_stderr


def test_k4_release_after_success_and_failure(space: dict[str, Any]) -> None:
    root: Path = space["root"]
    spec = _spec(root, "hj-x.job", 1.0)
    for code in (0, 3):
        assert spec.acquire()[0]
        assert _run(spec.release, [sys.executable, "-c", f"raise SystemExit({code})"]) == code
        assert not (root / "hj-x.job.json").exists()


def test_k4_release_after_stop_and_sigterm(
    space: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root: Path = space["root"]
    spec = _spec(root, "hj-x.job", 1.0)
    assert spec.acquire()[0]
    timer = threading.Timer(0.6, lambda: signal.raise_signal(signal.SIGTERM))
    timer.start()
    try:
        code = _run(spec.release, [sys.executable, "-c", "import time; time.sleep(30)"])
    finally:
        timer.cancel()
    assert code == 128 + signal.SIGTERM
    assert not (root / "hj-x.job.json").exists()

    directory = tmp_path / "jobs" / "t" / "n"
    _record(directory, root)
    assert _spec(root, "hj-t.n", 3.0).acquire()[0]

    def _query_running(_label: str) -> tuple[str, int | None]:
        return "running", None

    def _noop_bootout(_label: str) -> None:
        return None

    monkeypatch.setattr(submit, "_query", _query_running)
    monkeypatch.setattr(submit, "_bootout", _noop_bootout)
    assert submit._stop(directory, "t", "n") == 0  # pyright: ignore[reportPrivateUsage]
    assert not (root / "hj-t.n.json").exists()


def test_k4_release_when_process_disappears_force_kill(
    space: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root: Path = space["root"]
    directory = tmp_path / "jobs" / "t" / "n"
    record = _record(directory, root)
    assert conditions.space_lease_from_record(record) is not None
    assert _spec(root, "hj-t.n", 3.0).acquire()[0]

    def _query_gone(_label: str) -> tuple[str, int | None]:
        return "gone", None

    def _noop_bootout(_label: str) -> None:
        return None

    monkeypatch.setattr(submit, "_query", _query_gone)
    monkeypatch.setattr(submit, "_bootout", _noop_bootout)
    with submit._locked(directory):  # pyright: ignore[reportPrivateUsage]
        refreshed = submit._refresh_locked(directory, record)  # pyright: ignore[reportPrivateUsage]
    assert refreshed["state"] == "disappeared"
    assert not (root / "hj-t.n.json").exists()


def test_k4_release_after_reboot_disappearance_and_recovery_preserves_declaration(
    space: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root: Path = space["root"]
    boot_time = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(submit, "_system_boot_time", lambda: boot_time)
    monkeypatch.setattr(submit, "_launchctl", _fake_launchctl)

    # Case A: started & not resumable -> marked disappeared and lease released.
    jobs_a = tmp_path / "jobs-a"
    dir_a = jobs_a / "t" / "n"
    _record(
        dir_a,
        root,
        state="running",
        submitted_at=(boot_time - timedelta(minutes=10)).isoformat(timespec="seconds"),
        started_at=(boot_time - timedelta(minutes=5)).isoformat(timespec="seconds"),
        resumable=False,
    )
    assert _spec(root, "hj-t.n", 3.0).acquire()[0]
    submit._recover_after_reboot(jobs_a)  # pyright: ignore[reportPrivateUsage]
    saved_a = json.loads((dir_a / "job.json").read_text(encoding="utf-8"))
    assert saved_a["state"] == "disappeared"
    assert not (root / "hj-t.n.json").exists()

    # Case B: never started -> recovered, stale lease released, space declaration preserved.
    out_dir = tmp_path / "out-b"
    out_dir.mkdir()
    jobs_b = tmp_path / "jobs-b"
    dir_b = jobs_b / "t" / "n"
    _record(
        dir_b,
        root,
        state="queued",
        submitted_at=(boot_time - timedelta(minutes=10)).isoformat(timespec="seconds"),
        started_at=None,
        resumable=False,
        paths=[str(out_dir.resolve())],
    )
    assert _spec(root, "hj-t.n", 3.0).acquire()[0]
    submit._recover_after_reboot(jobs_b)  # pyright: ignore[reportPrivateUsage]
    saved_b = json.loads((dir_b / "job.json").read_text(encoding="utf-8"))
    assert saved_b["state"] == "queued"
    assert saved_b["reboot_recovery_count"] == 1
    assert not (root / "hj-t.n.json").exists()
    recovered_spec = conditions.load_job_space_lease(dir_b)
    assert recovered_spec is not None
    assert recovered_spec.need_gib == 3.0
    assert recovered_spec.paths == (str(out_dir.resolve()),)


def test_k6_one_hundred_waiters_with_space_lease_guard_hold_under_0_2s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = tmp_path / "queue"
    queue.mkdir()
    (queue / "queue.counter").write_text("0", encoding="ascii")
    ready = tmp_path / "holders-ready"
    release = tmp_path / "holders-release"
    code = (
        "import fcntl, json, os, sys, time, uuid\n"
        "from pathlib import Path\n"
        "queue = Path(sys.argv[1]); ready = Path(sys.argv[2]); release = Path(sys.argv[3])\n"
        "fds = []\n"
        "for ticket in range(2, 102):\n"
        "    path = queue / f'wait-general-{ticket:020d}-{os.getpid()}-{uuid.uuid4().hex}.lock'\n"
        "    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)\n"
        "    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    value = {'label': f'queued-{ticket}', 'pid': os.getpid(), 'ticket': ticket,\n"
        "             'lane': 'general', 'eligible': True}\n"
        "    os.write(fd, json.dumps(value).encode())\n"
        "    fds.append(fd)\n"
        "ready.touch()\n"
        "while not release.exists(): time.sleep(.002)\n"
        "for fd in fds: os.close(fd)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(queue), str(ready), str(release)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    _wait_until(ready.exists, timeout=3, message="100 synthetic waiter locks were not prepared")

    guard_started: dict[int, float] = {}
    guard_elapsed: list[float] = []
    original_locked_descriptor = heavy_slot._locked_descriptor  # pyright: ignore[reportPrivateUsage]
    original_close = os.close

    def track_lock(directory: Path, name: str) -> int:
        descriptor: int = original_locked_descriptor(directory, name)
        if name == "queue.guard":
            guard_started[descriptor] = time.perf_counter()
        return descriptor

    def track_close(descriptor: int) -> None:
        started_at = guard_started.pop(descriptor, None)
        if started_at is not None:
            guard_elapsed.append(time.perf_counter() - started_at)
        original_close(descriptor)

    monkeypatch.setattr(heavy_slot, "_locked_descriptor", track_lock)
    monkeypatch.setattr(heavy_slot.os, "close", track_close)

    polls = {"n": 0}

    def slow_space_check() -> tuple[bool, str]:
        time.sleep(0.012)
        polls["n"] += 1
        if polls["n"] >= 2:
            release.touch()
            return True, "ACQUIRED"
        return False, "INSUFFICIENT_SPACE"

    try:
        got = heavy_slot.wait_for_slot(
            "measured-space-waiter",
            directory=queue,
            capacity=1,
            wait_seconds=None,
            report_seconds=1,
            poll_seconds=0.002,
            space_lease_try_acquire=slow_space_check,
            space_lease_can_acquire=slow_space_check,
            space_poll_seconds=0.005,
            emit=lambda _line: None,
        )
        assert got is not None
        got.close()
    finally:
        release.touch()
        child.wait(timeout=3)
    assert guard_elapsed
    print(f"K6_SPACE_MAX_QUEUE_GUARD_HOLD_SECONDS={max(guard_elapsed):.9f}")
    assert max(guard_elapsed) <= 0.2, guard_elapsed
    assert child.returncode == 0, child.stderr.read() if child.stderr is not None else ""


def test_undeclared_job_is_unchanged(
    space: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root: Path = space["root"]
    jobs = tmp_path / "jobs"
    locks = tmp_path / "locks"
    locks.mkdir()
    monkeypatch.setattr(submit, "_launchctl", _fake_launchctl)

    rc = submit.main(
        [
            "--state-root",
            str(jobs),
            "submit",
            "--task-id",
            "plain",
            "--name",
            "job",
            "--lock-directory",
            str(locks),
            "--",
            sys.executable,
            "-c",
            "pass",
        ]
    )
    assert rc == 0
    saved = json.loads((jobs / "plain" / "job" / "job.json").read_text(encoding="utf-8"))
    assert "space_lease" not in saved
    assert list(root.glob("*.json")) == []
    assert conditions.space_lease_from_record({"state": "queued"}) is None

    rc_bad = submit.main(
        [
            "--state-root",
            str(jobs),
            "submit",
            "--task-id",
            "plain",
            "--name",
            "bad-path-only",
            "--lock-directory",
            str(locks),
            "--reserve-space-path",
            str(tmp_path),
            "--",
            sys.executable,
            "-c",
            "pass",
        ]
    )
    assert rc_bad == 2
