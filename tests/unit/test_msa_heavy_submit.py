"""Tests for durable heavy-job submission and process identity checks."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "msa_heavy_submit.py"


def _call(root: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(TOOL), "--state-root", str(root), *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=8,
    )


def _submit(
    root: Path, name: str, *command: str, lock_dir: Path | None = None
) -> dict[str, object]:
    args = ["submit", "--task-id", "test-task", "--name", name]
    selected_lock_dir = lock_dir or root / "test-slots"
    args += ["--lock-directory", str(selected_lock_dir)]
    args += ["--", *command]
    result = _call(root, *args)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _wait(root: Path, name: str, timeout: float = 8) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = _call(root, "status", "--task-id", "test-task", "--name", name)
        data = json.loads(result.stdout)
        if data["state"] in {"succeeded", "failed", "stopped", "disappeared"}:
            return data
        time.sleep(0.03)
    raise AssertionError("job did not finish")


def test_submission_survives_submitter_process_group_and_keeps_fifo_ticket(tmp_path: Path) -> None:
    root, locks = tmp_path / "jobs", tmp_path / "locks"
    locks.mkdir()
    blocker = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(ROOT / "tools" / "msa_heavy_slot.py"),
            "run",
            "--label",
            "blocker",
            "--",
            sys.executable,
            "-B",
            "-c",
            "import time; time.sleep(10)",
        ],
        env={**os.environ, "MSA_HEAVY_SLOT_DIR": str(locks), "MSA_HEAVY_SLOT_COUNT": "1"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    submitter: subprocess.Popen[str] | None = None
    try:
        deadline = time.monotonic() + 4
        while not list(locks.glob("slot-*.lock")) or not _slot_busy(locks):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        env = {**os.environ, "MSA_HEAVY_SLOT_DIR": str(locks), "MSA_HEAVY_SLOT_COUNT": "1"}
        invocation = [
            sys.executable,
            "-B",
            str(TOOL),
            "--state-root",
            str(root),
            "submit",
            "--task-id",
            "test-task",
            "--name",
            "survive",
            "--lock-directory",
            str(locks),
            "--",
            sys.executable,
            "-B",
            "-c",
            "print('finished')",
        ]
        shell_command = f"{shlex.join(invocation)}; sleep 30"
        submitter = subprocess.Popen(
            ["/bin/sh", "-c", shell_command],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        assert submitter.stdout is not None
        out = submitter.stdout.readline()
        assert out
        first = json.loads(out)
        assert first["state"] == "queued"
        ticket_line = _queued_ticket(locks, env)
        ticket = ticket_line.split("ticket=", 1)[1].split()[0]
        os.killpg(submitter.pid, signal.SIGKILL)
        assert submitter.wait(timeout=3) == -signal.SIGKILL
        ticket_after_line = _queued_ticket(locks, env)
        assert f"ticket={ticket} " in ticket_after_line
        assert ticket_after_line == ticket_line
        state = _wait(root, "survive")
        assert state["state"] == "succeeded"
        assert state["exit_code"] == 0
        assert "finished" in ((root / "test-task" / "survive" / "output.log").read_text())
        assert blocker.wait(timeout=3) == 0
    finally:
        if submitter is not None and submitter.poll() is None:
            os.killpg(submitter.pid, signal.SIGKILL)
            submitter.wait()
        if blocker.poll() is None:
            os.killpg(blocker.pid, signal.SIGKILL)
            blocker.wait()


def _slot_busy(directory: Path) -> bool:
    status = subprocess.run(
        [sys.executable, "-B", str(ROOT / "tools" / "msa_heavy_slot.py"), "status"],
        env={**os.environ, "MSA_HEAVY_SLOT_DIR": str(directory), "MSA_HEAVY_SLOT_COUNT": "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    return "MSA_HEAVY_SLOT_ACTIVE=1" in status.stdout


def _queued_ticket(directory: Path, environment: dict[str, str]) -> str:
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        status = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tools" / "msa_heavy_slot.py"), "status"],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        for line in status.stdout.splitlines():
            if "label=test-task:survive" in line:
                return line
        time.sleep(0.02)
    raise AssertionError(f"no queued job found in {directory}")


def test_same_name_submitted_five_times_runs_once(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    records = [
        _submit(
            tmp_path / "jobs",
            "once",
            sys.executable,
            "-B",
            "-c",
            f"open({str(marker)!r}, 'a').write('x')",
        )
        for _ in range(5)
    ]
    assert len({record["job_id"] for record in records}) == 1
    assert _wait(tmp_path / "jobs", "once")["state"] == "succeeded"
    assert marker.read_text() == "x"


@pytest.mark.parametrize(
    ("name", "command", "state", "exit_code"),
    [
        ("ok", [sys.executable, "-B", "-c", "pass"], "succeeded", 0),
        ("bad", [sys.executable, "-B", "-c", "raise SystemExit(7)"], "failed", 7),
        ("missing", [str(Path("/definitely/not/an/executable"))], "failed", 127),
    ],
)
def test_completed_outcomes(
    name: str, command: list[str], state: str, exit_code: int, tmp_path: Path
) -> None:
    _submit(tmp_path / "jobs", name, *command)
    result = _wait(tmp_path / "jobs", name)
    assert (result["state"], result["exit_code"]) == (state, exit_code)
    assert result["started_at"] and result["ended_at"]


def test_sigkill_is_reported_as_disappeared(tmp_path: Path) -> None:
    record = _submit(
        tmp_path / "jobs", "kill", sys.executable, "-B", "-c", "import time; time.sleep(30)"
    )
    pid = int(record["pid"])
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        data = json.loads((tmp_path / "jobs" / "test-task" / "kill" / "job.json").read_text())
        if data["state"] == "running":
            break
        time.sleep(0.02)
    os.killpg(pid, signal.SIGKILL)
    result = _wait(tmp_path / "jobs", "kill")
    assert result["state"] == "disappeared"
    assert result["exit_code"] is None


def test_stop_checks_owner_and_pid_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "jobs"
    _submit(root, "owned", sys.executable, "-B", "-c", "import time; time.sleep(30)")
    bad_owner = _call(root, "stop", "--task-id", "other-task", "--name", "owned")
    assert bad_owner.returncode != 0

    import importlib.util

    spec = importlib.util.spec_from_file_location("msa_heavy_submit_tested", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_pid_start", lambda pid: "different process")
    directory = root / "test-task" / "owned"
    assert module._stop(directory, "test-task", "owned") == 1
    stopped = _call(root, "stop", "--task-id", "test-task", "--name", "owned")
    assert stopped.returncode == 0
    result = json.loads(stopped.stdout)
    assert result["state"] == "stopped"
    assert result["exit_code"] == -signal.SIGTERM


def test_execute_command_is_rejected(tmp_path: Path) -> None:
    for command in (
        ["python", "thing.py", "--execute"],
        ["python", "thing.py", "--execute=true"],
        ["sh", "-c", "python thing.py --execute"],
    ):
        result = _call(
            tmp_path / "jobs",
            "submit",
            "--task-id",
            "test-task",
            "--name",
            "blocked-" + str(len(command)),
            "--",
            *command,
        )
        assert result.returncode == 2
        assert "--execute" in result.stderr
