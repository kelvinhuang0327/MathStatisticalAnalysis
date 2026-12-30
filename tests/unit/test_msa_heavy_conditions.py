"""Submit-time conditions and condition-aware FIFO scheduling tests."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from tools import msa_heavy_conditions as conditions
from tools import msa_heavy_slot as heavy_slot
from tools import msa_heavy_submit

GIB = 1024**3


def _git(root: Path, *arguments: str) -> str:
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(root),
            *arguments,
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _main_condition_repo(root: Path) -> None:
    root.mkdir()
    _git(root, "init", "-q")
    _git(
        root,
        "-c",
        "user.name=Condition Test",
        "-c",
        "user.email=condition-test@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")


def _condition_case(
    kind: str, root: Path
) -> tuple[conditions.ConditionChecker, Callable[[], None], Callable[[], None]]:
    environment = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    jobs_root = root / "jobs"
    project_root = root / "project"
    project_root.mkdir()
    if kind == "space":
        available: dict[str, Any] = {"bytes": 3 * GIB, "holders": ()}
        checker = conditions.ConditionChecker(
            {"free_gib": 2},
            project_root=project_root,
            jobs_root=jobs_root,
            cwd=root,
            environment=environment,
            task_id="task",
            space_root=root / "leases",
            space_snapshot=lambda: (available["bytes"], available["holders"]),
        )

        def fail() -> None:
            available["bytes"] = GIB
            available["holders"] = ("reservation=other-task",)

        def recover() -> None:
            available["bytes"] = 3 * GIB
            available["holders"] = ()

        return checker, fail, recover

    if kind == "main":
        main_root = root / "main-checkout"
        _main_condition_repo(main_root)
        checker = conditions.ConditionChecker(
            {"main_current": True},
            project_root=main_root,
            jobs_root=jobs_root,
            cwd=root,
            environment=environment,
            task_id="task",
        )

        def fail() -> None:
            _git(
                main_root,
                "-c",
                "user.name=Condition Test",
                "-c",
                "user.email=condition-test@example.invalid",
                "commit",
                "--allow-empty",
                "-m",
                "main advanced",
            )

        def recover() -> None:
            _git(main_root, "update-ref", "refs/remotes/origin/main", "HEAD")

        return checker, fail, recover

    if kind == "job":
        record = jobs_root / "previous-task" / "previous-job" / "job.json"
        record.parent.mkdir(parents=True)
        record.write_text(
            json.dumps({"state": "succeeded", "exit_code": 0}), encoding="utf-8"
        )
        checker = conditions.ConditionChecker(
            {"job_success": {"task_id": "previous-task", "name": "previous-job"}},
            project_root=project_root,
            jobs_root=jobs_root,
            cwd=root,
            environment=environment,
            task_id="task",
        )

        def fail() -> None:
            record.write_text(
                json.dumps({"state": "running", "exit_code": None}), encoding="utf-8"
            )

        def recover() -> None:
            record.write_text(
                json.dumps({"state": "succeeded", "exit_code": 0}), encoding="utf-8"
            )

        return checker, fail, recover

    if kind == "file":
        required = root / "required-input.bin"
        required.write_bytes(b"present")
        checker = conditions.ConditionChecker(
            {"files": [str(required)]},
            project_root=project_root,
            jobs_root=jobs_root,
            cwd=root,
            environment=environment,
            task_id="task",
        )

        def fail() -> None:
            required.unlink()

        def recover() -> None:
            required.write_bytes(b"restored")

        return checker, fail, recover

    state_file = root / "check-state.json"
    state_file.write_text("ready", encoding="utf-8")
    custom_code = (
        "from pathlib import Path; import sys; "
        "raise SystemExit(0 if Path(sys.argv[1]).read_text() == 'ready' else 4)"
    )
    custom = [
        sys.executable,
        "-c",
        custom_code,
        str(state_file),
    ]
    checker = conditions.ConditionChecker(
        {"checks": [custom]},
        project_root=project_root,
        jobs_root=jobs_root,
        cwd=root,
        environment=environment,
        task_id="task",
    )

    def fail() -> None:
        state_file.write_text("blocked", encoding="utf-8")

    def recover() -> None:
        state_file.write_text("ready", encoding="utf-8")

    return checker, fail, recover


@pytest.mark.parametrize("kind", ["space", "main", "job", "file", "custom"])
def test_each_condition_can_pass_fail_while_queued_and_recover(
    kind: str, tmp_path: Path
) -> None:
    checker, fail, recover = _condition_case(kind, tmp_path)
    assert checker.check(force_space=True).satisfied, kind

    # This is the submit-time refusal case and the same state while queued.
    fail()
    result = checker.check(force_space=True)
    assert not result.satisfied, kind
    assert result.missing, kind
    assert not checker.check(force_space=True).satisfied, kind

    recover()
    assert checker.check(force_space=True).satisfied, kind


@pytest.mark.parametrize("kind", ["space", "main", "job", "file", "custom"])
def test_each_unmet_condition_refuses_submission_without_a_job_record(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    checker, fail, _recover = _condition_case(kind, tmp_path)
    fail()

    def build_checker(*_args: object, **_kwargs: object) -> conditions.ConditionChecker:
        return checker

    monkeypatch.setattr(msa_heavy_submit, "ConditionChecker", build_checker)
    if kind == "space":
        requirement = ["--require-free-gib", "2"]
    elif kind == "main":
        requirement = ["--require-main-current"]
    elif kind == "job":
        requirement = ["--require-job-success", "previous-task/previous-job"]
    elif kind == "file":
        requirement = ["--require-file", str(tmp_path / "required-input.bin")]
    else:
        custom_checks = checker.conditions.get("checks")
        assert isinstance(custom_checks, list) and custom_checks
        requirement = ["--require-check", shlex.join(cast(list[str], custom_checks[0]))]

    state_root = tmp_path / "submitted-jobs"
    result = msa_heavy_submit.main(
        [
            "--state-root",
            str(state_root),
            "submit",
            "--task-id",
            "conditions",
            "--name",
            f"unmet-{kind}",
            *requirement,
            "--",
            sys.executable,
            "-c",
            "raise SystemExit(99)",
        ]
    )
    assert result == 75
    assert not (state_root / "conditions" / f"unmet-{kind}" / "job.json").exists()
    assert "CONDITIONS_NOT_MET at submit" in capsys.readouterr().err


def test_unmet_submit_condition_returns_without_a_job_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "not-created-yet"
    result = msa_heavy_submit.main(
        [
            "--state-root",
            str(tmp_path / "jobs"),
            "submit",
            "--task-id",
            "conditions",
            "--name",
            "missing-file",
            "--require-file",
            str(missing),
            "--",
            sys.executable,
            "-c",
            "pass",
        ]
    )
    assert result == 75
    assert not (tmp_path / "jobs" / "conditions" / "missing-file").exists()
    output = capsys.readouterr().err
    assert "file does not exist" in output
    assert "Not queued" in output


def test_missing_command_is_rejected_before_creating_job_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    result = msa_heavy_submit.main(
        [
            "--state-root",
            str(tmp_path / "jobs"),
            "submit",
            "--task-id",
            "conditions",
            "--name",
            "missing-command",
            "--",
            "msa-condition-no-such-executable",
        ]
    )
    assert result == 2
    assert not (tmp_path / "jobs" / "conditions" / "missing-command").exists()
    assert "pass environment variables with --env" in capsys.readouterr().err


def test_legacy_job_record_without_condition_fields_remains_readable(tmp_path: Path) -> None:
    path = tmp_path / "job.json"
    legacy = {
        "task_id": "older-task",
        "name": "older-job",
        "state": "queued",
        "command": [sys.executable, "-c", "pass"],
        "submitted_at": "2026-12-27T12:00:00+00:00",
    }
    path.write_text(json.dumps(legacy), encoding="utf-8")
    reader_name = "_read"
    read_job_record = cast(
        Callable[[Path], dict[str, Any] | None], getattr(msa_heavy_submit, reader_name)
    )
    assert read_job_record(path.parent) == legacy


def test_job_finished_condition_rejects_failed_terminal_job_and_waits_for_running_job(
    tmp_path: Path,
) -> None:
    jobs_root = tmp_path / "jobs"
    job_path = jobs_root / "prior" / "batch" / "job.json"
    job_path.parent.mkdir(parents=True)
    job_path.write_text(json.dumps({"state": "running"}), encoding="utf-8")
    checker = conditions.ConditionChecker(
        {"job_finished": {"task_id": "prior", "name": "batch"}},
        project_root=tmp_path,
        jobs_root=jobs_root,
        cwd=tmp_path,
        environment=os.environ,
        task_id="current",
    )
    waiting = checker.check()
    assert not waiting.satisfied and not waiting.impossible
    job_path.write_text(json.dumps({"state": "failed", "exit_code": 1}), encoding="utf-8")
    failed = checker.check()
    assert not failed.satisfied and failed.impossible
    assert "state=failed" in failed.missing[0]
    job_path.write_text(json.dumps({"state": "succeeded", "exit_code": 0}), encoding="utf-8")
    succeeded = checker.check()
    assert succeeded.satisfied and not succeeded.impossible


def test_custom_check_exit_78_marks_condition_impossible(tmp_path: Path) -> None:
    checker = conditions.ConditionChecker(
        {"checks": [[sys.executable, "-c", "raise SystemExit(78)"]]},
        project_root=tmp_path,
        jobs_root=tmp_path / "jobs",
        cwd=tmp_path,
        environment=os.environ,
        task_id="current",
    )
    result = checker.check()
    assert result.impossible and not result.satisfied
    assert "declared condition impossible" in result.missing[0]


def test_waiter_drops_permanently_blocked_condition_without_waiting(tmp_path: Path) -> None:
    messages: list[str] = []
    with pytest.raises(heavy_slot.ConditionImpossible):
        heavy_slot.wait_for_slot(
            "impossible",
            directory=tmp_path / "queue",
            wait_seconds=None,
            emit=messages.append,
            condition_timeout_seconds=0.02,
            condition_poll_seconds=0.005,
            condition_check=lambda _force: conditions.ConditionResult(
                False, ("prior job finished with state=failed",), True
            ),
        )
    assert any("CONDITION_IMPOSSIBLE" in line for line in messages)
    assert not list((tmp_path / "queue").glob("wait-*.lock"))


def test_waiter_rejects_permanent_space_lease_block_without_waiting(tmp_path: Path) -> None:
    messages: list[str] = []
    with pytest.raises(heavy_slot.ConditionImpossible):
        heavy_slot.wait_for_slot(
            "invalid-path",
            directory=tmp_path / "queue",
            wait_seconds=None,
            emit=messages.append,
            space_lease_try_acquire=lambda: (False, "APFS_CLONE_IN_PATH"),
        )
    assert any("SPACE_LEASE_REJECTED" in line and "APFS_CLONE_IN_PATH" in line for line in messages)
    assert not list((tmp_path / "queue").glob("wait-*.lock"))


def _wait_for_waiter(
    directory: Path,
    label: str,
    *,
    eligible: bool | None = None,
    predicate: Callable[[dict[str, Any]], bool] | None = None,
    timeout: float = 10,
) -> tuple[Path, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    last_error = "no matching waiter file"
    while time.monotonic() < deadline:
        for path in directory.glob("wait-*.lock"):
            try:
                raw = path.read_text(encoding="utf-8")
                value = json.loads(raw)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                last_error = f"{path.name}: {type(exc).__name__}: {exc}"
                continue
            if not isinstance(value, dict):
                last_error = f"{path.name}: waiter snapshot is not an object"
                continue
            state = cast(dict[str, Any], value)
            if state.get("label") != label:
                continue
            if eligible is not None and state.get("eligible", True) is not eligible:
                continue
            if predicate is not None and not predicate(state):
                continue
            return path, state
        time.sleep(0.002)
    raise AssertionError(
        f"waiter {label!r} was not published with eligible={eligible!r} "
        f"and requested state before timeout: {last_error}"
    )


def test_wait_for_waiter_retries_empty_and_partial_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "wait-first.lock"
    path.touch()
    snapshots = iter(
        [
            "",
            '{"label":"first","eligible":',
            '{"label":"first","eligible":false,"slot_capacity_blocked":false}',
        ]
    )

    def read_text(
        _path: Path, encoding: str | None = None, errors: str | None = None
    ) -> str:
        del encoding, errors
        return next(snapshots)

    monkeypatch.setattr(Path, "read_text", read_text)

    resolved, state = _wait_for_waiter(tmp_path, "first", eligible=False, timeout=0.2)

    assert resolved == path
    assert state == {
        "label": "first",
        "eligible": False,
        "slot_capacity_blocked": False,
    }


def test_wait_for_waiter_rejects_permanently_malformed_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "wait-first.lock"
    path.touch()

    def read_text(
        _path: Path, encoding: str | None = None, errors: str | None = None
    ) -> str:
        del _path, encoding, errors
        return "{"

    monkeypatch.setattr(Path, "read_text", read_text)

    with pytest.raises(AssertionError, match="JSONDecodeError"):
        _wait_for_waiter(tmp_path, "first", timeout=0.01)


def test_pre_slot_recheck_blocks_a_condition_that_changed_after_queue_check(
    tmp_path: Path,
) -> None:
    results = [True, False, True, True]
    calls = 0

    def check(_force_space: bool) -> conditions.ConditionResult:
        nonlocal calls
        index = min(calls, len(results) - 1)
        calls += 1
        return conditions.ConditionResult(
            results[index], ("changed",) if not results[index] else ()
        )

    lease = heavy_slot.wait_for_slot(
        "pre-slot-check",
        directory=tmp_path / "queue",
        capacity=1,
        wait_seconds=1,
        report_seconds=1,
        poll_seconds=0.001,
        condition_check=check,
        condition_timeout_seconds=1,
        condition_poll_seconds=0.005,
        emit=lambda _line: None,
    )
    assert lease is not None
    lease.close()
    assert calls >= 4


def _start_full_queue(
    tmp_path: Path, lock_directory: Path
) -> tuple[subprocess.Popen[str], Path, Path, Path]:
    ready = tmp_path / "full-ready"
    release_one = tmp_path / "release-one"
    release_two = tmp_path / "release-two"
    release_three = tmp_path / "release-three"
    code = (
        "import fcntl, os, sys, time\n"
        "from pathlib import Path\n"
        "directory = Path(sys.argv[1])\n"
        "releases = [Path(item) for item in sys.argv[2:5]]\n"
        "ready = Path(sys.argv[5])\n"
        "fds = []\n"
        "for number in range(1, 4):\n"
        "    fd = os.open(directory / f'slot-{number}.lock', os.O_RDWR | os.O_CREAT, 0o666)\n"
        "    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    fds.append(fd)\n"
        "ready.touch()\n"
        "for fd, release in zip(fds, releases, strict=True):\n"
        "    while not release.exists(): time.sleep(0.002)\n"
        "    fcntl.lockf(fd, fcntl.LOCK_UN)\n"
        "    os.close(fd)\n"
    )
    child = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            code,
            str(lock_directory),
            str(release_one),
            str(release_two),
            str(release_three),
            str(ready),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 3
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.002)
    assert ready.exists(), "test queue holder did not acquire all three slots"
    return child, release_one, release_two, release_three


def _start_waiting_process(
    queue: Path,
    label: str,
    output: Path,
    release: Path,
    *,
    condition_file: Path | None = None,
) -> subprocess.Popen[str]:
    code = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from tools.msa_heavy_slot import ConditionResult, wait_for_slot\n"
        "queue, label, output, release = map(Path, sys.argv[1:5])\n"
        "condition_file = None if sys.argv[5] == '-' else Path(sys.argv[5])\n"
        "def check(_force):\n"
        "    allowed = condition_file is None or condition_file.read_text() == 'ready'\n"
        "    return ConditionResult(allowed, () if allowed else ('first prerequisite',))\n"
        "lease = wait_for_slot(label.name, directory=queue, capacity=3, wait_seconds=30,\n"
        "                      report_seconds=1, poll_seconds=.002,\n"
        "                      condition_check=None if condition_file is None else check,\n"
        "                      condition_poll_seconds=.005, emit=lambda _line: None)\n"
        "if lease is None: raise SystemExit(3)\n"
        "output.write_text(label.name)\n"
        "while not release.exists(): time.sleep(.002)\n"
        "lease.close()\n"
    )
    return subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            code,
            str(queue),
            label,
            str(output),
            str(release),
            str(condition_file) if condition_file is not None else "-",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


@pytest.mark.parametrize("attempt", range(10))
def test_ineligible_waiter_yields_and_recovers_in_original_fifo_order(
    attempt: int, tmp_path: Path
) -> None:
    queue = tmp_path / f"queue-{attempt}"
    queue.mkdir()
    child, release_one, release_two, release_three = _start_full_queue(tmp_path, queue)
    condition_file = tmp_path / "first-condition"
    condition_file.write_text("blocked", encoding="utf-8")
    second_release = tmp_path / "second-release"
    first_release = tmp_path / "first-release"
    later_release = tmp_path / "later-release"
    second_output = tmp_path / "second-started"
    first_output = tmp_path / "first-started"
    later_output = tmp_path / "later-started"
    first_process: subprocess.Popen[str] | None = None
    second_process: subprocess.Popen[str] | None = None
    later_process: subprocess.Popen[str] | None = None
    try:
        first_process = _start_waiting_process(
            queue,
            "first",
            first_output,
            first_release,
            condition_file=condition_file,
        )
        _, first_state = _wait_for_waiter(
            queue,
            "first",
            eligible=False,
            predicate=lambda value: "slot_capacity_blocked" in value,
        )
        assert first_state["slot_capacity_blocked"] is False
        reason_line = next(
            line
            for line in heavy_slot.status_lines(directory=queue)
            if line.startswith("WAITING_REASON label=first ")
        )
        assert "conditions=" in reason_line
        assert "slot capacity" not in reason_line
        second_process = _start_waiting_process(
            queue, "second", second_output, second_release
        )
        _, second_state = _wait_for_waiter(
            queue,
            "second",
            eligible=True,
            predicate=lambda value: "slot_capacity_blocked" in value,
        )
        assert second_state["slot_capacity_blocked"] is True

        release_one.touch()
        deadline = time.monotonic() + 10
        while not second_output.exists() and time.monotonic() < deadline:
            time.sleep(0.002)
        assert second_output.exists()

        condition_file.write_text("ready", encoding="utf-8")
        _wait_for_waiter(queue, "first", eligible=True)
        later_process = _start_waiting_process(
            queue, "later", later_output, later_release
        )
        _wait_for_waiter(queue, "later", eligible=True)

        release_two.touch()
        deadline = time.monotonic() + 10
        while not first_output.exists() and time.monotonic() < deadline:
            time.sleep(0.002)
        assert first_output.exists()

        release_three.touch()
        deadline = time.monotonic() + 10
        while not later_output.exists() and time.monotonic() < deadline:
            time.sleep(0.002)
        assert later_output.exists()
        assert [second_output.read_text(), first_output.read_text(), later_output.read_text()] == [
            "second",
            "first",
            "later",
        ]
    finally:
        release_one.touch()
        release_two.touch()
        release_three.touch()
        for release_path in (second_release, first_release, later_release):
            release_path.touch()
        cleanup_errors: list[str] = []
        for process in (first_process, second_process, later_process):
            if process is not None:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=3)
                    cleanup_errors.append(f"terminated waiter process pid={process.pid}")
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)
            cleanup_errors.append(f"terminated queue holder process pid={child.pid}")
        for process in (first_process, second_process, later_process, child):
            if process is not None and process.returncode != 0:
                detail = (
                    process.stderr.read()
                    if process.stderr is not None
                    else "queue worker failed"
                )
                cleanup_errors.append(
                    f"child pid={process.pid} exit={process.returncode}: {detail}"
                )
        if cleanup_errors:
            message = "subprocess cleanup findings: " + "; ".join(cleanup_errors)
            active_error = sys.exception()
            if active_error is not None:
                active_error.add_note(message)
            else:
                pytest.fail(message)


@pytest.mark.parametrize("mode", ["error", "timeout"])
@pytest.mark.parametrize("attempt", range(10))
def test_custom_check_error_and_timeout_never_run_the_command(
    mode: str, attempt: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_directory = tmp_path / "jobs" / "conditions" / f"{mode}-{attempt}"
    job_directory.mkdir(parents=True)
    marker = tmp_path / "command-ran"
    check_command = (
        ["/bin/sh", "-c", "exit 7"]
        if mode == "error"
        else ["/bin/sleep", "0.2"]
    )
    job_record = {
        "task_id": "conditions",
        "name": "timeout",
        "cwd": str(tmp_path),
        "conditions": {
            "checks": [check_command]
        },
    }
    (job_directory / "job.json").write_text(json.dumps(job_record), encoding="utf-8")
    monkeypatch.setattr(
        conditions,
        "CUSTOM_CHECK_TIMEOUT_SECONDS",
        1.0 if mode == "error" else 0.01,
    )
    def no_power_wait(*args: object, **kwargs: object) -> None:
        del args, kwargs

    monkeypatch.setattr(heavy_slot, "wait_until_power_available", no_power_wait)
    monkeypatch.setattr(
        heavy_slot,
        "read_memory_status",
        lambda: heavy_slot.MemoryStatus(percentage=80),
    )
    monkeypatch.delenv("CI", raising=False)  # CI mode never waits for conditions
    monkeypatch.delenv(heavy_slot.HELD_ENVIRONMENT_VARIABLE, raising=False)
    monkeypatch.delenv(heavy_slot.ATTEMPTED_ENVIRONMENT_VARIABLE, raising=False)
    monkeypatch.setenv("MSA_HEAVY_SLOT_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("MSA_HEAVY_SLOT_COUNT", "1")
    monkeypatch.setenv("MSA_HEAVY_SLOT_TESTING", "1")
    monkeypatch.setenv("MSA_HEAVY_SLOT_REPORT_SECONDS", "0.01")
    monkeypatch.setenv("MSA_HEAVY_SLOT_POLL_SECONDS", "0.002")

    result = heavy_slot.main(
        [
            "run",
            "--label",
            "timeout",
            "--condition-directory",
            str(job_directory),
            "--condition-timeout-seconds",
            "0.05",
            "--condition-poll-seconds",
            "0.005",
            "--",
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).touch()",
        ]
    )
    assert result == 76
    assert not marker.exists()
    state = json.loads((job_directory / "condition-state.json").read_text(encoding="utf-8"))
    assert state["satisfied"] is False
    expected = "exited 7" if mode == "error" else "timed out after 20 seconds"
    assert expected in state["missing"][0]
    descriptor_name = "_locked_descriptor"
    locked_descriptor = cast(Callable[[Path, str], int], getattr(heavy_slot, descriptor_name))
    guard = locked_descriptor(tmp_path / "locks", "queue.guard")
    os.close(guard)


def test_one_hundred_waiters_do_not_extend_queue_guard_during_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = tmp_path / "queue"
    queue.mkdir()
    (queue / "queue.counter").write_text("100", encoding="ascii")
    ready = tmp_path / "holders-ready"
    release = tmp_path / "holders-release"
    code = (
        "import fcntl, json, os, sys, time, uuid\n"
        "from pathlib import Path\n"
        "queue = Path(sys.argv[1]); ready = Path(sys.argv[2]); release = Path(sys.argv[3])\n"
        "fds = []\n"
        "for ticket in range(1, 101):\n"
        "    path = queue / f'wait-general-{ticket:020d}-{os.getpid()}-{uuid.uuid4().hex}.lock'\n"
        "    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)\n"
        "    fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    value = {'label': f'queued-{ticket}', 'pid': os.getpid(), 'ticket': ticket,\n"
        "             'lane': 'general', 'eligible': True}\n"
        "    os.write(fd, json.dumps(value).encode())\n"
        "    fds.append(fd)\n"
        "slot = os.open(queue / 'slot-1.lock', os.O_RDWR | os.O_CREAT, 0o666)\n"
        "fcntl.lockf(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "ready.touch()\n"
        "while not release.exists(): time.sleep(.002)\n"
        "for fd in fds: os.close(fd)\n"
        "os.close(slot)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(queue), str(ready), str(release)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 3
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.002)
    assert ready.exists(), "100 synthetic waiter locks were not prepared"

    guard_started: dict[int, float] = {}
    guard_elapsed: list[float] = []
    descriptor_name = "_locked_descriptor"
    original_locked_descriptor = cast(
        Callable[[Path, str], int], getattr(heavy_slot, descriptor_name)
    )
    original_close = os.close

    def track_lock(directory: Path, name: str) -> int:
        descriptor = original_locked_descriptor(directory, name)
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

    def slow_false(_force: bool) -> conditions.ConditionResult:
        time.sleep(0.012)
        return conditions.ConditionResult(False, ("slow condition",))

    try:
        with pytest.raises(heavy_slot.ConditionWaitExpired):
            heavy_slot.wait_for_slot(
                "measured-waiter",
                directory=queue,
                capacity=1,
                wait_seconds=None,
                report_seconds=1,
                poll_seconds=0.002,
                condition_check=slow_false,
                condition_timeout_seconds=0.04,
                condition_poll_seconds=0.005,
                emit=lambda _line: None,
            )
    finally:
        release.touch()
        child.wait(timeout=3)
    assert guard_elapsed
    assert max(guard_elapsed) <= 0.2, guard_elapsed
    (tmp_path / "k7-max-queue-guard-hold-seconds.txt").write_text(
        f"{max(guard_elapsed):.9f}\n", encoding="ascii"
    )
    assert child.returncode == 0, child.stderr.read() if child.stderr is not None else ""
