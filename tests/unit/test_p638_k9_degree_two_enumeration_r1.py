from __future__ import annotations

import itertools
import json
import random
import shutil
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from lottolab.research import p638_k9_degree_two_enumeration_r1 as k9
from lottolab.research.p638_k7_k9_optimality_r1 import (
    OUTCOMES,
    PICK,
    realize,
    structure_of,
)
from lottolab.research.p638_k9_tree_bound_r1 import catalog_layout, exact_lost, spot_layouts


def _certificate() -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(k9.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    return payload


@pytest.fixture(scope="module")
def helper(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("cc") is None:
        pytest.skip("no C compiler (cc) to build the enumeration helper")
    return k9.compile_helper(tmp_path_factory.mktemp("p638_k9_helper"))


def test_orderly_generation_matches_brute_force_and_burnside(helper: Path) -> None:
    rows = k9.reduced_scale_checks(helper)
    assert [(r["vertices"], r["edges"], r["degree_cap"]) for r in rows] == list(k9.REDUCED_SCALES)
    assert all(r["classes"] > 0 for r in rows)


def test_burnside_counts_of_small_multigraphs() -> None:
    # Two edges on four vertices: doubled, adjacent, disjoint.
    assert k9.burnside_counts(4, 2, PICK)[0] == 3
    # With degree cap one only the matching is left; its pairs are in two classes.
    assert k9.burnside_counts(4, 2, 1) == (1, 2)


def test_helper_counts_match_the_exact_evaluators(helper: Path) -> None:
    catalog, _ = catalog_layout()
    layouts = [catalog, *spot_layouts(), *k9.random_layouts(40)]
    values = k9.helper_lost(helper, layouts)
    # The spot layouts have a number on three tickets and take the generic walk.
    assert max(mask.bit_count() for mask in structure_of(spot_layouts()[0])[1]) == 3
    for index in (0, 1, 3):
        assert values[index] == exact_lost(layouts[index])
    # A number on three tickets while six numbers stay unused.
    shared = ((1, 9, 21, 22, 23, 24), catalog[-1][1])
    sparse = (*catalog[:-1], shared)
    assert max(mask.bit_count() for mask in structure_of(sparse)[1]) == 3
    assert k9.helper_lost(helper, [sparse]) == [exact_lost(sparse)]
    # Both helper methods on the same pairs-only layouts.
    for layout, value in zip(layouts[3:], values[3:], strict=True):
        _, structure = structure_of(layout)
        out = k9.run_helper(
            helper, ["generic"], " ".join(map(str, [len(structure), *structure]))
        )
        assert k9.zone_lost([int(v) for v in out.split()], layout) == value


def test_helper_pair_losses_match_the_python_walk(helper: Path) -> None:
    rng = random.Random(9)
    for _ in range(5):
        load = [0] * k9.TICKETS
        edges: list[int] = []
        while len(edges) < k9.EXTRA:
            a, b = rng.choice(k9.PAIRS)
            if load[a] < PICK and load[b] < PICK:
                load[a] += 1
                load[b] += 1
                edges.append(1 << a | 1 << b)
        structure = tuple(sorted(edges))
        vector = [structure.count(1 << a | 1 << b) for a, b in k9.PAIRS]
        out = k9.run_helper(helper, ["fast"], " ".join(map(str, vector)))
        assert k9.lost_by_pair([int(v) for v in out.split()]) == k9.python_lost(structure)


def test_heavy_families_cover_what_compression_allows() -> None:
    families = k9.heavy_families()
    assert len(families) == len(set(families))
    for family in families:
        union = 0
        for mask in family:
            union |= mask
            assert 3 <= mask.bit_count() <= 5
        assert union.bit_count() <= 5
    assert (0b111,) in families
    assert (0b1111,) in families
    # One five-set leaves its tickets 25 numbers to share with 12 more copies.
    assert (0b11111,) not in families


def test_heavy_completions_match_burnside_and_the_python_walk(helper: Path) -> None:
    family = (0b111,) * 6
    out = k9.run_helper(
        helper,
        ["completions"],
        k9._completion_input(family),  # pyright: ignore[reportPrivateUsage]
    )
    summary = json.loads(out.splitlines()[-1])
    assert (summary["structures"], summary["pair_orbits"]) == k9.completion_burnside(family)
    first = summary["best"][0]
    structure = tuple(sorted(first["shared"]))
    index = k9.PAIRS.index((first["pair"][0], first["pair"][1]))
    assert k9.python_lost(structure)[index] == summary["best_lost"]
    assert exact_lost(realize(k9.TICKETS, structure, k9.PAIRS[index])) == summary["best_lost"]


def test_certificate_accounting_and_optimum() -> None:
    data = _certificate()
    assert data["helper_source_sha256"] == k9.source_stamp()
    pairs_only = data["at_most_two_tickets_per_number"]
    heavy = data["a_number_on_three_or_more_tickets"]
    accounting = data["accounting"]
    graphs, pairs = k9.burnside_counts(k9.TICKETS, k9.EXTRA, PICK)
    assert (pairs_only["structures"], pairs_only["pair_orbits"]) == (graphs, pairs)
    assert accounting["structures"] == graphs + sum(f["structures"] for f in heavy["families"])
    assert accounting["pair_orbits"] == pairs + sum(f["pair_orbits"] for f in heavy["families"])
    assert accounting["pair_orbits_counted_exactly"] == accounting["pair_orbits"]
    assert accounting["pair_orbits_pruned"] == 0
    assert (
        accounting["pair_orbits"] + accounting["pairs_skipped_as_automorphic"]
        == accounting["labelled_pairs_of_the_structures"]
        == accounting["structures"] * len(k9.PAIRS)
    )
    assert [
        k9.completion_burnside(tuple(sum(1 << t for t in s) for s in f["family"]))
        for f in heavy["families"][-5:]
    ] == [(f["structures"], f["pair_orbits"]) for f in heavy["families"][-5:]]
    optimum = data["optimum"]
    lost = optimum["lost_outcomes"]
    assert lost == min(pairs_only["best_lost"], heavy["best_lost"])
    assert Fraction(optimum["probability"]) == Fraction(OUTCOMES - lost, OUTCOMES)
    layout = tuple(
        (tuple(numbers), zone) for numbers, zone in optimum["confirmation"]["layout"]
    )
    assert exact_lost(layout) == lost
    for first, second in itertools.combinations(layout, 2):
        assert first != second
