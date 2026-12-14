"""Exact, fair-model checks for the independent K20..30 search."""

from __future__ import annotations

import json
import random
from collections import Counter
from fractions import Fraction
from itertools import combinations
from pathlib import Path

import pytest

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, best_known_layout
from lottolab.research import b649_any_prize_fast_dp as dp
from lottolab.research import b649_k20_k30_layout_search_r2 as r2
from lottolab.research import biglotto_layout_catalog_r1 as frozen

REPORT = Path(__file__).resolve().parents[2] / "docs/research/b649-k20-k30-layout-search-r2.json"
# Computed independently with a995fda3's best_known_layout, including ticket digests.
PINNED_BASELINES = "232fa56a8cc3c366355f3f2be29ea2ee89b63a3a8c4010dbb64225db188b7bf2"


@pytest.mark.parametrize(
    "bad",
    [
        (0, 2, 3, 4, 5, 6),
        (1, 2, 3, 4, 5, 50),
        (1, 1, 3, 4, 5, 6),
        (1, 2, 3, 4, 5),
        (True, 2, 3, 4, 5, 6),
    ],
)
def test_reject_illegal_ticket(bad: tuple[int, ...]) -> None:
    with pytest.raises(ValueError, match="illegal"):
        r2.normalize([bad], 1)


def test_duplicate_tickets_even_when_reordered() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        r2.normalize([range(1, 7), range(6, 0, -1)], 2)


def test_anchor_extension_and_deltas_match_dense_dp() -> None:
    # Deliberate pair and triple overlaps. Both exchanged tickets may be
    # saturated at once. The last ticket also exercises first-win partitioning.
    ts = (
        (1, 2, 3, 4, 5, 6),
        (1, 2, 3, 7, 8, 9),
        (1, 4, 7, 10, 11, 12),
        (3, 4, 5, 7, 9, 11),
        (1, 2, 5, 8, 9, 13),
        (2, 3, 6, 7, 12, 14),
        (4, 6, 8, 10, 12, 14),
        (2, 4, 9, 11, 12, 15),
    )
    table = r2.LossTable(ts)
    initial = r2.covered(ts)
    assert 7 * initial == dp.covered_outcomes(ts)
    moves: tuple[r2.Move, ...] = (
        (0, 4, 7, None),
        (0, 4, 7, 1),
        (1, 9, 49, None),
        (3, 5, 12, 7),
        (7, 15, 6, 5),
    )
    for move in moves:
        edited = r2.moved(ts, move)
        assert 7 * (initial + table.delta(move)) == dp.covered_outcomes(edited)
        assert r2.covered(edited) == initial + table.delta(move)


def test_unrestricted_moves_are_complete_and_unique() -> None:
    ts = r2.steiner_start(20)
    moves = list(r2.candidates(r2.LossTable(ts), unrestricted=True))
    assert len(moves) == len(set(moves))
    assert sum(m[-1] is None for m in moves) == 20 * 6 * 43
    assert sum(m[-1] is not None for m in moves) == sum(
        (6 - len(set(a) & set(b))) ** 2 for a, b in combinations(ts, 2)
    )


@pytest.mark.parametrize("k", r2.KS)
def test_balanced_design(k: int) -> None:
    ts = r2.balanced_start(k, random.Random(r2.SEED + k), k - 13)
    counts = Counter(n for t in ts for n in t)
    assert len(counts) == 49
    assert max(counts.values()) - min(counts.values()) <= 1
    assert all(len(set(a) & set(b)) <= 1 for a, b in combinations(ts, 2))


def test_strict_selection_and_abort_above_bound() -> None:
    ts = r2.steiner_start(20)
    n = r2.covered(ts)
    search = r2.Search(ts, n, r2.bounds()[20], random.Random(1))
    search.improve(tuple(reversed(ts)), n)
    assert search.best == ts
    with pytest.raises(ArithmeticError, match="PR #593"):
        search.improve(ts, int(search.upper * r2.SETS) + 1)


def test_seeded_restarts_repeat() -> None:
    def repeat() -> tuple[r2.Tickets, int, int, int]:
        ts = r2.steiner_start(21)
        search = r2.Search(ts, r2.covered(ts), r2.bounds()[21], random.Random(42))
        search.climb("small", search.kick(2), 80, 1200)
        assert search.singles and search.exchanges
        return search.best, search.score, search.singles, search.exchanges

    assert repeat() == repeat()


def test_published_fractions_tickets_and_baseline_pins() -> None:
    raw = REPORT.read_bytes()
    assert len(raw) < 300_000
    assert b"/Users/" not in raw
    report = json.loads(raw)
    rows = report["rows"]
    assert report["catalog_commit"] == r2.PIN
    assert report["catalog_sha256"] == r2.CATALOG_SHA
    assert report["certificate_sha256"] == r2.CERT_SHA
    assert [r["k"] for r in rows] == list(range(20, 31))
    assert (
        r2.digest(
            [[r["k"], r["baseline_source"], r["old_exact"], r["baseline_sha256"]] for r in rows]
        )
        == PINNED_BASELINES
    )
    limits = r2.bounds()
    improved = 0
    for row in rows:
        k = row["k"]
        ts = r2.normalize(row["tickets"], k)
        assert row["seed"] == r2.SEED + k
        assert row["sha256"] == r2.digest(ts)
        assert row["single_evaluations"] >= 2 * k * 6 * 43
        assert row["exchange_evaluations"] > 0
        old = Fraction(row["old_exact"])
        new = Fraction(row["new_exact"])
        assert old == Fraction(row["start_covered_sets"]["catalog"], r2.SETS)
        assert new == Fraction(r2.covered(ts), r2.SETS)
        assert Fraction(row["ranked_exact"]) == r2.ranked_probability(ts) <= new
        assert old <= new <= limits[k] == Fraction(row["upper_bound"])
        assert Fraction(row["delta_pp"]) == 100 * (new - old)
        assert Fraction(row["gap_pp"]) == 100 * (limits[k] - new)
        if new > old:
            assert row["status"] == "IMPROVED"
            improved += 1
        else:
            assert row["status"] == "NO_IMPROVEMENT"
            assert row["sha256"] == row["baseline_sha256"]
    assert report["improved_count"] == improved


def test_live_catalog_matches_r2_and_frozen_catalog_keeps_baselines() -> None:
    rows = json.loads(REPORT.read_bytes())["rows"]
    for row in rows:
        k = row["k"]
        baseline = frozen.best_known_layout(k, OFFICIAL_ANY_PRIZE)
        choice = best_known_layout(k, OFFICIAL_ANY_PRIZE)
        assert baseline is not None and choice is not None
        assert baseline.source == row["baseline_source"]
        assert baseline.probability == Fraction(row["old_exact"])
        assert r2.digest(r2.normalize(baseline.tickets, k)) == row["baseline_sha256"]
        assert choice.probability == Fraction(row["new_exact"])
        assert r2.digest(choice.tickets) == row["sha256"]
        if k == 20:
            assert choice == baseline
        else:
            assert choice.probability > baseline.probability
