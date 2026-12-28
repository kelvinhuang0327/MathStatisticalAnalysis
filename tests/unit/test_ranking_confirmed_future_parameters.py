"""FUT1: strategies whose parameters are confirmed to use future data get no rank."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lottolab.application.ranking_family_verdict import family_verdict
from lottolab.application.replay_official_ranking import (
    CONFIRMED_FUTURE_PARAMETERS_REASON,
    JsonObject,
    aggregate_ranking,
    ranking_eligibility_summary,
)

WIN = [1, 2, 3, 8, 9, 10]
LOSE = [11, 12, 13, 14, 15, 16]
LOSE_B = [17, 18, 19, 20, 21, 22]
LOSE_C = [23, 24, 25, 26, 27, 28]
TARGET: JsonObject = {
    "run_id": "r",
    "target_draw_id": "1",
    "target_draw_date": "2026-01-01",
    "main": "[1,2,3,4,5,6]",
    "special": "[7]",
}


def _cell(strategy_id: str, ticket: list[int]) -> JsonObject:
    payload = {
        "expected_native_ticket_count": 1,
        "predicted_tickets": [
            {"ticket_position": 1, "main_numbers": ticket, "special_number": None}
        ],
        "winning_numbers": {"main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 7},
    }
    return {
        "run_id": "r",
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


def _registry(path: Path, future: set[str]) -> Path:
    entries = [
        {
            "lottery_type": "BIG_LOTTO",
            "strategy_id": strategy_id,
            "strategy_version": "v1",
            "category": "BACKTEST_SELECTED",
            "lookahead_status": "CONFIRMED_FUTURE" if strategy_id in future else "UNDETERMINED",
        }
        for strategy_id in ("a", "b", "c", "d", "e")
    ]
    path.write_text(json.dumps({"schema_version": 1, "entries": entries}), encoding="utf-8")
    return path


def _rows(
    tmp_path: Path, cells: list[tuple[str, list[int]]], future: set[str]
) -> dict[str, JsonObject]:
    registry = _registry(tmp_path / f"s{len(future)}{sorted(future)}.json", future)
    rows = aggregate_ranking(
        "BIG_LOTTO",
        "FULL",
        [TARGET],
        [_cell(name, ticket) for name, ticket in cells],
        {},
        parameter_sources_path=registry,
    )
    return {str(row["strategy_id"]): row for row in rows}


def test_listed_rows_lose_rank_and_others_close_the_gap(tmp_path: Path) -> None:
    cells = [("a", WIN), ("b", [*WIN[:5], 30]), ("c", LOSE), ("d", LOSE_B), ("e", LOSE_C)]
    before = _rows(tmp_path, cells, set())
    after = _rows(tmp_path, cells, {"a", "c"})
    assert before["a"]["rank"] == 1
    for name in ("a", "c"):
        assert after[name]["rank"] is None
        assert after[name]["comparison_rank"] is None
        assert after[name]["ranking_exclusion_reason"] == CONFIRMED_FUTURE_PARAMETERS_REASON
    ranked = sorted(
        (row for row in after.values() if row["rank"] is not None), key=lambda r: r["rank"]
    )
    assert [row["rank"] for row in ranked] == [1, 2, 3]
    assert [row["comparison_rank"] for row in ranked] == [1, 2, 3]
    assert all(row["comparison_group_size"] == 3 for row in ranked)
    assert ranked[0]["strategy_id"] == "b"
    for name in ("b", "d", "e"):
        assert after[name]["ranking_exclusion_reason"] is None


def test_rates_gains_and_pvalues_unchanged_and_holm_family_unchanged(tmp_path: Path) -> None:
    cells = [("a", WIN), ("b", [*WIN[:5], 30]), ("c", LOSE), ("d", LOSE_B)]
    before = _rows(tmp_path, cells, set())
    after = _rows(tmp_path, cells, {"a"})
    # Non-listed rows: only rank, comparison_rank, and comparison_group_size change.
    for name in ("b", "c", "d"):
        for key, value in before[name].items():
            if key not in {"rank", "comparison_rank", "comparison_group_size"}:
                assert after[name][key] == value, (name, key)
    # Listed row: metrics and Holm p-values stay identical; rank/group fields are cleared.
    listed_metrics = (
        "rate",
        "successes",
        "evaluated",
        "baseline",
        "delta",
        "exact_expectation",
        "structural_gain",
        "predictive_gain",
        "predictive_gain_p_value",
        "predictive_gain_p_holm",
        "comparison_p_holm",
    )
    for key in listed_metrics:
        assert after["a"][key] == before["a"][key], ("a", key)
    assert after["a"]["rank"] is None
    assert after["a"]["comparison_rank"] is None
    assert after["a"]["comparison_group_id"] is None
    assert after["a"]["comparison_group_size"] is None
    assert after["a"]["comparison_note"] == "NOT_RANKED"
    assert after["a"]["ranking_exclusion_reason"] == CONFIRMED_FUTURE_PARAMETERS_REASON


def test_ties_with_listed_row_keep_normal_tie_order_continuous(tmp_path: Path) -> None:
    # b and c tie with winning tickets; a is listed and also tied.
    cells = [("a", WIN), ("b", [*WIN[:5], 30]), ("c", [*WIN[:4], 29, 30]), ("d", LOSE)]
    after = _rows(tmp_path, cells, {"a"})
    assert after["a"]["rank"] is None
    assert after["a"]["comparison_rank"] is None
    assert after["a"]["comparison_group_id"] is None
    assert (after["b"]["rank"], after["c"]["rank"], after["d"]["rank"]) == (1, 2, 3)
    assert (
        after["b"]["comparison_rank"],
        after["c"]["comparison_rank"],
        after["d"]["comparison_rank"],
    ) == (1, 2, 3)
    assert all(after[name]["comparison_group_size"] == 3 for name in ("b", "c", "d"))


def test_same_ticket_duplicate_row_and_single_remaining_row(tmp_path: Path) -> None:
    cells = [("a", WIN), ("b", WIN), ("c", LOSE)]
    after = _rows(tmp_path, cells, {"a"})
    assert after["a"]["rank"] is None
    assert after["a"]["comparison_group_id"] is None
    assert after["b"]["rank"] == 1
    assert after["b"]["comparison_rank"] == 1
    assert after["c"]["comparison_rank"] == 2
    assert after["b"]["comparison_group_size"] == 2

    # Both duplicate-ticket rows are listed: neither gets a rank or counts in group size,
    # and Holm treats their identical ticket sequence as 1 portfolio.
    both_listed = _rows(tmp_path, [("a", WIN), ("b", WIN), ("c", LOSE)], {"a", "b"})
    assert both_listed["a"]["rank"] is None
    assert both_listed["b"]["rank"] is None
    assert both_listed["a"]["comparison_rank"] is None
    assert both_listed["b"]["comparison_rank"] is None
    assert both_listed["a"]["comparison_p_holm"] == both_listed["b"]["comparison_p_holm"]
    assert both_listed["c"]["comparison_group_size"] == 1
    assert both_listed["c"]["comparison_note"] == "SINGLE_ROW_GROUP"

    only = _rows(tmp_path, [("a", WIN), ("b", LOSE)], {"a"})
    assert only["b"]["rank"] == 1
    assert only["b"]["comparison_rank"] is None
    assert only["b"]["comparison_group_size"] == 1
    assert only["b"]["comparison_note"] == "SINGLE_ROW_GROUP"
    assert only["a"]["comparison_rank"] is None


def test_whole_group_listed_has_no_ranks_and_summary_counts_reason(tmp_path: Path) -> None:
    rows = _rows(tmp_path, [("a", WIN), ("b", LOSE)], {"a", "b"})
    assert all(row["rank"] is None for row in rows.values())
    assert all(row["comparison_rank"] is None for row in rows.values())
    assert all(row["comparison_group_id"] is None for row in rows.values())
    assert all(
        row["ranking_exclusion_reason"] == CONFIRMED_FUTURE_PARAMETERS_REASON
        for row in rows.values()
    )
    summary = ranking_eligibility_summary(list(rows.values()))
    assert summary["excluded_by_reason"][CONFIRMED_FUTURE_PARAMETERS_REASON] == 2
    assert summary["included"] == 0


def test_family_verdict_keeps_unranked_confirmed_rows_in_holm_family() -> None:
    def row(
        strategy_id: str,
        p_value: float,
        *,
        rank: int | None,
        exclusion: str | None = None,
        fingerprint: str | None = None,
    ) -> JsonObject:
        return {
            "strategy_id": strategy_id,
            "strategy_name": strategy_id,
            "ticket_count": 1,
            "target_ids": ["1"],
            "warmup_excluded_count": 0,
            "rank": rank,
            "ranking_exclusion_reason": exclusion,
            "comparison_group_id": "grp1" if rank is not None else None,
            "ticket_sequence_fingerprint": fingerprint or f"fp-{strategy_id}",
            "exact_expectation": 0.1,
            "baseline": 0.1,
            "predictive_gain": 0.05,
            "predictive_gain_p_value": p_value,
        }

    # Case 1: listed row (p=0.5) keeps ranked row's (p=0.03) p_holm at 0.06, not 0.03.
    case1 = family_verdict(
        [
            row("future", 0.5, rank=None, exclusion=CONFIRMED_FUTURE_PARAMETERS_REASON),
            row("clean", 0.03, rank=1),
        ]
    )
    assert case1["ranked"] == 1
    assert case1["tested"] == 1
    assert case1["holm_significant"] == 0
    assert case1["best"] is not None
    assert case1["best"]["strategy_id"] == "clean"
    assert case1["best"]["p_holm"] == pytest.approx(0.06)

    # Case 2: listed row (p=0.0001) never becomes best or triggers significance.
    case2 = family_verdict(
        [
            row("future-hot", 0.0001, rank=None, exclusion=CONFIRMED_FUTURE_PARAMETERS_REASON),
            row("clean-cold", 0.4, rank=1),
        ]
    )
    assert case2["ranked"] == 1
    assert case2["tested"] == 1
    assert case2["holm_significant"] == 0
    assert case2["verdict"] == "NO_EDGE"
    assert case2["best"] is not None
    assert case2["best"]["strategy_id"] == "clean-cold"
    assert case2["best"]["p_holm"] == pytest.approx(0.4)

    # Case 3: duplicate ticket sequence with ranked row occupies 0 extra family slots.
    case3 = family_verdict(
        [
            row(
                "future-dup",
                0.03,
                rank=None,
                exclusion=CONFIRMED_FUTURE_PARAMETERS_REASON,
                fingerprint="shared",
            ),
            row("clean-dup", 0.03, rank=1, fingerprint="shared"),
        ]
    )
    assert case3["best"] is not None
    assert case3["best"]["p_holm"] == pytest.approx(0.03)
    assert case3["holm_significant"] == 1


def test_status_change_restores_rank(tmp_path: Path) -> None:
    cells = [("a", WIN), ("b", LOSE)]
    assert _rows(tmp_path, cells, {"a"})["a"]["rank"] is None
    assert _rows(tmp_path, cells, set())["a"]["rank"] == 1


@pytest.mark.parametrize("contents", [None, "{", '{"schema_version":2,"entries":[]}'])
def test_missing_or_malformed_registry_raises(tmp_path: Path, contents: str | None) -> None:
    path = tmp_path / "bad.json"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")
    with pytest.raises(ValueError, match="parameter sources unavailable"):
        aggregate_ranking(
            "BIG_LOTTO", "FULL", [TARGET], [_cell("a", WIN)], {}, parameter_sources_path=path
        )


def test_unlisted_unknown_strategy_is_unaffected(tmp_path: Path) -> None:
    rows = _rows(tmp_path, [("zz", WIN)], set())
    assert rows["zz"]["rank"] == 1
    assert rows["zz"]["ranking_exclusion_reason"] is None
