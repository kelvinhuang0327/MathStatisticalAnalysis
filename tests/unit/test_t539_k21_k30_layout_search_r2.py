"""Verify the constrained series and the separate all-outcomes construction."""

from __future__ import annotations

import hashlib
import json
import random
from fractions import Fraction
from itertools import combinations
from math import comb
from typing import cast

import pytest

from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research.t539_k10_k20_layout_search_r2 import (
    OUTCOMES,
    SINGLE,
    Layout,
    canonical,
    digest,
    score,
)
from lottolab.research.t539_k21_k30_layout_search_r2 import (
    DESTINATION,
    SEED,
    ResultRow,
    best_extension,
    full_cover,
    pr658_layout,
    result_row,
    search,
    uncovered,
    upper_bounds,
)


def _rows() -> list[ResultRow]:
    return cast(list[ResultRow], json.loads(DESTINATION.read_bytes())["results"])


def _brute_force_misses(layout: Layout) -> int:
    """Check all 575,757 possible outcomes without graph recursion."""
    pairs = {pair for ticket in layout for pair in combinations(ticket, 2)}
    return sum(pairs.isdisjoint(combinations(draw, 2)) for draw in combinations(range(1, 40), 5))


def test_published_series_and_independent_counts() -> None:
    raw = DESTINATION.read_bytes()
    assert len(raw) < 250_000 and b"/Users/" not in raw
    report = json.loads(raw)
    assert report["game"] == "DAILY_539"
    assert report["draws_read"] == report["scratch_db_copies"] == 0
    assert report["outcomes"] == OUTCOMES == comb(39, 5)
    assert Fraction(report["single"]) == SINGLE == Fraction(65621, 575757)
    base = pr658_layout()
    assert (
        report["pr658_k20_sha256"]
        == digest(base)
        == ("cf46eee75c22e346f5d2118d7520f42392287d9a1aec9f697421564462454bdf")
    )
    previous = exact_t539_success_probability(base)
    assert previous == Fraction(187981, 191919)
    rows = _rows()
    assert [r["k"] for r in rows] == list(range(21, 31))
    bounds = upper_bounds()
    for row in rows:
        k = row["k"]
        layout = canonical(row["tickets"])
        assert len(layout) == len(set(layout)) == k
        assert all(len(t) == len(set(t)) == 5 and 1 <= min(t) <= max(t) <= 39 for t in layout)
        normalized = json.loads(json.dumps(layout))
        assert normalized == row["tickets"]
        encoded = json.dumps(normalized, separators=(",", ":")).encode()
        assert hashlib.sha256(encoded).hexdigest() == row["tickets_sha256"]
        misses = _brute_force_misses(layout)
        assert misses == row["uncovered_5_cliques"] == OUTCOMES - score(layout)
        assert misses == sum(1 for _ in uncovered(layout))
        p = Fraction(row["probability"])
        assert p == Fraction(OUTCOMES - misses, OUTCOMES)
        assert p - exact_t539_success_probability(layout) == 0
        assert previous < p <= bounds.get(k, Fraction(1))
        previous = p
        assert row["upper_bound"] == (str(bounds[k]) if k in bounds else None)
        iid = 1 - (1 - SINGLE) ** k
        assert Fraction(row["iid"]) == iid
        assert Fraction(row["structural_gain"]) == p - iid > 0
        permutation = random.Random(SEED + k).sample(range(1, 40), 39)
        renamed = tuple(tuple(permutation[n - 1] for n in t) for t in layout)
        assert exact_t539_success_probability(renamed) == p
        assert score(renamed) == OUTCOMES - misses
        if k >= 22:
            assert p >= Fraction(995, 1000)
        if k >= 26:
            assert misses == 30 - k


def test_full_cover_is_separate_from_the_increasing_series() -> None:
    witness = json.loads(DESTINATION.read_bytes())["unconstrained_full_cover"]
    layout = full_cover()
    assert len(layout) == 23
    assert witness == json.loads(json.dumps(result_row(layout, upper_bounds().get(23))))
    assert _brute_force_misses(layout) == 0
    assert exact_t539_success_probability(layout) == 1
    with pytest.raises(ValueError, match="insufficient misses"):
        search(layout, seed=SEED, attempts=1)


def test_feasible_extension_and_fixed_seed() -> None:
    previous = canonical(_rows()[1]["tickets"])
    assert len(previous) == 22
    assert _brute_force_misses(previous) == 480
    extension = best_extension(previous)
    assert set(previous) < set(extension)
    assert _brute_force_misses(extension) == 70
    first = search(previous, seed=SEED + 23, attempts=20)
    assert first == search(previous, seed=SEED + 23, attempts=20)
    assert score(extension) <= score(first) <= OUTCOMES - 7


def test_upper_bound_and_invalid_inputs() -> None:
    assert upper_bounds()[10] == Fraction(551155, 575757)
    base = pr658_layout()
    bound = Fraction(187981, 191919)
    assert result_row(base, bound)["upper_bound"] == str(bound)
    with pytest.raises(ValueError, match="upper bound"):
        result_row(base, bound - Fraction(1, OUTCOMES))
    with pytest.raises(ValueError, match="duplicate"):
        search((*base, base[0][::-1]), seed=0)
    with pytest.raises(ValueError, match="invalid ticket"):
        search((*base, (1, 2, 3, 4, 40)), seed=0)
    with pytest.raises(ValueError, match="invalid ticket"):
        search((*base, (1, 2, 3, 4, 4)), seed=0)
    with pytest.raises(ValueError, match="K=21"):
        search(base[:-1], seed=0)
    with pytest.raises(ValueError, match="positive attempts"):
        search(base, seed=0, attempts=0)
