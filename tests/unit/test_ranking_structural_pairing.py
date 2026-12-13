"""Structural (_layout) rows are paired with their originals for display only."""

from __future__ import annotations

from typing import Any

from lottolab.application.replay_official_ranking import link_structural_variants


def _row(strategy_id: str, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "strategy_id": strategy_id,
        "strategy_version": "v1",
        "scope_status": "MANIFEST",
        "ticket_count": 3,
        "target_ids": ["1", "2"],
        "successes": 1,
        "evaluated": 2,
        "rate": 0.5,
        "rank": 1,
    }
    row.update(overrides)
    return row


def test_structural_row_gets_original_rate_and_original_gets_variant_id() -> None:
    original = _row("parent", rate=0.25, rank=2)
    structural = _row("parent_layout", rate=0.5, rank=1)
    other = _row("solo", rate=0.1, rank=3)
    rows = [structural, original, other]
    before = [(row["rank"], row["rate"]) for row in rows]

    link_structural_variants(rows)

    assert structural["structural_parent_id"] == "parent"
    assert structural["original_rate"] == 0.25
    assert structural["original_evaluated"] == 2
    assert structural["structural_variant_id"] is None
    assert original["structural_variant_id"] == "parent_layout"
    assert original["structural_parent_id"] is None
    assert other["structural_variant_id"] is None
    assert other["structural_parent_id"] is None
    assert [(row["rank"], row["rate"]) for row in rows] == before


def test_pairing_needs_the_same_ticket_count_and_a_comparable_original() -> None:
    other_count = _row("a", ticket_count=5)
    unranked = _row("b", rate=None)
    outside = _row("c", scope_status="OUTSIDE_MANIFEST")
    rows = [
        _row("a_layout"),
        other_count,
        _row("b_layout"),
        unranked,
        _row("c_layout"),
        outside,
        _row("missing_layout"),
    ]

    link_structural_variants(rows)

    assert all(row["structural_parent_id"] is None for row in rows)
    assert all(row["structural_variant_id"] is None for row in rows)
    assert all(row["original_rate"] is None for row in rows)


def test_prefers_the_original_over_the_same_draws_then_the_longest_record() -> None:
    longer = _row("p", target_ids=["9"], evaluated=10, rate=0.3, strategy_version="v2")
    same_draws = _row("p", evaluated=2, rate=0.2)
    structural = _row("p_layout")
    link_structural_variants([structural, longer, same_draws])
    assert structural["original_rate"] == 0.2
    assert longer["structural_variant_id"] == same_draws["structural_variant_id"] == "p_layout"

    shorter = _row("q", target_ids=["8"], evaluated=3, rate=0.4)
    longest = _row("q", target_ids=["9"], evaluated=7, rate=0.1)
    structural_q = _row("q_layout")
    link_structural_variants([shorter, longest, structural_q])
    assert structural_q["original_rate"] == 0.1
    assert structural_q["original_evaluated"] == 7
