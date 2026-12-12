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
from lottolab.infrastructure.persistence import project_database_paths


def _item(strategy: str, rate: str, **extra: Any) -> dict[str, Any]:
    return {"strategy_id": strategy, "strategy_version": "v1", "success_rate": rate, **extra}


def _snapshot(items: list[dict[str, Any]], name: str = "BIG_LOTTO/FULL") -> dict[str, Any]:
    return {"rankings": {name: items}}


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
