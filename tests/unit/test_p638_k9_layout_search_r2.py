"""Bounds, small-K audit and start validity for the K=9 search; no long search runs."""

from __future__ import annotations

import random
from fractions import Fraction

import pytest

from lottolab.application.other_lottery_layout_search import best_known_power
from lottolab.research import p638_k9_layout_search_r2 as search
from lottolab.research.p638_k10_k20_layout_search_r2 import quota_bound


@pytest.mark.parametrize("count", range(7, 13))
def test_conditional_union_bound_matches_the_r2_dynamic_program(count: int) -> None:
    bound, quotas = search.conditional_union_bound(count)
    assert bound == quota_bound(count)
    assert sum(quotas) == count and len(quotas) == 8


def test_k9_bounds_and_best_known() -> None:
    chained = search.chained_bound(9)
    union, quotas = search.conditional_union_bound(9)
    assert chained == Fraction(5875, 6216)
    assert union == Fraction(2698009, 3155064)
    assert quotas == (2, 1, 1, 1, 1, 1, 1, 1)
    best = best_known_power(9)
    assert best is not None
    assert best.probability <= union < chained


def test_small_counts_are_proven_or_stored() -> None:
    lines = search.audit_small_counts()
    assert len(lines) == 7
    assert all("source=disjoint" in line for line in lines[:6])
    assert "source=stored" in lines[6]


def test_random_start_uses_every_zone() -> None:
    for seed in range(20):
        layout = search.random_start(random.Random(seed))
        assert len(layout) == search.K
        assert {zone for _, zone in layout} == set(range(1, 9))
