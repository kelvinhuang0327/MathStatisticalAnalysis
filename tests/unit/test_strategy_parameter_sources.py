from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

from lottolab.application.strategy_parameter_sources import (
    load_strategy_parameter_sources,
    parameter_lookahead_counts,
    parameter_source_counts,
    source_fields_for_row,
)


def _write_registry(path: Path, entries: list[dict[str, object]]) -> None:
    path.write_text(json.dumps({"schema_version": 1, "entries": entries}), encoding="utf-8")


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


def _repository_registry() -> dict[str, object]:
    from lottolab.application.strategy_parameter_sources import DEFAULT_PARAMETER_SOURCE_PATH

    return cast(
        dict[str, object], json.loads(DEFAULT_PARAMETER_SOURCE_PATH.read_text(encoding="utf-8"))
    )


def _entries(document: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], document["entries"])


def _key(entry: dict[str, object]) -> tuple[str, str, str]:
    return (
        str(entry["lottery_type"]),
        str(entry["strategy_id"]),
        str(entry["strategy_version"]),
    )


def test_repository_registry_has_pending_ehg4_rows_and_current_counts() -> None:
    document = _repository_registry()
    entries = _entries(document)
    names = ("SOURCE_UNKNOWN", "PENDING_AUDIT", "PORTED_ONLY", "BACKTEST_SELECTED", "RULES_OR_MATH")
    ehg4_ids = {
        "research_biglotto_eh03_k5_saved_portfolio_gate_v1",
        "research_biglotto_eh06_k5_event_kernel_gate_v1",
        "research_biglotto_eh07_k5_nvar_gate_v1",
        "research_biglotto_eh08_k5_h0_persistence_gate_v1",
        "research_biglotto_eh11_k5_saved_portfolio_gate_v1",
        "research_biglotto_eh12_k5_saved_portfolio_gate_v1",
        "research_biglotto_eh15_k5_changepoint_gate_v1",
    }
    pending = [entry for entry in entries if entry["category"] == "PENDING_AUDIT"]

    assert load_strategy_parameter_sources().available
    assert len(pending) == 14
    assert {entry["strategy_id"] for entry in pending} == ehg4_ids | {
        f"{strategy_id}_layout" for strategy_id in ehg4_ids
    }
    assert all(entry["lookahead_status"] == "NOT_AUDITED" for entry in pending)
    assert all(entry["lottery_type"] == "BIG_LOTTO" for entry in pending)
    inventory = cast(dict[str, object], document["inventory"])
    assert inventory["current_executable_versions"] == len(entries)
    assert document["category_counts"] == {
        name: sum(entry["category"] == name for entry in entries) for name in names
    }
    by_lottery = cast(
        dict[str, dict[str, object]], document["category_counts_by_lottery"]
    )
    assert by_lottery["BIG_LOTTO"]["PENDING_AUDIT"] == 14


def test_psa1_rows_cite_evidence_and_match_their_parent() -> None:
    entries = _entries(_repository_registry())
    by_key = {_key(entry): entry for entry in entries}
    audited: list[tuple[dict[str, object], dict[str, object]]] = []
    for entry in entries:
        audit_value = entry.get("audit")
        if not isinstance(audit_value, dict):
            continue
        audit = cast(dict[str, object], audit_value)
        psa1_value = audit.get("psa1")
        if isinstance(psa1_value, dict):
            audited.append((entry, cast(dict[str, object], psa1_value)))

    assert len(audited) == 214
    for entry, psa1 in audited:
        evidence = cast(list[dict[str, object]], entry["evidence"])
        assert evidence, _key(entry)
        assert all(
            item.get("commit") and (item.get("quote") or item.get("summary")) for item in evidence
        )
        parent_key = cast(list[str] | None, psa1["parent_key"])
        if parent_key is not None:
            parent = by_key[(parent_key[0], parent_key[1], parent_key[2])]
            assert entry["category"] == parent["category"]
            assert entry["lookahead_status"] == parent["lookahead_status"]
        if entry["lookahead_status"] == "CONFIRMED_NO_FUTURE":
            assert entry["category"] == "RULES_OR_MATH" or parent_key is not None


def test_src2_rows_cite_evidence_and_respect_selection_end() -> None:
    from tools.msa_parameter_source_audit import SELECTION_END

    entries = _entries(_repository_registry())
    by_key = {_key(entry): entry for entry in entries}
    audited: list[tuple[dict[str, object], dict[str, object]]] = []
    for entry in entries:
        audit_value = entry.get("audit")
        if not isinstance(audit_value, dict):
            continue
        audit = cast(dict[str, object], audit_value)
        src2_value = audit.get("src2")
        if isinstance(src2_value, dict):
            audited.append((entry, cast(dict[str, object], src2_value)))
    original = [entry for entry, src2 in audited if src2["rule"] != "FOLLOWS_RELABELLED_PARENT"]

    assert len(original) == 429
    assert sum(entry["category"] != "SOURCE_UNKNOWN" for entry in original) == 68
    for entry, src2 in audited:
        if entry["category"] == "SOURCE_UNKNOWN":
            assert str(src2["missing"]).startswith("Missing: "), _key(entry)
            continue
        evidence = cast(list[dict[str, object]], entry["evidence"])
        assert evidence, _key(entry)
        assert all(
            item.get("commit") and (item.get("quote") or item.get("summary")) for item in evidence
        )
        parent_key = cast(list[str] | None, src2["parent_key"])
        if parent_key is not None:
            parent = by_key[(parent_key[0], parent_key[1], parent_key[2])]
            assert entry["category"] == parent["category"]
            assert entry["lookahead_status"] == parent["lookahead_status"]
        if src2["rule"] == "DONOR_FIXED_BEFORE_SELECTION_END":
            limit = SELECTION_END[str(entry["lottery_type"])][1]
            donor = [item for item in evidence if item.get("date")]
            assert donor
            assert all(str(item["date"]) <= limit for item in donor)
        if entry["lookahead_status"] == "CONFIRMED_NO_FUTURE":
            assert (
                entry["category"] == "RULES_OR_MATH"
                or src2["rule"] == "DONOR_FIXED_BEFORE_SELECTION_END"
                or parent_key is not None
            )
