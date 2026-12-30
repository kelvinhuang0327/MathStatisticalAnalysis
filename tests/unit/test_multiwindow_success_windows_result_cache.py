from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict

from lottolab.infrastructure.persistence.multiwindow_success_windows_result_cache import (
    MultiWindowSuccessWindowsResultCache,
)


class _CacheInputs(TypedDict):
    database: Path
    lottery: str
    run_id: str
    selection_end: str


def _database(path: Path) -> Path:
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE source_rows (value TEXT)")
    return path


def _cache(directory: Path, program: list[str] | None = None, *, max_bytes: int = 50_000_000):
    selected_program = program if program is not None else ["program-v1"]
    return MultiWindowSuccessWindowsResultCache(
        directory,
        program_digest=lambda: selected_program[0],
        max_bytes=max_bytes,
    )


def _encode(value: str) -> dict[str, object]:
    return {"value": value}


def _decode(value: dict[str, object]) -> str:
    result = value.get("value")
    if not isinstance(result, str):
        raise ValueError("cached value is invalid")
    return result


def _fetch(
    cache: MultiWindowSuccessWindowsResultCache, key: str, compute: Callable[[], str]
) -> str:
    return cache.get_or_compute(
        key,
        compute=compute,
        encode=_encode,
        decode=_decode,
        key_is_current=lambda: True,
    )


def test_key_changes_for_database_program_selection_lottery_and_run(tmp_path: Path) -> None:
    original = _database(tmp_path / "original.sqlite")
    copied = tmp_path / "copied.sqlite"
    shutil.copy2(original, copied)
    program = ["program-v1"]
    cache = _cache(tmp_path / "cache", program)
    base = cache.key(original, "DAILY_539", "RUN_A", "115000102")

    assert cache.key(copied, "DAILY_539", "RUN_A", "115000102") != base
    assert cache.key(original, "POWER_LOTTO", "RUN_A", "115000102") != base
    assert cache.key(original, "DAILY_539", "RUN_B", "115000102") != base
    assert cache.key(original, "DAILY_539", "RUN_A", "115000103") != base

    program[0] = "program-v2"
    assert cache.key(original, "DAILY_539", "RUN_A", "115000102") != base


def test_key_changes_when_database_size_mtime_or_header_version_changes(tmp_path: Path) -> None:
    database = _database(tmp_path / "source.sqlite")
    cache = _cache(tmp_path / "cache")
    initial = cache.key(database, "DAILY_539", "RUN_A", "115000102")

    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE more_rows (value TEXT)")
    changed_size = cache.key(database, "DAILY_539", "RUN_A", "115000102")
    assert changed_size != initial

    metadata = database.stat()
    os.utime(database, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 2_000_000_000))
    changed_mtime = cache.key(database, "DAILY_539", "RUN_A", "115000102")
    assert changed_mtime != changed_size

    with database.open("r+b") as stream:
        stream.seek(18)
        version = stream.read(1)
        stream.seek(18)
        stream.write(b"\x02" if version != b"\x02" else b"\x01")
    changed_header = cache.key(database, "DAILY_539", "RUN_A", "115000102")
    assert changed_header != changed_mtime


def test_each_identity_change_causes_a_new_computation(tmp_path: Path) -> None:
    database = _database(tmp_path / "source.sqlite")
    copied = tmp_path / "other.sqlite"
    shutil.copy2(database, copied)
    program = ["program-v1"]
    cache = _cache(tmp_path / "cache", program)
    inputs: _CacheInputs = {
        "database": database,
        "lottery": "DAILY_539",
        "run_id": "RUN_A",
        "selection_end": "115000102",
    }
    calls = 0

    def request() -> str:
        nonlocal calls
        key = cache.key(
            inputs["database"],
            inputs["lottery"],
            inputs["run_id"],
            inputs["selection_end"],
        )

        def compute() -> str:
            nonlocal calls
            calls += 1
            return f"result-{calls}"

        return cache.get_or_compute(
            key,
            compute=compute,
            encode=_encode,
            decode=_decode,
            key_is_current=lambda: cache.key(
                inputs["database"],
                inputs["lottery"],
                inputs["run_id"],
                inputs["selection_end"],
            )
            == key,
        )

    assert request() == "result-1"
    inputs["database"] = copied
    assert request() == "result-2"
    inputs["lottery"] = "POWER_LOTTO"
    assert request() == "result-3"
    inputs["run_id"] = "RUN_B"
    assert request() == "result-4"
    inputs["selection_end"] = "115000103"
    assert request() == "result-5"
    program[0] = "program-v2"
    assert request() == "result-6"

    inputs["database"] = database
    metadata = database.stat()
    os.utime(database, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 2_000_000_000))
    assert request() == "result-7"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE another_table (value TEXT)")
    assert request() == "result-8"
    with database.open("r+b") as stream:
        stream.seek(18)
        version = stream.read(1)
        stream.seek(18)
        stream.write(b"\x02" if version != b"\x02" else b"\x01")
    assert request() == "result-9"


def test_corrupt_truncated_and_unwritable_cache_recompute(tmp_path: Path) -> None:
    cache = _cache(tmp_path / "cache")
    database = _database(tmp_path / "source.sqlite")
    key = cache.key(database, "DAILY_539", "RUN_A", "115000102")
    calls = 0

    def compute() -> str:
        nonlocal calls
        calls += 1
        return f"result-{calls}"

    assert _fetch(cache, key, compute) == "result-1"
    result_path = tmp_path / "cache" / f"mwsw2-{key}.json"
    result_path.write_text("not-json", encoding="utf-8")
    assert _fetch(cache, key, compute) == "result-2"

    result_path.write_text('{"key":', encoding="utf-8")
    assert _fetch(cache, key, compute) == "result-3"

    blocked_parent = tmp_path / "blocked"
    blocked_parent.write_text("file blocks cache directory", encoding="utf-8")
    unwritable = _cache(blocked_parent / "cache")
    unwritable_key = unwritable.key(database, "DAILY_539", "RUN_A", "115000102")
    assert _fetch(unwritable, unwritable_key, lambda: "computed-without-write") == (
        "computed-without-write"
    )


def test_cache_evicts_oldest_entries_to_stay_under_byte_limit(tmp_path: Path) -> None:
    database = _database(tmp_path / "source.sqlite")
    cache = _cache(tmp_path / "cache", max_bytes=260)
    first_key = cache.key(database, "DAILY_539", "RUN_A", "115000102")
    second_key = cache.key(database, "DAILY_539", "RUN_B", "115000102")

    assert _fetch(cache, first_key, lambda: "x" * 80) == "x" * 80
    first_path = tmp_path / "cache" / f"mwsw2-{first_key}.json"
    os.utime(first_path, ns=(1, 1))
    assert _fetch(cache, second_key, lambda: "y" * 80) == "y" * 80

    files = tuple((tmp_path / "cache").glob("mwsw2-*.json"))
    assert sum(path.stat().st_size for path in files) <= 260
    assert not first_path.exists()
    assert (tmp_path / "cache" / f"mwsw2-{second_key}.json").is_file()


def test_old_saved_result_format_is_not_reused(tmp_path: Path) -> None:
    database = _database(tmp_path / "source.sqlite")
    directory = tmp_path / "cache"
    cache = _cache(directory)
    key = cache.key(database, "DAILY_539", "RUN_A", "115000102")
    old_payload = {"value": "old-format-result"}
    canonical = json.dumps(old_payload, sort_keys=True, separators=(",", ":"))
    old_envelope = {
        "key": key,
        "sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "payload": old_payload,
    }
    directory.mkdir()
    old_path = directory / f"mwsw1-{key}.json"
    old_path.write_text(json.dumps(old_envelope, separators=(",", ":")), encoding="utf-8")
    calls = 0

    def compute() -> str:
        nonlocal calls
        calls += 1
        return "new-format-result"

    assert _fetch(cache, key, compute) == "new-format-result"
    assert calls == 1
    assert old_path.is_file()
    assert (directory / f"mwsw2-{key}.json").is_file()


def test_single_flight_computes_one_result_for_concurrent_callers(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    from time import sleep

    database = _database(tmp_path / "source.sqlite")
    cache = _cache(tmp_path / "cache")
    key = cache.key(database, "DAILY_539", "RUN_A", "115000102")
    start = Barrier(8)
    count_lock = Lock()
    calls = 0

    def compute() -> str:
        nonlocal calls
        with count_lock:
            calls += 1
        sleep(0.05)
        return "shared-result"

    def request() -> str:
        start.wait()
        return _fetch(cache, key, compute)

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(request) for _index in range(8)]
        results = tuple(future.result() for future in futures)

    assert results == ("shared-result",) * 8
    assert calls == 1
