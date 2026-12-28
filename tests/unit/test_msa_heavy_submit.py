"""Tests for one-shot heavy-job submission; a fake launchctl stands in for launchd."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "msa_heavy_submit.py"
SLOT_TOOL = ROOT / "tools" / "msa_heavy_slot.py"
TASK = "test-task"

# Implements bootstrap, print, and bootout the way launchd treats a RunAtLoad job
# without KeepAlive: a new process group, a clean environment, and only the main
# process signalled on bootout before the rest of the group is removed.
FAKE_LAUNCHCTL = r"""
import json, os, plistlib, signal, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXTRA = json.loads((HERE / "extra-environment.json").read_text())

def alive(pid):
    state = subprocess.run(
        ["ps", "-p", str(pid), "-o", "state="], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")

action, target = sys.argv[1], sys.argv[2]
with (HERE / "calls.log").open("a") as calls:
    calls.write(" ".join(sys.argv[1:]) + "\n")
if action == "bootstrap":
    if (HERE / "refuse-bootstrap").exists():
        print("Bootstrap failed: 5: Input/output error", file=sys.stderr)
        raise SystemExit(5)
    job = plistlib.loads(Path(sys.argv[3]).read_bytes())
    record = HERE / (job["Label"] + ".loaded")
    if record.exists():
        raise SystemExit(5)
    environment = {"PATH": "/usr/bin:/bin", **job.get("EnvironmentVariables", {}), **EXTRA}
    with open(job["StandardOutPath"], "ab") as log:
        child = subprocess.Popen(
            job["ProgramArguments"],
            cwd=job["WorkingDirectory"],
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    record.write_text(str(child.pid))
    raise SystemExit(0)
record = HERE / (target.rsplit("/", 1)[1] + ".loaded")
if not record.exists():
    raise SystemExit(113 if action == "print" else 3)
pid = int(record.read_text())
if action == "print":
    if alive(pid):
        print(f"x = {{\n\tstate = running\n\truns = 1\n\tpid = {pid}\n}}")
    else:
        print("x = {\n\tstate = not running\n\truns = 1\n\tlast exit code = 0\n}")
    raise SystemExit(0)
record.unlink()
if os.getpgrp() != pid and alive(pid):
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 5
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass
"""


class Launchd:
    def __init__(self, root: Path) -> None:
        self.directory = root / "fake-launchd"
        self.directory.mkdir()
        self.jobs = root / "jobs"
        self.locks = root / "locks"
        self.locks.mkdir()
        self.memory = root / "memory-percent"
        self.memory.write_text("80", encoding="utf-8")
        self.program = self.directory / "launchctl"
        self.program.write_text(f"#!{sys.executable}\n{FAKE_LAUNCHCTL}", encoding="utf-8")
        self.program.chmod(0o755)
        (self.directory / "extra-environment.json").write_text(
            json.dumps(
                {
                    "MSA_HEAVYJOB_LAUNCHCTL": str(self.program),
                    "MSA_HEAVY_SLOT_GUARD_ROOT": str(root / "guard"),
                    "MSA_HEAVY_SLOT_POLL_SECONDS": "0.02",
                    "PYTEST_CURRENT_TEST": "no power check",
                    # Synthetic memory readings; ample unless the file says otherwise.
                    "MSA_HEAVY_SLOT_TESTING": "1",
                    "MSA_HEAVY_SLOT_TEST_MEMORY_FILE": str(root / "memory-percent"),
                    "MSA_HEAVY_SLOT_TEST_MEMORY_POLL_SECONDS": "0.02",
                }
            ),
            encoding="utf-8",
        )
        self.environment = {
            key: value for key, value in os.environ.items() if not key.startswith("MSA_HEAVY")
        }
        self.environment["MSA_HEAVYJOB_LAUNCHCTL"] = str(self.program)

    def command(self, *args: str) -> list[str]:
        return [sys.executable, "-B", str(TOOL), "--state-root", str(self.jobs), *args]

    def call(self, *args: str, **environment: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.command(*args),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env={**self.environment, **environment},
        )

    def submit_args(self, name: str, *command: str, extra: tuple[str, ...] = ()) -> list[str]:
        options = ["submit", "--task-id", TASK, "--name", name]
        return [*options, "--lock-directory", str(self.locks), *extra, "--", *command]

    def submit(
        self, name: str, *command: str, extra: tuple[str, ...] = (), **environment: str
    ) -> dict[str, Any]:
        result = self.call(*self.submit_args(name, *command, extra=extra), **environment)
        assert result.returncode == 0, result.stderr
        return cast(dict[str, Any], json.loads(result.stdout))

    def status(self, name: str, task: str = TASK) -> dict[str, Any]:
        result = self.call("status", "--task-id", task, "--name", name)
        assert result.returncode == 0, result.stderr
        return cast(dict[str, Any], json.loads(result.stdout))

    def wait(self, name: str) -> subprocess.CompletedProcess[str]:
        return self.call("wait", "--task-id", TASK, "--name", name, "--poll-seconds", "0.05")

    def record(self, name: str) -> Path:
        return self.jobs / TASK / name / "job.json"

    def loaded(self) -> list[str]:
        return sorted(path.stem for path in self.directory.glob("*.loaded"))

    def output(self, name: str) -> str:
        return (self.record(name).parent / "output.log").read_text(encoding="utf-8")


@pytest.fixture
def launchd(tmp_path: Path) -> Iterator[Launchd]:
    fake = Launchd(tmp_path)
    yield fake
    for path in fake.directory.glob("*.loaded"):
        with contextlib.suppress(OSError):
            os.killpg(int(path.read_text()), signal.SIGKILL)


def _until(condition: Callable[[], bool], seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition was not met"
        time.sleep(0.02)


def _python(code: str, *args: str) -> list[str]:
    return [sys.executable, "-B", "-c", code, *args]


# Appends one line per execution, then stays until the release file appears.
COUNT_AND_HOLD = (
    "import sys, time; from pathlib import Path; "
    "Path(sys.argv[1]).open('a').write('ran\\n'); "
    "\nwhile not Path(sys.argv[2]).exists(): time.sleep(0.02)"
)


def test_jobs_outlive_submitter_group_and_keep_their_ticket(
    launchd: Launchd, tmp_path: Path
) -> None:
    release = tmp_path / "release"
    commands = [
        launchd.command(
            *launchd.submit_args(
                name,
                *_python(COUNT_AND_HOLD, str(tmp_path / name), str(release)),
                extra=("--env", "MSA_HEAVY_SLOT_COUNT"),
            )
        )
        for name in ("first", "second")
    ]
    script = (
        "import json, subprocess, sys, time; "
        "[subprocess.run(c, check=True) for c in json.loads(sys.argv[1])]; time.sleep(60)"
    )
    submitter = subprocess.Popen(
        [sys.executable, "-B", "-c", script, json.dumps(commands)],
        env={**launchd.environment, "MSA_HEAVY_SLOT_COUNT": "1"},
        stdout=subprocess.DEVNULL,
        start_new_session=True,
    )

    def tickets() -> list[str]:
        return [path.name for path in launchd.locks.glob("wait-*.lock")]

    try:
        _until(lambda: (tmp_path / "first").exists() or (tmp_path / "second").exists())
        _until(lambda: len(tickets()) == 1)
        before = tickets()
    finally:
        os.killpg(submitter.pid, signal.SIGKILL)
        submitter.wait(timeout=10)
    assert tickets() == before
    release.touch()
    for name in ("first", "second"):
        assert launchd.wait(name).returncode == 0
        assert (tmp_path / name).read_text() == "ran\n"
    _until(lambda: launchd.loaded() == [])


def test_same_name_runs_once(launchd: Launchd, tmp_path: Path) -> None:
    marker = tmp_path / "runs"
    command = _python(
        "import sys; from pathlib import Path; Path(sys.argv[1]).open('a').write('ran\\n')",
        str(marker),
    )
    records = [launchd.submit("once", *command) for _ in range(5)]
    assert len({record["submitted_at"] for record in records}) == 1
    assert launchd.wait("once").returncode == 0
    launchd.submit("once", *command)
    assert marker.read_text() == "ran\n"
    calls = (launchd.directory / "calls.log").read_text()
    assert calls.count("bootstrap ") == 1

    # A second start of the same job directory must not run the command again.
    again = subprocess.run(
        [sys.executable, "-B", str(TOOL), "_run", str(launchd.record("once").parent)],
        env=launchd.environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert again.returncode == 0
    assert marker.read_text() == "ran\n"


@pytest.mark.parametrize(
    ("command", "state", "code", "wait_code"),
    [
        (_python("pass"), "succeeded", 0, 0),
        (_python("raise SystemExit(7)"), "failed", 7, 7),
        (_python("import os, signal; os.kill(os.getpid(), signal.SIGKILL)"), "failed", -9, 137),
    ],
)
def test_reports_how_the_command_ended(
    launchd: Launchd, command: list[str], state: str, code: int, wait_code: int
) -> None:
    launchd.submit("end", *command)
    assert launchd.wait("end").returncode == wait_code
    record = launchd.status("end")
    assert (record["state"], record["exit_code"]) == (state, code)
    assert record["started_at"] and record["ended_at"]
    _until(lambda: launchd.loaded() == [])


def test_rejects_missing_executable_before_creating_a_job_record(launchd: Launchd) -> None:
    result = launchd.call(
        *launchd.submit_args("missing-executable", "msa-no-such-executable")
    )
    assert result.returncode == 2
    assert "first word is not an executable" in result.stderr
    assert not launchd.record("missing-executable").exists()


@pytest.mark.parametrize("item_removed", [True, False])
def test_job_without_end_record_shows_disappeared(
    launchd: Launchd, tmp_path: Path, item_removed: bool
) -> None:
    marker = tmp_path / "started"
    launchd.submit("lost", *_python(COUNT_AND_HOLD, str(marker), str(tmp_path / "never")))
    _until(marker.exists)
    loaded = launchd.directory / "com.msa.heavyjob.test-task.lost.loaded"
    os.killpg(int(loaded.read_text()), signal.SIGKILL)
    if item_removed:  # as after a reboot
        loaded.unlink()
    _until(lambda: launchd.status("lost")["state"] != "running")
    record = launchd.status("lost")
    assert (record["state"], record["exit_code"]) == ("disappeared", None)
    assert launchd.wait("lost").returncode == 1
    assert launchd.loaded() == []


def test_stop_is_limited_to_its_own_job_and_live_pid(launchd: Launchd, tmp_path: Path) -> None:
    marker = tmp_path / "started"
    launchd.submit("long", *_python(COUNT_AND_HOLD, str(marker), str(tmp_path / "never")))
    _until(marker.exists)
    record_path = launchd.record("long")
    original = record_path.read_text(encoding="utf-8")

    def stop(task: str = TASK) -> subprocess.CompletedProcess[str]:
        return launchd.call("stop", "--task-id", task, "--name", "long")

    assert stop("other-task").returncode != 0
    for change in (
        {"task_id": "other-task"},
        {"label": "com.lottolab.b649-goalc-r1"},
        {"pid_start": "Thu Jan  1 00:00:00 1970"},
        {"pid": os.getpid()},
    ):
        record_path.write_text(json.dumps({**json.loads(original), **change}), encoding="utf-8")
        refused = stop()
        assert refused.returncode != 0, change
        assert launchd.loaded() == ["com.msa.heavyjob.test-task.long"]
    assert "bootout" not in (launchd.directory / "calls.log").read_text()

    record_path.write_text(original, encoding="utf-8")
    result = stop()
    assert result.returncode == 0, result.stderr
    assert launchd.status("long")["state"] == "stopped"
    assert launchd.loaded() == []


@pytest.mark.parametrize(
    "command",
    [
        ["tool.py", "--execute"],
        ["tool.py", "--execute=yes"],
        ["tool.py", "--exec"],
        ["bash", "-lc", "tool.py --execute; true"],
        ["python", "tools/msa_merge.py", "--source", "/stage.sqlite"],
        ["python", "tools/msa_promote.py"],
        ["lottolab", "db-registry", "add-writable", "x.db"],
        ["bash", "-lc", "echo y | python tool.py"],
        ["bash", "-lc", "yes | python tool.py"],
    ],
)
def test_refuses_commands_that_need_the_owner(launchd: Launchd, command: list[str]) -> None:
    result = launchd.call(*launchd.submit_args("danger", *command))
    assert result.returncode == 2
    assert "refusing" in result.stderr
    assert not launchd.jobs.exists()
    assert launchd.loaded() == []


def test_passes_only_listed_variables_and_records_no_values(
    launchd: Launchd, tmp_path: Path
) -> None:
    seen = tmp_path / "seen.json"
    command = _python(
        "import json, os, sys; json.dump(dict(os.environ), open(sys.argv[1], 'w'))", str(seen)
    )
    values = {
        "PYTHONPATH": "value-for-pythonpath",
        "LISTED": "value-for-listed",
        "UNLISTED": "value-for-unlisted",
        "API_TOKEN": "value-for-token",
    }
    for name in ("API_TOKEN", "NOT_SET_ANYWHERE"):
        refused = launchd.call(
            *launchd.submit_args("env", *command, extra=("--env", name)), **values
        )
        assert refused.returncode == 2
    launchd.submit("env", *command, extra=("--env", "LISTED"), **values)
    assert launchd.wait("env").returncode == 0
    inherited = json.loads(seen.read_text(encoding="utf-8"))
    assert inherited["PYTHONPATH"] == "value-for-pythonpath"
    assert inherited["LISTED"] == "value-for-listed"
    assert inherited["PATH"] == launchd.environment["PATH"]
    assert "UNLISTED" not in inherited and "API_TOKEN" not in inherited
    assert inherited["MSA_HEAVY_SLOT_HELD"] == "1"
    for path in launchd.record("env").parent.iterdir():
        assert b"value-for-" not in path.read_bytes(), path.name


def test_failed_bootstrap_leaves_the_name_free(launchd: Launchd) -> None:
    refusal = launchd.directory / "refuse-bootstrap"
    refusal.touch()
    result = launchd.call(*launchd.submit_args("retry", *_python("pass")))
    assert result.returncode == 1
    assert "Bootstrap failed: 5" in result.stderr
    refusal.unlink()
    launchd.submit("retry", *_python("pass"))
    assert launchd.wait("retry").returncode == 0


def test_job_definition_is_one_shot(launchd: Launchd) -> None:
    launchd.submit("shape", *_python("pass"))
    assert launchd.wait("shape").returncode == 0
    directory = launchd.record("shape").parent
    specification = importlib.util.spec_from_file_location("msa_heavy_submit", TOOL)
    assert specification is not None and specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    job = module.plistlib.loads((directory / "job.plist").read_bytes())
    assert job["Label"] == "com.msa.heavyjob.test-task.shape"
    assert job["RunAtLoad"] is True
    assert "KeepAlive" not in job and "EnvironmentVariables" not in job
    assert "start" in launchd.output("shape").lower()


def test_low_memory_keeps_the_job_queued_until_it_recovers(
    launchd: Launchd, tmp_path: Path
) -> None:
    launchd.memory.write_text("5", encoding="utf-8")
    marker = tmp_path / "ran"
    launchd.submit("memory", *_python("import sys; open(sys.argv[1], 'w')", str(marker)))
    _until(lambda: "MEMORY_WAIT available=5%" in launchd.output("memory"))
    record = launchd.status("memory")
    assert (record["state"], record["started_at"], record["exit_code"]) == ("queued", None, None)
    assert not marker.exists()
    launchd.memory.write_text("80", encoding="utf-8")
    assert launchd.wait("memory").returncode == 0
    assert marker.exists()
    assert launchd.status("memory")["state"] == "succeeded"


def test_resumable_exit_75_retries_once_without_duplicate_start(
    launchd: Launchd, tmp_path: Path
) -> None:
    checkpoint = tmp_path / "checkpoint.json"
    audit = tmp_path / "cell-audit"
    code = (
        "import json, sys; from pathlib import Path\n"
        "checkpoint, audit = map(Path, sys.argv[1:3])\n"
        "cells = json.loads(checkpoint.read_text()) if checkpoint.exists() else []\n"
        "start = len(cells); end = min(1000, start + 334)\n"
        "cells.extend(range(start, end))\n"
        "checkpoint.write_text(json.dumps(cells))\n"
        "with audit.open('a') as stream:\n"
        "    stream.writelines(f'{cell}\\n' for cell in range(start, end))\n"
        "raise SystemExit(75 if end < 1000 else 0)\n"
    )
    launchd.submit(
        "resumable",
        *_python(code, str(checkpoint), str(audit)),
        extra=(
            "--resumable",
            "--min-free-memory-percent",
            "20",
            "--max-retries",
            "2",
        ),
    )
    _until(lambda: launchd.status("resumable").get("state") == "waiting_resources")
    paused = launchd.status("resumable")
    assert isinstance(paused.get("paused_minutes"), (float, int))
    assert paused.get("paused_since") is not None
    assert launchd.wait("resumable").returncode == 0
    record = launchd.status("resumable")
    assert record["state"] == "succeeded"
    assert record["retry_count"] == 2
    assert record["max_total_hours"] == 24
    assert record["paused_seconds"] >= 0
    assert record["paused_minutes"] >= 0
    assert json.loads(checkpoint.read_text(encoding="utf-8")) == list(range(1000))
    assert audit.read_text(encoding="utf-8").splitlines() == [str(value) for value in range(1000)]


def test_resumable_job_stops_at_zero_retry_limit(launchd: Launchd, tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    command = _python(
        "from pathlib import Path; import sys; Path(sys.argv[1]).open('a').write('run\\n'); "
        "raise SystemExit(75)",
        str(attempts),
    )
    launchd.submit(
        "bounded-resume",
        *command,
        extra=(
            "--resumable",
            "--min-free-memory-percent",
            "20",
            "--max-retries",
            "0",
            "--max-total-hours",
            "1",
        ),
    )
    assert launchd.wait("bounded-resume").returncode == 75
    record = launchd.status("bounded-resume")
    assert record["state"] == "stopped_resources"
    assert record["retry_count"] == 1
    assert attempts.read_text(encoding="utf-8").splitlines() == ["run"]
