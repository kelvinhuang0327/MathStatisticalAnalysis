#!/usr/bin/env python3
"""Submit durable, deduplicated jobs through the heavy-slot FIFO queue."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SLOT_TOOL = ROOT / "tools" / "msa_heavy_slot.py"
TERMINAL = {"succeeded", "failed", "stopped", "disappeared"}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _safe_name(value: str) -> str:
    if (
        not value
        or value in {".", ".."}
        or any(
            c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
            for c in value
        )
    ):
        raise ValueError(
            "task id and job name may contain only letters, digits, dot, underscore, and hyphen"
        )
    return value


def _job_dir(state_root: Path, task_id: str, name: str) -> Path:
    return state_root / _safe_name(task_id) / _safe_name(name)


def _read(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _write(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _pid_start(pid: int) -> str | None:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def _pid_command(pid: int) -> str | None:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def _pid_state(pid: int) -> str | None:
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "state="],
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def _command_hash(command: str | None) -> str | None:
    return hashlib.sha256(command.encode("utf-8")).hexdigest() if command else None


def _worker_marker(directory: Path) -> str:
    return f"{Path(__file__).resolve()} _worker {directory}"


def _pid_matches(pid: int, directory: Path, marker_hash: str) -> bool:
    marker = _worker_marker(directory)
    command = _pid_command(pid)
    return (
        _command_hash(marker) == marker_hash
        and command is not None
        and marker in command
        and not (_pid_state(pid) or "Z").startswith("Z")
    )


def _refresh(directory: Path, record: dict[str, Any]) -> dict[str, Any]:
    if record.get("state") not in {"queued", "running"}:
        return record
    pid = record.get("pid")
    expected = record.get("pid_start")
    expected_command = record.get("pid_command_sha256")
    if pid is None or expected is None or expected_command is None:
        return record
    if (
        not isinstance(pid, int)
        or not isinstance(expected, str)
        or not isinstance(expected_command, str)
        or _pid_start(pid) != expected
        or not _pid_matches(pid, directory, expected_command)
    ):
        record.update(state="disappeared", ended_at=_now(), exit_code=None)
        _write(directory / "job.json", record)
    return record


def _run_worker(directory: Path, command: list[str], lock_directory: str | None) -> int:
    if sys.stdin.buffer.readline() != b"start\n":
        return 2
    record_path = directory / "job.json"
    record = _read(record_path)
    if record is None:
        return 2
    with (directory / "output.log").open("ab", buffering=0) as log:
        log.write((f"\n[{record['submitted_at']}] SUBMITTED\n").encode())
        environment = os.environ.copy()
        if lock_directory:
            environment["MSA_HEAVY_SLOT_DIR"] = lock_directory
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SLOT_TOOL),
                "run",
                "--label",
                f"{record['task_id']}:{record['name']}",
                "--",
                sys.executable,
                "-B",
                str(SLOT_TOOL.with_name("msa_heavy_submit.py")),
                "_execute",
                str(directory),
                json.dumps(command),
            ],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=environment,
            check=False,
        )
        ended = _now()
        current = _read(record_path) or record
        state = "succeeded" if result.returncode == 0 else "failed"
        log.write((f"\n[{ended}] END exit_code={result.returncode}\n").encode())
    current.update(state=state, ended_at=ended, exit_code=result.returncode)
    _write(record_path, current)
    return result.returncode


def _execute(directory: Path, command: list[str]) -> int:
    record_path = directory / "job.json"
    record = _read(record_path)
    if record is None:
        return 2
    record.update(state="running", started_at=_now())
    _write(record_path, record)
    try:
        os.execvpe(command[0], command, os.environ.copy())
    except OSError as exc:
        code = 127 if isinstance(exc, FileNotFoundError) else 126
        print(f"msa_heavy_submit.py: cannot execute {command[0]}: {exc}", file=sys.stderr)
        record.update(state="failed", ended_at=_now(), exit_code=code)
        _write(record_path, record)
        return code


def _reject_command(command: list[str]) -> None:
    if any(re.search(r"(?:^|\s)--execute(?:=|\s|$)", arg) for arg in command):
        raise ValueError("refusing command containing --execute")


def _submit(
    directory: Path, task_id: str, name: str, command: list[str], lock_directory: str | None
) -> int:
    _reject_command(command)
    directory.mkdir(parents=True, exist_ok=True)
    record_path = directory / "job.json"
    lock_path = directory / "submit.lock"
    with lock_path.open("a+b") as lock:
        import fcntl

        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        existing = _read(record_path)
        if existing is not None:
            existing = _refresh(directory, existing)
            if existing.get("state") in {"queued", "running"} | TERMINAL:
                print(json.dumps(existing, ensure_ascii=False, sort_keys=True))
                return 0
        job_id = uuid.uuid4().hex
        record: dict[str, Any] = {
            "task_id": task_id,
            "name": name,
            "job_id": job_id,
            "state": "queued",
            "submitted_at": _now(),
            "started_at": None,
            "ended_at": None,
            "exit_code": None,
            "pid": None,
            "pid_start": None,
            "pid_command_sha256": None,
        }
        _write(record_path, record)
        stdout_fd = os.open(directory / "output.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    str(SLOT_TOOL).replace("msa_heavy_slot.py", "msa_heavy_submit.py"),
                    "_worker",
                    str(directory),
                    json.dumps(command),
                    lock_directory or "",
                ],
                stdin=subprocess.PIPE,
                stdout=stdout_fd,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
                env={
                    key: value
                    for key, value in os.environ.items()
                    if key
                    in {
                        "PATH",
                        "HOME",
                        "TMPDIR",
                        "LANG",
                        "LC_ALL",
                        "LC_CTYPE",
                        "VIRTUAL_ENV",
                        "PYTHONPATH",
                    }
                },
            )
        except OSError as exc:
            record.update(
                state="failed",
                ended_at=_now(),
                exit_code=127 if isinstance(exc, FileNotFoundError) else 126,
            )
            _write(record_path, record)
            print(f"submit failed: {exc}", file=sys.stderr)
            return 1
        finally:
            os.close(stdout_fd)
        record.update(
            pid=child.pid,
            pid_start=_pid_start(child.pid),
            pid_command_sha256=_command_hash(_worker_marker(directory)),
        )
        _write(record_path, record)
        if child.stdin is not None:
            child.stdin.write(b"start\n")
            child.stdin.close()
    print(json.dumps(record, ensure_ascii=False, sort_keys=True))
    return 0


def _status(directory: Path, task_id: str, name: str) -> int:
    record = _read(directory / "job.json")
    if record is None or record.get("task_id") != task_id or record.get("name") != name:
        print("job not found", file=sys.stderr)
        return 1
    print(json.dumps(_refresh(directory, record), ensure_ascii=False, sort_keys=True))
    return 0


def _stop(directory: Path, task_id: str, name: str) -> int:
    record = _read(directory / "job.json")
    if record is None or record.get("task_id") != task_id or record.get("name") != name:
        print("refusing: task id does not own this job", file=sys.stderr)
        return 1
    record = _refresh(directory, record)
    if record.get("state") not in {"queued", "running"}:
        print(json.dumps(record, ensure_ascii=False, sort_keys=True))
        return 0
    pid, expected = record.get("pid"), record.get("pid_start")
    expected_command = record.get("pid_command_sha256")
    if (
        not isinstance(pid, int)
        or not isinstance(expected, str)
        or not isinstance(expected_command, str)
        or _pid_start(pid) != expected
        or not _pid_matches(pid, directory, expected_command)
    ):
        print("refusing: pid identity changed", file=sys.stderr)
        return 1
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        record.update(state="disappeared", ended_at=_now(), exit_code=None)
    else:
        record.update(state="stopped", ended_at=_now(), exit_code=-signal.SIGTERM)
    _write(directory / "job.json", record)
    print(json.dumps(record, ensure_ascii=False, sort_keys=True))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="action", required=True)
    submit = sub.add_parser("submit")
    submit.add_argument("--task-id", required=True)
    submit.add_argument("--name", required=True)
    submit.add_argument("--lock-directory")
    submit.add_argument("command", nargs=argparse.REMAINDER)
    for action in ("status", "wait", "logs", "stop"):
        item = sub.add_parser(action)
        item.add_argument("--task-id", required=True)
        item.add_argument("--name", required=True)
        if action == "wait":
            item.add_argument("--poll-seconds", type=float, default=1)
    return parser


def _default_state_root() -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    common = Path(result.stdout.strip())
    checkout = common.parent if result.returncode == 0 else ROOT
    return checkout / ".task-data" / "_scratch" / "heavy-jobs"


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    state_root = args.state_root or _default_state_root()
    if args.action == "_worker":
        return 64
    try:
        task_id, name = _safe_name(args.task_id), _safe_name(args.name)
        directory = _job_dir(state_root, task_id, name)
        if args.action == "submit":
            command = args.command[1:] if args.command[:1] == ["--"] else args.command
            if not command:
                raise ValueError("submit requires a command after --")
            return _submit(directory, task_id, name, command, args.lock_directory)
        if args.action == "status":
            return _status(directory, task_id, name)
        if args.action == "stop":
            return _stop(directory, task_id, name)
        if args.action == "logs":
            path = directory / "output.log"
            sys.stdout.write(path.read_text(encoding="utf-8") if path.exists() else "")
            return 0
        while True:
            record = _read(directory / "job.json")
            if record is None or record.get("task_id") != task_id or record.get("name") != name:
                print("job not found", file=sys.stderr)
                return 1
            record = _refresh(directory, record)
            if record.get("state") in TERMINAL:
                print(json.dumps(record, ensure_ascii=False, sort_keys=True))
                exit_code = record.get("exit_code")
                return int(exit_code) if isinstance(exit_code, int) else 1
            time.sleep(max(0.05, args.poll_seconds))
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "_execute":
        raise SystemExit(_execute(Path(sys.argv[2]), json.loads(sys.argv[3])))
    if len(sys.argv) > 1 and sys.argv[1] == "_worker":
        raise SystemExit(
            _run_worker(Path(sys.argv[2]), json.loads(sys.argv[3]), sys.argv[4] or None)
        )
    raise SystemExit(main())
