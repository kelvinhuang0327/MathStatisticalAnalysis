from __future__ import annotations

import json
from collections import Counter

import pytest

from lottolab.application import strategy_dispositions as dispositions
from lottolab.application.replay_official_ranking import aggregate_ranking
from lottolab.application.strategy_dispositions import (
    Disposition,
    alias_targets,
    big_lotto_alias_targets,
    catalog_dispositions,
    is_zero_predictive_gain,
    resolve_alias_targets,
)
from lottolab.application.strategy_parameter_sources import (
    load_strategy_parameter_sources,
    source_fields_for_row,
)
from lottolab.interfaces.api.replay_backfill import OfficialRankingRow


def test_every_catalog_row_has_exactly_one_disposition() -> None:
    rows = catalog_dispositions()
    assert len(rows) == 221
    assert len({row.strategy_id for row in rows}) == 221
    assert Counter(row.disposition for row in rows) == {
        Disposition.KEEP: 135,
        Disposition.CLOSED_UNEXECUTABLE: 74,
        Disposition.MERGED_INTO_TARGET: 12,
    }
    assert all(row.reason for row in rows)
    for row in rows:
        assert (row.merged_into is not None) == (row.disposition is Disposition.MERGED_INTO_TARGET)


def test_alias_targets_are_final_and_never_aliases_themselves() -> None:
    targets = big_lotto_alias_targets()
    assert len(targets) == 12
    assert not set(targets.values()) & set(targets)
    assert targets["legacy_biglotto__biglotto_diversified_ensemble_v6_backup__8caaac8fcb5d"] == (
        "legacy_biglotto__biglotto_diversified_ensemble_v6__8caaac8fcb5d"
    )
    assert alias_targets("DAILY_539") == {}


def test_alias_chains_resolve_and_cycles_are_refused() -> None:
    assert resolve_alias_targets({"a": "b", "b": "c", "d": "c"}) == {"a": "c", "b": "c", "d": "c"}
    with pytest.raises(ValueError):
        resolve_alias_targets({"a": "b", "b": "a"})


def test_zero_gain_flag() -> None:
    assert is_zero_predictive_gain(0.0)
    assert not is_zero_predictive_gain(0.001)
    assert not is_zero_predictive_gain(None)


def _cell(strategy_id: str, ticket: tuple[int, ...]) -> dict[str, object]:
    return {
        "run_id": "r",
        "target_draw_id": "103000081",
        "target_draw_date": "2026-01-01",
        "strategy_id": strategy_id,
        "strategy_version": "v1",
        "execution_version": "e1",
        "dataset_identity": "d1",
        "execution_status": "COMPLETE",
        "ticket_count": 1,
        "ticket_evidence_valid": True,
        "source_history_provenance_status": "VERIFIED",
        "tickets": [(1, json.dumps(ticket), "[]")],
    }


def test_ranking_lists_a_duplicate_alias_once_and_without_rank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dispositions, "big_lotto_alias_targets", lambda: {"alias": "target"})
    targets = [
        {
            "run_id": "r",
            "target_draw_id": "103000081",
            "target_draw_date": "2026-01-01",
            "main": "[1,2,3,4,5,6]",
            "special": "[7]",
        }
    ]
    rows = aggregate_ranking(
        "BIG_LOTTO",
        "FULL",
        targets,
        [
            _cell("alias", (1, 2, 7, 8, 9, 10)),
            _cell("other", (1, 2, 8, 9, 10, 11)),
            _cell("target", (1, 2, 7, 8, 9, 10)),
        ],
        {},
    )
    by_id = {row["strategy_id"]: row for row in rows}
    assert by_id["alias"]["rank"] is None
    assert by_id["alias"]["merged_into"] == "target"
    assert "已合併到 target" in by_id["alias"]["unknown_reason"]
    assert (by_id["target"]["rank"], by_id["other"]["rank"]) == (1, 2)
    assert by_id["target"]["merged_into"] is None
    ranked = [row["strategy_id"] for row in rows if row["rank"] is not None]
    assert len(ranked) == len(set(ranked)) == 2
    source_registry = load_strategy_parameter_sources()
    for row in rows:
        assert isinstance(row["zero_predictive_gain"], bool)
        OfficialRankingRow.model_validate(
            {
                **row,
                **source_fields_for_row(
                    source_registry,
                    lottery_type="BIG_LOTTO",
                    strategy_id=str(row["strategy_id"]),
                    strategy_version=str(row["strategy_version"]),
                ),
                "strategy_name": row["strategy_id"],
                "source_parity": {
                    "conclusion": "NOT_CHECKED",
                    "compared_periods": None,
                    "different_periods": None,
                    "repaired_strategy_id": None,
                    "repaired_strategy_enabled": None,
                },
            }
        )


def test_api_fields_default_to_no_alias_and_no_zero_gain() -> None:
    assert OfficialRankingRow.model_fields["merged_into"].default is None
    assert OfficialRankingRow.model_fields["zero_predictive_gain"].default is False
