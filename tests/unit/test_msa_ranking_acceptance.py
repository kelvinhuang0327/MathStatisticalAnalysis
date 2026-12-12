from __future__ import annotations

import json
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tools import msa_ranking_acceptance as acceptance

from lottolab.application import replay_official_ranking, replay_strategy_inventory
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


def test_identical_order_with_new_field_passes() -> None:
    base = _snapshot([_item("a", "0.5"), _item("b", "0.4")])
    new = _snapshot([_item("a", "0.5", p_holm="0.1"), _item("b", "0.4", p_holm="0.2")])
    code, lines = acceptance.compare_snapshots(base, new)
    assert code == 0
    assert "BIG_LOTTO/FULL: rank order identical (2 strategies)" in lines
    assert "  field added: p_holm" in lines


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
        self, lottery_type: str, window: str = "FULL"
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


def test_snapshot_command_opens_copy_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy, out = tmp_path / "copy.db", tmp_path / "out.json"
    copy.touch()

    def open_copy(database: Path, *, read_only: bool) -> _FakeStore:
        assert database == copy.resolve()
        assert read_only is True
        return _FakeStore()

    def no_registry(_: object) -> dict[str, str]:
        return {}

    def fake_items(*_: object) -> list[dict[str, Any]]:
        return [_run()]

    monkeypatch.setattr(project_database_paths, "project_database_environment", no_registry)
    monkeypatch.setattr(replay_backfill_store, "SQLiteBackfillStore", open_copy)
    monkeypatch.setattr(acceptance, "ranking_items", fake_items)
    args = ["snapshot", "--db", str(copy), "--out", str(out), "--lottery", "BIG_LOTTO"]
    assert acceptance.main(args) == 0
    assert json.loads(out.read_text()) == _snapshot([_run()])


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
