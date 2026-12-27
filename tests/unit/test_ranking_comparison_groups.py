"""Strategies are compared across runs only when tickets, draws and results all match."""

import json
from typing import Any

from lottolab.application.replay_official_ranking import (
    COMPARISON_FIELDS,
    JsonObject,
    aggregate_ranking,
    annotate_comparison_groups,
)
from lottolab.application.win_rate_multiple_comparison import holm_adjust

_DRAWS = ("115000001", "115000002", "115000003", "115000004")
_WINNING = (1, 2, 3, 4, 5)
_HIT = (1, 2, 10, 11, 12)
_MISS = (20, 21, 22, 23, 24)
_OTHER_MISS = (19, 20, 21, 22, 23)


def _run(
    run_id: str,
    strategy: str,
    tickets: list[tuple[int, ...]],
    *,
    draws: tuple[str, ...] = _DRAWS,
    winning: tuple[int, ...] = _WINNING,
    provenance: str = "VERIFIED",
    copies: int = 1,
) -> tuple[list[JsonObject], list[JsonObject]]:
    """One strategy replayed in its own run: one ticket per draw unless ``copies``."""
    targets: list[JsonObject] = []
    cells: list[JsonObject] = []
    for index, (draw, ticket) in enumerate(zip(draws, tickets, strict=True), 1):
        date = f"2026-01-{index:02}"
        targets.append(
            {
                "run_id": run_id,
                "target_draw_id": draw,
                "target_draw_date": date,
                "main": json.dumps(list(winning)),
                "special": "[]",
            }
        )
        cells.append(
            {
                "run_id": run_id,
                "target_draw_id": draw,
                "target_draw_date": date,
                "strategy_id": strategy,
                "strategy_version": "v",
                "execution_version": "e",
                "dataset_identity": f"dataset-{run_id}",
                "execution_status": "COMPLETE",
                "ticket_count": copies,
                "ticket_evidence_valid": True,
                "source_history_provenance_status": provenance,
                "tickets": [
                    (position, json.dumps(ticket), "[]") for position in range(1, copies + 1)
                ],
            }
        )
    return targets, cells


def _rank(*runs: tuple[list[JsonObject], list[JsonObject]]) -> dict[str, JsonObject]:
    targets = [target for run_targets, _ in runs for target in run_targets]
    cells = [cell for _, run_cells in runs for cell in run_cells]
    rows = aggregate_ranking("DAILY_539", "FULL", targets, cells, {})
    json.loads(json.dumps(rows))
    return {row["strategy_id"]: row for row in rows}


def _comparison(row: JsonObject) -> tuple[Any, Any, Any]:
    return row["comparison_rank"], row["comparison_group_size"], row["comparison_note"]


def test_rows_from_separate_runs_are_ranked_together_with_one_holm_family() -> None:
    rows = _rank(
        _run("r1", "weak", [_HIT, _MISS, _MISS, _MISS]),
        _run("r2", "strong", [_HIT, _HIT, _HIT, _MISS]),
        _run("r3", "middle", [_HIT, _HIT, _MISS, _MISS]),
    )

    assert {name: _comparison(row) for name, row in rows.items()} == {
        "strong": (1, 3, None),
        "middle": (2, 3, None),
        "weak": (3, 3, None),
    }
    assert len({row["comparison_group_id"] for row in rows.values()}) == 1
    names = ["weak", "strong", "middle"]
    expected = holm_adjust([rows[name]["predictive_gain_p_value"] for name in names])
    assert [rows[name]["comparison_p_holm"] for name in names] == list(expected)
    assert rows["strong"]["comparison_p_holm"] > rows["strong"]["predictive_gain_p_value"]
    # The per-run fields keep their old meaning for old-versus-new checks.
    for row in rows.values():
        assert row["rank"] == 1
        assert row["predictive_gain_p_holm"] == row["predictive_gain_p_value"]


def test_a_single_row_group_has_no_rank() -> None:
    rows = _rank(
        _run("r1", "one-ticket", [_HIT, _MISS, _MISS, _MISS]),
        _run("r2", "two-tickets", [_HIT, _MISS, _MISS, _MISS], copies=2),
        _run("r3", "fewer-draws", [_HIT, _MISS, _MISS], draws=_DRAWS[:3]),
    )

    for row in rows.values():
        assert row["rank"] == 1
        assert _comparison(row) == (None, 1, "SINGLE_ROW_GROUP")
        assert row["comparison_group_id"] is None
        assert row["comparison_p_holm"] is None


def test_an_excluded_row_is_not_compared_and_does_not_count() -> None:
    rows = _rank(
        _run("r1", "a", [_HIT, _MISS, _MISS, _MISS]),
        _run("r2", "b", [_MISS, _MISS, _MISS, _MISS]),
        _run("r3", "unverified", [_HIT, _HIT, _HIT, _HIT], provenance="UNKNOWN"),
    )

    assert _comparison(rows["unverified"]) == (None, None, "NOT_RANKED")
    assert rows["unverified"]["comparison_p_holm"] is None
    assert _comparison(rows["a"]) == (1, 2, None)
    assert _comparison(rows["b"]) == (2, 2, None)


def test_different_results_for_the_same_draw_keep_rows_apart() -> None:
    rows = _rank(
        _run("r1", "a", [_HIT, _MISS, _MISS, _MISS]),
        _run("r2", "b", [_MISS, _MISS, _MISS, _MISS]),
        _run("r3", "other-results", [_HIT, _HIT, _HIT, _HIT], winning=(1, 2, 3, 4, 6)),
    )

    assert _comparison(rows["a"]) == (1, 2, "DRAW_EVIDENCE_MISMATCH")
    assert _comparison(rows["b"]) == (2, 2, "DRAW_EVIDENCE_MISMATCH")
    assert _comparison(rows["other-results"]) == (None, 1, "DRAW_EVIDENCE_MISMATCH")


def test_winning_number_order_is_not_a_different_result() -> None:
    rows = _rank(
        _run("r1", "a", [_HIT, _MISS, _MISS, _MISS]),
        _run("r2", "b", [_MISS, _MISS, _MISS, _MISS], winning=(5, 4, 3, 2, 1)),
    )

    assert _comparison(rows["a"]) == (1, 2, None)
    assert _comparison(rows["b"]) == (2, 2, None)


def _row(name: str, **overrides: Any) -> JsonObject:
    return {
        "strategy_id": name,
        "strategy_version": "v",
        "execution_version": "e",
        "dataset_identity": "d",
        "run_id": f"run-{name}",
        "rank": 1,
        "ticket_count": 2,
        "target_ids": ["warmup", "1", "2", "3", "4"],
        "warmup_excluded_count": 1,
        "successes": 2,
        "evaluated": 4,
        "structural_gain": 0.01,
        "predictive_gain_p_value": 0.02,
        **overrides,
    }


def _annotate(*rows: JsonObject) -> dict[str, JsonObject]:
    annotate_comparison_groups(
        list(rows),
        {id(row): "evidence" for row in rows},
        lottery_type="BIG_LOTTO",
        window="FULL",
    )
    return {row["strategy_id"]: row for row in rows}


def test_ties_go_to_structural_gain_and_then_to_strategy_id() -> None:
    rows = _annotate(
        _row("z-same"),
        _row("unknown-structure", structural_gain=None),
        _row("more-structure", structural_gain=0.03),
        _row("a-same"),
        _row("higher-rate", successes=3, structural_gain=-0.05),
    )

    assert sorted(rows, key=lambda name: rows[name]["comparison_rank"]) == [
        "higher-rate",
        "more-structure",
        "a-same",
        "z-same",
        "unknown-structure",
    ]


def test_a_row_without_a_p_value_is_ranked_outside_the_holm_family() -> None:
    rows = _annotate(
        _row("no-p", successes=4, predictive_gain_p_value=None),
        _row("first-p", successes=3, predictive_gain_p_value=0.02),
        _row("second-p", predictive_gain_p_value=0.04),
    )

    assert _comparison(rows["no-p"]) == (1, 3, None)
    assert rows["no-p"]["comparison_p_holm"] is None
    assert [rows["first-p"]["comparison_p_holm"], rows["second-p"]["comparison_p_holm"]] == [
        0.04,
        0.04,
    ]


def test_duplicate_strategy_rows_are_not_ranked_or_counted_in_group_holm() -> None:
    duplicate_a = _row("duplicate", run_id="run-a", predictive_gain_p_value=0.001)
    duplicate_b = _row("duplicate", run_id="run-b", predictive_gain_p_value=0.002)
    unique_a = _row("unique-a", predictive_gain_p_value=0.04)
    unique_b = _row("unique-b", predictive_gain_p_value=0.05)
    rows = [duplicate_a, duplicate_b, unique_a, unique_b]

    annotate_comparison_groups(
        rows,
        {id(row): "evidence" for row in rows},
        lottery_type="DAILY_539",
        window="RECENT_50",
    )

    assert (duplicate_a["comparison_rank"], duplicate_a["comparison_group_size"]) == (None, 1)
    assert (duplicate_b["comparison_rank"], duplicate_b["comparison_group_size"]) == (None, 1)
    assert duplicate_a["comparison_note"] == duplicate_b["comparison_note"] == "DUPLICATE_STRATEGY"
    assert duplicate_a["comparison_p_holm"] is duplicate_b["comparison_p_holm"] is None
    assert (unique_a["comparison_rank"], unique_a["comparison_group_size"]) == (1, 2)
    assert (unique_b["comparison_rank"], unique_b["comparison_group_size"]) == (2, 2)
    assert unique_a["comparison_p_holm"] == 0.08
    assert unique_b["comparison_p_holm"] == 0.08


def test_identical_duplicate_strategy_rows_keep_one_canonical_group_member() -> None:
    duplicate_a = _row(
        "duplicate", run_id="run-a", dataset_identity="dataset-a", predictive_gain_p_value=0.03
    )
    duplicate_b = _row(
        "duplicate", run_id="run-b", dataset_identity="dataset-b", predictive_gain_p_value=0.03
    )
    other = _row("other", predictive_gain_p_value=0.04)
    rows = [duplicate_b, other, duplicate_a]

    annotate_comparison_groups(
        rows,
        {id(row): "evidence" for row in rows},
        lottery_type="POWER_LOTTO",
        window="RECENT_50",
    )

    assert duplicate_a["comparison_group_id"] is not None
    assert duplicate_a["comparison_group_size"] == 2
    assert duplicate_a["comparison_rank"] is not None
    assert duplicate_b["comparison_group_id"] is None
    assert duplicate_b["comparison_group_size"] == 1
    assert duplicate_b["comparison_rank"] is None
    assert duplicate_b["comparison_note"] == "DUPLICATE_STRATEGY"
    assert duplicate_b["comparison_p_holm"] is None
    assert other["comparison_group_id"] == duplicate_a["comparison_group_id"]


def test_warmup_ids_do_not_split_a_group_and_missing_evidence_blocks_it() -> None:
    longer_warmup = _row(
        "longer-warmup",
        target_ids=["older", "warmup", "1", "2", "3", "4"],
        warmup_excluded_count=2,
    )
    plain = _row("plain")
    unverified = _row("unverified")
    rows = [longer_warmup, plain, unverified]

    annotate_comparison_groups(
        rows,
        {id(longer_warmup): "evidence", id(plain): "evidence", id(unverified): None},
        lottery_type="BIG_LOTTO",
        window="FULL",
    )

    assert _comparison(longer_warmup)[1:] == (2, None)
    assert _comparison(plain)[1:] == (2, None)
    assert _comparison(unverified) == (None, None, "DRAW_EVIDENCE_UNVERIFIED")
    assert all(set(COMPARISON_FIELDS) <= row.keys() for row in rows)


def test_identical_ticket_sequences_share_one_comparison_position() -> None:
    rows = _rank(
        _run("r1", "first", [_HIT, _MISS, _MISS, _MISS]),
        _run("r2", "second", [_HIT, _MISS, _MISS, _MISS]),
        _run("r3", "third", [_HIT, _MISS, _MISS, _MISS]),
        _run("r4", "different-one-draw", [_HIT, _MISS, _MISS, _OTHER_MISS]),
        _run("r5", "different-window", [_HIT, _MISS, _MISS], draws=_DRAWS[:3]),
    )
    identical = [rows[name] for name in ("first", "second", "third")]
    assert {row["comparison_group_size"] for row in identical} == {2}
    assert len({row["comparison_rank"] for row in identical}) == 1
    assert len({row["comparison_p_holm"] for row in identical}) == 1
    assert rows["second"]["same_tickets_as"] == "first"
    assert rows["third"]["same_tickets_as"] == "first"
    assert rows["first"]["same_tickets_as"] == "second"
    assert rows["different-one-draw"]["same_tickets_as"] is None
    assert rows["different-one-draw"]["successes"] == rows["first"]["successes"]
    assert (
        rows["different-one-draw"]["predictive_gain_p_value"]
        == rows["first"]["predictive_gain_p_value"]
    )
    assert rows["different-window"]["comparison_group_size"] == 1


def test_power_lotto_second_area_is_part_of_ticket_identity() -> None:
    runs = [
        _run("r1", "same-a", [(1, 2, 3, 4, 5, 6)] * 4, winning=(1, 2, 3, 4, 5, 6)),
        _run("r2", "same-b", [(6, 5, 4, 3, 2, 1)] * 4, winning=(1, 2, 3, 4, 5, 6)),
        _run("r3", "different-special", [(1, 2, 3, 4, 5, 6)] * 4, winning=(1, 2, 3, 4, 5, 6)),
    ]
    for index, (targets, cells) in enumerate(runs):
        for target in targets:
            target["special"] = "[1]"
        for cell in cells:
            position, main, _ = cell["tickets"][0]
            cell["tickets"] = [(position, main, json.dumps([2 if index == 2 else 1]))]
    rows = aggregate_ranking(
        "POWER_LOTTO", "FULL", [t for targets, _ in runs for t in targets],
        [c for _, cells in runs for c in cells], {},
    )
    by_name = {row["strategy_id"]: row for row in rows}
    same_fingerprint = by_name["same-a"]["ticket_sequence_fingerprint"]
    assert same_fingerprint == by_name["same-b"]["ticket_sequence_fingerprint"]
    assert same_fingerprint != by_name["different-special"]["ticket_sequence_fingerprint"]
    assert by_name["same-b"]["same_tickets_as"] == "same-a"
    assert by_name["different-special"]["comparison_group_size"] == 2


def test_single_portfolio_with_multiple_rows_has_a_shared_rank_and_p_value() -> None:
    rows = _rank(
        _run("r1", "first", [_HIT, _MISS, _MISS, _MISS]),
        _run("r2", "second", [_HIT, _MISS, _MISS, _MISS]),
    )
    assert rows["first"]["comparison_group_size"] == 1
    assert rows["first"]["comparison_rank"] == rows["second"]["comparison_rank"] == 1
    assert rows["first"]["comparison_p_holm"] == rows["second"]["comparison_p_holm"]
    assert rows["second"]["same_tickets_as"] == "first"


def test_different_ticket_sequences_under_one_strategy_are_both_compared() -> None:
    runs = (
        _run("r1", "same-name", [_HIT, _MISS, _MISS, _MISS]),
        _run("r2", "same-name", [_HIT, _MISS, _MISS, _HIT]),
    )
    rows = aggregate_ranking(
        "DAILY_539", "FULL", [target for targets, _ in runs for target in targets],
        [cell for _, cells in runs for cell in cells], {},
    )
    assert len(rows) == 2
    assert {row["comparison_group_size"] for row in rows} == {2}
    assert {row["comparison_rank"] for row in rows} == {1, 2}


def test_missing_p_value_still_counts_in_ticket_comparison_family() -> None:
    scored = _row("scored", ticket_sequence_fingerprint="a", predictive_gain_p_value=0.02)
    unscored = _row("unscored", ticket_sequence_fingerprint="b", predictive_gain_p_value=None)
    annotate_comparison_groups(
        [scored, unscored], {id(scored): "evidence", id(unscored): "evidence"},
        lottery_type="DAILY_539", window="FULL",
    )
    assert scored["comparison_group_size"] == 2
    assert scored["comparison_p_holm"] == 0.04
    assert unscored["comparison_p_holm"] is None


def test_contained_run_evidence_flows_through_ranking() -> None:
    short = _run("short", "same", [_HIT, _MISS], draws=_DRAWS[:2])
    long = _run("long", "same", [_HIT, _MISS, _HIT, _MISS])
    targets = short[0] + long[0]
    cells = short[1] + long[1]
    rows = aggregate_ranking("DAILY_539", "FULL", targets, cells, {})
    by_run = {row["run_id"]: row for row in rows}
    assert by_run["short"]["represented_by_run_id"] == "long"
    assert by_run["long"]["represented_by_run_id"] is None
    assert not by_run["short"]["run_outcome_conflict"]


def test_contained_and_conflicting_runs_across_recent_windows() -> None:
    for window in ("RECENT_750", "RECENT_300", "RECENT_50"):
        short = _run("short", "same", [_HIT, _MISS], draws=_DRAWS[:2])
        long = _run("long", "same", [_HIT, _MISS, _HIT, _MISS])
        rows = aggregate_ranking("DAILY_539", window, short[0] + long[0], short[1] + long[1], {})
        by_run = {row["run_id"]: row for row in rows}
        assert by_run["short"]["represented_by_run_id"] == "long"
        conflict = _run("long", "same", [_MISS, _MISS, _HIT, _MISS])
        rows = aggregate_ranking(
            "DAILY_539", window, short[0] + conflict[0], short[1] + conflict[1], {}
        )
        assert all(row["run_outcome_conflict"] for row in rows)
        assert all(row["represented_by_run_id"] is None for row in rows)
