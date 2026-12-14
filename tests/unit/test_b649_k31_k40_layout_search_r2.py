"""Check the K31..40 structural designs and the published exact probabilities."""

from __future__ import annotations

import json
import random
from fractions import Fraction
from itertools import combinations
from math import comb
from pathlib import Path

import pytest

from lottolab.research import b649_k20_k30_layout_search_r2 as exact
from lottolab.research import b649_k31_k40_layout_search_r2 as r2

REPORT = Path(__file__).resolve().parents[2] / "docs/research/b649-k31-k40-layout-search-r2.json"
# best_known_layout(k, OFFICIAL_ANY_PRIZE) at c4c62d3d, including normalized ticket hashes.
BASELINES = "1a47920937a76499bff75e196685740548a0f7cacd13c04348cdbc6b501ddd97"


@pytest.mark.parametrize("k", range(31, 41))
def test_geometric_starts_are_linear(k: int) -> None:
    for design in (r2.cyclic_start, r2.affine_start):
        ts = design(k)
        assert ts == exact.normalize(ts, k)
        assert all(len(set(a) & set(b)) <= 1 for a, b in combinations(ts, 2))


def test_removal_maximizes_coverage_with_stable_ties() -> None:
    # Removing either of the first two overlapping tickets costs the least.
    ts = ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 7), (8, 9, 10, 11, 12, 13))
    assert r2.best_deletion(ts) == ts[1:]
    larger = r2.cyclic_start(32)
    assert exact.covered(r2.best_deletion(larger)) == max(
        exact.covered(larger[:i] + larger[i + 1 :]) for i in range(32)
    )


@pytest.mark.parametrize("k", [31, 40])
def test_incremental_single_and_exchange_match_recount(k: int) -> None:
    ts = r2.affine_start(k)
    table = exact.LossTable(ts)
    start = exact.covered(ts)
    for exchange in (False, True):
        move = next(m for m in exact.candidates(table) if (m[-1] is not None) == exchange)
        changed = exact.normalize(exact.moved(ts, move), k)
        assert start + table.delta(move) == exact.covered(changed)


def test_ties_preserve_incumbent_and_upper_bound_is_hard() -> None:
    ts = r2.cyclic_start(34)
    score = exact.covered(ts)
    upper = r2.bounds()[34]
    search = exact.Search(ts, score, upper, random.Random(123))
    search.improve(tuple(reversed(ts)), score)
    assert search.best == ts
    with pytest.raises(ArithmeticError, match="bound"):
        search.improve(ts, int(upper * exact.SETS) + 1)


def test_kick_and_climb_repeat() -> None:
    ts = r2.cyclic_start(40)
    score = exact.covered(ts)

    def run() -> tuple[exact.Tickets, int, int, int]:
        search = exact.Search(ts, score, Fraction(1), random.Random(r2.SEED + 40))
        search.climb("kick", search.kick(3), 100, 0)
        assert search.singles and search.exchanges
        assert search.score == exact.covered(search.best) >= score
        return search.best, search.score, search.singles, search.exchanges

    assert run() == run()


def test_published_results() -> None:
    raw = REPORT.read_bytes()
    assert len(raw) < 350_000
    assert b"/Users/" not in raw
    report = json.loads(raw)
    assert report["catalog_commit"] == r2.PIN == "c4c62d3d338e2c4ad173782953025d84b2bcd6ef"
    assert report["catalog_sha256"] == r2.CATALOG_SHA
    assert report["certificate_sha256"] == exact.CERT_SHA
    assert report["objective"] == "OFFICIAL_ANY_PRIZE"
    assert report["ranked_event"] == "OFFICIAL_RANKED_PRIZE"
    assert report["seven_sets"] == comb(49, 7)
    assert report["outcomes"] == 7 * comb(49, 7)
    assert report["draws_read"] == report["scratch_db_copies"] == 0
    rows = report["rows"]
    assert [r["k"] for r in rows] == list(range(31, 41))
    assert (
        exact.digest(
            [[r["k"], r["baseline_source"], r["old_exact"], r["baseline_sha256"]] for r in rows]
        )
        == BASELINES
    )
    limits = r2.bounds()
    improved = 0
    prev_any = prev_ranked = Fraction(0)
    for row in rows:
        k = row["k"]
        ts = exact.normalize(row["tickets"], k)
        assert row["tickets"] == json.loads(json.dumps(ts))
        assert row["sha256"] == exact.digest(ts)
        assert row["seed"] == r2.SEED + k
        assert row["single_evaluations"] >= k * 6 * 43
        assert row["exchange_evaluations"] > 0
        starts = row["start_covered_sets"]
        assert {"catalog", "cyclic", "affine", "perturbed", "polish"} <= starts.keys()
        assert ("drop_one" in starts) == (k < 40)
        old = Fraction(row["old_exact"])
        new = Fraction(row["new_exact"])
        ranked = Fraction(row["ranked_exact"])
        assert old == Fraction(starts["catalog"], exact.SETS)
        assert new == Fraction(exact.covered(ts), exact.SETS)
        assert ranked == exact.ranked_probability(ts) <= new
        assert new >= prev_any and ranked >= prev_ranked
        prev_any, prev_ranked = new, ranked
        assert new >= Fraction(max(starts.values()), exact.SETS)
        assert Fraction(row["delta_pp"]) == 100 * (new - old)
        if k <= 34:
            assert new <= limits[k] == Fraction(row["upper_bound"])
            assert Fraction(row["gap_pp"]) == 100 * (limits[k] - new)
        else:
            assert row["upper_bound"] is row["gap_pp"] is None
        if new > old:
            assert row["status"] == "IMPROVED"
            improved += 1
        else:
            assert row["status"] == "NO_IMPROVEMENT"
            assert row["sha256"] == row["baseline_sha256"]
    assert report["improved_count"] == improved
