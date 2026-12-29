from __future__ import annotations

import json
from pathlib import Path

from lottolab.application.replay_official_ranking import (
    CONFIRMED_FUTURE_PARAMETERS_REASON,
    aggregate_ranking,
)
from lottolab.application.strategy_parameter_dependencies import (
    load_strategy_parameter_dependencies,
    resolve_parameter_dependency,
    resolved_source_fields_for_row,
)
from lottolab.application.strategy_parameter_sources import load_strategy_parameter_sources

TARGET = {
    "run_id": "run",
    "target_draw_id": "1",
    "target_draw_date": "2026-01-01",
    "main": "[1,2,3,4,5,6]",
    "special": "[7]",
}


def _entry(strategy_id: str, lookahead_status: str) -> dict[str, str]:
    return {
        "lottery_type": "BIG_LOTTO",
        "strategy_id": strategy_id,
        "strategy_version": "v1",
        "category": "BACKTEST_SELECTED",
        "lookahead_status": lookahead_status,
    }


def _dependency(
    child: str,
    parent: str,
    *,
    parent_version: str = "v1",
) -> dict[str, object]:
    return {
        "lottery_type": "BIG_LOTTO",
        "strategy_id": child,
        "strategy_version": "v1",
        "parents": [
            {
                "lottery_type": "BIG_LOTTO",
                "strategy_id": parent,
                "strategy_version": parent_version,
                "roles": ["SELECTOR_EVIDENCE", "TICKET_SOURCE"],
            }
        ],
    }


def _write_registries(
    tmp_path: Path,
    *,
    sources: list[dict[str, str]],
    dependencies: list[dict[str, object]],
) -> tuple[Path, Path]:
    source_path = tmp_path / "sources.json"
    dependency_path = tmp_path / "dependencies.json"
    source_path.write_text(
        json.dumps({"schema_version": 1, "entries": sources}), encoding="utf-8"
    )
    dependency_path.write_text(
        json.dumps({"schema_version": 1, "entries": dependencies}), encoding="utf-8"
    )
    return source_path, dependency_path


def _cell(strategy_id: str, ticket: list[int]) -> dict[str, object]:
    payload = {
        "expected_native_ticket_count": 1,
        "predicted_tickets": [
            {"ticket_position": 1, "main_numbers": ticket, "special_number": None}
        ],
        "winning_numbers": {"main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 7},
    }
    return {
        "run_id": "run",
        "target_draw_id": "1",
        "target_draw_date": "2026-01-01",
        "strategy_id": strategy_id,
        "strategy_version": "v1",
        "execution_version": "e",
        "dataset_identity": "d",
        "execution_status": "COMPLETE",
        "expected_ticket_count": 1,
        "ticket_evidence_valid": True,
        "source_history_provenance_status": "VERIFIED",
        "payload_json": json.dumps(payload),
        "tickets": [(1, json.dumps(ticket), "[]")],
    }


def test_r9_inherits_confirmed_future_through_versioned_parent_edges() -> None:
    sources = load_strategy_parameter_sources()
    dependencies = load_strategy_parameter_dependencies()
    child_key = (
        "BIG_LOTTO",
        "research_k5_switch_r9_orthogonal_quick_251",
        "K5_SWITCH_R9_251_PRIOR_OUTCOMES_V1",
    )
    quick_key = (
        "BIG_LOTTO",
        "legacy_composite__quick_predict_5bet_ts3_markov_freqort",
        "v0.1",
    )
    resolution = resolve_parameter_dependency(child_key, sources, dependencies)
    assert resolution.lookahead_status == "CONFIRMED_FUTURE"
    assert resolution.dependency_status == "CONFIRMED_FUTURE"
    assert resolution.dependency_uncertain is False
    assert quick_key[1] in (resolution.reason or "")
    assert "CONDITIONAL_TICKET_SOURCE" in (resolution.reason or "")

    fields = resolved_source_fields_for_row(
        sources,
        lottery_type=child_key[0],
        strategy_id=child_key[1],
        strategy_version=child_key[2],
        dependencies=dependencies,
    )
    assert fields["parameter_lookahead_status"] == "CONFIRMED_FUTURE"
    assert fields["parameter_source_reason"] == resolution.reason


def test_multilayer_future_and_unknown_unrelated_sources_are_distinct(tmp_path: Path) -> None:
    sources_path, dependencies_path = _write_registries(
        tmp_path,
        sources=[
            _entry("root", "CONFIRMED_FUTURE"),
            _entry("middle", "CONFIRMED_NO_FUTURE"),
            _entry("child", "CONFIRMED_NO_FUTURE"),
            _entry("unrelated", "UNDETERMINED"),
        ],
        dependencies=[_dependency("middle", "root"), _dependency("child", "middle")],
    )
    sources = load_strategy_parameter_sources(sources_path)
    dependencies = load_strategy_parameter_dependencies(dependencies_path)
    child = resolve_parameter_dependency(("BIG_LOTTO", "child", "v1"), sources, dependencies)
    unrelated = resolve_parameter_dependency(
        ("BIG_LOTTO", "unrelated", "v1"), sources, dependencies
    )
    assert child.lookahead_status == "CONFIRMED_FUTURE"
    assert "root@v1" in (child.reason or "")
    assert unrelated.lookahead_status == "UNDETERMINED"
    assert unrelated.dependency_status == "NONE"
    assert unrelated.dependency_uncertain is False


def test_missing_parent_version_and_cycle_are_not_treated_as_safe(tmp_path: Path) -> None:
    sources_path, dependencies_path = _write_registries(
        tmp_path,
        sources=[
            _entry("missing-child", "CONFIRMED_NO_FUTURE"),
            _entry("version-child", "CONFIRMED_NO_FUTURE"),
            _entry("version-parent", "CONFIRMED_NO_FUTURE"),
            _entry("cycle-a", "UNDETERMINED"),
            _entry("cycle-b", "UNDETERMINED"),
            _entry("unrelated", "UNDETERMINED"),
        ],
        dependencies=[
            _dependency("missing-child", "missing-parent", parent_version="v0"),
            _dependency("version-child", "version-parent", parent_version="v0"),
            _dependency("cycle-a", "cycle-b"),
            _dependency("cycle-b", "cycle-a"),
        ],
    )
    sources = load_strategy_parameter_sources(sources_path)
    dependencies = load_strategy_parameter_dependencies(dependencies_path)
    missing = resolve_parameter_dependency(
        ("BIG_LOTTO", "missing-child", "v1"), sources, dependencies
    )
    version_mismatch = resolve_parameter_dependency(
        ("BIG_LOTTO", "version-child", "v1"), sources, dependencies
    )
    cycle = resolve_parameter_dependency(("BIG_LOTTO", "cycle-a", "v1"), sources, dependencies)
    unrelated = resolve_parameter_dependency(
        ("BIG_LOTTO", "unrelated", "v1"), sources, dependencies
    )
    assert missing.dependency_status == "MISSING_PARENT"
    assert missing.dependency_uncertain is True
    assert "missing-parent@v0" in (missing.reason or "")
    assert version_mismatch.dependency_status == "VERSION_MISMATCH"
    assert version_mismatch.dependency_uncertain is True
    assert "version-parent@v0" in (version_mismatch.reason or "")
    assert cycle.dependency_status == "CYCLE"
    assert cycle.dependency_uncertain is True
    assert "cycle-a@v1 ->" in (cycle.reason or "")
    assert unrelated.dependency_uncertain is False


def test_unresolved_dependencies_lose_rank_but_unrelated_unknown_row_keeps_rank(
    tmp_path: Path,
) -> None:
    sources_path, dependencies_path = _write_registries(
        tmp_path,
        sources=[
            _entry("future", "CONFIRMED_FUTURE"),
            _entry("future-child", "UNDETERMINED"),
            _entry("missing-child", "CONFIRMED_NO_FUTURE"),
            _entry("version-child", "CONFIRMED_NO_FUTURE"),
            _entry("version-parent", "CONFIRMED_NO_FUTURE"),
            _entry("cycle-a", "UNDETERMINED"),
            _entry("cycle-b", "UNDETERMINED"),
            _entry("unrelated", "UNDETERMINED"),
        ],
        dependencies=[
            _dependency("future-child", "future"),
            _dependency("missing-child", "missing-parent", parent_version="v0"),
            _dependency("version-child", "version-parent", parent_version="v0"),
            _dependency("cycle-a", "cycle-b"),
            _dependency("cycle-b", "cycle-a"),
        ],
    )
    rows = aggregate_ranking(
        "BIG_LOTTO",
        "FULL",
        [TARGET],
        [
            _cell("future-child", [1, 2, 3, 4, 5, 6]),
            _cell("missing-child", [1, 2, 3, 4, 5, 7]),
            _cell("version-child", [1, 2, 3, 4, 5, 8]),
            _cell("cycle-a", [1, 2, 3, 4, 5, 9]),
            _cell("unrelated", [1, 2, 3, 4, 5, 10]),
        ],
        {},
        parameter_sources_path=sources_path,
        parameter_dependencies_path=dependencies_path,
    )
    by_id = {str(row["strategy_id"]): row for row in rows}
    assert by_id["future-child"]["rank"] is None
    assert by_id["future-child"]["ranking_exclusion_reason"] == CONFIRMED_FUTURE_PARAMETERS_REASON
    assert by_id["missing-child"]["rank"] is None
    assert by_id["missing-child"]["ranking_exclusion_reason"] == "SOURCE_UNKNOWN"
    assert by_id["version-child"]["rank"] is None
    assert by_id["version-child"]["ranking_exclusion_reason"] == "SOURCE_UNKNOWN"
    assert by_id["cycle-a"]["rank"] is None
    assert by_id["cycle-a"]["ranking_exclusion_reason"] == "SOURCE_UNKNOWN"
    assert by_id["unrelated"]["rank"] == 1
    assert by_id["unrelated"]["ranking_exclusion_reason"] is None
