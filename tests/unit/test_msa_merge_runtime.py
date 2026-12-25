from __future__ import annotations

import io
import os
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from tools import msa_merge_runtime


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
