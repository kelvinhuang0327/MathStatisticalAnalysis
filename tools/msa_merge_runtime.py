"""Runtime safeguards for long-running SQLite imports."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
import tempfile
import time
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO, cast

MAX_CACHE_KIB = 512 * 1024
LOW_MEMORY_CACHE_KIB = 128 * 1024
LOW_MEMORY_BYTES = 2 * 1024**3
PROGRESS_INTERVAL_SECONDS = 30.0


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
