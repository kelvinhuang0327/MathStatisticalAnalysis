from __future__ import annotations

import itertools
import json
import random
from fractions import Fraction
from typing import Any

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research import t539_k8_k10_exhaustive_optimum_r1 as ex


def _stored_counts() -> dict[str, Any]:
    stored = json.loads(ex.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    return stored["payload"]["counts"]


def _random_structure(rng: random.Random, tickets: int, extra: int) -> ex.Structure:
    while True:
        masks: list[int] = []
        while ex.weight(tuple(masks)) < extra:
            room = extra - ex.weight(tuple(masks))
            size = rng.randint(2, min(room + 1, tickets))
            masks.append(sum(1 << t for t in rng.sample(range(tickets), size)))
        if max(ex.loads(tuple(masks), tickets)) <= ex.PICK:
            return tuple(sorted(masks))


def test_canonical_form_separates_exactly_the_isomorphism_classes() -> None:
    rng = random.Random(20261213)
    structures = [_random_structure(rng, 6, rng.randint(3, 6)) for _ in range(120)]
    for structure in structures:
        perm = list(range(6))
        rng.shuffle(perm)
        moved = tuple(
            sorted(sum(1 << perm[u] for u in range(6) if mask >> u & 1) for mask in structure)
        )
        assert ex.canonical_form(moved, 6) == ex.canonical_form(structure, 6)
    fast = [ex.canonical_form(s, 6) for s in structures]
    slow = [ex.brute_canonical_form(s, 6) for s in structures]
    for i, j in itertools.combinations(range(len(structures)), 2):
        assert (fast[i] == fast[j]) == (slow[i] == slow[j])


def test_small_enumeration_is_complete_against_brute_force() -> None:
    tickets, extra = 5, 4
    masks = [m for m in range(1 << tickets) if m.bit_count() >= 2]
    labelled: set[ex.CanonKey] = set()
    for edges in range(1, extra + 1):
        for chosen in itertools.combinations_with_replacement(masks, edges):
            if ex.weight(chosen) == extra and max(ex.loads(chosen, tickets)) <= ex.PICK:
                labelled.add(ex.brute_canonical_form(chosen, tickets))
    classes = ex.enumerate_classes(tickets, extra=extra)
    assert {ex.brute_canonical_form(c.structure, tickets) for c in classes.values()} == labelled
    assert len(classes) == len(labelled)


def test_k8_has_one_class_and_k9_reproduces_the_703_class_proof() -> None:
    k8 = ex.enumerate_classes(8)
    assert len(k8) == 1
    assert [c.lost for c in k8.values()] == [143125]
    k9 = ex.enumerate_classes(9)
    assert len(k9) == 703
    assert min(c.lost for c in k9.values()) == 125025


def test_closed_form_matches_the_exact_evaluator_on_k9_classes() -> None:
    for item in list(ex.enumerate_classes(9).values())[::7]:
        tickets = ex.realize(item.structure, 9)
        assert ex.structure_of(tickets) == item.structure
        won = Fraction(ex.DRAWS - item.lost, ex.DRAWS)
        assert exact_t539_success_probability(tickets) == won


def test_pinned_optima_and_catalog_layouts_agree_with_the_exact_evaluator() -> None:
    counts = _stored_counts()
    assert sorted(counts) == ["10", "8", "9"]
    for key, entry in counts.items():
        k = int(key)
        for block in (entry["optimum"], entry["catalog"]):
            tickets = tuple(tuple(t) for t in block["tickets"])
            assert ex.layout_sha256(tickets) == block["layout_sha256"]
            lost = ex.losing_draws(ex.structure_of(tickets), k)
            assert lost == block["losing_draws"]
            won = Fraction(ex.DRAWS - lost, ex.DRAWS)
            assert exact_t539_success_probability(tickets) == won
        catalog = best_known_t539(k)
        assert catalog is not None
        assert ex.layout_sha256(catalog.tickets) == entry["catalog"]["layout_sha256"]
        assert entry["catalog"]["losing_draws"] >= entry["optimum"]["losing_draws"]
        assert entry["catalog"]["is_in_class_list"] is True


def test_certificate_k8_and_k9_recompute_and_digest_holds() -> None:
    assert ex.check_certificate(counts=(8, 9)) == []


def test_k10_optimum_checks_by_walking_every_draw() -> None:
    entry = _stored_counts()["10"]
    assert entry["isomorphism_classes"] == 2397207
    assert entry["optimal_classes"] == 1
    assert entry["catalog"]["is_optimal"] is True
    lost = ex.losing_draws_by_enumeration(entry["optimum"]["tickets"])
    assert lost == entry["optimum"]["losing_draws"] == 105666
