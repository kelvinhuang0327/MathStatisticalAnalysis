"""Exact independent checks of the 539 structural search artifact."""

from __future__ import annotations

import json
from fractions import Fraction
from itertools import combinations
from pathlib import Path
from typing import TypedDict, cast

import pytest

from lottolab.application import other_lottery_searched_layouts_r1 as r1
from lottolab.application.other_lottery_searched_layouts import (
    SEARCHED_T539_LAYOUTS_R2 as SEARCHED_T539_LAYOUTS,
)
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research.t539_k10_k20_layout_search_r2 import (
    OUTCOMES,
    SINGLE,
    canonical,
    digest,
    score,
    search,
)

ROOT = Path(__file__).resolve().parents[2]


class Row(TypedDict):
    k: int
    tickets: list[list[int]]
    probability: str
    iid: str
    old_probability: str | None
    structural_gain: str
    old_difference: str | None
    status: str
    tickets_sha256: str


def artifact() -> list[Row]:
    payload = json.loads((ROOT / "docs/research/t539-k10-k20-layout-search-r2.json").read_text())
    return cast(list[Row], payload["results"])


def independent_probability(tickets: tuple[tuple[int, ...], ...]) -> Fraction:
    """Count losing 5-sets by triples and compatible tail pairs, independently."""
    edges = {tuple(sorted(edge)) for ticket in tickets for edge in combinations(ticket, 2)}
    failures = 0
    for a, b, c in combinations(range(1, 40), 3):
        if (a, b) in edges or (a, c) in edges or (b, c) in edges:
            continue
        tail = [
            n
            for n in range(c + 1, 40)
            if (a, n) not in edges and (b, n) not in edges and (c, n) not in edges
        ]
        failures += sum(1 for pair in combinations(tail, 2) if pair not in edges)
    return Fraction(OUTCOMES - failures, OUTCOMES)


def test_results_exact_invariants_and_bounds() -> None:
    rows = artifact()
    assert [row["k"] for row in rows] == list(range(10, 21))
    previous = SEARCHED_T539_LAYOUTS[9][1]
    for row in rows:
        k = row["k"]
        tickets = canonical(row["tickets"])
        assert len(tickets) == k
        p = Fraction(row["probability"])
        assert SEARCHED_T539_LAYOUTS[k] == (tickets, p)
        assert p == Fraction(score(tickets), OUTCOMES)
        assert p == exact_t539_success_probability(tickets)
        assert p == independent_probability(tickets)
        renamed = tuple(tuple(40 - n for n in t) for t in tickets)
        assert p == Fraction(score(renamed), OUTCOMES)
        iid = 1 - (1 - SINGLE) ** k
        assert Fraction(row["iid"]) == iid
        assert Fraction(row["structural_gain"]) == p - iid > 0
        assert p > previous
        previous = p
        assert row["tickets_sha256"] == digest(tickets)
        if k < 13:
            assert k not in r1.SEARCHED_T539_LAYOUTS
            assert row["status"] == "NEW_GAP_FILLED"
            assert row["old_probability"] is None
            assert row["old_difference"] is None
        else:
            old = r1.SEARCHED_T539_LAYOUTS[k][1]
            old_probability = row["old_probability"]
            old_difference = row["old_difference"]
            assert old_probability is not None and old_difference is not None
            assert Fraction(old_probability) == old
            assert Fraction(old_difference) == p - old > 0
            assert row["status"] == "IMPROVED"
        if k == 10:
            assert p <= Fraction(551155, 575757)


def test_search_reproducible_and_validates_inputs() -> None:
    assert search(13, seed=42, evaluations=20) == search(13, seed=42, evaluations=20)
    with pytest.raises(ValueError):
        search(9, seed=1)
    with pytest.raises(ValueError):
        canonical(((1, 2, 3, 4, 5), (5, 4, 3, 2, 1)))
    with pytest.raises(ValueError):
        canonical(((1, 2, 3, 4, 40),))
