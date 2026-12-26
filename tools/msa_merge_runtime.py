"""Runtime safeguards for long-running SQLite imports."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO, cast

MAX_CACHE_KIB = 512 * 1024
LOW_MEMORY_CACHE_KIB = 128 * 1024
LOW_MEMORY_BYTES = 2 * 1024**3
PROGRESS_INTERVAL_SECONDS = 30.0
CONFIRMATION_REMINDER_SECONDS = 10 * 60.0
CONFIRMATION_REMINDER_LIMIT = 6
NOTIFICATION_TIMEOUT_SECONDS = 1.0
NOTIFICATION_SCRIPT = (
    'on run argv\n'
    '    display notification (item 1 of argv) with title "LottoLab" sound name "Glass"\n'
    'end run'
)

_active_execution_status: MergeExecutionStatus | None = None


def _notification_command(message: str) -> list[str]:
    """Build a fixed AppleScript invocation with user text passed as an argument."""
    return ["osascript", "-e", NOTIFICATION_SCRIPT, message]


def _run_notification(command: Sequence[str]) -> None:
    with suppress(Exception):
        subprocess.run(
            list(command),
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=NOTIFICATION_TIMEOUT_SECONDS,
        )


def send_macos_notification(message: str) -> None:
    """Send a best-effort notification without making the caller wait for osascript."""
    with suppress(Exception):
        worker = threading.Thread(
            target=_run_notification,
            args=(_notification_command(message),),
            name="msa-merge-notification",
            # Let the final notification finish before the CLI process exits.
            # _run_notification bounds osascript to one second.
            daemon=False,
        )
        worker.start()


def notification_text(strategy_count: int, cell_count: int) -> str:
    """Return the deliberately limited Owner notification text."""
    return f"{strategy_count} 策略; {cell_count} 格; 請回終端機輸入 y."


class MergeExecutionStatus:
    """Atomically expose the active stage of one interactive merge execution."""

    def __init__(self, path: Path, source_filename: str) -> None:
        self.path = path
        self.source_filename = source_filename
        self.pid = os.getpid()
        self.confirmation_rejected = False
        self.last_notification_message = notification_text(0, 0)

    def update(self, stage: str) -> None:
        payload = {
            "pid": self.pid,
            "source_filename": self.source_filename,
            "stage": stage,
            "entered_at": datetime.now(UTC).isoformat(),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def safe_update(self, stage: str) -> None:
        try:
            self.update(stage)
        except Exception as exc:
            print(f"msa_merge: could not update status: {exc}", file=sys.stderr, flush=True)

    def activate(self) -> Callable[[], None]:
        global _active_execution_status
        previous = _active_execution_status
        _active_execution_status = self

        def restore() -> None:
            global _active_execution_status
            _active_execution_status = previous

        return restore


def prevent_idle_sleep(pid: int) -> bool:
    """Ask macOS to inhibit idle sleep while the given process remains alive."""
    try:
        subprocess.Popen(
            ["caffeinate", "-i", "-w", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except Exception as exc:
        print(f"msa_merge: caffeinate could not start: {exc}", file=sys.stderr, flush=True)
        return False
    print(
        "msa_merge: 已防止閒置睡眠, 闔上筆電仍會睡眠.",
        file=sys.stderr,
        flush=True,
    )
    return True


def _remind_until_input(
    stop: threading.Event,
    message: str,
    interval_seconds: float,
    reminder_limit: int,
) -> None:
    for _ in range(reminder_limit):
        if stop.wait(interval_seconds):
            return
        send_macos_notification(message)


def confirm_owner_write(
    prompt: str,
    *,
    notification_message: str,
    reminder_interval_seconds: float | None = None,
    reminder_limit: int | None = None,
) -> str:
    """Read the existing confirmation verbatim and add best-effort Owner notices."""
    status = _active_execution_status
    reminders_stopped = threading.Event()
    reminder_worker: threading.Thread | None = None
    if status is not None:
        status.last_notification_message = notification_message
        status.safe_update("等 y")
        send_macos_notification(notification_message)
        reminder_worker = threading.Thread(
            target=_remind_until_input,
            args=(
                reminders_stopped,
                notification_message,
                CONFIRMATION_REMINDER_SECONDS
                if reminder_interval_seconds is None
                else reminder_interval_seconds,
                CONFIRMATION_REMINDER_LIMIT if reminder_limit is None else reminder_limit,
            ),
            name="msa-merge-confirmation-reminders",
            daemon=True,
        )
        try:
            reminder_worker.start()
        except Exception:
            reminder_worker = None
    try:
        response = input(prompt)
    finally:
        reminders_stopped.set()
        if reminder_worker is not None:
            reminder_worker.join(timeout=0.1)
    if status is not None:
        if response == "y":
            status.safe_update("寫入中")
        else:
            status.confirmation_rejected = True
    return response


def _process_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def format_merge_status(path: Path) -> str:
    """Read status without changing it and distinguish an interrupted process."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "目前沒有匯入狀態。"
    except (OSError, json.JSONDecodeError):
        return "匯入狀態檔無法讀取。"
    if not isinstance(data, dict):
        return "匯入狀態檔格式錯誤。"
    status_data = cast(dict[str, object], data)
    pid = status_data.get("pid")
    source_filename = status_data.get("source_filename", "未知")
    stage = status_data.get("stage", "未知")
    entered_at = status_data.get("entered_at", "未知")
    if not isinstance(pid, int):
        return "匯入狀態檔格式錯誤。"
    alive = _process_is_alive(pid)
    if not alive and isinstance(stage, str) and stage in {"預覽中", "等 y", "寫入中"}:
        stage = "已中斷"
    source_label = source_filename if isinstance(source_filename, str) else "未知"
    stage_label = stage if isinstance(stage, str) else "未知"
    entered_label = entered_at if isinstance(entered_at, str) else "未知"
    process_label = "執行中" if alive else "已結束"
    return (
        f"PID: {pid}\n來源檔名: {source_label}\n階段: {stage_label}\n"
        f"進入時間: {entered_label}\n程序: {process_label}"
    )


def available_memory_bytes() -> int:
    """Return available memory, with a portable sysconf fallback."""
    try:
        import psutil  # pyright: ignore[reportMissingModuleSource]

        return int(psutil.virtual_memory().available)
    except (ImportError, OSError, AttributeError):
        try:
            return int(os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
        except (OSError, ValueError):
            return LOW_MEMORY_BYTES


def configure_cache(connection: object) -> int:
    """Set the connection-local SQLite page cache to at most 512 MiB."""
    cache_kib = (
        LOW_MEMORY_CACHE_KIB
        if available_memory_bytes() < LOW_MEMORY_BYTES
        else MAX_CACHE_KIB
    )
    connection.execute(f"PRAGMA cache_size=-{cache_kib}")  # type: ignore[attr-defined]
    return cache_kib


class MergeWriterLock(AbstractContextManager["MergeWriterLock"]):
    """A non-blocking process lock keyed by the canonical target database path."""

    def __init__(
        self,
        database: Path,
        *,
        lock_directory: Path | None = None,
        stderr: TextIO | None = None,
    ) -> None:
        canonical = str(database.resolve())
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        directory = lock_directory if lock_directory is not None else Path(tempfile.gettempdir())
        self.path = directory / f"msa-merge-writer-{digest}.lock"
        self.database = canonical
        self.stderr = stderr if stderr is not None else sys.stderr
        self._stream: TextIO | None = None

    def acquire(self) -> MergeWriterLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._stream = self.path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(self._stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            owner: dict[str, object] = {}
            for _ in range(20):
                self._stream.seek(0)
                try:
                    owner = cast(dict[str, object], json.loads(self._stream.read()))
                except (json.JSONDecodeError, OSError):
                    owner = {}
                if isinstance(owner.get("pid"), int):
                    break
                time.sleep(0.01)
            pid = owner.get("pid", "unknown")
            started = owner.get("started_at", "unknown")
            print(
                f"msa_merge: another import is running (pid {pid}, started {started})",
                file=self.stderr,
                flush=True,
            )
            self._stream.close()
            self._stream = None
            raise RuntimeError("another import is already running for this database") from exc
        self._stream.seek(0)
        self._stream.truncate()
        json.dump(
            {"pid": os.getpid(), "started_at": datetime.now(UTC).isoformat()},
            self._stream,
        )
        self._stream.flush()
        os.fsync(self._stream.fileno())
        return self

    def close(self) -> None:
        if self._stream is not None:
            fcntl.flock(self._stream.fileno(), fcntl.LOCK_UN)
            self._stream.close()
            self._stream = None

    def __exit__(self, *_: object) -> None:
        self.close()


def writer_lock(database: Path, lock_directory: Path | None = None) -> MergeWriterLock:
    """Acquire a lock that is automatically released when its process exits."""
    return MergeWriterLock(database, lock_directory=lock_directory).acquire()


def sha256_file(path: Path, *, step: str | None = None) -> str:
    """Hash a file with timed stderr progress for large database snapshots."""
    import hashlib

    digest = hashlib.sha256()
    reporter = ProgressReporter(
        step or f"SHA-256 {path.name}", path.stat().st_size, item_name="已處理位元組"
    )
    reporter.attach_counter()
    completed = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
            completed += len(block)
            reporter.update(completed)
    reporter.finish(completed)
    return digest.hexdigest()


class ProgressReporter:
    """SQLite progress callback that emits a line every 30 seconds."""

    def __init__(
        self,
        step: str,
        total_rows: int,
        *,
        stream: TextIO | None = None,
        item_name: str = "已寫列數",
    ) -> None:
        self.step = step
        self.total_rows = max(0, total_rows)
        self.stream = stream if stream is not None else sys.stderr
        self.item_name = item_name
        self.started = time.monotonic()
        self.last_report = self.started
        self.last_changes = 0
        self.connection: object | None = None

    def attach(self, connection: object) -> None:
        set_progress_handler = getattr(connection, "set_progress_handler", None)
        if callable(set_progress_handler):
            self.connection = connection
            set_progress_handler(self, 10_000)
        self.attach_counter()

    def attach_counter(self) -> None:
        print(
            f"msa_merge: {self.step}; {self.item_name} 0/{self.total_rows}; 經過 0 秒; "
            "預估剩餘 計算中",
            file=self.stream,
            flush=True,
        )

    def __call__(self) -> int:
        now = time.monotonic()
        if now - self.last_report >= PROGRESS_INTERVAL_SECONDS:
            changes = int(self.connection.total_changes) if self.connection else 0  # type: ignore[attr-defined]
            elapsed = now - self.started
            rate = (changes - self.last_changes) / max(now - self.last_report, 0.001)
            remaining = max(0, self.total_rows - changes)
            eta = remaining / rate if rate > 0 else 0.0
            print(
                f"msa_merge: {self.step}; {self.item_name} {changes}/{self.total_rows}; "
                f"經過 {elapsed:.0f} 秒; 預估剩餘 {eta:.0f} 秒",
                file=self.stream,
                flush=True,
            )
            self.last_report = now
            self.last_changes = changes
        return 0

    def finish(self, completed: int) -> None:
        elapsed = time.monotonic() - self.started
        print(
            f"msa_merge: {self.step}; {self.item_name} {completed}/{self.total_rows}; "
            f"經過 {elapsed:.0f} 秒; 預估剩餘 0 秒; 完成",
            file=self.stream,
            flush=True,
        )

    def update(self, completed: int) -> None:
        now = time.monotonic()
        elapsed = now - self.started
        rate = completed / elapsed if elapsed > 0 else 0.0
        remaining = max(0, self.total_rows - completed)
        eta = remaining / rate if rate > 0 else 0.0
        if now - self.last_report >= PROGRESS_INTERVAL_SECONDS:
            print(
                f"msa_merge: {self.step}; {self.item_name} {completed}/{self.total_rows}; "
                f"經過 {elapsed:.0f} 秒; 預估剩餘 {eta:.0f} 秒",
                file=self.stream,
                flush=True,
            )
            self.last_report = now

    def close(self) -> None:
        if self.connection is not None:
            self.connection.set_progress_handler(None, 0)  # type: ignore[attr-defined]
            self.connection = None


def interrupt_cleanup_notice() -> None:
    """Tell an interactive user that preview cleanup is still in progress."""
    print("msa_merge: 正在清理，請不要關閉視窗", file=sys.stderr, flush=True)  # noqa: RUF001
