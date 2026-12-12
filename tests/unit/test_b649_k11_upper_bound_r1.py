"""K=11 upper bound: closed form, certificate, and small-instance checks."""

from __future__ import annotations

import itertools
import json
from math import comb
from pathlib import Path

import pytest

from lottolab.application.biglotto_layout_catalog import best_known_layout
from lottolab.research import b649_k11_upper_bound_r1 as bound_module
from lottolab.research.b649_k1_k8_global_optimality import (
    OFFICIAL_ANY_PRIZE_DENOMINATOR,
    OFFICIAL_ANY_PRIZE_DISJOINT_PAIR_OUTCOMES,
    OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
)
from lottolab.research.b649_k11_upper_bound_r1 import (
    BIG_LOTTO_ANY_PRIZE,
    K10_OPTIMUM_OUTCOMES,
    K11_BEST_KNOWN_PROBABILITY,
    Instance,
    brute_force_optimum,
    certificate_payload,
    check_certificate,
    coverage,
    cp_sat_optimum,
    k11_bound_outcomes,
    max_cover_multiplicity,
    removal_upper_bound,
)

SMALL = (
    Instance(pool=7, ticket_size=3, outcome_size=3, threshold=2),
    Instance(pool=8, ticket_size=3, outcome_size=4, threshold=2),
    Instance(pool=7, ticket_size=3, outcome_size=4, threshold=3),
)


def test_k11_bound_matches_closed_form() -> None:
    assert max_cover_multiplicity(BIG_LOTTO_ANY_PRIZE, 11) == 8
    bound = k11_bound_outcomes()
    rhs = 77 * K10_OPTIMUM_OUTCOMES - 11 * OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES
    assert 69 * bound <= rhs < 69 * (bound + 1)
    assert bound == 193_824_477


def test_k11_bound_sits_above_best_known_and_below_simple_bounds() -> None:
    payload = certificate_payload()
    best = payload["best_known_outcomes"]
    assert best == 191_284_450
    assert payload["upper_bound_outcomes"] > best
    simple = payload["previous_simple_bounds_outcomes"]
    assert payload["upper_bound_outcomes"] < min(simple.values())


def test_catalog_improves_on_the_k11_certificate_incumbent() -> None:
    choice = best_known_layout(11, "OFFICIAL_ANY_PRIZE")
    assert choice is not None
    assert choice.probability > K11_BEST_KNOWN_PROBABILITY
    assert choice.probability * OFFICIAL_ANY_PRIZE_DENOMINATOR <= k11_bound_outcomes()
    assert (K11_BEST_KNOWN_PROBABILITY * OFFICIAL_ANY_PRIZE_DENOMINATOR).denominator == 1


def test_stored_certificate_checks() -> None:
    assert check_certificate() == []


def test_certificate_check_reports_an_edited_bound(tmp_path: Path) -> None:
    stored = json.loads(bound_module.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    stored["payload"]["upper_bound_outcomes"] += 1
    edited = tmp_path / "edited.json"
    edited.write_text(json.dumps(stored), encoding="utf-8")
    problems = check_certificate(edited)
    assert "payload_sha256 does not match the payload" in problems
    assert "upper_bound_outcomes differs from a fresh recomputation" in problems


def test_bound_holds_for_proven_big_lotto_optima() -> None:
    single = OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES
    pair = OFFICIAL_ANY_PRIZE_DISJOINT_PAIR_OUTCOMES
    optimum = {k: k * single - comb(k, 2) * pair for k in range(1, 9)}
    optimum[9] = 161_337_120
    optimum[10] = K10_OPTIMUM_OUTCOMES
    for k in range(2, 11):
        k_max = max_cover_multiplicity(BIG_LOTTO_ANY_PRIZE, k)
        assert removal_upper_bound(k, optimum[k - 1], single, k_max) >= optimum[k]


@pytest.mark.parametrize("instance", SMALL)
def test_cp_sat_matches_brute_force(instance: Instance) -> None:
    for k in (1, 2, 3):
        assert cp_sat_optimum(instance, k) == brute_force_optimum(instance, k)


@pytest.mark.parametrize("instance", SMALL)
def test_removal_bound_never_cuts_below_the_true_optimum(instance: Instance) -> None:
    single = coverage(instance, [tuple(range(1, instance.ticket_size + 1))])
    optimum = {k: brute_force_optimum(instance, k) for k in range(1, 5)}
    assert optimum[1] == single
    for k in range(2, 5):
        k_max = max_cover_multiplicity(instance, k)
        assert removal_upper_bound(k, optimum[k - 1], single, k_max) >= optimum[k]


def test_full_support_portfolios_respect_k_max() -> None:
    instance = Instance(pool=7, ticket_size=3, outcome_size=4, threshold=2)
    k = 3
    k_max = max_cover_multiplicity(instance, k)
    assert k_max == 3
    tickets = list(itertools.combinations(range(1, 8), 3))
    outcomes = [frozenset(o) for o in itertools.combinations(range(1, 8), 4)]
    seen = 0
    for portfolio in itertools.combinations(tickets, k):
        if len(set(itertools.chain.from_iterable(portfolio))) != instance.pool:
            continue
        seen += 1
        for outcome in outcomes:
            winners = sum(len(outcome & set(ticket)) >= instance.threshold for ticket in portfolio)
            assert winners <= k_max
    assert seen > 0


def test_main_check_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    assert bound_module.main(["--check"]) == 0
    assert "OK" in capsys.readouterr().out
