from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from lottolab.infrastructure.persistence.official_ranking_result_cache import (
    JsonObject,
    OfficialRankingResultCache,
    ranking_program_digest,
)


def _database(path: Path) -> Path:
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS sample(value INTEGER)")
        connection.execute("INSERT INTO sample VALUES (1)")
    return path


def _cache(
    tmp_path: Path, digest: Callable[[], str] = lambda: "program-a"
) -> OfficialRankingResultCache:
    return OfficialRankingResultCache(tmp_path / "cache", program_digest=digest)


def test_key_changes_for_database_identity_query_and_program(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    digest_value = ["program-a"]
    cache = _cache(tmp_path, lambda: digest_value[0])
    key = cache.key(database, "BIG_LOTTO", "FULL", False)
    assert cache.key(database, "DAILY_539", "FULL", False) != key
    assert cache.key(database, "BIG_LOTTO", "RECENT_50", False) != key
    assert cache.key(database, "BIG_LOTTO", "FULL", True) != key
    digest_value[0] = "program-b"
    assert cache.key(database, "BIG_LOTTO", "FULL", False) != key
    digest_value[0] = "program-a"
    database.touch()
    assert cache.key(database, "BIG_LOTTO", "FULL", False) != key


def test_database_replacement_changes_inode_key(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    key = cache.key(database, "BIG_LOTTO", "FULL", False)
    replacement = _database(tmp_path / "replacement.db")
    replacement.replace(database)
    assert cache.key(database, "BIG_LOTTO", "FULL", False) != key


def test_query_variants_coexist_for_same_database_version(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, lambda: {"answer": 1})
    cache.get_or_compute(database, "BIG_LOTTO", "RECENT_50", False, lambda: {"answer": 2})
    assert len(list(cache.directory.glob("rsc1-*.json"))) == 2


def test_program_content_digest_refreshes_changed_inputs(tmp_path: Path) -> None:
    source = tmp_path / "src/lottolab/application/replay_official_ranking.py"
    source.parent.mkdir(parents=True)
    source.write_text("ranking = 1", encoding="utf-8")
    manifest = tmp_path / "cache/.program-inputs.json"
    first = ranking_program_digest(tmp_path, manifest_path=manifest)
    assert ranking_program_digest(tmp_path, manifest_path=manifest) == first
    source.write_text("ranking = 2", encoding="utf-8")
    assert ranking_program_digest(tmp_path, manifest_path=manifest) != first


def test_invalid_cache_is_recomputed_and_symlink_is_ignored(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    calls = 0

    def compute() -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"answer": calls}

    first = cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute)
    path = next(cache.directory.glob("rsc1-*.json"))
    path.write_text("{truncated", encoding="utf-8")
    assert cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute) == {"answer": 2}
    path.unlink()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"answer": 999}), encoding="utf-8")
    path.symlink_to(outside)
    assert cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute) == {"answer": 3}
    assert first == {"answer": 1}
    assert outside.read_text(encoding="utf-8") == json.dumps({"answer": 999})


def test_database_change_during_calculation_does_not_save(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)

    def compute() -> dict[str, object]:
        with sqlite3.connect(database) as connection:
            connection.execute("INSERT INTO sample VALUES (2)")
        return {"answer": 42}

    result = cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute)
    assert result == {"answer": 42}
    assert not list(cache.directory.glob("rsc1-*.json"))


def test_identical_concurrent_requests_compute_once(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    count = 0
    count_lock = threading.Lock()
    values: list[dict[str, object]] = []

    def compute() -> dict[str, object]:
        nonlocal count
        with count_lock:
            count += 1
        time.sleep(0.03)
        return {"answer": 42}

    def request() -> None:
        values.append(cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute))

    threads = [threading.Thread(target=request) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert count == 1
    assert values == [{"answer": 42}, {"answer": 42}]


def test_identical_concurrent_failure_is_shared(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    count = 0
    count_lock = threading.Lock()
    errors: list[BaseException] = []

    def compute() -> dict[str, object]:
        nonlocal count
        with count_lock:
            count += 1
        time.sleep(0.03)
        raise ValueError("same failure")

    def request() -> None:
        try:
            cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute)
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=request) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert count == 1
    assert len(errors) == 2 and errors[0] is errors[1]


def test_unwritable_cache_does_not_change_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)

    def fail_write(_key: str, _group: str, _result: JsonObject) -> None:
        raise OSError("read only")

    monkeypatch.setattr(cache, "_write", fail_write)
    expected: JsonObject = {"answer": 7}
    assert cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, lambda: expected) == expected
