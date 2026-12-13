"""Exact structural checks only. No draw fixtures or database access."""

from __future__ import annotations

import hashlib
import json
import random
from fractions import Fraction
from math import comb

import pytest

from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.research import p638_k10_k20_layout_search_r2 as r2


def test_stored_layouts_against_independent_calculator() -> None:
    data = r2.OUTPUT.read_bytes()
    assert len(data) < 250_000 and b"/Users/" not in data
    report = json.loads(data)
    rows: list[r2.Row] = report["results"]
    assert [row["K"] for row in rows] == list(range(10, 21))
    assert report["lottery_type"] == "POWER_LOTTO"
    assert report["outcomes"] == 8 * comb(38, 6)
    assert report["certificate_upper_bound_K"] == [7, 8, 9]
    assert r2.certified_bounds()[9] == Fraction(5875, 6216)
    baseline = r2.baselines()
    previous = Fraction(0)
    improved: list[int] = []
    for row in rows:
        k = row["K"]
        layout = r2.tickets(row)
        assert len(layout) == len(set(layout)) == k
        assert row["zone2_counts"] == [sum(z == i for _, z in layout) for i in range(1, 9)]
        raw = json.loads(json.dumps(row["tickets"]))
        encoded = json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()
        assert hashlib.sha256(encoded).hexdigest() == row["layout_sha256"]
        old, p = exact_power_success(baseline[k]), exact_power_success(layout)
        assert old == Fraction(row["r1_exact"])
        assert p == Fraction(row["p_layout"]) == r2.probability(layout)
        assert p > previous
        previous = p
        assert p >= old and p - old == Fraction(row["delta"])
        if p > old:
            improved.append(k)
            assert row["status"] == "IMPROVED"
        else:
            assert row["status"] == "NO_IMPROVEMENT"
            assert layout == baseline[k]

        # Collapse the tags. Seven zones then pay on main hits only. The
        # eighth pays on any intersection with the union of all main labels.
        union = {n for nums, _ in layout for n in nums}
        hit_one = 1 - Fraction(comb(38 - len(union), 6), comb(38, 6))
        collapsed = exact_power_success((nums, 1) for nums, _ in layout)
        main = (8 * collapsed - hit_one) / 7
        assert main == Fraction(row["main_zone_only"])
        assert main + Fraction(row["zone2_increment"]) == p
        assert Fraction(row["delta_main"]) + Fraction(row["delta_zone2"]) == p - old
        iid = 1 - (1 - exact_power_success(layout[:1])) ** k
        assert iid == Fraction(row["p_iid"])
        assert Fraction(row["structure_gain"]) == p - iid
        iid_main = 1 - (1 - Fraction(106833, comb(38, 6))) ** k
        assert Fraction(row["main_structure_gain"]) == main - iid_main
        assert Fraction(row["zone2_structure_gain"]) == p - main - (iid - iid_main)
        assert sum(row["losing_outcomes_by_zone"]) == (1 - p) * r2.OUTCOMES
        assert p <= Fraction(row["proven_upper_bound"]) == r2.quota_bound(k)
        assert Fraction(row["gap_to_upper_bound"]) == r2.quota_bound(k) - p

        # The permutations are independent, including when using just one.
        main_only = tuple((tuple(n % 38 + 1 for n in nums), z) for nums, z in layout)
        zone_only = tuple((nums, z % 8 + 1) for nums, z in layout)
        assert p == exact_power_success(main_only) == exact_power_success(zone_only)
        assert r2.coverage(layout) == r2.coverage(main_only)
        assert r2.probability(zone_only) == p

    assert improved == list(range(11, 21))
    assert report["improved_count"] == len(improved)
    assert data == r2.serialize(r2.build_report({row["K"]: r2.tickets(row) for row in rows}))


def test_quota_bound_includes_all_allocations() -> None:
    # K=10 balanced quotas give six one-ticket and two two-ticket zones.
    # Even one empty zone, or seven singles, already gives a higher loss floor.
    loss = 6 * (comb(32, 6) - 9 * 57032) + 2 * (comb(26, 6) - 8 * 25771)
    assert r2.quota_bound(10) == 1 - Fraction(loss, r2.OUTCOMES)
    assert all(r2.quota_bound(k) < 1 for k in range(10, 16))
    assert all(r2.quota_bound(k) == 1 for k in range(16, 21))


def test_exact_exchange_deltas_and_zone_reallocation() -> None:
    layout = r2.baselines()[16]
    delta, swapped = r2.Exchanges(layout).best_move(4, 9)
    zones = {a[1] for a, b in zip(layout, swapped, strict=True) if a != b}
    assert len(zones) == 2
    assert delta == 492
    assert exact_power_success(swapped) - exact_power_success(layout) == Fraction(
        delta, r2.OUTCOMES
    )
    repeated: r2.Layout = (((1, 2, 3, 4, 5, 6), 1), ((1, 7, 8, 9, 10, 11), 1))
    gain, replaced = r2.Exchanges(repeated).best_move(1, 12)
    assert gain > 0 and sum(12 in nums for nums, _ in replaced) == 1
    assert exact_power_success(replaced) - exact_power_success(repeated) == Fraction(
        gain, r2.OUTCOMES
    )
    gain, retagged = r2.best_zone_move(replaced)
    assert gain > 0 and len({z for _, z in retagged}) == 2
    assert exact_power_success(retagged) - exact_power_success(replaced) == Fraction(
        gain, r2.OUTCOMES
    )


def test_worse_or_tied_layout_retains_original() -> None:
    baseline = r2.baselines()[10]
    weaker = tuple((nums, 1) for nums, _ in baseline)
    assert r2.probability(weaker) < r2.probability(baseline)
    for candidate in (weaker, r2.relabel(baseline)):
        row = r2.result_row(baseline, candidate, r2.quota_bound(10))
        assert row["status"] == "NO_IMPROVEMENT"
        assert r2.tickets(row) == baseline and Fraction(row["delta"]) == 0
    with pytest.raises(AssertionError, match="upper bound"):
        r2.result_row(baseline, baseline, Fraction(0))


def test_seeded_search_is_repeatable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(r2, "PASSES", 1)
    monkeypatch.setattr(r2, "KICKS", (3,))
    start = r2.clustered_start(10, random.Random(638))
    found = r2.search(start)
    assert r2.probability(found) > r2.probability(start)
    assert found == r2.search(start)


@pytest.mark.parametrize(
    "ticket",
    [
        ((1, 2, 3, 4, 5), 1),
        ((1, 2, 3, 4, 5, 5), 1),
        ((0, 2, 3, 4, 5, 6), 1),
        ((1, 2, 3, 4, 5, 39), 1),
        ((1, 2, 3, 4, 5, 6), 0),
        ((1, 2, 3, 4, 5, 6), 9),
        ((1, 2, 3, 4, 5, 6), True),
    ],
)
def test_invalid_tickets(ticket: r2.Ticket) -> None:
    with pytest.raises(ValueError):
        r2.coverage((ticket,))


def test_duplicate_with_reversed_main_numbers() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        r2.coverage((((1, 2, 3, 4, 5, 6), 1), ((6, 5, 4, 3, 2, 1), 1)))
