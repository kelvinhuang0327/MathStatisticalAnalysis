# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
import sqlite3
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tools import msa_ranking_acceptance as acceptance

from lottolab.application import replay_official_ranking, replay_strategy_inventory
from lottolab.application.replay_official_ranking import (
    BigLottoExpectations,
    portfolio_geometry_key,
    portfolio_geometry_key_json,
)
from lottolab.infrastructure.persistence import project_database_paths, replay_backfill_store


def _item(strategy: str, rate: str, **extra: Any) -> dict[str, Any]:
    return {"strategy_id": strategy, "strategy_version": "v1", "success_rate": rate, **extra}


def _snapshot(items: list[dict[str, Any]], name: str = "BIG_LOTTO/FULL") -> dict[str, Any]:
    return {"rankings": {name: items}}


def _run(**changes: Any) -> dict[str, Any]:
    return {
        "strategy_id": "sample",
        "strategy_version": "v1",
        "execution_version": "e1",
        "dataset_identity": "d1",
        "run_id": "r1",
        "ticket_count": 3,
        "scope_status": "MANIFEST",
        "rate": 0.5,
        **changes,
    }


def _full_bytes_row(strategy: str, rank: int | None = 1, **changes: Any) -> dict[str, Any]:
    row = _run(
        strategy_id=strategy,
        rank=rank,
        successes=1,
        evaluated=2,
        missing=0,
        rate=0.5,
        baseline=0.25,
        delta=0.25,
    )
    row.update(changes)
    return row


def _standard_full_snapshot(
    *,
    big_lotto: list[dict[str, Any]] | None = None,
    daily_539: list[dict[str, Any]] | None = None,
    power_lotto: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "rankings": {
            "BIG_LOTTO/FULL": big_lotto if big_lotto is not None else [_full_bytes_row("big-a")],
            "DAILY_539/FULL": daily_539 if daily_539 is not None else [_full_bytes_row("daily-a")],
            "POWER_LOTTO/FULL": power_lotto
            if power_lotto is not None
            else [_full_bytes_row("power-a")],
        }
    }


def test_identical_order_with_new_field_passes() -> None:
    base = _snapshot([_item("a", "0.5"), _item("b", "0.4")])
    new = _snapshot([_item("a", "0.5", p_holm="0.1"), _item("b", "0.4", p_holm="0.2")])
    code, lines = acceptance.compare_snapshots(base, new)
    assert code == 0
    assert "BIG_LOTTO/FULL: rank order identical (2 strategies)" in lines
    assert "  field added: p_holm" in lines


def test_compare_snapshots_ignores_expectation_cache_status() -> None:
    base = _snapshot([_item("a", "0.5")])
    new = _snapshot([_item("a", "0.5")])
    base["exact_expectation_cache"] = {"state": "REJECTED", "reason": "old schema"}
    new["exact_expectation_cache"] = {"state": "ACTIVE", "path": "/cache.db", "entries": 2}

    assert acceptance.compare_snapshots(base, new) == (
        0,
        ["BIG_LOTTO/FULL: rank order identical (1 strategies)"],
    )


def test_rank_change_and_value_change_are_reported() -> None:
    base = _snapshot([_item("a", "0.5"), _item("b", "0.4")])
    new = _snapshot([_item("b", "0.6"), _item("a", "0.5")])
    code, lines = acceptance.compare_snapshots(base, new)
    assert code == 1
    assert "BIG_LOTTO/FULL: RANK ORDER CHANGED" in lines
    assert "  a@v1: 1 -> 2" in lines
    assert "  b@v1: 2 -> 1" in lines
    assert "  b@v1 changed: success_rate" in lines


def test_removed_field_and_missing_strategy() -> None:
    base = _snapshot([_item("a", "0.5", old="x"), _item("b", "0.4", old="y")])
    new = _snapshot([_item("a", "0.5")])
    code, lines = acceptance.compare_snapshots(base, new)
    assert code == 1
    assert "  field removed: old" in lines
    assert "  b@v1: 2 -> None" in lines


def test_different_coverage_is_not_comparable() -> None:
    code, lines = acceptance.compare_snapshots(
        _snapshot([], "BIG_LOTTO/FULL"), _snapshot([], "DAILY_539/FULL")
    )
    assert code == 2
    assert lines[0].startswith("snapshots cover different rankings")


@pytest.mark.parametrize(
    ("field", "other"),
    [
        ("run_id", "r2"),
        ("execution_version", "e2"),
        ("dataset_identity", "d2"),
        ("ticket_count", 5),
        ("scope_status", "OUTSIDE_MANIFEST"),
    ],
)
def test_distinct_identities_move_and_report_only_their_own_changes(
    field: str, other: str | int
) -> None:
    first, second = _run(), _run(**{field: other}, rate=0.1)
    base = _snapshot([first, second])
    new = _snapshot([dict(second, rate=0.7), first])
    code, lines = acceptance.compare_snapshots(base, new, require_rate=True)
    assert code == 1
    assert sum("1 -> 2" in line for line in lines) == 1
    assert sum("2 -> 1" in line for line in lines) == 1
    changes = [line for line in lines if " changed:" in line]
    assert len(changes) == 1
    assert f"{field}={other!r}" in changes[0]
    assert changes[0].endswith(" changed: rate")
    assert lines[-1].endswith("valid=2/2 invalid=none exit=1")


def test_swap_runs_alone_changes_order_and_added_run_has_its_own_rank() -> None:
    a, b = _run(), _run(run_id="r2")
    code, lines = acceptance.compare_snapshots(_snapshot([a, b]), _snapshot([b, a]))
    assert code == 1
    assert not any(" changed:" in line for line in lines)
    code, lines = acceptance.compare_snapshots(_snapshot([a]), _snapshot([a, b]))
    assert code == 1
    assert any("run_id='r2'" in line and "None -> 2" in line for line in lines)


@pytest.mark.parametrize("duplicate_in_base", [True, False])
def test_duplicate_identity_is_not_comparable(duplicate_in_base: bool) -> None:
    single = _snapshot([_run()])
    duplicate = _snapshot([_run(), _run(rate=0.9)])
    base, new = (duplicate, single) if duplicate_in_base else (single, duplicate)
    code, lines = acceptance.compare_snapshots(base, new)
    assert code == 2
    assert "duplicate identity" in lines[0]


def test_identical_legacy_rows_cannot_be_disambiguated() -> None:
    snapshot = _snapshot([_item("a", "0.5"), _item("a", "0.5")])
    assert acceptance.compare_snapshots(snapshot, snapshot)[0] == 2


@pytest.mark.parametrize("field", ["strategy_id", "strategy_version", "run_id", "ticket_count"])
def test_missing_identity_field_cannot_masquerade_as_null(field: str) -> None:
    complete = _run(**{field: None})
    partial = complete.copy()
    del partial[field]
    for before, after in ((partial, complete), (complete, partial)):
        code, lines = acceptance.compare_snapshots(_snapshot([before]), _snapshot([after]))
        assert code == 2
        assert "NOT COMPARABLE" in lines[0]


def test_legacy_and_run_identities_are_incompatible_for_same_strategy() -> None:
    legacy = _snapshot([_item("sample", "0.5")])
    runs = _snapshot([_run(), _run(run_id="r2")])
    code, lines = acceptance.compare_snapshots(legacy, runs)
    assert code == 2
    assert "incompatible identity fields" in lines[0]


@pytest.mark.parametrize(
    "changes", [{"lottery_type": "DAILY_539"}, {"window": "RECENT_50"}, {"run_id": False}]
)
def test_invalid_row_identity_is_rejected(changes: dict[str, Any]) -> None:
    code, _ = acceptance.compare_snapshots(_snapshot([_run()]), _snapshot([_run(**changes)]))
    assert code == 2


def test_delimiters_and_falsy_values_do_not_collapse_distinct_keys() -> None:
    legacy = [_item("x@y", "0.1"), dict(_item("x", "0.1"), strategy_version="y@v1")]
    rows = [_run(ticket_count=v) for v in (None, 0, "", "0")]
    for items in (legacy, rows):
        code, lines = acceptance.compare_snapshots(_snapshot(items), _snapshot(items[::-1]))
        assert code == 1
        moves = [line.split(": ")[0] for line in lines if " -> " in line]
        assert len(set(moves)) == len(items)


def test_synthetic_four_window_collisions_keep_every_row() -> None:
    rankings: dict[str, list[dict[str, Any]]] = {}
    for lottery, window, extra in (
        ("BIG_LOTTO", "FULL", 12),
        ("BIG_LOTTO", "RECENT_50", 12),
        ("DAILY_539", "FULL", 11),
        ("DAILY_539", "RECENT_50", 11),
    ):
        rankings[f"{lottery}/{window}"] = [
            _run(strategy_id=f"s{i % 36}", run_id=f"run{i}") for i in range(36 + extra)
        ]
    assert sum(len(rows) for rows in rankings.values()) == 190
    legacy_keys = {
        (name, row["strategy_id"], row["strategy_version"])
        for name, rows in rankings.items()
        for row in rows
    }
    assert len(legacy_keys) == 144
    base = json.loads(json.dumps({"rankings": rankings}))
    new = json.loads(json.dumps(base))
    for rows in new["rankings"].values():
        for row in rows:
            row["rate"] = 0.6
    code, lines = acceptance.compare_snapshots(base, new)
    assert code == 0
    assert sum(line.endswith(" changed: rate") for line in lines) == 190


class _FakeStore:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    @contextmanager
    def official_ranking_snapshot(
        self,
        lottery_type: str,
        window: str = "FULL",
        *,
        selection_projection: Any | None = None,
    ) -> Generator[tuple[list[Any], Iterator[Any], tuple[Any, ...]]]:
        self.calls.append((lottery_type, window))
        yield [], iter(()), ()


def test_snapshot_reads_each_lottery_and_window(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str]] = []

    def fake_aggregate(lottery: str, window: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        seen.append((lottery, window))
        return [_item(f"{lottery}-{window}", "0.1")]

    monkeypatch.setattr(replay_official_ranking, "aggregate_ranking", fake_aggregate)
    monkeypatch.setattr(
        replay_strategy_inventory,
        "load_replay_strategy_inventory",
        lambda: SimpleNamespace(items=[]),
    )
    store = _FakeStore()
    result = acceptance.take_snapshot(store, ["BIG_LOTTO", "DAILY_539"], ["FULL", "RECENT_50"])
    assert list(result["rankings"]) == [
        "BIG_LOTTO/FULL",
        "BIG_LOTTO/RECENT_50",
        "DAILY_539/FULL",
        "DAILY_539/RECENT_50",
    ]
    assert store.calls == seen
    assert result["rankings"]["DAILY_539/RECENT_50"][0]["strategy_id"] == "DAILY_539-RECENT_50"


@pytest.mark.parametrize("clone_grew", [False, True])
def test_snapshot_command_opens_copy_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clone_grew: bool
) -> None:
    scratch = tmp_path / ".task-data" / "_scratch" / "test"
    scratch.mkdir(parents=True)
    copy, out = scratch / "copy.db", tmp_path / "out.json"
    official = tmp_path / "official.db"
    official.write_bytes(b"official-source")
    copy.write_bytes(b"official-source" + (b"+lineage" if clone_grew else b""))
    copy.chmod(0o444)

    def open_copy(database: Path, *, read_only: bool) -> _FakeStore:
        assert database == copy.resolve()
        assert read_only is True
        return _FakeStore()

    Path(f"{copy}.holder.json").write_text(
        json.dumps({"source_path": str(official), "source_size_bytes": official.stat().st_size})
    )

    def no_registry(_: object) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(official)}

    def fake_items(*_: object) -> list[dict[str, Any]]:
        return [_run()]

    monkeypatch.setattr(project_database_paths, "project_database_environment", no_registry)
    monkeypatch.setattr(project_database_paths, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(replay_backfill_store, "SQLiteBackfillStore", open_copy)
    monkeypatch.setattr(acceptance, "ranking_items", fake_items)
    args = ["snapshot", "--db", str(copy), "--out", str(out), "--lottery", "BIG_LOTTO"]
    assert acceptance.main(args) == 0
    expected = _snapshot([_run()])
    expected["exact_expectation_cache"] = {"state": "ABSENT", "hits": 0, "misses": 0}
    assert json.loads(out.read_text()) == expected


def test_expectation_cache_status_is_absent_when_unregistered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB", raising=False)

    def no_cache_registry(environment: Mapping[str, str]) -> dict[str, str]:
        path = environment.get("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB")
        return {"LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": path} if path else {}

    monkeypatch.setattr(project_database_paths, "project_database_environment", no_cache_registry)

    assert acceptance.exact_expectation_cache_status() == {"state": "ABSENT"}


def test_expectation_cache_status_uses_environment_override_and_counts_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "explicit.db"
    registered = tmp_path / "registered-missing.db"
    connection = sqlite3.connect(explicit)
    connection.execute(replay_official_ranking.EXACT_EXPECTATION_SCHEMA)
    connection.executemany(
        "INSERT INTO exact_any_prize_expectation VALUES (?, ?, ?, ?, ?)",
        [(2, "[]", "1/10", "1/9", "unused"), (3, "[[1,2]]", "1/8", "1/7", "unused")],
    )
    connection.commit()
    connection.close()
    monkeypatch.setenv("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB", str(explicit))

    def registered_cache(environment: Mapping[str, str]) -> dict[str, str]:
        path = environment.get("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB") or str(registered)
        return {"LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": path}

    monkeypatch.setattr(
        project_database_paths,
        "project_database_environment",
        registered_cache,
    )

    assert acceptance.exact_expectation_cache_status() == {
        "state": "ACTIVE",
        "path": str(explicit.resolve()),
        "entries": 2,
    }


def test_expectation_cache_status_rejects_legacy_exact_expectation_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = tmp_path / "legacy.db"
    connection = sqlite3.connect(legacy)
    connection.execute(
        "CREATE TABLE exact_expectation (ticket_count INTEGER, geometry_key TEXT, "
        "current TEXT, checksum TEXT)"
    )
    connection.close()
    monkeypatch.setenv("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB", str(legacy))

    def no_cache_registry(environment: Mapping[str, str]) -> dict[str, str]:
        path = environment.get("LOTTOLAB_EXACT_EXPECTATION_CACHE_DB")
        return {"LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": path} if path else {}

    monkeypatch.setattr(project_database_paths, "project_database_environment", no_cache_registry)

    status = acceptance.exact_expectation_cache_status()
    assert status["state"] == "REJECTED"
    assert "exact_any_prize_expectation table is missing or has an incompatible schema" in status[
        "reason"
    ]


@pytest.mark.parametrize(
    ("scenario", "expected_state", "expected_hits", "expected_misses"),
    [
        ("registered", "ACTIVE", 1, 0),
        ("absent", "ABSENT", 0, 1),
        ("legacy", "REJECTED", 0, 1),
        ("override", "ACTIVE", 1, 0),
        ("missing-group", "PARTIAL", 1, 1),
    ],
)
def test_snapshot_uses_resolved_cache_and_records_actual_hits_and_misses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    expected_state: str,
    expected_hits: int,
    expected_misses: int,
) -> None:
    registered_cache = tmp_path / "registered-cache.sqlite3"
    override_cache = tmp_path / "override-cache.sqlite3"
    cached_tickets = ((1, 2, 3, 4, 5, 6),)
    missing_tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 7, 8, 9, 10))
    cached_key = portfolio_geometry_key(cached_tickets)
    cache_pair = BigLottoExpectations(Fraction(4654, 249711), Fraction(7729, 249711))
    fallback_pair = BigLottoExpectations(Fraction(1, 10), Fraction(1, 9))

    def write_cache(path: Path, *, include_sentinel: bool) -> None:
        with sqlite3.connect(path) as connection:
            connection.execute(replay_official_ranking.EXACT_EXPECTATION_SCHEMA)
            if include_sentinel:
                key = portfolio_geometry_key_json(cached_key)
                connection.execute(
                    "INSERT INTO exact_any_prize_expectation VALUES (1,?,?,?,?)",
                    (key, *cache_pair.cache_values(1, key)),
                )

    if scenario in {"registered", "missing-group"}:
        write_cache(registered_cache, include_sentinel=True)
    elif scenario == "override":
        write_cache(registered_cache, include_sentinel=False)
        write_cache(override_cache, include_sentinel=True)
    elif scenario == "legacy":
        with sqlite3.connect(registered_cache) as connection:
            connection.execute(
                "CREATE TABLE exact_expectation "
                "(ticket_count INTEGER, geometry_key TEXT, current TEXT, checksum TEXT)"
            )

    cache_env = "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB"
    monkeypatch.delenv(cache_env, raising=False)
    if scenario == "override":
        monkeypatch.setenv(cache_env, str(override_cache))

    registered_path = (
        str(registered_cache)
        if scenario in {"registered", "override", "missing-group", "legacy"}
        else None
    )

    def resolve_cache_environment(environment: Mapping[str, str]) -> dict[str, str]:
        selected = environment.get(cache_env)
        if selected:
            return {cache_env: selected}
        if registered_path:
            return {cache_env: registered_path}
        return {}

    monkeypatch.setattr(
        project_database_paths,
        "project_database_environment",
        resolve_cache_environment,
    )
    ranking_calls: list[Fraction] = []

    def aggregate(_lottery: str, _window: str, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        ranking_calls.append(replay_official_ranking.exact_portfolio_probability(cached_tickets))
        if scenario == "missing-group":
            ranking_calls.append(
                replay_official_ranking.exact_portfolio_probability(missing_tickets)
            )
        return [_item("cache-probe", "0.5")]

    monkeypatch.setattr(replay_official_ranking, "aggregate_ranking", aggregate)

    def fallback_expectation(*_args: object) -> BigLottoExpectations:
        return fallback_pair

    monkeypatch.setattr(
        replay_official_ranking,
        "compute_geometry_expectations",
        fallback_expectation,
    )
    monkeypatch.setattr(
        replay_strategy_inventory,
        "load_replay_strategy_inventory",
        lambda: SimpleNamespace(items=[]),
    )

    replay_official_ranking.configure_exact_expectation_cache(None)
    replay_official_ranking._geometry_probability.cache_clear()
    try:
        status = acceptance.exact_expectation_cache_status()
        expected_preflight_state = {
            "registered": "ACTIVE",
            "absent": "ABSENT",
            "legacy": "REJECTED",
            "override": "ACTIVE",
            "missing-group": "ACTIVE",
        }[scenario]
        assert status["state"] == expected_preflight_state, status
        if scenario == "override":
            assert status["path"] == str(override_cache.resolve())
        snapshot = acceptance.take_snapshot(
            _FakeStore(), ["BIG_LOTTO"], ["FULL"], cache_status=status
        )
        cache_result = snapshot["exact_expectation_cache"]
        assert cache_result["state"] == expected_state
        assert cache_result["hits"] == expected_hits
        assert cache_result["misses"] == expected_misses
        assert ranking_calls[0] == (
            cache_pair.current if expected_hits else fallback_pair.current
        )
        if scenario == "missing-group":
            assert ranking_calls[1] == fallback_pair.current
    finally:
        replay_official_ranking.configure_exact_expectation_cache(None)
        replay_official_ranking._geometry_probability.cache_clear()


def test_cache_setting_is_cleared_when_a_process_moves_to_no_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache.sqlite3"
    tickets = ((1, 2, 3, 4, 5, 6),)
    key = portfolio_geometry_key_json(portfolio_geometry_key(tickets))
    pair = BigLottoExpectations(Fraction(4654, 249711), Fraction(7729, 249711))
    with sqlite3.connect(cache) as connection:
        connection.execute(replay_official_ranking.EXACT_EXPECTATION_SCHEMA)
        connection.execute(
            "INSERT INTO exact_any_prize_expectation VALUES (1,?,?,?,?)",
            (key, *pair.cache_values(1, key)),
        )

    cache_env = "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB"
    monkeypatch.setenv(cache_env, str(cache))

    def selected_environment(environment: Mapping[str, str]) -> dict[str, str]:
        selected = environment.get(cache_env)
        return {cache_env: selected} if selected else {}

    monkeypatch.setattr(
        project_database_paths,
        "project_database_environment",
        selected_environment,
    )

    def aggregate(_lottery: str, _window: str, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        replay_official_ranking.exact_portfolio_probability(tickets)
        return [_item("cache-probe", "0.5")]

    monkeypatch.setattr(replay_official_ranking, "aggregate_ranking", aggregate)
    monkeypatch.setattr(
        replay_strategy_inventory,
        "load_replay_strategy_inventory",
        lambda: SimpleNamespace(items=[]),
    )

    def fallback_expectation(*_args: object) -> BigLottoExpectations:
        return BigLottoExpectations(Fraction(1, 10), Fraction(1, 9))

    monkeypatch.setattr(
        replay_official_ranking,
        "compute_geometry_expectations",
        fallback_expectation,
    )

    replay_official_ranking.configure_exact_expectation_cache(None)
    replay_official_ranking._geometry_probability.cache_clear()
    try:
        with_cache = acceptance.take_snapshot(
            _FakeStore(),
            ["BIG_LOTTO"],
            ["FULL"],
            cache_status=acceptance.exact_expectation_cache_status(),
        )
        monkeypatch.delenv(cache_env)
        without_cache = acceptance.take_snapshot(
            _FakeStore(),
            ["BIG_LOTTO"],
            ["FULL"],
            cache_status=acceptance.exact_expectation_cache_status(),
        )
        assert with_cache["exact_expectation_cache"]["hits"] == 1
        assert without_cache["exact_expectation_cache"] == {
            "state": "ABSENT",
            "hits": 0,
            "misses": 1,
        }
    finally:
        replay_official_ranking.configure_exact_expectation_cache(None)
        replay_official_ranking._geometry_probability.cache_clear()


@pytest.mark.parametrize("cache_state", ["ABSENT", "REJECTED"])
def test_require_expectation_cache_fails_before_database_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cache_state: str,
) -> None:
    monkeypatch.setattr(
        acceptance,
        "exact_expectation_cache_status",
        lambda: {"state": cache_state, "reason": "legacy schema"},
    )

    def unexpected_open(*_: Any, **__: Any) -> Any:
        raise AssertionError("database must not be opened")

    monkeypatch.setattr(replay_backfill_store, "SQLiteBackfillStore", unexpected_open)
    code = acceptance.main(
        [
            "snapshot",
            "--db",
            str(tmp_path / "does-not-exist.db"),
            "--out",
            str(tmp_path / "out.json"),
            "--lottery",
            "BIG_LOTTO",
            "--require-expectation-cache",
        ]
    )

    assert code == 2
    stderr = capsys.readouterr().err
    assert f"精確期望快取: {cache_state}" in stderr
    if cache_state == "REJECTED":
        assert "FULL 可能超過一小時" in stderr
        assert "tools/msa_build_exact_expectation_cache.py" in stderr
    assert "refusing before database read" in stderr


def test_require_expectation_cache_rejects_an_unregistered_override_before_database_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registered = tmp_path / "registered-cache.sqlite3"
    override = tmp_path / "override-cache.sqlite3"
    with sqlite3.connect(override) as connection:
        connection.execute(replay_official_ranking.EXACT_EXPECTATION_SCHEMA)
    cache_env = "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB"
    monkeypatch.setenv(cache_env, str(override))

    def selected_cache(environment: Mapping[str, str]) -> dict[str, str]:
        selected = environment.get(cache_env, str(registered))
        return {cache_env: selected}

    monkeypatch.setattr(project_database_paths, "project_database_environment", selected_cache)

    def unexpected_open(*_: Any, **__: Any) -> Any:
        raise AssertionError("database must not be opened")

    monkeypatch.setattr(replay_backfill_store, "SQLiteBackfillStore", unexpected_open)
    code = acceptance.main(
        [
            "snapshot",
            "--db",
            str(tmp_path / "does-not-exist.db"),
            "--out",
            str(tmp_path / "out.json"),
            "--lottery",
            "BIG_LOTTO",
            "--require-expectation-cache",
        ]
    )

    assert code == 2
    stderr = capsys.readouterr().err
    assert "精確期望快取: ACTIVE" in stderr
    assert "selected cache is not the registered cache" in stderr
    assert "refusing before database read" in stderr


def test_require_expectation_cache_rejects_a_missing_geometry_group_after_ranking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "copy.db"
    database.write_bytes(b"scratch database")
    out = tmp_path / "snapshot.json"
    monkeypatch.setattr(
        acceptance,
        "exact_expectation_cache_status",
        lambda: {"state": "ACTIVE", "path": str(tmp_path / "cache.db"), "entries": 1},
    )
    monkeypatch.setattr(
        acceptance,
        "_registered_exact_expectation_cache_path",
        lambda: tmp_path / "cache.db",
    )

    def allow_copy(_database: Path) -> None:
        return None

    def open_fake_store(*_args: object, **_kwargs: object) -> _FakeStore:
        return _FakeStore()

    def partial_snapshot(*_args: object, **_kwargs: object) -> dict[str, Any]:
        return {
            "rankings": {},
            "exact_expectation_cache": {"state": "PARTIAL", "hits": 1, "misses": 1},
        }

    monkeypatch.setattr(acceptance, "_refuse_official_database", allow_copy)
    monkeypatch.setattr(
        replay_backfill_store,
        "SQLiteBackfillStore",
        open_fake_store,
    )
    monkeypatch.setattr(
        acceptance,
        "take_snapshot",
        partial_snapshot,
    )

    code = acceptance.main(
        [
            "snapshot",
            "--db",
            str(database),
            "--out",
            str(out),
            "--lottery",
            "BIG_LOTTO",
            "--require-expectation-cache",
        ]
    )

    assert code == 2
    assert not out.exists()
    assert "at least one exact expectation was not served by the cache" in capsys.readouterr().err


def test_refuses_clone_when_registered_source_size_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / ".task-data" / "_scratch" / "test"
    scratch.mkdir(parents=True)
    copy, official = scratch / "copy.db", tmp_path / "official.db"
    official.write_bytes(b"original source")
    copy.write_bytes(b"original source+lineage")
    copy.chmod(0o444)
    Path(f"{copy}.holder.json").write_text(
        json.dumps({"source_path": str(official), "source_size_bytes": official.stat().st_size})
    )
    official.write_bytes(b"source changed after cloning")

    def changed_source(_: Mapping[str, str]) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(official)}

    monkeypatch.setattr(project_database_paths, "project_database_environment", changed_source)
    monkeypatch.setattr(project_database_paths, "canonical_project_root", lambda: tmp_path)

    with pytest.raises(SystemExit, match="registered source size changed since clone creation"):
        acceptance.main(["snapshot", "--db", str(copy), "--out", str(tmp_path / "out.json")])


def test_refuses_registered_official_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    official = tmp_path / "official.db"
    official.write_bytes(b"")

    def registered(_: object) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(official)}

    monkeypatch.setattr(project_database_paths, "project_database_environment", registered)
    with pytest.raises(SystemExit, match="refusing the registered official database"):
        acceptance.main(["snapshot", "--db", str(official), "--out", str(tmp_path / "o.json")])


def test_missing_database_is_reported(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="database not found"):
        acceptance.main(["snapshot", "--db", str(tmp_path / "nope.db"), "--out", "x.json"])


def test_compare_command_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = tmp_path / "base.json"
    new = tmp_path / "new.json"
    base.write_text(json.dumps(_snapshot([_item("a", "0.5"), _item("b", "0.4")])))
    new.write_text(json.dumps(_snapshot([_item("a", "0.5"), _item("b", "0.4")])))
    assert acceptance.main(["compare", str(base), str(new)]) == 0
    assert capsys.readouterr().out.strip().endswith("OK: rank order identical")
    new.write_text(json.dumps(_snapshot([_item("b", "0.4"), _item("a", "0.5")])))
    assert acceptance.main(["compare", str(base), str(new)]) == 1


@pytest.mark.parametrize("serialization", ["whitespace", "key-order"])
def test_compare_full_bytes_reports_format_only_difference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], serialization: str
) -> None:
    base, new = tmp_path / "base.json", tmp_path / "new.json"
    snapshot = _standard_full_snapshot()
    base.write_text(json.dumps(snapshot, separators=(",", ":")))
    if serialization == "whitespace":
        new.write_text(json.dumps(snapshot, indent=2))
    else:
        new.write_text(json.dumps(snapshot, sort_keys=True, separators=(",", ":")))

    assert acceptance.main(["compare-full-bytes", str(base), str(new)]) == 1
    output = capsys.readouterr().out
    assert "classification: pure formatting/serialization difference" in output


def test_compare_full_bytes_identical_file_passes_and_reports_hashes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = _standard_full_snapshot()
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot, sort_keys=True, separators=(",", ":")))

    assert acceptance.main(["compare-full-bytes", str(path), str(path)]) == 0
    output = capsys.readouterr().out
    assert output.count("SHA-256:") == 2
    assert "rows base=1 new=1; position-different rows=0" in output
    assert "first byte difference: none" in output
    assert "classification: byte-identical" in output


def test_compare_full_bytes_ignores_only_expectation_cache_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshot = _standard_full_snapshot()
    base, new = tmp_path / "base.json", tmp_path / "new.json"
    base.write_text(json.dumps(snapshot, separators=(",", ":")))
    new_snapshot = dict(
        snapshot,
        exact_expectation_cache={"state": "ACTIVE", "path": "/cache.db", "entries": 4},
    )
    new.write_text(json.dumps(new_snapshot, separators=(",", ":")))

    assert acceptance.main(["compare-full-bytes", str(base), str(new)]) == 0
    output = capsys.readouterr().out
    assert "first byte difference: none" in output
    assert "classification: byte-identical" in output


def test_compare_full_bytes_null_score_row_swap_has_same_multiset(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _full_bytes_row("null-a", None, rate=None, successes=0, evaluated=0)
    second = _full_bytes_row("null-b", None, rate=None, successes=0, evaluated=0)
    base = tmp_path / "base.json"
    new = tmp_path / "new.json"
    base.write_text(json.dumps(_standard_full_snapshot(big_lotto=[first, second])))
    new.write_text(json.dumps(_standard_full_snapshot(big_lotto=[second, first])))

    assert acceptance.main(["compare-full-bytes", str(base), str(new)]) == 1
    output = capsys.readouterr().out
    assert "position-different rows=2" in output
    assert "complete-row multiset removed=0 added=0" in output
    assert "position shift/reordering; complete-row multisets identical" in output
    assert "null-a" not in output and "null-b" not in output


def test_compare_full_bytes_reports_missing_and_changed_rows_without_row_contents(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "base.json"
    new = tmp_path / "new.json"
    base.write_text(
        json.dumps(
            _standard_full_snapshot(big_lotto=[_full_bytes_row("a"), _full_bytes_row("b", 2)])
        )
    )
    new.write_text(json.dumps(_standard_full_snapshot(big_lotto=[_full_bytes_row("a")])))

    assert acceptance.main(["compare-full-bytes", str(base), str(new)]) == 1
    output = capsys.readouterr().out
    assert "rows base=2 new=1; position-different rows=1" in output
    assert "complete-row multiset removed=1 added=0" in output
    assert '"strategy_id"' not in output

    before = _full_bytes_row("score")
    after = _full_bytes_row("score", rate=1.0, successes=2, delta=0.75)
    base.write_text(json.dumps(_standard_full_snapshot(big_lotto=[before])))
    new.write_text(json.dumps(_standard_full_snapshot(big_lotto=[after])))
    assert acceptance.main(["compare-full-bytes", str(base), str(new)]) == 1
    output = capsys.readouterr().out
    assert "position-different rows=1" in output
    assert "complete-row multiset removed=1 added=1" in output
    assert "complete-row content/membership difference" in output


@pytest.mark.parametrize(
    ("raw", "diagnostic"),
    [
        ('{"rankings":', "invalid JSON"),
        ('{"rankings":{},"rankings":{}}', "duplicate JSON key"),
        (
            json.dumps(_standard_full_snapshot()).replace(
                '"rate": 0.5', '"rate": 0.5, "extra": 1e999', 1
            ),
            "non-finite JSON number",
        ),
    ],
)
def test_compare_full_bytes_rejects_invalid_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    raw: str,
    diagnostic: str,
) -> None:
    base, new = tmp_path / "base.json", tmp_path / "new.json"
    base.write_text(raw)
    new.write_text(json.dumps(_standard_full_snapshot()))

    assert acceptance.main(["compare-full-bytes", str(base), str(new)]) == 2
    output = capsys.readouterr().out
    assert diagnostic in output
    assert "NOT COMPARABLE: input validation failed; exit=2" in output


@pytest.mark.parametrize(
    "snapshot",
    [
        {"rankings": {"BIG_LOTTO/FULL": [_full_bytes_row("a")]}},
        _standard_full_snapshot(daily_539=[]),
        _standard_full_snapshot(big_lotto=[{"strategy_id": "a"}]),
        _standard_full_snapshot(big_lotto=[_full_bytes_row("a"), _full_bytes_row("a")]),
    ],
)
def test_compare_full_bytes_rejects_missing_windows_or_invalid_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], snapshot: dict[str, Any]
) -> None:
    base, new = tmp_path / "base.json", tmp_path / "new.json"
    base.write_text(json.dumps(snapshot))
    new.write_text(json.dumps(_standard_full_snapshot()))

    assert acceptance.main(["compare-full-bytes", str(base), str(new)]) == 2
    assert "NOT COMPARABLE: input validation failed; exit=2" in capsys.readouterr().out


def test_compare_full_bytes_missing_file_is_not_comparable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.json"
    valid = tmp_path / "valid.json"
    valid.write_text(json.dumps(_standard_full_snapshot()))

    assert acceptance.main(["compare-full-bytes", str(missing), str(valid)]) == 2
    output = capsys.readouterr().out
    assert "BASE SHA-256: unavailable" in output
    assert "BASE: cannot read" in output


def test_require_rate_cli_checks_only_new_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base, new = tmp_path / "base.json", tmp_path / "new.json"
    base.write_text(json.dumps(_snapshot([_run(rate=None)])))
    new.write_text(base.read_text())
    args = ["compare", str(base), str(new)]
    assert acceptance.main(args) == 0
    capsys.readouterr()
    assert acceptance.main([*args, "--require-rate"]) == 2
    output = capsys.readouterr().out
    assert "BIG_LOTTO/FULL: rate valid=0/1 invalid=null=1 exit=2" in output
    assert "OK:" not in output
    new.write_text(json.dumps(_snapshot([_run(rate=0.0)])))
    assert acceptance.main(["compare", "--require-rate", str(base), str(new)]) == 0
    assert "rate valid=1/1 invalid=none exit=0" in capsys.readouterr().out


@pytest.mark.parametrize("malformed", ["[]", "null", "{not-json"])
def test_compare_cli_rejects_invalid_documents(tmp_path: Path, malformed: str) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(malformed)
    assert acceptance.main(["compare", "--require-rate", str(bad), str(bad)]) == 2


def test_field_summary_distinguishes_boolean_from_zero_and_ignores_repeated_nan() -> None:
    base = _snapshot([_run(rate=0.0), _run(run_id="r2", rate=float("nan"))])
    new = _snapshot([_run(rate=False), _run(run_id="r2", rate=float("nan"))])
    code, lines = acceptance.compare_snapshots(base, new, require_rate=True)
    assert code == 2
    changes = [line for line in lines if line.endswith(" changed: rate")]
    assert len(changes) == 1
    assert "run_id='r1'" in changes[0]
    assert lines[-1].endswith("valid=0/2 invalid=boolean=1, non-finite=1 exit=2")


@pytest.mark.parametrize("rate", [0.0, 1.0, 0, 1, 0.125])
def test_valid_rate_is_sufficient_even_with_invalid_rows(rate: float) -> None:
    snapshot = _snapshot([_run(rate=rate), _run(run_id="r2", rate=None)])
    code, lines = acceptance.compare_snapshots(snapshot, snapshot, require_rate=True)
    assert code == 0
    assert lines[-1].endswith("valid=1/2 invalid=null=1 exit=0")


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (None, "null"),
        (float("nan"), "non-finite"),
        (float("inf"), "non-finite"),
        (float("-inf"), "non-finite"),
        (-0.01, "out-of-range"),
        (1.01, "out-of-range"),
        (True, "boolean"),
        (False, "boolean"),
        ("0.5", "non-numeric"),
    ],
)
def test_invalid_rate_cannot_use_a_fallback(value: object, reason: str) -> None:
    new = _snapshot([_run(rate=value, success_rate=0.5, baseline=0.25)])
    code, lines = acceptance.compare_snapshots(_snapshot([_run()]), new, require_rate=True)
    assert code == 2
    assert lines[-1].endswith(f"valid=0/1 invalid={reason}=1 exit=2")


def test_legacy_rate_is_compared_but_never_counts_as_current_rate() -> None:
    base = _snapshot([_item("a", "0.5"), _item("b", "0.5")])
    new = _snapshot([_item("a", "0.6"), _item("b", "0.5")])
    code, lines = acceptance.compare_snapshots(base, new)
    assert code == 0
    assert "  a@v1 changed: success_rate" in lines
    code, lines = acceptance.compare_snapshots(base, new, require_rate=True)
    assert code == 2
    assert "missing (legacy success_rate)=2" in lines[-1]
    item = _run(baseline=0.5, successes=1)
    del item["rate"]
    snapshot = _snapshot([item])
    code, lines = acceptance.compare_snapshots(snapshot, snapshot, require_rate=True)
    assert code == 2
    assert "invalid=missing=1" in lines[-1]


def test_each_window_needs_its_own_rate_and_failure_outranks_a_swap() -> None:
    rows = [_run(), _run(run_id="r2")]
    base = {"rankings": {"BIG_LOTTO/FULL": rows, "BIG_LOTTO/RECENT_50": [_run()]}}
    new = {
        "rankings": {
            "BIG_LOTTO/FULL": rows[::-1],
            "BIG_LOTTO/RECENT_50": [_run(rate=None)],
        }
    }
    code, lines = acceptance.compare_snapshots(base, new, require_rate=True)
    assert code == 2
    assert "BIG_LOTTO/FULL: rate valid=2/2 invalid=none exit=1" in lines
    assert "BIG_LOTTO/RECENT_50: rate valid=0/1 invalid=null=1 exit=2" in lines
    code, lines = acceptance.compare_snapshots(new, new, require_rate=True)
    assert code == 2
    assert "BIG_LOTTO/FULL: rate valid=2/2 invalid=none exit=0" in lines
    assert "BIG_LOTTO/RECENT_50: rate valid=0/1 invalid=null=1 exit=2" in lines


def test_strict_missing_window_reports_remaining_windows() -> None:
    base = {"rankings": {"BIG_LOTTO/FULL": [_run()], "BIG_LOTTO/RECENT_50": [_run()]}}
    new = _snapshot([_run()])
    assert acceptance.compare_snapshots(base, new)[0] == 2
    code, lines = acceptance.compare_snapshots(base, new, require_rate=True)
    assert code == 2
    assert "BIG_LOTTO/FULL: rate valid=1/1 invalid=none exit=0" in lines
    assert "BIG_LOTTO/RECENT_50: rate valid=0/0 invalid=missing window exit=2" in lines


@pytest.mark.parametrize(
    ("snapshot", "reason"),
    [
        ({"rankings": {}}, "no ranking windows"),
        (_snapshot([]), "valid=0/0 invalid=empty items"),
        ({}, "missing or invalid rankings"),
        ({"rankings": {"BIG_LOTTO/FULL": None}}, "invalid items"),
    ],
)
def test_strict_rejects_empty_or_malformed_snapshots(snapshot: dict[str, Any], reason: str) -> None:
    code, lines = acceptance.compare_snapshots(snapshot, snapshot, require_rate=True)
    assert code == 2
    assert reason in lines[-1]


def _strict_snapshot(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "rankings": {"BIG_LOTTO/FULL": rows},
        "provenance": {
            "version": 1,
            "mode": "experiment",
            "revision": "a" * 40,
            "bounds": {"BIG_LOTTO": 123},
            "fingerprints": {"BIG_LOTTO/FULL": "b" * 64},
        },
    }


def _strict_row(number: int, **changes: Any) -> dict[str, Any]:
    return _run(
        strategy_id=f"s{number}", rank=number + 1, successes=1, evaluated=2, missing=0, **changes
    )


@pytest.mark.parametrize("remaining", [0, 1])
def test_same_order_lost_ranks_fails_strict(remaining: int) -> None:
    before = [_strict_row(i) for i in range(6)]
    after = [
        dict(row, rank=None, rate=None, unknown_reason="withheld") if i >= remaining else row.copy()
        for i, row in enumerate(before)
    ]
    old, new = _strict_snapshot(before), _strict_snapshot(after)
    assert acceptance.compare_snapshots(old, new)[0] == 0
    code, lines = acceptance.compare_snapshots(old, new, strict=True)
    assert code == 1
    assert any(f"valid ranks 6 -> {remaining}" in line for line in lines)
    assert any("FAIL:" in line and "rank became null" in line for line in lines)


def test_zero_rate_and_existing_withholding_are_valid() -> None:
    row = dict(_strict_row(0), successes=0, rate=0.0)
    withheld = dict(_strict_row(1), rank=None, rate=None, unknown_reason="not eligible")
    snapshot = _strict_snapshot([row, withheld])
    assert acceptance.compare_snapshots(snapshot, snapshot, strict=True)[0] == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"evaluated": 1, "successes": 1, "rate": 1.0},
        {"missing": 1},
        {"rate": 0.6},
        {"rank": None},
        {"successes": 3},
    ],
)
def test_strict_detects_regression_and_arithmetic(changes: dict[str, Any]) -> None:
    before = _strict_snapshot([_strict_row(0)])
    after = _strict_snapshot([dict(_strict_row(0), **changes)])
    assert acceptance.compare_snapshots(before, after, strict=True)[0] == 1


def test_strict_identity_changes_are_reported_and_need_shared_comparison() -> None:
    before = _strict_snapshot([_strict_row(0), _strict_row(1)])
    after = _strict_snapshot([_strict_row(0), _strict_row(2)])
    code, lines = acceptance.compare_snapshots(before, after, strict=True)
    assert code == 1
    assert any("lost identity" in line for line in lines)
    assert any("added identity" in line for line in lines)
    assert (
        acceptance.compare_snapshots(
            _strict_snapshot([_strict_row(1)]), _strict_snapshot([_strict_row(2)]), strict=True
        )[0]
        == 2
    )


def test_strict_identity_distinguishes_ranges_for_same_run() -> None:
    row = _strict_row(0)
    first = dict(row, target_ids=["1"])
    second = dict(row, target_ids=["2"], rank=2)
    before = _strict_snapshot([first, second])
    after = _strict_snapshot([first, dict(second, rank=None, rate=None)])
    code, lines = acceptance.compare_snapshots(before, after, strict=True)
    assert code == 1
    assert any("target_ids" in line and "rank became null" in line for line in lines)


def test_strict_detects_score_arithmetic_error() -> None:
    row = dict(_strict_row(0), baseline=0.25, delta=0.25)
    before = _strict_snapshot([row])
    after = _strict_snapshot([dict(row, delta=0.2)])
    code, lines = acceptance.compare_snapshots(before, after, strict=True)
    assert code == 1
    assert any("delta != rate - baseline" in line for line in lines)


def test_strict_requires_identical_data_window_and_provenance() -> None:
    before = _strict_snapshot([_strict_row(0)])
    different = json.loads(json.dumps(before))
    different["provenance"]["revision"] = "c" * 40
    assert acceptance.compare_snapshots(before, different, strict=True)[0] == 0
    different["provenance"]["fingerprints"]["BIG_LOTTO/FULL"] = "d" * 64
    assert acceptance.compare_snapshots(before, different, strict=True)[0] == 2
    assert acceptance.compare_snapshots(before, _snapshot([_strict_row(0)]), strict=True)[0] == 2
    assert (
        acceptance.compare_snapshots(
            before, _snapshot([_strict_row(0)], "BIG_LOTTO/RECENT_50"), strict=True
        )[0]
        == 2
    )
    assert (
        acceptance.compare_snapshots(
            _strict_snapshot([_strict_row(0), _strict_row(0)]), before, strict=True
        )[0]
        == 2
    )


@pytest.mark.parametrize(
    "field,value", [("rank", True), ("rate", float("nan")), ("missing", -1), ("evaluated", False)]
)
def test_strict_invalid_fields_are_incomparable(field: str, value: object) -> None:
    before = _strict_snapshot([_strict_row(0)])
    after = _strict_snapshot([dict(_strict_row(0), **{field: value})])
    assert acceptance.compare_snapshots(before, after, strict=True)[0] == 2


def test_registry_failures_refuse_unknown_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = tmp_path / "copy.db"
    copy.touch()

    def fail(_: object) -> dict[str, str]:
        raise ValueError("invalid registration")

    monkeypatch.setattr(project_database_paths, "project_database_environment", fail)
    with pytest.raises(SystemExit, match="cannot identify registered official database"):
        acceptance._refuse_official_database(copy)  # pyright: ignore[reportPrivateUsage]


def test_strict_snapshot_fingerprints_the_aggregated_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lottolab.application.holdout import promotion

    class Store:
        ranking_read_mode = promotion.DrawReadMode.EXPERIMENT
        cell_value = 1

        @contextmanager
        def official_ranking_snapshot(
            self,
            lottery_type: str,
            window: str = "FULL",
            *,
            selection_projection: Any | None = None,
        ) -> Generator[tuple[list[Any], Iterator[Any], tuple[Any, ...]]]:
            yield [{"target_draw_id": "1"}], iter([{"value": self.cell_value}]), ()

    def fake_aggregate(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [_strict_row(0)]

    def fake_git(*_: Any, **__: Any) -> SimpleNamespace:
        return SimpleNamespace(stdout="a" * 40)

    def fake_bound(*_: object, **__: object) -> int:
        return 123

    monkeypatch.setattr(promotion, "selection_upper_bound", fake_bound)
    monkeypatch.setattr(replay_official_ranking, "aggregate_ranking", fake_aggregate)
    monkeypatch.setattr(
        replay_strategy_inventory,
        "load_replay_strategy_inventory",
        lambda: SimpleNamespace(items=[]),
    )
    monkeypatch.setattr(acceptance.subprocess, "run", fake_git)
    store = Store()
    first = acceptance.take_strict_snapshot(store, ["BIG_LOTTO"], ["FULL"])
    assert acceptance.compare_snapshots(first, first, strict=True)[0] == 0
    store.cell_value = 2
    second = acceptance.take_strict_snapshot(store, ["BIG_LOTTO"], ["FULL"])
    assert acceptance.compare_snapshots(first, second, strict=True)[0] == 2


def _write_selection_only_bounds(tmp_path: Path) -> Path:
    path = tmp_path / "selection_only_bounds.json"
    path.write_text(
        json.dumps(
            {
                "BIG_LOTTO": {"selection_end": "115000011"},
                "DAILY_539": {"selection_end": "115000102"},
                "POWER_LOTTO": {"selection_end": "114000065"},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_take_strict_snapshot_uses_selection_end_only_without_loading_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lottolab.application.holdout import promotion

    bounds_path = _write_selection_only_bounds(tmp_path)

    def forbid_full_boundaries(*_: object, **__: object) -> Any:
        raise AssertionError("full boundary loader must not be called")

    def fake_aggregate(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [_strict_row(0)]

    def fake_git(*_: Any, **__: Any) -> SimpleNamespace:
        return SimpleNamespace(stdout="a" * 40)

    monkeypatch.setattr(promotion, "load_boundaries", forbid_full_boundaries)
    monkeypatch.setattr(promotion, "draw_upper_bound", forbid_full_boundaries)
    monkeypatch.setattr(replay_official_ranking, "aggregate_ranking", fake_aggregate)
    monkeypatch.setattr(
        replay_strategy_inventory,
        "load_replay_strategy_inventory",
        lambda: SimpleNamespace(items=[]),
    )
    monkeypatch.setattr(acceptance.subprocess, "run", fake_git)

    class Store:
        ranking_read_mode = promotion.DrawReadMode.EXPERIMENT

        def __init__(self) -> None:
            self.selection_projections: list[Any] = []

        @contextmanager
        def official_ranking_snapshot(
            self,
            lottery_type: str,
            window: str = "FULL",
            *,
            selection_projection: Any | None = None,
        ) -> Generator[tuple[list[Any], Iterator[Any], tuple[Any, ...]]]:
            self.selection_projections.append(selection_projection)
            if window == "FULL":
                yield (
                    [{"target_draw_id": "115000009"}, {"target_draw_id": "115000011"}],
                    iter(()),
                    (),
                )
            else:
                yield [], iter(()), ()

    store = Store()
    snapshot = acceptance.take_strict_snapshot(
        store,
        ["BIG_LOTTO"],
        ["FULL", "RECENT_50"],
        selection_bounds_path=bounds_path,
    )
    provenance = snapshot["provenance"]
    assert provenance["boundary_isolation"] == "selection_end_only"
    assert provenance["bounds"] == {"BIG_LOTTO": 115000011}
    assert len(store.selection_projections) == 2
    assert all(
        isinstance(projection, promotion.SelectionBoundProjection)
        and projection.verified_upper_bound("BIG_LOTTO") == 115000011
        for projection in store.selection_projections
    )
    assert provenance["max_observed_draw_ids"] == {
        "BIG_LOTTO/FULL": "115000011",
        "BIG_LOTTO/RECENT_50": None,
    }
    assert acceptance.compare_snapshots(snapshot, snapshot, strict=True)[0] == 0


@pytest.mark.parametrize(
    "bad_target",
    [
        {"target_draw_id": "115000012"},
        {"target_draw_id": "abc"},
        {"target_draw_id": ""},
        {"target_draw_id": "000000000"},
        {"target_draw_id": "-1"},
        {"target_draw_id": 115000011},
        {"target_draw_id": None},
        {},
        "115000011",
    ],
)
def test_take_strict_snapshot_rejects_out_of_bound_or_invalid_target_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_target: object
) -> None:
    from lottolab.application.holdout import promotion

    bounds_path = _write_selection_only_bounds(tmp_path)

    def forbid_full_boundaries(*_: object, **__: object) -> Any:
        raise AssertionError("full boundary loader must not be called")

    def fake_aggregate(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [_strict_row(0)]

    def fake_git(*_: Any, **__: Any) -> SimpleNamespace:
        return SimpleNamespace(stdout="a" * 40)

    monkeypatch.setattr(promotion, "load_boundaries", forbid_full_boundaries)
    monkeypatch.setattr(promotion, "draw_upper_bound", forbid_full_boundaries)
    monkeypatch.setattr(replay_official_ranking, "aggregate_ranking", fake_aggregate)
    monkeypatch.setattr(
        replay_strategy_inventory,
        "load_replay_strategy_inventory",
        lambda: SimpleNamespace(items=[]),
    )
    monkeypatch.setattr(acceptance.subprocess, "run", fake_git)

    class Store:
        ranking_read_mode = promotion.DrawReadMode.EXPERIMENT

        @contextmanager
        def official_ranking_snapshot(
            self,
            lottery_type: str,
            window: str = "FULL",
            *,
            selection_projection: Any | None = None,
        ) -> Generator[tuple[list[Any], Iterator[Any], tuple[Any, ...]]]:
            yield [bad_target], iter(()), ()

    with pytest.raises(ValueError):
        acceptance.take_strict_snapshot(
            Store(),
            ["BIG_LOTTO"],
            ["FULL"],
            selection_bounds_path=bounds_path,
        )


def test_snapshot_cli_selection_bounds_requires_strict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bounds_path = _write_selection_only_bounds(tmp_path)
    code = acceptance.main(
        [
            "snapshot",
            "--db",
            str(tmp_path / "copy.db"),
            "--out",
            str(tmp_path / "out.json"),
            "--selection-bounds",
            str(bounds_path),
        ]
    )
    assert code == 2
    assert "--selection-bounds requires --strict" in capsys.readouterr().err


def test_snapshot_cli_passes_selection_bounds_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lottolab.application.holdout import promotion

    scratch = tmp_path / ".task-data" / "_scratch" / "test"
    scratch.mkdir(parents=True)
    copy, out = scratch / "copy.db", tmp_path / "out.json"
    official = tmp_path / "official.db"
    official.write_bytes(b"official-source")
    copy.write_bytes(b"official-source")
    copy.chmod(0o444)
    Path(f"{copy}.holder.json").write_text(
        json.dumps({"source_path": str(official), "source_size_bytes": official.stat().st_size})
    )
    bounds_path = _write_selection_only_bounds(tmp_path)
    seen: list[Path | None] = []

    def open_copy(database: Path, *, read_only: bool, ranking_read_mode: Any) -> _FakeStore:
        assert database == copy.resolve()
        assert read_only is True
        assert ranking_read_mode == promotion.DrawReadMode.EXPERIMENT
        return _FakeStore()

    def fake_strict(
        store: Any,
        lotteries: Any,
        windows: Any,
        selection_bounds_path: Path | None = None,
        *,
        cache_status: dict[str, Any],
    ) -> dict[str, Any]:
        seen.append(selection_bounds_path)
        snapshot = _strict_snapshot([_strict_row(0)])
        snapshot["exact_expectation_cache"] = {
            **cache_status,
            "hits": 0,
            "misses": 0,
        }
        return snapshot

    def fake_env(_: object) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(official)}

    monkeypatch.setattr(project_database_paths, "project_database_environment", fake_env)
    monkeypatch.setattr(project_database_paths, "canonical_project_root", lambda: tmp_path)
    monkeypatch.setattr(replay_backfill_store, "SQLiteBackfillStore", open_copy)
    monkeypatch.setattr(acceptance, "take_strict_snapshot", fake_strict)

    code = acceptance.main(
        [
            "snapshot",
            "--db",
            str(copy),
            "--out",
            str(out),
            "--lottery",
            "BIG_LOTTO",
            "--window",
            "FULL",
            "--strict",
            "--selection-bounds",
            str(bounds_path),
        ]
    )
    assert code == 0
    assert seen == [bounds_path]
    expected = _strict_snapshot([_strict_row(0)])
    expected["exact_expectation_cache"] = {"state": "ABSENT", "hits": 0, "misses": 0}
    assert json.loads(out.read_text(encoding="utf-8")) == expected
