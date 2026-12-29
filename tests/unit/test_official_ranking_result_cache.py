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


def test_previous_result_requires_same_program_and_query(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    program = ["program-a"]
    cache = _cache(tmp_path, lambda: program[0])
    result = {"answer": 42}
    cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, lambda: result)
    replacement = _database(tmp_path / "replacement.db")
    replacement.replace(database)
    previous = cache.previous(database, "BIG_LOTTO", "FULL", False)
    assert previous is not None
    assert previous["result"] == result
    assert cache.previous(database, "DAILY_539", "FULL", False) is None
    assert cache.previous(database, "BIG_LOTTO", "RECENT_50", False) is None
    assert cache.previous(database, "BIG_LOTTO", "FULL", True) is None
    program[0] = "program-b"
    assert cache.previous(database, "BIG_LOTTO", "FULL", False) is None


@pytest.mark.parametrize(
    ("changed_identity", "previous_available"),
    [
        ("formal_database", True),
        ("program", False),
        ("lottery", False),
        ("window", False),
        ("excluded_rows", False),
    ],
)
def test_previous_result_five_identity_compatibility_matrix(
    tmp_path: Path, changed_identity: str, previous_available: bool
) -> None:
    database = _database(tmp_path / "formal.db")
    program = ["program-a"]
    cache = _cache(tmp_path, lambda: program[0])
    result = {"answer": 42}
    cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, lambda: result)

    lottery = "BIG_LOTTO"
    window = "FULL"
    include_excluded = False
    if changed_identity == "formal_database":
        replacement = _database(tmp_path / "replacement.db")
        replacement.replace(database)
    elif changed_identity == "program":
        program[0] = "program-b"
    elif changed_identity == "lottery":
        lottery = "DAILY_539"
    elif changed_identity == "window":
        window = "RECENT_50"
    else:
        include_excluded = True

    previous = cache.previous(database, lottery, window, include_excluded)
    assert (previous is not None) is previous_available
    if previous_available:
        assert previous is not None
        assert previous["result"] == result
        assert isinstance(previous["generated_at"], str)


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


def test_distinct_requests_never_compute_concurrently(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    active = 0
    maximum = 0
    guard = threading.Lock()

    def compute(_cancel: threading.Event) -> dict[str, object]:
        nonlocal active, maximum
        with guard:
            active += 1
            maximum = max(maximum, active)
        threading.Event().wait(0.05)
        with guard:
            active -= 1
        return {"ok": True}

    workers = [
        threading.Thread(
            target=cache.get_or_compute,
            args=(database, lottery, window, False, compute),
        )
        for lottery, window in (
            ("BIG_LOTTO", "RECENT_50"),
            ("BIG_LOTTO", "RECENT_300"),
            ("POWER_LOTTO", "RECENT_50"),
            ("POWER_LOTTO", "RECENT_300"),
            ("DAILY_539", "RECENT_50"),
            ("DAILY_539", "RECENT_300"),
        )
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=2)
    assert all(not worker.is_alive() for worker in workers)
    assert maximum == 1


def test_last_cancelled_waiter_interrupts_active_computation(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    cancellation = threading.Event()
    started = threading.Event()
    stopped = threading.Event()

    def compute(cancel: threading.Event) -> dict[str, object]:
        started.set()
        while not cancel.wait(0.01):
            pass
        stopped.set()
        raise InterruptedError("ranking request cancelled")

    errors: list[BaseException] = []

    def run() -> None:
        try:
            cache.get_or_compute(
                database, "BIG_LOTTO", "FULL", False, compute, cancellation_event=cancellation
            )
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=run)
    worker.start()
    assert started.wait(1)
    cancellation.set()
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert stopped.is_set()
    assert errors and isinstance(errors[0], InterruptedError)


def test_active_flight_continues_when_another_waiter_remains(tmp_path: Path) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    leader_cancel = threading.Event()
    started = threading.Event()
    release_compute = threading.Event()
    results: list[dict[str, object]] = []

    def compute(_cancel: threading.Event) -> dict[str, object]:
        started.set()
        release_compute.wait(1)
        return {"complete": True}

    def leader() -> None:
        results.append(
            cache.get_or_compute(
                database, "BIG_LOTTO", "FULL", False, compute, cancellation_event=leader_cancel
            )
        )

    first = threading.Thread(target=leader)
    first.start()
    assert started.wait(1)
    key = cache.key(database, "BIG_LOTTO", "FULL", False)
    flight = cache._flights[key]  # pyright: ignore[reportPrivateUsage]
    observed = _ObservedWaitEvent(flight["event"])
    flight["event"] = observed
    second = threading.Thread(
        target=lambda: results.append(
            cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute)
        )
    )
    second.start()
    assert observed.wait_started.wait(1)
    leader_cancel.set()
    threading.Event().wait(0.05)
    assert not flight["cancellation"].is_set()
    release_compute.set()
    first.join(timeout=1)
    second.join(timeout=1)
    assert not first.is_alive()
    assert not second.is_alive()
    assert results == [{"complete": True}, {"complete": True}]


def test_cancelled_waiter_keeps_database_connection_and_worker_for_remaining_waiter(
    tmp_path: Path,
) -> None:
    database = _database(tmp_path / "formal.db")
    cache = _cache(tmp_path)
    leader_cancel = threading.Event()
    connection_open = threading.Event()
    probe_connection = threading.Event()
    connection_probed = threading.Event()
    release_compute = threading.Event()
    connection_closed = threading.Event()
    query_results: list[tuple[int]] = []
    cancellation_states: list[bool] = []
    results: list[dict[str, object]] = []

    def compute(cancel: threading.Event) -> dict[str, object]:
        connection = sqlite3.connect(database)
        connection_open.set()
        try:
            assert probe_connection.wait(2)
            query_results.append(connection.execute("SELECT COUNT(*) FROM sample").fetchone())
            cancellation_states.append(cancel.is_set())
            connection_probed.set()
            assert release_compute.wait(2)
            return {"database_rows": query_results[0][0]}
        finally:
            connection.close()
            connection_closed.set()

    def leader() -> None:
        results.append(
            cache.get_or_compute(
                database,
                "BIG_LOTTO",
                "FULL",
                False,
                compute,
                cancellation_event=leader_cancel,
            )
        )

    first = threading.Thread(target=leader)
    first.start()
    assert connection_open.wait(1)
    key = cache.key(database, "BIG_LOTTO", "FULL", False)
    flight = cache._flights[key]  # pyright: ignore[reportPrivateUsage]
    observed = _ObservedWaitEvent(flight["event"])
    flight["event"] = observed
    second = threading.Thread(
        target=lambda: results.append(
            cache.get_or_compute(database, "BIG_LOTTO", "FULL", False, compute)
        )
    )
    second.start()
    assert observed.wait_started.wait(1)

    try:
        leader_cancel.set()
        probe_connection.set()
        assert connection_probed.wait(1)
        assert query_results == [(1,)]
        assert cancellation_states == [False]
        assert first.is_alive()
        assert not connection_closed.is_set()
        assert not flight["cancellation"].is_set()
    finally:
        release_compute.set()
        first.join(timeout=2)
        second.join(timeout=2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert connection_closed.is_set()
    assert results == [{"database_rows": 1}, {"database_rows": 1}]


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
