# pyright: reportPrivateUsage=false

from __future__ import annotations

import io
import json
import os
import pty
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
import tools.msa_merge as msa_merge
from tools import msa_import_queue as queue
from tools import msa_merge_runtime


class _InteractiveTerminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _ignore_notification(_message: str) -> None:
    return None


def test_configure_cache_uses_512_mib_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(msa_merge_runtime, "available_memory_bytes", lambda: 4 * 1024**3)
    connection = sqlite3.connect(":memory:")
    assert msa_merge_runtime.configure_cache(connection) == 512 * 1024
    assert connection.execute("PRAGMA cache_size").fetchone() == (-512 * 1024,)
    connection.close()


def test_configure_cache_uses_128_mib_below_two_gib(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(msa_merge_runtime, "available_memory_bytes", lambda: 2 * 1024**3 - 1)
    connection = sqlite3.connect(":memory:")
    assert msa_merge_runtime.configure_cache(connection) == 128 * 1024
    assert connection.execute("PRAGMA cache_size").fetchone() == (-128 * 1024,)
    connection.close()


def test_writer_lock_refuses_second_process_lock_and_releases(tmp_path: Path) -> None:
    database = tmp_path / "target.sqlite3"
    database.touch()
    first = msa_merge_runtime.writer_lock(database)
    error_output = io.StringIO()
    second = msa_merge_runtime.MergeWriterLock(database, stderr=error_output)
    with pytest.raises(RuntimeError, match="already running"):
        second.acquire()
    assert "pid" in error_output.getvalue()
    first.close()
    third = msa_merge_runtime.writer_lock(database)
    third.close()


def test_os_writer_lock_releases_after_sigkill(tmp_path: Path) -> None:
    database = tmp_path / "target.sqlite3"
    database.touch()
    lock_directory = tmp_path / "locks"
    code = (
        "import time; from pathlib import Path; from tools.msa_merge_runtime import writer_lock; "
        "lock=writer_lock(Path(__import__('sys').argv[1]), Path(__import__('sys').argv[2])); "
        "print('ready', flush=True); time.sleep(60)"
    )
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(database), str(lock_directory)],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        second = msa_merge_runtime.MergeWriterLock(database, lock_directory=lock_directory)
        with pytest.raises(RuntimeError, match="already running"):
            second.acquire()
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=5)
        third = msa_merge_runtime.writer_lock(database, lock_directory)
        third.close()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_confirmation_sends_reminder_until_input_then_stops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent: list[str] = []
    prompts: list[str] = []
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(msa_merge_runtime, "send_macos_notification", sent.append)
    status = msa_merge_runtime.MergeExecutionStatus(tmp_path / "latest.json", "stage.sqlite3")
    restore = status.activate()

    def answer(prompt: str = "") -> str:
        prompts.append(prompt)
        time.sleep(0.025)
        return "y"

    monkeypatch.setattr("builtins.input", answer)
    try:
        response = msa_merge_runtime.confirm_owner_write(
            "Continue? [y/N] ",
            notification_message="1 策略; 2 格; 請回終端機輸入 y.",
            reminder_interval_seconds=0.005,
            reminder_limit=3,
        )
    finally:
        restore()
    count_after_input = len(sent)
    time.sleep(0.03)
    assert response == "y"
    assert prompts == ["Continue? [y/N] "]
    assert 2 <= count_after_input <= 4
    assert len(sent) == count_after_input
    assert json.loads((tmp_path / "latest.json").read_text())["stage"] == "寫入中"


@pytest.mark.parametrize("stdin_kind", ["closed", "none", "regular_file"])
def test_confirmation_skips_terminal_clear_for_unavailable_stdin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdin_kind: str
) -> None:
    if stdin_kind == "closed":
        stdin = io.TextIOWrapper(io.BytesIO())
        stdin.close()
    elif stdin_kind == "none":
        stdin = None
    else:
        stdin_path = tmp_path / "stdin.txt"
        stdin_path.write_text("not a terminal\n", encoding="utf-8")
        stdin = stdin_path.open(encoding="utf-8")

    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")
    try:
        assert not msa_merge_runtime.stdin_is_interactive()
        assert (
            msa_merge_runtime.confirm_owner_write("Continue? ", notification_message="x")
            == "n"
        )
    finally:
        if stdin is not None and not stdin.closed:
            stdin.close()


def test_confirmation_with_closed_stdin_never_accepts_without_real_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stdin = io.TextIOWrapper(io.BytesIO())
    stdin.close()
    original_stdin = sys.stdin
    with monkeypatch.context() as patch:
        patch.setattr(sys, "stdin", stdin)
        with pytest.raises(ValueError, match="I/O operation on closed file") as error:
            msa_merge_runtime.confirm_owner_write("Continue? [y/N] ", notification_message="x")

    assert error.traceback[-1].name == "confirm_owner_write"
    assert sys.stdin is original_stdin


def test_confirmation_terminal_probe_recognizes_a_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stdin", _InteractiveTerminal())
    assert msa_merge_runtime.stdin_is_interactive()


@pytest.mark.parametrize("answer", ["n", "", "Y"])
def test_confirmation_keeps_the_existing_exact_y_rule(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: str
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(msa_merge_runtime, "send_macos_notification", _ignore_notification)
    monkeypatch.setattr("builtins.input", lambda _prompt="": answer)
    status = msa_merge_runtime.MergeExecutionStatus(tmp_path / f"{answer or 'enter'}.json", "x.db")
    restore = status.activate()
    try:
        response = msa_merge_runtime.confirm_owner_write(
            "Continue? [y/N] ", notification_message=msa_merge_runtime.notification_text(0, 0)
        )
    finally:
        restore()
    assert response == answer
    assert status.confirmation_rejected
    assert json.loads(status.path.read_text())["stage"] == "等 y"


_EARLY_INPUT_CHILD = """
import os, sys
from tools import msa_merge_runtime
os.read(int(sys.argv[1]), 1)
answer = msa_merge_runtime.confirm_owner_write("Continue? [y/N] ", notification_message="x")
print(f"ANSWER={answer!r}", flush=True)
"""


def _read_terminal_until(master: int, marker: str, output: str = "") -> str:
    deadline = time.monotonic() + 20
    while marker not in output:
        remaining = deadline - time.monotonic()
        assert remaining > 0, f"missing {marker!r} in {output!r}"
        if select.select([master], [], [], remaining)[0]:
            output += os.read(master, 4096).decode("utf-8", errors="replace")
    return output


@pytest.mark.parametrize("early", ["y\n", "y\ny\n", "y"])
@pytest.mark.parametrize("real", ["n", "y"])
def test_confirmation_ignores_input_typed_before_the_prompt(early: str, real: str) -> None:
    master, slave = pty.openpty()
    ready, start = os.pipe()
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", _EARLY_INPUT_CHILD, str(ready)],
        cwd=Path(__file__).resolve().parents[2],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        pass_fds=(ready,),
    )
    os.close(slave)
    os.close(ready)
    try:
        # The terminal echoes the early keys before the child may show its prompt.
        os.write(master, early.encode())
        output = _read_terminal_until(master, early.replace("\n", "\r\n"))
        os.write(start, b"1")
        output = _read_terminal_until(master, "Continue? [y/N] ", output)
        assert ("已忽略" in output) is early.endswith("\n")
        assert not select.select([master], [], [], 0.3)[0]
        assert process.poll() is None
        os.write(master, f"{real}\n".encode())
        output = _read_terminal_until(master, "ANSWER=", output)
        output = _read_terminal_until(master, f"ANSWER={real!r}", output)
        assert process.wait(timeout=20) == 0
    finally:
        os.close(start)
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        os.close(master)


def test_confirmation_stops_when_early_input_cannot_be_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(_descriptor: int, _queue: int) -> None:
        raise msa_merge_runtime.termios.error("cannot flush")

    def never(_prompt: str = "") -> str:
        raise AssertionError("the prompt must not be shown")

    master, slave = pty.openpty()
    try:
        with os.fdopen(slave, encoding="utf-8") as terminal:
            monkeypatch.setattr("sys.stdin", terminal)
            monkeypatch.setattr(msa_merge_runtime.termios, "tcflush", refuse)
            monkeypatch.setattr("builtins.input", never)
            with pytest.raises(msa_merge_runtime.termios.error):
                msa_merge_runtime.confirm_owner_write("Continue? ", notification_message="x")
    finally:
        os.close(master)


def test_notification_command_keeps_message_out_of_applescript() -> None:
    message = '3 策略; 400 格; 請回終端機輸入 y.'
    command = msa_merge_runtime._notification_command(message)
    assert command[-1] == message
    assert message not in command[2]
    assert "display notification" in command[2]
    assert "sound name" in command[2]


def test_notification_worker_finishes_before_cli_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    worker_options: dict[str, object] = {}

    class Worker:
        def __init__(self, **kwargs: object) -> None:
            worker_options.update(kwargs)

        def start(self) -> None:
            return None

    monkeypatch.setattr(msa_merge_runtime.threading, "Thread", Worker)
    msa_merge_runtime.send_macos_notification("0 策略; 0 格; 請回終端機輸入 y.")

    assert worker_options["daemon"] is False


def test_notification_failure_does_not_block_or_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = iter(
        [
            ["msa-notification-command-does-not-exist"],
            [sys.executable, "-c", "raise SystemExit(1)"],
            [sys.executable, "-c", "import time; time.sleep(60)"],
        ]
    )
    def next_command(_message: str) -> list[str]:
        return next(commands)

    monkeypatch.setattr(msa_merge_runtime, "_notification_command", next_command)
    started = time.monotonic()
    for _ in range(3):
        msa_merge_runtime.send_macos_notification("0 策略; 0 格; 請回終端機輸入 y.")
    assert time.monotonic() - started < 0.5


def test_caffeinate_watches_the_merge_pid(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    command: list[str] = []

    class Process:
        pass

    def popen(args: list[str], **_kwargs: object) -> Process:
        command.extend(args)
        return Process()

    monkeypatch.setattr(msa_merge_runtime.subprocess, "Popen", popen)
    assert msa_merge_runtime.prevent_idle_sleep(2468)
    assert command == ["caffeinate", "-i", "-w", "2468"]
    assert "闔上筆電仍會睡眠" in capsys.readouterr().err


def test_dead_execution_status_is_reported_as_interrupted(tmp_path: Path) -> None:
    path = tmp_path / "latest.json"
    path.write_text(
        json.dumps(
            {
                "pid": 2**30,
                "source_filename": "stage.sqlite3",
                "stage": "寫入中",
                "entered_at": "2026-12-26T00:00:00+00:00",
            }
        )
    )
    shown = msa_merge_runtime.format_merge_status(path)
    assert "階段: 已中斷" in shown
    assert "程序: 已結束" in shown
    assert "程序已消失，沒有留下原因" in shown  # noqa: RUF001


def test_sigkill_releases_caffeinate_and_status_reports_interrupted(tmp_path: Path) -> None:
    if shutil.which("caffeinate") is None:
        pytest.skip("caffeinate is unavailable on this host")
    status_path = tmp_path / "latest.json"
    code = (
        "import os,sys,time; from pathlib import Path; "
        "from tools.msa_merge_runtime import MergeExecutionStatus,prevent_idle_sleep; "
        "status=MergeExecutionStatus(Path(sys.argv[1]),'stage.sqlite3'); "
        "status.safe_update('等 y'); prevent_idle_sleep(os.getpid()); "
        "print('READY',flush=True); time.sleep(60)"
    )
    process = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(status_path)],
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    caffeinate_pid: int | None = None
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "READY"
        deadline = time.monotonic() + 2
        while caffeinate_pid is None and time.monotonic() < deadline:
            process_list = subprocess.run(
                ["ps", "-Ao", "pid=,command="], capture_output=True, text=True, check=False
            )
            needle = f"caffeinate -i -w {process.pid}"
            for line in process_list.stdout.splitlines():
                if needle in line:
                    caffeinate_pid = int(line.split(maxsplit=1)[0])
                    break
            if caffeinate_pid is None:
                time.sleep(0.02)
        assert caffeinate_pid is not None
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=2)
        deadline = time.monotonic() + 5
        while msa_merge_runtime._process_is_alive(caffeinate_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not msa_merge_runtime._process_is_alive(caffeinate_pid)
        shown = msa_merge_runtime.format_merge_status(status_path)
        assert "階段: 已中斷" in shown
        assert "程序已消失，沒有留下原因" in shown  # noqa: RUF001
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)


def test_status_cli_is_read_only_and_reports_interrupted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:

    def allow_version(*_args: object, **_kwargs: object) -> int:
        return 0

    monkeypatch.setattr(msa_merge, "check_official_tool_version", allow_version)
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)
    path = tmp_path / ".task-data" / "_scratch" / "msa_merge_status" / "latest.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "pid": 2**30,
                "source_filename": "stage.sqlite3",
                "stage": "等 y",
                "entered_at": "2026-12-26T00:00:00+00:00",
            }
        )
    )
    before = path.read_bytes()
    assert msa_merge.main(["--status"]) == 0
    assert "階段: 已中斷" in capsys.readouterr().out
    assert path.read_bytes() == before


def test_merge_status_includes_active_queue_pid_and_stage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def allow_version(*_args: object, **_kwargs: object) -> int:
        return 0

    monkeypatch.setattr(msa_merge, "check_official_tool_version", allow_version)
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)
    state_path = tmp_path / "queue" / "latest.json"
    monkeypatch.setattr(queue, "_state_path", lambda: state_path)
    queue._write_state(
        {"pid": 123, "items": [{"source": "previous.sqlite3"}], "reason": "previous failure"}
    )
    run = queue._new_run_state([tmp_path / "one.sqlite3", tmp_path / "two.sqlite3"])
    run.update(phase="RUNNING", current_item=2, total_items=2, items=[])
    queue._write_run_state(run)

    assert msa_merge.main(["--status"]) == 0
    output = capsys.readouterr().out
    assert "匯入佇列目前執行中" in output
    assert str(run["pid"]) in output and "執行中" in output and "2/2" in output
    assert "上次佇列結果" in output and "previous failure" in output


def test_execution_failure_is_persisted_with_source_and_bounded_history(
    tmp_path: Path,
) -> None:
    latest = tmp_path / "latest.json"
    execution = msa_merge_runtime.MergeExecutionStatus(
        latest, "stage.sqlite3", "/scratch/a/stage.sqlite3"
    )
    execution.finish(
        1,
        "insufficient space for stage: required 2204246016 bytes; available 1575677952 bytes",
    )
    data = json.loads(latest.read_text(encoding="utf-8"))
    assert data["source_path"] == "/scratch/a/stage.sqlite3"
    assert data["exit_code"] == 1
    assert data["required_bytes"] == 2204246016
    assert data["available_bytes"] == 1575677952
    assert data["short_bytes"] == 628568064
    shown = msa_merge_runtime.format_merge_status(latest)
    assert "原因：" in shown  # noqa: RUF001
    assert "空間不足" in shown
    assert "差額位元組: 628568064" in shown
    assert "來源路徑: /scratch/a/stage.sqlite3" in shown
    history = latest.parent / "history.jsonl"
    assert len(history.read_text(encoding="utf-8").splitlines()) == 1


def test_execution_history_keeps_at_most_200_records_and_success_updates_latest(
    tmp_path: Path,
) -> None:
    latest = tmp_path / "latest.json"
    execution = msa_merge_runtime.MergeExecutionStatus(latest, "stage.sqlite3")
    for index in range(205):
        execution.source_path = f"/scratch/{index}/stage.sqlite3"
        execution.finish(1, f"failure {index}")
    history = latest.parent / "history.jsonl"
    assert len(history.read_text(encoding="utf-8").splitlines()) == 200
    execution.finish(0)
    data = json.loads(latest.read_text(encoding="utf-8"))
    assert data["result"] == "success"
    assert "reason" not in data
    assert len(history.read_text(encoding="utf-8").splitlines()) == 200


def test_old_status_format_remains_readable(tmp_path: Path) -> None:
    path = tmp_path / "latest.json"
    path.write_text(json.dumps({
        "pid": os.getpid(), "source_filename": "stage.sqlite3", "stage": "完成",
        "entered_at": "2026-12-26T00:00:00+00:00",
    }))
    shown = msa_merge_runtime.format_merge_status(path)
    assert "來源檔名: stage.sqlite3" in shown
    assert "原因：" not in shown  # noqa: RUF001


def test_duplicate_owner_launch_preserves_active_status_and_records_rejection(
    tmp_path: Path,
) -> None:
    code = (
        "import sys,time; from pathlib import Path; import tools.msa_merge as m; "
        "root=Path(sys.argv[1]); m.canonical_project_root=lambda:root; "
        "m._owner_execution_request=lambda _args:(True,'stage.sqlite3'); "
        "m.prevent_idle_sleep=lambda _pid:False; m.send_macos_notification=lambda _msg:None; "
        "m._main_impl=lambda _argv,**_kw:(time.sleep(float(sys.argv[2])) or 0); "
        "raise SystemExit(m.main([]))"
    )
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    first = subprocess.Popen(
        [sys.executable, "-B", "-c", code, str(tmp_path), "5"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    latest = tmp_path / ".task-data/_scratch/msa_merge_status/latest.json"
    try:
        deadline = time.monotonic() + 5
        while not latest.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert latest.exists()
        first_status = json.loads(latest.read_text(encoding="utf-8"))
        second = subprocess.run(
            [sys.executable, "-B", "-c", code, str(tmp_path), "0"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert second.returncode == 1
        assert "another import is running" in second.stderr
        still_active = json.loads(latest.read_text(encoding="utf-8"))
        assert still_active == first_status
        history = latest.parent / "history.jsonl"
        rejected = [json.loads(line) for line in history.read_text().splitlines()]
        assert rejected[-1]["result"] == "failed"
        assert "another import is already running" in rejected[-1]["reason"]
        assert first.wait(timeout=10) == 0
        completed = json.loads(latest.read_text(encoding="utf-8"))
        assert completed["result"] == "success"
        assert completed["pid"] == first_status["pid"]

        interrupted = subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(tmp_path), "60"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        deadline = time.monotonic() + 5
        interrupted_status: dict[str, object] | None = None
        while interrupted_status is None and time.monotonic() < deadline:
            try:
                candidate = json.loads(latest.read_text(encoding="utf-8"))
            except (FileNotFoundError, json.JSONDecodeError):
                time.sleep(0.01)
                continue
            if candidate.get("pid") == interrupted.pid:
                interrupted_status = candidate
            else:
                time.sleep(0.01)
        assert interrupted_status is not None
        interrupted.kill()
        interrupted.wait(timeout=5)
        assert "階段: 已中斷" in msa_merge_runtime.format_merge_status(latest)
        recovery = subprocess.run(
            [sys.executable, "-B", "-c", code, str(tmp_path), "0"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        assert recovery.returncode == 0
        assert json.loads(latest.read_text(encoding="utf-8"))["result"] == "success"
    finally:
        if first.poll() is None:
            first.kill()
            first.wait(timeout=5)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("insufficient space: required 20 bytes; available 10 bytes", "空間不足"),
        ("official freshness check: main behind", "main 落後"),
        ("source manifest hash does not match", "雜湊不符"),
        ("target database changed after confirmation", "正式庫已被另一次匯入改動"),
        ("Owner 未輸入小寫 y", "Owner 未確認寫入"),
    ],
)
def test_failure_reason_has_a_specific_next_step(reason: str, expected: str) -> None:
    assert expected in msa_merge_runtime.failure_next_step(reason)


def test_preview_check_and_clone_execution_do_not_start_owner_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    starts: list[int] = []
    notifications: list[str] = []

    def no_idle_sleep(_pid: int) -> None:
        starts.append(_pid)

    def fake_main(
        _arguments: list[str] | None = None, *, warn_stale_previews: bool = False
    ) -> int:
        del _arguments, warn_stale_previews
        return 0

    def capture_notification(message: str) -> None:
        notifications.append(message)

    monkeypatch.setattr(msa_merge, "_owner_cli_execution", True)
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(msa_merge, "prevent_idle_sleep", no_idle_sleep)
    monkeypatch.setattr(msa_merge, "send_macos_notification", capture_notification)
    monkeypatch.setattr(msa_merge, "_main_impl", fake_main)
    monkeypatch.setattr("sys.stdin", _InteractiveTerminal())

    calls = (
        ["--source", "stage.sqlite3"],
        ["--source", "stage.sqlite3", "--check"],
        [
            "--source",
            "stage.sqlite3",
            "--and-activate-single-version-cohorts",
            "--execute",
            "--clone-target",
            "clone.sqlite3",
        ],
    )
    for arguments in calls:
        assert msa_merge.main(arguments) == 0

    assert starts == []
    assert notifications == []
    assert not (tmp_path / ".task-data" / "_scratch" / "msa_merge_status" / "latest.json").exists()


def test_owner_execution_records_nonzero_stderr_without_changing_output_or_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(msa_merge, "_owner_cli_execution", True)
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)

    def no_idle_sleep(_pid: int) -> None:
        return None

    monkeypatch.setattr(msa_merge, "prevent_idle_sleep", no_idle_sleep)
    monkeypatch.setattr(msa_merge, "send_macos_notification", _ignore_notification)
    monkeypatch.setattr("sys.stdin", _InteractiveTerminal())

    def fail(*_args: object, **_kwargs: object) -> int:
        print("source manifest hash does not match", file=sys.stderr)
        return 7

    monkeypatch.setattr(msa_merge, "_main_impl", fail)
    result = msa_merge.main(["--source", str(tmp_path / "stage.sqlite3"), "--execute"])
    status_path = tmp_path / ".task-data/_scratch/msa_merge_status/latest.json"
    data = json.loads(status_path.read_text())
    captured = capsys.readouterr()
    assert result == 7
    assert captured.err == "source manifest hash does not match\n"
    assert data["exit_code"] == 7
    assert data["source_path"] == str(tmp_path / "stage.sqlite3")
    assert "雜湊不符" in data["next_step"]


@pytest.mark.parametrize(
    ("message", "expected_next"),
    [
        ("main freshness check: checkout is behind origin/main", "main 落後"),
        ("source manifest hash does not match", "雜湊不符"),
        (
            "target database changed after confirmation",
            "正式庫已被另一次匯入改動",
        ),
    ],
)
def test_owner_execution_records_common_nonzero_failures(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    message: str,
    expected_next: str,
) -> None:
    monkeypatch.setattr(msa_merge, "_owner_cli_execution", True)
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)

    def no_idle_sleep(_pid: int) -> None:
        return None

    monkeypatch.setattr(msa_merge, "prevent_idle_sleep", no_idle_sleep)
    monkeypatch.setattr(msa_merge, "send_macos_notification", _ignore_notification)
    monkeypatch.setattr("sys.stdin", _InteractiveTerminal())

    def fail(*_args: object, **_kwargs: object) -> int:
        print(message, file=sys.stderr)
        return 9

    monkeypatch.setattr(msa_merge, "_main_impl", fail)
    assert msa_merge.main(["--source", str(tmp_path / "stage.sqlite3"), "--execute"]) == 9
    data = json.loads((tmp_path / ".task-data/_scratch/msa_merge_status/latest.json").read_text())
    assert data["exit_code"] == 9
    assert message in data["reason"]
    assert expected_next in data["next_step"]


def test_owner_execution_records_exception_and_preserves_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(msa_merge, "_owner_cli_execution", True)
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)

    def no_idle_sleep(_pid: int) -> None:
        return None

    monkeypatch.setattr(msa_merge, "prevent_idle_sleep", no_idle_sleep)
    monkeypatch.setattr(msa_merge, "send_macos_notification", _ignore_notification)
    monkeypatch.setattr("sys.stdin", _InteractiveTerminal())

    def explode(*_args: object, **_kwargs: object) -> int:
        raise ValueError("write exploded")

    monkeypatch.setattr(msa_merge, "_main_impl", explode)
    with pytest.raises(ValueError, match="write exploded"):
        msa_merge.main(["--source", str(tmp_path / "stage.sqlite3"), "--execute"])
    data = json.loads((tmp_path / ".task-data/_scratch/msa_merge_status/latest.json").read_text())
    assert data["exit_code"] == 1
    assert "ValueError: write exploded" in data["reason"]


def test_owner_execution_records_ctrl_c_without_changing_interruption(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(msa_merge, "_owner_cli_execution", True)
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)

    def no_idle_sleep(_pid: int) -> None:
        return None

    monkeypatch.setattr(msa_merge, "prevent_idle_sleep", no_idle_sleep)
    monkeypatch.setattr(msa_merge, "send_macos_notification", _ignore_notification)
    monkeypatch.setattr("sys.stdin", _InteractiveTerminal())

    def interrupt(*_args: object, **_kwargs: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(msa_merge, "_main_impl", interrupt)
    with pytest.raises(KeyboardInterrupt):
        msa_merge.main(["--source", str(tmp_path / "stage.sqlite3"), "--execute"])
    data = json.loads((tmp_path / ".task-data/_scratch/msa_merge_status/latest.json").read_text())
    assert data["exit_code"] == 130
    assert "Ctrl-C" in data["reason"]
    assert "檢查正式庫狀態" in data["next_step"]


def test_owner_decline_is_kept_as_failure_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(msa_merge, "_owner_cli_execution", True)
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)

    def no_idle_sleep(_pid: int) -> None:
        return None

    monkeypatch.setattr(msa_merge, "prevent_idle_sleep", no_idle_sleep)
    monkeypatch.setattr(msa_merge, "send_macos_notification", _ignore_notification)
    monkeypatch.setattr("sys.stdin", _InteractiveTerminal())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")

    def decline(*_args: object, **_kwargs: object) -> int:
        msa_merge.confirm_owner_write("Continue?", notification_message="notice")
        return 1

    monkeypatch.setattr(msa_merge, "_main_impl", decline)
    assert msa_merge.main(["--source", str(tmp_path / "stage.sqlite3"), "--execute"]) == 1
    data = json.loads((tmp_path / ".task-data/_scratch/msa_merge_status/latest.json").read_text())
    assert "Owner 未輸入小寫 y" in data["reason"]
    assert "輸入小寫 y" in data["next_step"]


def test_owner_execution_logging_failure_keeps_import_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(msa_merge, "_owner_cli_execution", True)
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)

    def no_idle_sleep(_pid: int) -> None:
        return None

    monkeypatch.setattr(msa_merge, "prevent_idle_sleep", no_idle_sleep)
    monkeypatch.setattr(msa_merge, "send_macos_notification", _ignore_notification)
    monkeypatch.setattr("sys.stdin", _InteractiveTerminal())

    def succeed(*_args: object, **_kwargs: object) -> int:
        return 0

    monkeypatch.setattr(msa_merge, "_main_impl", succeed)

    def fail_record(*_args: object, **_kwargs: object) -> None:
        raise OSError("read only")

    monkeypatch.setattr(msa_merge_runtime.MergeExecutionStatus, "finish", fail_record)
    assert msa_merge.main(["--source", str(tmp_path / "stage.sqlite3"), "--execute"]) == 0
    assert "could not record execution result: read only" in capsys.readouterr().err


def test_owner_execution_read_only_status_directory_adds_one_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permission bits")
    monkeypatch.setattr(msa_merge, "_owner_cli_execution", True)
    monkeypatch.setattr(msa_merge, "canonical_project_root", lambda: tmp_path)

    def no_idle_sleep(_pid: int) -> None:
        return None

    monkeypatch.setattr(msa_merge, "prevent_idle_sleep", no_idle_sleep)
    monkeypatch.setattr(msa_merge, "send_macos_notification", _ignore_notification)
    monkeypatch.setattr("sys.stdin", _InteractiveTerminal())
    status_directory = tmp_path / ".task-data/_scratch/msa_merge_status"
    status_directory.mkdir(parents=True)
    status_directory.chmod(0o555)

    def succeed(*_args: object, **_kwargs: object) -> int:
        print("success output")
        return 0

    monkeypatch.setattr(msa_merge, "_main_impl", succeed)
    try:
        assert msa_merge.main(["--source", str(tmp_path / "stage.sqlite3"), "--execute"]) == 0
        captured = capsys.readouterr()
        assert captured.out == "success output\n"
        assert captured.err.count("could not update status") == 1
    finally:
        status_directory.chmod(0o755)


def test_lineage_schema_execute_is_an_owner_write_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(msa_merge, "_owner_cli_execution", True)
    monkeypatch.setattr("sys.stdin", _InteractiveTerminal())

    assert msa_merge._owner_execution_request(["--install-lineage-schema", "--execute"]) == (
        True,
        "lottolab.db",
    )
    assert msa_merge._owner_execution_request(["--install-lineage-schema"]) == (
        False,
        "lottolab.db",
    )


def test_merge_has_no_direct_confirmation_input_calls() -> None:
    source = Path(msa_merge.__file__).read_text(encoding="utf-8")
    assert "input(" not in source
    assert source.count("confirm_owner_write(") == 11


def test_merge_terminal_gates_use_safe_stdin_probe() -> None:
    source = Path(msa_merge.__file__).read_text(encoding="utf-8")
    assert "sys.stdin.isatty()" not in source
    assert source.count("msa_merge_runtime.stdin_is_interactive()") == 11
