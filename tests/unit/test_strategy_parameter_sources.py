from __future__ import annotations

import json
from pathlib import Path

import pytest

from lottolab.application.strategy_parameter_sources import (
    load_strategy_parameter_sources,
    parameter_lookahead_counts,
    parameter_source_counts,
    source_fields_for_row,
)


def _write_registry(path: Path, entries: list[dict[str, object]]) -> None:
    path.write_text(
        json.dumps({"schema_version": 1, "entries": entries}), encoding="utf-8"
    )


def _entry(**updates: object) -> dict[str, object]:
    return {
        "lottery_type": "BIG_LOTTO",
        "strategy_id": "strategy",
        "strategy_version": "v1",
        "category": "SOURCE_UNKNOWN",
        "lookahead_status": "UNDETERMINED",
        "display_text": "參數：來源不明",  # noqa: RUF001
        **updates,
    }


def test_resolves_known_version_and_fails_closed_for_unlisted_version(tmp_path: Path) -> None:
    registry_path = tmp_path / "sources.json"
    _write_registry(registry_path, [_entry()])

    registry = load_strategy_parameter_sources(registry_path)

    assert registry.available
    known = source_fields_for_row(
        registry,
        lottery_type="BIG_LOTTO",
        strategy_id="strategy",
        strategy_version="v1",
    )
    assert known["parameter_source_category"] == "SOURCE_UNKNOWN"
    unknown = source_fields_for_row(
        registry,
        lottery_type="BIG_LOTTO",
        strategy_id="strategy",
        strategy_version="v2",
    )
    assert unknown["parameter_source_category"] == "PENDING_AUDIT"
    assert unknown["parameter_lookahead_status"] == "NOT_AUDITED"
    assert unknown["parameter_source_reason"] == "VERSION_NOT_IN_SOURCE_FILE"


@pytest.mark.parametrize(
    ("contents", "expected_reason"),
    [
        (None, "SOURCE_FILE_MISSING"),
        ("{", "SOURCE_FILE_INVALID_JSON"),
        ('{"schema_version":1,"schema_version":1,"entries":[]}', "DUPLICATE_JSON_KEY"),
        (
            json.dumps({"schema_version": 1, "entries": [_entry(category="UNKNOWN")]}),
            "UNKNOWN_CATEGORY",
        ),
        (
            json.dumps({"schema_version": 1, "entries": [_entry(), _entry()]}),
            "DUPLICATE_STRATEGY_VERSION",
        ),
    ],
)
def test_invalid_registry_fails_closed(
    tmp_path: Path, contents: str | None, expected_reason: str
) -> None:
    registry_path = tmp_path / "sources.json"
    if contents is not None:
        registry_path.write_text(contents, encoding="utf-8")

    registry = load_strategy_parameter_sources(registry_path)
    source = registry.resolve("BIG_LOTTO", "strategy", "v1")

    assert not registry.available
    assert registry.failure_reason == expected_reason
    assert source.category == "PENDING_AUDIT"
    assert source.lookahead_status == "NOT_AUDITED"
    assert source.reason == expected_reason


def test_category_and_lookahead_counts_are_complete() -> None:
    rows: list[dict[str, object]] = [
        {
            "parameter_source_category": "BACKTEST_SELECTED",
            "parameter_lookahead_status": "CONFIRMED_FUTURE",
        },
        {"parameter_source_category": "PENDING_AUDIT", "parameter_lookahead_status": "NOT_AUDITED"},
    ]

    categories = parameter_source_counts(rows)
    lookahead = parameter_lookahead_counts(rows)

    assert sum(categories.values()) == len(rows)
    assert sum(lookahead.values()) == len(rows)
    assert categories["BACKTEST_SELECTED"] == 1
    assert lookahead["NOT_AUDITED"] == 1
