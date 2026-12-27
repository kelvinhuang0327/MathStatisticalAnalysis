"""Repeated runs only collapse when their per-period outcomes agree."""

from typing import Any

import pytest

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.ranking_family_verdict import family_verdict


def _row(run: str, *, execution: str = "e", count: int = 1) -> dict[str, Any]:
    return {
        "strategy_id": "s",
        "strategy_version": "v",
        "execution_version": execution,
        "ticket_count": count,
        "run_id": run,
        "dataset_identity": run,
        "rank": 1,
        "predictive_gain_p_value": 0.1,
    }


def _annotate(rows: list[dict[str, Any]], outcomes: list[dict[str, bool]]) -> None:
    ranking.annotate_strategy_representatives(
        rows, {id(row): result for row, result in zip(rows, outcomes, strict=True)}
    )


def test_complete_containment_uses_longer_run() -> None:
    short, long = _row("short"), _row("long")
    _annotate([short, long], [{"1": True}, {"1": True, "2": False}])
    assert short["represented_by_run_id"] == "long"
    assert long["represented_by_run_id"] is None
    assert family_verdict([short, long])["tested"] == 1


def test_identical_periods_choose_reproducible_run() -> None:
    a, b = _row("a"), _row("b")
    _annotate([b, a], [{"1": True}, {"1": True}])
    assert a["represented_by_run_id"] is None
    assert b["represented_by_run_id"] == "a"


@pytest.mark.parametrize("case", ["partial", "execution", "count"])
def test_nonmatching_identity_or_partial_overlap_stays_separate(case: str) -> None:
    a, b = (
        _row("a"),
        _row(
            "b",
            execution="other" if case == "execution" else "e",
            count=2 if case == "count" else 1,
        ),
    )
    other = {"2": False, "3": True} if case == "partial" else {"1": True, "2": False, "3": True}
    _annotate([a, b], [{"1": True, "2": False}, other])
    assert a["represented_by_run_id"] is None
    assert b["represented_by_run_id"] is None


def test_conflicting_overlapping_outcomes_keep_both_and_mark_conflict() -> None:
    a, b = _row("a"), _row("b")
    _annotate([a, b], [{"1": True}, {"1": False, "2": True}])
    assert a["represented_by_run_id"] is b["represented_by_run_id"] is None
    assert a["run_outcome_conflict"] is b["run_outcome_conflict"] is True


def test_identical_tickets_and_represented_run_count_once_each() -> None:
    short, long, other = _row("short"), _row("long"), _row("other")
    other["strategy_id"] = "different"
    for row in (long, other):
        row.update(comparison_group_id="group", ticket_sequence_fingerprint="same")
    _annotate([short, long, other], [{"1": True}, {"1": True, "2": False}, {"1": True, "2": False}])
    verdict = family_verdict([short, long, other])
    assert verdict["ranked"] == 2
    assert verdict["tested"] == 1
