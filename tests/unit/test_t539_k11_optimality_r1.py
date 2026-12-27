from __future__ import annotations

import json
import random
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from lottolab.research import t539_k11_optimality_r1 as k11


def _certificate() -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(k11.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    return payload


@pytest.fixture(scope="module")
def helper(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if shutil.which("cc") is None:
        pytest.skip("no C compiler (cc) to build the enumeration helper")
    return k11.compile_helper(tmp_path_factory.mktemp("t539_k11_helper"))


def _structure_line(tickets: Sequence[Sequence[int]]) -> str:
    holders: dict[int, int] = {}
    for index, ticket in enumerate(tickets):
        for number in ticket:
            holders[number] = holders.get(number, 0) | 1 << index
    shared = [mask for mask in holders.values() if mask.bit_count() >= 2]
    return f"{len(tickets)} {len(shared)} {' '.join(map(str, shared))}"


def test_structural_minimum_matches_brute_force_at_reduced_scales(helper: Path) -> None:
    # (8, 3, 3, 5) needs a number on three tickets to reach its minimum.
    for numbers, pick, draw, tickets in ((7, 3, 3, 4), (8, 3, 3, 4), (8, 4, 3, 4), (8, 3, 3, 5)):
        assert k11.structural_minimum(helper, numbers, pick, draw, tickets) == (
            k11.brute_force_minimum(helper, numbers, pick, draw, tickets)
        )
    pairs = k11.enumerate_pairs(helper, 5, 8, 3, 3, shards=1, workers=1)
    assert pairs["smallest_losses"][0][0] == 2  # heavy family reaches 0


def test_heavy_completions_match_burnside(helper: Path) -> None:
    for numbers, pick, draw, tickets in ((8, 3, 3, 6), (9, 3, 3, 6)):
        families = k11.heavy_families(tickets, numbers, pick)
        rows = k11.enumerate_heavy(helper, families, tickets, numbers, pick, draw, 1)
        generated = [row["structures"] for row in rows]
        assert generated == [k11.completion_burnside(f, tickets, numbers, pick) for f in families]
        assert sum(generated) > 0


def test_orderly_graph_listing_matches_brute_force(helper: Path) -> None:
    for vertices, edges, cap in ((5, 6, 5), (6, 7, 3)):
        out = k11.run_helper(
            helper,
            ["graphs", str(vertices), str(edges), str(cap), "64", str(cap), "2", "0", "1", "list"],
        )
        listed = [tuple(json.loads(line)["graph"]) for line in out.splitlines() if "graph" in line]
        assert len(listed) == len(set(listed)) == k11.burnside_counts(vertices, edges, cap)[0]
        assert set(listed) == k11.brute_force_graphs(vertices, edges, cap)


def test_helper_losses_match_the_exact_evaluator(helper: Path) -> None:
    rng = random.Random(539_011)
    layouts = [k11.catalog_layout()]
    for _ in range(12):
        layouts.append(tuple(tuple(sorted(rng.sample(range(1, 40), 5))) for _ in range(11)))
    # Unused numbers and numbers on three or more tickets take the generic walk.
    crowded = tuple(tuple(sorted(rng.sample(range(1, 21), 5))) for _ in range(11))
    layouts.append(crowded)
    text = "\n".join(_structure_line(layout) for layout in layouts) + "\n"
    values = [int(v) for v in k11.run_helper(helper, ["loss", "39", "5", "5"], text).split()]
    assert values == [k11.exact_lost(layout) for layout in layouts]
    assert values[0] == 86_945


def test_heavy_families_are_compressed() -> None:
    families = k11.heavy_families()
    assert len(families) == 398
    assert max(f.tickets for f in families) == 6
    for family in families:
        loads = [sum(mask >> t & 1 for mask in family.sets) for t in range(family.tickets)]
        assert max(loads) <= k11.PICK and min(loads) >= 1
        assert family.extra <= k11.EXTRA
        assert not k11._nested_too_deep(family.sets)  # pyright: ignore[reportPrivateUsage]
        assert tuple(range(family.tickets)) in family.automorphisms


def test_realized_optimum_is_the_catalog_class() -> None:
    data = _certificate()
    vector = data["pairs_family"]["optimum_pair_vector"]
    optimum = k11.realize_pairs(vector)
    assert k11.is_pairs_only(optimum) and k11.is_pairs_only(k11.catalog_layout())
    assert k11.exact_lost(optimum) == data["optimum_losing_draws"] == 86_945
    # Exactly one pairs-only class reaches the optimum and the catalog is pairs-only.
    assert data["pairs_family"]["optimum_classes"] == 1


def test_certificate_is_consistent() -> None:
    data = _certificate()
    assert data["result"] == "PROVEN_OPTIMUM"
    assert data["optimum_probability"] == "488812/575757"
    assert data["pairs_family"]["structures"] == 28_120_746
    assert data["heavy_family"]["smallest_loss"] > data["optimum_losing_draws"]
    assert k11.check_certificate() == []
