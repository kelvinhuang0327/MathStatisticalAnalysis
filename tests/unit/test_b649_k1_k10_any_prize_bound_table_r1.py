"""Checks for the Big Lotto K=1..10 OFFICIAL_ANY_PRIZE bound table."""

from __future__ import annotations

import itertools
import json
from fractions import Fraction
from math import comb
from typing import Any, cast

import pytest

from lottolab.research import b649_k1_k10_any_prize_bound_table_r1 as table
from lottolab.research.b649_official_any_prize_exact import evaluate_portfolio

SMALL_POOL = 14

# Pinned OFFICIAL_ANY_PRIZE outcome counts out of 601,304,088.
EXPECTED_EXACT = {
    1: 18_611_432,
    2: 37_115_064,
    3: 55_510_896,
    4: 73_798_928,
    5: 91_979_160,
    6: 110_051_592,
    7: 128_016_224,
    8: 145_873_056,
    9: 161_337_120,
    10: 176_345_645,
}
EXPECTED_REMOVAL = {9: 163_959_548, 10: 179_107_765}
K10_PORTFOLIO_SHA256 = "13b1126d5b26ce44c9aba24670142eeab49f4a4b51aaf3bbabe7a7f1659ac673"


def _brute_force_union(layout: list[tuple[int, ...]], pool: int) -> int:
    """Main draw plus special, scored with the plain prize rule (3+ main, or 2 + special)."""
    sets = [frozenset(ticket) for ticket in layout]
    total = 0
    for main in itertools.combinations(range(1, pool + 1), 6):
        drawn = frozenset(main)
        for special in range(1, pool + 1):
            if special in drawn:
                continue
            for ticket in sets:
                hits = len(ticket & drawn)
                if hits >= 3 or (hits == 2 and special in ticket):
                    total += 1
                    break
    return total


def test_seven_set_rule_matches_official_evaluator() -> None:
    assert table.any_prize_rule_matches_official_evaluator()


def test_closed_forms_match_the_k1_k8_theorem() -> None:
    assert table.single_ticket_outcomes() == 18_611_432
    assert table.disjoint_pair_outcomes() == 107_800
    assert table.OUTCOME_COUNT == 601_304_088
    assert Fraction(table.single_ticket_outcomes(), table.OUTCOME_COUNT) == Fraction(7729, 249711)
    for ticket_count in range(1, 9):
        assert table.certified_bound(ticket_count)[0] == table.disjoint_closed_form_outcomes(
            ticket_count
        )


@pytest.mark.parametrize(
    "layout",
    [
        [(1, 2, 3, 4, 5, 6)],
        [(1, 2, 3, 4, 5, 6), (3, 4, 7, 8, 9, 10)],
        [(1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12), (2, 5, 8, 11, 13, 14)],
    ],
)
def test_independent_recount_matches_brute_force_and_evaluator(
    layout: list[tuple[int, ...]],
) -> None:
    (sets,) = table.independent_union_counts([layout], pool_size=SMALL_POOL)
    outcomes = table.OUTCOME_SIZE * sets
    assert outcomes == _brute_force_union(layout, SMALL_POOL)
    evaluated = evaluate_portfolio(layout, pool_size=SMALL_POOL).official_any_prize
    assert evaluated * comb(SMALL_POOL, 6) * (SMALL_POOL - 6) == outcomes


def test_independent_recount_visits_every_seven_set_once() -> None:
    every = [[tuple(range(1, SMALL_POOL + 1))[:6]]]
    full_pool = [[(1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12), (9, 10, 11, 12, 13, 14)]]
    (single,) = table.independent_union_counts(every, pool_size=SMALL_POOL)
    (cover,) = table.independent_union_counts(full_pool, pool_size=SMALL_POOL, threshold=0)
    assert cover == comb(SMALL_POOL, 7)
    assert single == sum(comb(6, hits) * comb(8, 7 - hits) for hits in range(3, 7))


def test_bound_table_rows_and_gaps() -> None:
    rows = table.bound_table()
    assert [row.ticket_count for row in rows] == list(range(1, 11))
    for row in rows:
        assert row.exact_outcomes == EXPECTED_EXACT[row.ticket_count]
        assert row.bound_outcomes >= row.exact_outcomes
        assert row.gap_outcomes == 0
        assert not row.needs_search
    assert rows[9].layout_sha256 == K10_PORTFOLIO_SHA256
    assert {row.ticket_count: row.removal_bound_outcomes for row in rows[8:]} == EXPECTED_REMOVAL
    assert rows[0].removal_bound_outcomes is None
    for row in rows[1:]:
        assert row.removal_bound_outcomes is not None
        assert row.removal_bound_outcomes >= row.bound_outcomes


def test_certified_bound_rejects_other_ticket_counts() -> None:
    with pytest.raises(ValueError):
        table.certified_bound(11)


def test_stored_result_matches_a_fresh_recomputation() -> None:
    assert table.check_result() == []
    stored = cast(dict[str, Any], json.loads(table.RESULT_PATH.read_text(encoding="utf-8")))
    payload = cast(dict[str, Any], stored["payload"])
    assert payload["event"] == "OFFICIAL_ANY_PRIZE"
    assert payload["ticket_counts_needing_search"] == []
    assert payload["max_gap_pp"] == "0"
    rows = cast(list[dict[str, Any]], payload["rows"])
    assert all(row["independent_recount_matches"] is True for row in rows)
    assert all(row["improved"] is False for row in rows)
