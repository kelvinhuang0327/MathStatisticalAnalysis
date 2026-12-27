from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from lottolab.infrastructure.persistence.official_ranking_result_cache import (
    JsonObject,
    OfficialRankingResultCache,
    ranking_program_digest,
    ranking_program_files,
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


def test_expected_value_cache_identity_changes_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _database(tmp_path / "formal.db")
    expected_cache = _database(tmp_path / "expected.db")
    monkeypatch.setenv("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB", str(expected_cache))
    cache = _cache(tmp_path)
    key = cache.key(database, "BIG_LOTTO", "FULL", False)
    expected_cache.touch()
    assert cache.key(database, "BIG_LOTTO", "FULL", False) != key


def test_query_variants_coexist_for_same_database_version(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, lambda: {"answer": 1})
    cache.get_or_compute(database, "BIG_LOTTO", "RECENT_50", False, lambda: {"answer": 2})
    assert len(list(cache.directory.glob("rsc1-*.json"))) == 2


def test_program_content_digest_refreshes_changed_inputs(tmp_path: Path) -> None:
    entry = tmp_path / "src/lottolab/interfaces/api/replay_backfill.py"
    ranking = tmp_path / "src/lottolab/application/replay_official_ranking.py"
    package_init = tmp_path / "src/lottolab/__init__.py"
    application_init = tmp_path / "src/lottolab/application/__init__.py"
    strategy = tmp_path / "src/lottolab/strategies/alpha.py"
    strategy_data = tmp_path / "src/lottolab/strategies/data/alpha.json"
    config = tmp_path / "config/ranking.toml"
    for path in (entry, ranking, package_init, application_init, strategy, strategy_data, config):
        path.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("from lottolab.application import replay_official_ranking\n", encoding="utf-8")
    ranking.write_text("ranking = 1\n", encoding="utf-8")
    package_init.write_text("", encoding="utf-8")
    application_init.write_text("", encoding="utf-8")
    strategy.write_text("strategy = 1\n", encoding="utf-8")
    strategy_data.write_text('{"threshold": 1}\n', encoding="utf-8")
    config.write_text("threshold = 1\n", encoding="utf-8")
    manifest = tmp_path / "cache/.program-inputs.json"
    first = ranking_program_digest(tmp_path, manifest_path=manifest)
    assert ranking_program_digest(tmp_path, manifest_path=manifest) == first
    selected = {path.relative_to(tmp_path).as_posix() for path in ranking_program_files(tmp_path)}
    assert {
        "src/lottolab/interfaces/api/replay_backfill.py",
        "src/lottolab/application/replay_official_ranking.py",
        "src/lottolab/strategies/alpha.py",
        "src/lottolab/strategies/data/alpha.json",
        "config/ranking.toml",
    } <= selected
    ranking.write_text("ranking = 2\n", encoding="utf-8")
    assert ranking_program_digest(tmp_path, manifest_path=manifest) != first


def test_unparseable_import_falls_back_to_all_lottolab_files(tmp_path: Path) -> None:
    entry = tmp_path / "src/lottolab/interfaces/api/replay_backfill.py"
    imported = tmp_path / "src/lottolab/application/replay_official_ranking.py"
    unrelated = tmp_path / "src/lottolab/domain/unrelated.py"
    for path in (entry, imported, unrelated):
        path.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("from lottolab.application import replay_official_ranking\n", encoding="utf-8")
    imported.write_text("ranking = (\n", encoding="utf-8")
    unrelated.write_text("value = 1\n", encoding="utf-8")
    files = {path.relative_to(tmp_path).as_posix() for path in ranking_program_files(tmp_path)}
    assert "src/lottolab/domain/unrelated.py" in files
    first = ranking_program_digest(tmp_path)
    unrelated.write_text("value = 2\n", encoding="utf-8")
    assert ranking_program_digest(tmp_path) != first


def test_unresolved_import_falls_back_to_all_lottolab_files(tmp_path: Path) -> None:
    entry = tmp_path / "src/lottolab/interfaces/api/replay_backfill.py"
    unrelated = tmp_path / "src/lottolab/domain/unrelated.py"
    for path in (entry, unrelated):
        path.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("import lottolab.application.missing_module\n", encoding="utf-8")
    unrelated.write_text("value = 1\n", encoding="utf-8")
    files = {path.relative_to(tmp_path).as_posix() for path in ranking_program_files(tmp_path)}
    assert "src/lottolab/domain/unrelated.py" in files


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
    path = next(cache.directory.glob("rsc1-*.json"))
    damaged = path.read_text(encoding="utf-8").replace('"answer": 2', '"answer": 9', 1)
    assert damaged != path.read_text(encoding="utf-8")
    path.write_text(damaged, encoding="utf-8")
    assert cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute) == {"answer": 3}
    path.unlink()
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"answer": 999}), encoding="utf-8")
    path.symlink_to(outside)
    assert cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute) == {"answer": 4}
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
    compute_started = threading.Event()
    release_compute = threading.Event()
    values: list[dict[str, object]] = []

    def compute() -> dict[str, object]:
        nonlocal count
        with count_lock:
            count += 1
        compute_started.set()
        release_compute.wait()
        return {"answer": 42}

    def request() -> None:
        values.append(cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute))

    leader = threading.Thread(target=request)
    leader.start()
    compute_started.wait()
    key = cache.key(database, "BIG_LOTTO", "FULL", False)
    flight = cache._flights[key]  # pyright: ignore[reportPrivateUsage]
    observed = _ObservedWaitEvent(flight["event"])
    flight["event"] = observed
    waiter = threading.Thread(target=request)
    waiter.start()
    observed.wait_started.wait()
    release_compute.set()
    leader.join()
    waiter.join()
    assert count == 1
    assert values == [{"answer": 42}, {"answer": 42}]


def test_identical_concurrent_failure_is_shared(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    count = 0
    count_lock = threading.Lock()
    compute_started = threading.Event()
    release_compute = threading.Event()
    errors: list[BaseException] = []

    def compute() -> dict[str, object]:
        nonlocal count
        with count_lock:
            count += 1
        compute_started.set()
        release_compute.wait()
        raise ValueError("same failure")

    def request() -> None:
        try:
            cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute)
        except BaseException as error:
            errors.append(error)

    leader = threading.Thread(target=request)
    leader.start()
    compute_started.wait()
    key = cache.key(database, "BIG_LOTTO", "FULL", False)
    flight = cache._flights[key]  # pyright: ignore[reportPrivateUsage]
    observed = _ObservedWaitEvent(flight["event"])
    flight["event"] = observed
    waiter = threading.Thread(target=request)
    waiter.start()
    observed.wait_started.wait()
    release_compute.set()
    leader.join()
    waiter.join()
    assert count == 1
    assert len(errors) == 2 and errors[0] is errors[1]
    result = cache.get_or_compute(
        database,
        "BIG_LOTTO",
        "FULL",
        False,
        lambda: {"answer": 42},
    )
    assert result == {"answer": 42}


class _ObservedWaitEvent(threading.Event):
    def __init__(self, target: threading.Event) -> None:
        super().__init__()
        self.target = target
        self.wait_started = threading.Event()

    def wait(self, timeout: float | None = None) -> bool:
        self.wait_started.set()
        return self.target.wait(timeout)

    def set(self) -> None:
        self.target.set()


def test_cache_round_trip_preserves_json_field_order(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    expected: JsonObject = {"z_first": 1, "a_second": {"z_nested": 2, "a_nested": 3}}
    first = cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, lambda: expected)
    second = cache.get_or_compute(
        database,
        "BIG_LOTTO",
        "FULL",
        False,
        lambda: pytest.fail("second request should load the disk cache"),
    )
    first_bytes = json.dumps(first, ensure_ascii=False).encode("utf-8")
    second_bytes = json.dumps(second, ensure_ascii=False).encode("utf-8")
    assert first_bytes == second_bytes
    assert list(second) == ["z_first", "a_second"]
    nested = cast(dict[str, object], second["a_second"])
    assert list(nested) == ["z_nested", "a_nested"]


def test_unwritable_cache_does_not_change_response(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    cache.directory.mkdir()
    cache.directory.chmod(0o555)
    expected: JsonObject = {"answer": 7}
    try:
        assert (
            cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, lambda: expected)
            == expected
        )
    finally:
        cache.directory.chmod(0o755)
