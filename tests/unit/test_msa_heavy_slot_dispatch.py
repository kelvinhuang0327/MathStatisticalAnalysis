from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SLOT_TOOL = ROOT / "tools" / "msa_heavy_slot.py"


def _environment(lock_directory: Path) -> dict[str, str]:
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("MSA_HEAVY_SLOT")
    }
    for name in ("CI", "PYTEST_CURRENT_TEST"):
        environment.pop(name, None)
    environment.update(
        {
            "PYTHONPATH": str(ROOT / "src"),
            "MSA_HEAVY_SLOT_DIR": str(lock_directory),
            "MSA_HEAVY_SLOT_COUNT": "1",
            "MSA_HEAVY_SLOT_POLL_SECONDS": "0.01",
            "MSA_HEAVY_SLOT_REPORT_SECONDS": "0.01",
            "MSA_HEAVY_SLOT_GUARD_ROOT": str(lock_directory.parent / "guard"),
            "MSA_HEAVY_SLOT_TESTING": "1",
            "MSA_HEAVY_SLOT_TEST_POWER_STATE": "ac",
        }
    )
    return environment


def _full_slot(lock_directory: Path) -> subprocess.Popen[str]:
    holder = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(SLOT_TOOL),
            "run",
            "--label",
            "test-holder",
            "--wait-forever",
            "--",
            sys.executable,
            "-B",
            "-c",
            "import sys; print('HOLDER_READY', flush=True); sys.stdin.readline()",
        ],
        cwd=ROOT,
        env=_environment(lock_directory),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "HOLDER_READY"
    from tools import msa_heavy_slot

    assert "MSA_HEAVY_SLOT_ACTIVE=1" in msa_heavy_slot.status_lines(
        directory=lock_directory, capacity=1
    )
    return holder


def _release_holder(holder: subprocess.Popen[str]) -> None:
    if holder.poll() is not None:
        return
    assert holder.stdin is not None
    holder.stdin.write("release\n")
    holder.stdin.flush()
    assert holder.wait(timeout=5) == 0


def test_replay_help_prints_with_a_full_test_queue_within_five_seconds(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    locks = tmp_path / "locks"
    holder = _full_slot(locks)
    script = (
        "import sys, time\n"
        "from lottolab.interfaces.cli import replay_backfill\n"
        "print('REPLAY_IMPORTED', flush=True)\n"
        "for option in ('-h', '--help'):\n"
        "    sys.argv = ['replay_backfill.py', option]\n"
        "    started = time.monotonic()\n"
        "    try:\n"
        "        replay_backfill.main()\n"
        "    except SystemExit as exc:\n"
        "        code = exc.code\n"
        "    else:\n"
        "        code = 0\n"
        "    print(f'HELP_RESULT={option},{code},{time.monotonic() - started:.3f}', flush=True)\n"
    )
    process: subprocess.Popen[str] | None = None
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                script,
            ],
            cwd=ROOT,
            env=_environment(locks),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "REPLAY_IMPORTED"
        started = time.monotonic()
        stdout, stderr = process.communicate(timeout=5)
        elapsed = time.monotonic() - started
        assert process.returncode == 0, stderr
        assert stdout.lower().count("usage:") == 2
        results = [line for line in stdout.splitlines() if line.startswith("HELP_RESULT=")]
        assert len(results) == 2
        assert all(line.split(",", 2)[1] == "0" for line in results)
        assert all(float(line.rsplit(",", 1)[1]) < 5 for line in results)
        assert elapsed < 5
        assert not list(locks.glob("wait-*.lock"))
        with capsys.disabled():
            print(f"K1_HELP {results[0]} {results[1]}; pair_wall_seconds={elapsed:.3f}", flush=True)
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        _release_holder(holder)


def test_real_replay_command_waits_in_the_full_test_queue(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    locks = tmp_path / "locks"
    holder = _full_slot(locks)
    queued: subprocess.Popen[str] | None = None
    script = (
        "import sys\n"
        "from lottolab.interfaces.cli.heavy_slot_dispatch import maybe_exec_under_slot\n"
        "print('DISPATCH_READY', flush=True)\n"
        "command = [sys.executable, '-B', '-m',\n"
        "          'lottolab.interfaces.cli.replay_backfill', '--lottery-type',\n"
        "          'BIG_LOTTO', '--all-strategies', '--all-draws']\n"
        "result = maybe_exec_under_slot('replay-backfill', command)\n"
        "print(f'DISPATCH_RETURNED={result}', flush=True)\n"
    )
    try:
        queued = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                script,
            ],
            cwd=ROOT,
            env=_environment(locks),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert queued.stdout is not None
        assert queued.stdout.readline().strip() == "DISPATCH_READY"
        started = time.monotonic()
        deadline = started + 5
        waiter: Path | None = None
        while time.monotonic() < deadline:
            waiters = list(locks.glob("wait-*.lock"))
            if waiters:
                waiter = waiters[0]
                break
            if queued.poll() is not None:
                break
            time.sleep(0.01)
        if waiter is None:
            return_code = queued.poll()
            if return_code is None:
                queued.terminate()
                return_code = queued.wait(timeout=5)
            stdout, stderr = queued.communicate(timeout=5)
            raise AssertionError(
                "real replay did not create a ticket in the test queue: "
                f"return_code={return_code}; stdout={stdout!r}; stderr={stderr!r}"
            )
        assert queued.poll() is None
        payload = json.loads(waiter.read_text(encoding="utf-8"))
        assert payload["label"] == "replay-backfill"
        assert time.monotonic() - started < 5
        with capsys.disabled():
            print(f"K1_REPLAY_TICKET seconds={time.monotonic() - started:.3f}", flush=True)
    finally:
        if queued is not None and queued.poll() is None:
            queued.terminate()
            try:
                queued.wait(timeout=5)
            except subprocess.TimeoutExpired:
                queued.kill()
                queued.wait(timeout=5)
        _release_holder(holder)
