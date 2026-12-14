from __future__ import annotations

import itertools
import json
import random
from fractions import Fraction
from typing import Any

from lottolab.application.other_lottery_layout_search import best_known_power
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.research import p638_k7_k9_optimality_r1 as q2


def _certificate() -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(q2.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    return payload


def _brute_force_classes(ticket_count: int, target: int) -> int:
    """Compressed structures of one weight, classed by trying every ticket permutation."""
    masks = [m for m in range(1, 1 << ticket_count) if m.bit_count() >= 2]
    forms: set[tuple[int, ...]] = set()
    for size in range(1, target + 1):
        for chosen in itertools.combinations_with_replacement(masks, size):
            if sum(m.bit_count() - 1 for m in chosen) != target:
                continue
            if not q2.is_compressed(ticket_count, chosen):
                continue
            forms.add(
                min(
                    tuple(
                        sorted(
                            sum(1 << order[t] for t in range(ticket_count) if m >> t & 1)
                            for m in chosen
                        )
                    )
                    for order in itertools.permutations(range(ticket_count))
                )
            )
    return len(forms)


def test_win_rule_matches_the_official_evaluator() -> None:
    cases = q2.prize_rule_cases()
    assert len(cases) == 14
    assert [c["is_winner"] for c in cases] == [
        hits >= 3 or (hits >= 1 and zone) for hits in range(7) for zone in (False, True)
    ]
    assert cases == _certificate()["win_rule_cases"]


def test_enumeration_matches_brute_force_on_small_cases() -> None:
    for ticket_count, target in ((5, 3), (5, 4), (6, 3)):
        assert len(q2.enumerate_structures(ticket_count, target)) == _brute_force_classes(
            ticket_count, target
        )


def test_random_compressed_structures_fall_in_a_k7_class() -> None:
    forms = set(q2.enumerate_structures(7))
    rng = random.Random(20261213)
    checked = 0
    while checked < 300:
        masks: list[int] = []
        while sum(m.bit_count() - 1 for m in masks) < q2.extra_copies(7):
            room = q2.extra_copies(7) - sum(m.bit_count() - 1 for m in masks)
            size = rng.randint(2, room + 1)
            masks.append(sum(1 << t for t in rng.sample(range(7), size)))
        structure = tuple(sorted(masks))
        if not q2.is_compressed(7, structure):
            continue
        assert q2.canonical_form(7, structure) in forms
        checked += 1


def test_loss_counter_matches_the_exact_evaluator() -> None:
    rng = random.Random(7)
    for ticket_count in (7, 8, 9):
        done = 0
        while done < 3:
            masks: list[int] = []
            while sum(m.bit_count() - 1 for m in masks) < q2.extra_copies(ticket_count):
                masks.append(sum(1 << t for t in rng.sample(range(ticket_count), 2)))
            structure = tuple(sorted(masks))
            if max(q2.degrees(ticket_count, structure)) > q2.PICK:
                continue
            lost, pair = q2.best_zone_split(ticket_count, structure)
            layout = q2.realize(ticket_count, structure, pair)
            assert exact_power_success(layout) == Fraction(q2.OUTCOMES - lost, q2.OUTCOMES)
            done += 1


def test_k7_exhaustive_optimum_is_the_catalog_value() -> None:
    section = _certificate()["k7"]
    structures = q2.enumerate_structures(7)
    scores = [q2.best_zone_split(7, s)[0] for s in structures]
    assert len(structures) == section["classes"] == 22
    assert min(scores) == section["optimum_lost_outcomes"] == 6251148
    assert scores.count(min(scores)) == section["optimal_classes"] == 1
    catalog = best_known_power(7)
    assert catalog is not None
    assert (
        catalog.probability
        == Fraction(1319525, 1840454)
        == Fraction(section["optimum_probability"])
    )
    assert section["catalog_is_optimal"] is True
    assert section["gap_pp"] == "0.0000"
    assert q2.factorized_wins(catalog.tickets) == section["catalog_factorized_wins"]


def test_k8_pinned_optimum_and_catalog() -> None:
    section = _certificate()["k8"]
    structure = tuple(
        sorted(sum(1 << t for t in tickets) for tickets in section["optimum_structure_tickets"])
    )
    lost, _ = q2.best_zone_split(8, structure)
    assert lost == section["optimum_lost_outcomes"] == 4661736
    layout = q2.realize(8, structure)
    assert q2.layout_sha256(layout) == section["optimum_layout_sha256"]
    assert exact_power_success(layout) == Fraction(725988, 920227)
    catalog = best_known_power(8)
    assert catalog is not None
    assert q2.layout_sha256(catalog.tickets) == section["catalog_layout_sha256"]
    assert catalog.probability == Fraction(section["optimum_probability"])
    assert section["classes"] == 14301
    assert section["optimal_classes"] == 1
    assert section["catalog_is_optimal"] is True
    assert section["optimum_factorized_wins"] == section["catalog_factorized_wins"] == 17423712


def test_k9_bound_and_catalog() -> None:
    section = _certificate()["k9"]
    lost, pair_overlap = q2.k9_overlap_union_bound()
    assert lost == section["upper_bound_lost_outcomes_floor"] == 3447794
    assert pair_overlap == section["upper_bound_argmin_pair_overlap"]
    bound = Fraction(q2.OUTCOMES - lost, q2.OUTCOMES)
    assert bound == Fraction(1331261, 1577532) == Fraction(section["upper_bound_probability"])
    assert bound < q2.PREVIOUS_K9_BOUND
    catalog = best_known_power(9)
    assert catalog is not None
    assert q2.layout_sha256(catalog.tickets) == section["catalog_layout_sha256"]
    _, structure = q2.structure_of(catalog.tickets)
    assert q2.best_zone_split(9, structure)[0] == section["catalog_lost_outcomes"]
    assert (
        catalog.probability
        == Fraction(section["catalog_probability"])
        == Fraction(1292633, 1577532)
    )
    assert section["gap_pp"] == "2.4486"
    assert section["restricted_family"]["best_equals_catalog"] is True
