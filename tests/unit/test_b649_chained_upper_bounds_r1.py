from __future__ import annotations

import itertools
import json
from fractions import Fraction
from pathlib import Path

import pytest

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, best_known_layout
from lottolab.research import b649_chained_upper_bounds_r1 as chain
from lottolab.research.b649_k1_k8_global_optimality import (
    OFFICIAL_ANY_PRIZE_DENOMINATOR,
    OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
)
from lottolab.research.b649_k11_upper_bound_r1 import k11_bound_outcomes


def test_first_step_matches_k11_certificate() -> None:
    first = chain.chained_bounds(11)[0]
    assert first.ticket_count == 11
    assert first.bound_outcomes == k11_bound_outcomes() == 193_824_477
    assert first.binding == "removal_kmax"


def test_k12_and_k13_closed_forms() -> None:
    steps = {step.ticket_count: step for step in chain.chained_bounds(13)}
    assert steps[12].k_max == 10
    assert steps[12].bound_outcomes == (
        12 * 9 * 193_824_477 - 12 * OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES
    ) // (11 * 9 - 1)
    assert steps[12].bound_outcomes == 211_323_534
    assert steps[13].bound_outcomes == 228_834_478
    assert steps[13].binding == "removal_kmax"


def test_cap_stops_binding_from_k14() -> None:
    steps = chain.chained_bounds(40)
    assert all(step.binding == "removal_kmax" for step in steps)
    assert next(step.ticket_count for step in steps if step.k_max == step.ticket_count) == 14
    increments = [b.bound_outcomes - a.bound_outcomes for a, b in itertools.pairwise(steps)]
    assert set(increments[3:]) == {17_518_587}
    assert all(delta < OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES for delta in increments)


def test_bounds_increase_and_stay_below_total() -> None:
    steps = chain.chained_bounds(10_000)
    values = [step.bound_outcomes for step in steps]
    assert values == sorted(values)
    assert values[-1] < OFFICIAL_ANY_PRIZE_DENOMINATOR
    assert chain.last_useful_ticket_count() == steps[-1].ticket_count == 34


def test_every_best_known_is_below_its_bound() -> None:
    bounds = {step.ticket_count: step.bound_outcomes for step in chain.chained_bounds(34)}
    for ticket_count, probability in chain.BEST_KNOWN_PROBABILITY.items():
        assert probability * OFFICIAL_ANY_PRIZE_DENOMINATOR <= bounds[ticket_count]


@pytest.mark.parametrize("ticket_count", sorted(chain.BEST_KNOWN_PROBABILITY))
def test_catalog_against_frozen_certificate_incumbents(ticket_count: int) -> None:
    choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
    assert choice is not None
    incumbent = chain.BEST_KNOWN_PROBABILITY[ticket_count]
    if ticket_count == 20:
        assert choice.probability == incumbent
    else:
        assert choice.probability > incumbent
    bound = chain.chained_bounds(ticket_count)[-1]
    assert choice.probability * OFFICIAL_ANY_PRIZE_DENOMINATOR <= bound.bound_outcomes


def test_step_bounds_rejects_single_ticket() -> None:
    with pytest.raises(ValueError):
        chain.step_bounds(1, 0, 1)


def test_certificate_checks() -> None:
    assert chain.check_certificate() == []
    stored = json.loads(chain.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    rows = stored["payload"]["rows"]
    assert rows[1]["upper_bound_probability"] == str(
        Fraction(211_323_534, OFFICIAL_ANY_PRIZE_DENOMINATOR)
    )
    assert stored["payload"]["first_uncapped_ticket_count"] == 14


def test_tampered_certificate_fails(tmp_path: Path) -> None:
    stored = json.loads(chain.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    stored["payload"]["rows"][0]["upper_bound_outcomes"] += 1
    path = tmp_path / "certificate.json"
    path.write_text(json.dumps(stored), encoding="utf-8")
    problems = chain.check_certificate(path)
    assert "payload_sha256 does not match the payload" in problems
    assert "rows differs from a fresh recomputation" in problems


def test_main_check(capsys: pytest.CaptureFixture[str]) -> None:
    assert chain.main(["--check"]) == 0
    out = capsys.readouterr().out
    assert "K=12 bound 35.1442%" in out
    assert out.strip().endswith("OK")
