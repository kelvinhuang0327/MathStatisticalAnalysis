from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

import lottolab.interfaces.api.replay_backfill as api_module
from lottolab.application.strategy_source_parity import (
    StrategySourceParityError,
    load_strategy_source_parity,
)
from lottolab.infrastructure.persistence.replay_backfill_store import JsonObject


def _registry(path: Path):
    path.write_text(
        '{"schema_version":1,"entries":['
        '{"lottery_type":"BIG_LOTTO","strategy_id":"same-id",'
        '"strategy_version":"v1","conclusion":"DIFFERENT",'
        '"compared_periods":100,"different_periods":7,"reason":"source differs",'
        '"evidence_path":"evidence/a.json","repaired_strategy_id":"repair-a"},'
        '{"lottery_type":"BIG_LOTTO","strategy_id":"same-id",'
        '"strategy_version":"v2","conclusion":"SAME",'
        '"compared_periods":100,"different_periods":0,"reason":"same source",'
        '"evidence_path":"evidence/b.json"},'
        '{"lottery_type":"BIG_LOTTO","strategy_id":"unresolved",'
        '"strategy_version":"v1","conclusion":"UNRESOLVED",'
        '"compared_periods":100,"different_periods":null,"reason":"not resolved",'
        '"evidence_path":"evidence/c.json"}'
        ']}' ,
        encoding="utf-8",
    )
    return load_strategy_source_parity(path)


class _RepairStatusStore:
    def __init__(self, active: frozenset[str]) -> None:
        self.active = active
        self.calls = 0

    def active_execution_strategy_ids(
        self, lottery_type: str, strategy_ids: frozenset[str]
    ) -> frozenset[str]:
        assert lottery_type == "BIG_LOTTO"
        assert strategy_ids == frozenset({"repair-a"})
        self.calls += 1
        return self.active


def test_source_parity_uses_exact_strategy_version_and_current_repair_activation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry = _registry(tmp_path / "strategy_source_parity.json")
    monkeypatch.setattr(api_module, "load_strategy_source_parity", lambda: registry)
    store = _RepairStatusStore(frozenset({"repair-a"}))
    cached: JsonObject = {
        "items": [
            {"strategy_id": "same-id", "strategy_version": "v1"},
            {"strategy_id": "same-id", "strategy_version": "v2"},
            {"strategy_id": "unresolved", "strategy_version": "v1"},
            {"strategy_id": "not-registered", "strategy_version": "v1"},
        ]
    }

    response = api_module.add_source_parity(
        cached, cast(api_module.SQLiteBackfillStore, store), "BIG_LOTTO"
    )
    rows = cast(list[dict[str, object]], response["items"])

    assert rows[0]["source_parity"] == {
        "conclusion": "DIFFERENT",
        "compared_periods": 100,
        "different_periods": 7,
        "repaired_strategy_id": "repair-a",
        "repaired_strategy_enabled": True,
    }
    assert rows[1]["source_parity"] == {
        "conclusion": "SAME",
        "compared_periods": 100,
        "different_periods": 0,
        "repaired_strategy_id": None,
        "repaired_strategy_enabled": None,
    }
    assert cast(dict[str, object], rows[2]["source_parity"])["conclusion"] == "UNRESOLVED"
    assert cast(dict[str, object], rows[3]["source_parity"])["conclusion"] == "NOT_CHECKED"
    assert "source_parity" not in cast(list[dict[str, object]], cached["items"])[0]
    assert store.calls == 1


def test_source_parity_marks_a_repair_as_not_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry = _registry(tmp_path / "strategy_source_parity.json")
    monkeypatch.setattr(api_module, "load_strategy_source_parity", lambda: registry)
    response = api_module.add_source_parity(
        {"items": [{"strategy_id": "same-id", "strategy_version": "v1"}]},
        cast(api_module.SQLiteBackfillStore, _RepairStatusStore(frozenset())),
        "BIG_LOTTO",
    )

    row = cast(list[dict[str, object]], response["items"])[0]
    assert cast(dict[str, object], row["source_parity"])["repaired_strategy_enabled"] is False


def test_unreadable_registry_keeps_ranking_rows_and_reports_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def damaged_registry():
        raise StrategySourceParityError("INVALID_JSON")

    monkeypatch.setattr(api_module, "load_strategy_source_parity", damaged_registry)
    original: JsonObject = {"items": [{"strategy_id": "same-id", "strategy_version": "v1"}]}
    response = api_module.add_source_parity(
        original, cast(api_module.SQLiteBackfillStore, _RepairStatusStore(frozenset())), "BIG_LOTTO"
    )

    assert len(cast(list[object], response["items"])) == 1
    row = cast(list[dict[str, object]], response["items"])[0]
    assert row["source_parity"] == {
        "conclusion": "UNAVAILABLE",
        "compared_periods": None,
        "different_periods": None,
        "repaired_strategy_id": None,
        "repaired_strategy_enabled": None,
    }
    assert "source_parity" not in cast(list[dict[str, object]], original["items"])[0]


def test_source_parity_distinguishes_no_original_from_not_checked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "strategy_source_parity.json"
    path.write_text(
        '{"schema_version":1,"entries":['
        '{"lottery_type":"BIG_LOTTO","strategy_id":"native-research",'
        '"strategy_version":"v1","conclusion":"NO_ORIGINAL",'
        '"compared_periods":0,"different_periods":null,"reason":"native research strategy",'
        '"evidence_path":"evidence/no-original.json"}'
        ']}',
        encoding="utf-8",
    )
    registry = load_strategy_source_parity(path)
    monkeypatch.setattr(api_module, "load_strategy_source_parity", lambda: registry)
    response = api_module.add_source_parity(
        {
            "items": [
                {"strategy_id": "native-research", "strategy_version": "v1"},
                {"strategy_id": "unchecked", "strategy_version": "v1"},
            ]
        },
        cast(api_module.SQLiteBackfillStore, _RepairStatusStore(frozenset())),
        "BIG_LOTTO",
    )
    rows = cast(list[dict[str, object]], response["items"])

    assert rows[0]["source_parity"] == {
        "conclusion": "NO_ORIGINAL",
        "compared_periods": 0,
        "different_periods": None,
        "repaired_strategy_id": None,
        "repaired_strategy_enabled": None,
    }
    assert cast(dict[str, object], rows[1]["source_parity"])["conclusion"] == "NOT_CHECKED"
