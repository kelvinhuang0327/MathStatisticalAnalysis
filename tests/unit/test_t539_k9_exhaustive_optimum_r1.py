from __future__ import annotations

import random
from fractions import Fraction

from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research import t539_k9_exhaustive_optimum_r1 as k9


def _probability(structure: k9.Structure) -> Fraction:
    return Fraction(k9.DRAWS - k9.losing_draws(structure), k9.DRAWS)


def test_every_class_matches_the_exact_evaluator() -> None:
    structures = k9.enumerate_structures()
    assert len(structures) == 703
    assert len({k9.canonical_form(s) for s in structures}) == len(structures)
    for structure in structures:
        tickets = k9.realize(structure)
        assert sorted({n for ticket in tickets for n in ticket}) == list(range(1, 40))
        assert k9.canonical_form(k9.structure_of(tickets)) == k9.canonical_form(structure)
        assert exact_t539_success_probability(tickets) == _probability(structure)


def test_random_structures_fall_in_an_enumerated_class() -> None:
    forms = {k9.canonical_form(s) for s in k9.enumerate_structures()}
    rng = random.Random(20261213)
    checked = 0
    while checked < 400:
        masks: list[int] = []
        while sum(m.bit_count() - 1 for m in masks) < k9.EXTRA_COPIES:
            room = k9.EXTRA_COPIES - sum(m.bit_count() - 1 for m in masks)
            size = rng.randint(2, room + 1)
            masks.append(sum(1 << t for t in rng.sample(range(k9.TICKET_COUNT), size)))
        loads = [sum(1 for m in masks if m >> t & 1) for t in range(k9.TICKET_COUNT)]
        if max(loads) > k9.PICK:
            continue
        assert k9.canonical_form(tuple(masks)) in forms
        checked += 1


def test_catalog_layout_is_the_unique_optimum() -> None:
    catalog = best_known_t539(k9.TICKET_COUNT)
    assert catalog is not None
    lost = min(k9.losing_draws(s) for s in k9.enumerate_structures())
    assert lost == 125025
    assert catalog.probability == Fraction(150244, 191919) == Fraction(k9.DRAWS - lost, k9.DRAWS)
    structure = k9.structure_of(catalog.tickets)
    assert k9.losing_draws(structure) == lost
    assert k9.losing_draws_by_enumeration(catalog.tickets) == lost
    assert sum(k9.losing_draws(s) == lost for s in k9.enumerate_structures()) == 1


def test_certificate_matches_a_fresh_recomputation() -> None:
    assert k9.check_certificate() == []
    payload = k9.certificate_payload()
    bound = payload["chained_upper_bound_r1"]
    assert bound["upper_bound_outcomes"] == 497541
    assert bound["slack_over_optimum_outcomes"] == 497541 - 450732
