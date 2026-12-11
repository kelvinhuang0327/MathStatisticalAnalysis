from __future__ import annotations

import json
import random
from fractions import Fraction
from pathlib import Path

import pytest

from lottolab.application.other_lottery_layout_search import (
    disjoint_power,
    disjoint_t539,
    search_t539,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.research import other_lottery_bounds_r1 as bounds


def test_single_and_pair_counts_match_exact_evaluators() -> None:
    assert Fraction(bounds.T539.single, bounds.T539_OUTCOMES) == exact_t539_success_probability(
        disjoint_t539(1)
    )
    pair = exact_t539_success_probability(disjoint_t539(2)) * bounds.T539_OUTCOMES
    assert pair == 2 * bounds.T539.single - bounds.T539.disjoint_pair
    assert exact_power_success(disjoint_power(1)) * bounds.POWER_OUTCOMES == bounds.POWER.single
    pair = exact_power_success(disjoint_power(2)) * bounds.POWER_OUTCOMES
    assert pair == 2 * bounds.POWER.single - bounds.POWER.disjoint_pair


@pytest.mark.parametrize("ticket_count", range(1, 8))
def test_t539_disjoint_optimum_matches_exact(ticket_count: int) -> None:
    exact = exact_t539_success_probability(disjoint_t539(ticket_count))
    assert exact * bounds.T539_OUTCOMES == bounds.disjoint_optimum(bounds.T539, ticket_count)


@pytest.mark.parametrize("ticket_count", range(1, 7))
def test_power_disjoint_optimum_matches_exact(ticket_count: int) -> None:
    exact = exact_power_success(disjoint_power(ticket_count))
    assert exact * bounds.POWER_OUTCOMES == bounds.disjoint_optimum(bounds.POWER, ticket_count)


def test_random_overlapping_portfolios_never_beat_disjoint() -> None:
    rng = random.Random(5)
    for ticket_count in (3, 5, 7):
        optimum = bounds.disjoint_optimum(bounds.T539, ticket_count)
        for _ in range(20):
            tickets = [tuple(sorted(rng.sample(range(1, 40), 5))) for _ in range(ticket_count)]
            value = exact_t539_success_probability(tickets) * bounds.T539_OUTCOMES
            assert value <= optimum
    for ticket_count in (3, 6):
        optimum = bounds.disjoint_optimum(bounds.POWER, ticket_count)
        for _ in range(20):
            tickets = [
                (tuple(sorted(rng.sample(range(1, 39), 6))), rng.randint(1, 8))
                for _ in range(ticket_count)
            ]
            assert exact_power_success(tickets) * bounds.POWER_OUTCOMES <= optimum


def test_local_search_does_not_beat_proven_optimum() -> None:
    result = search_t539(5, seed=1, max_evaluations=400)
    assert result.probability * bounds.T539_OUTCOMES <= bounds.disjoint_optimum(bounds.T539, 5)


def test_k_max_values() -> None:
    assert [bounds.t539_k_max(k) for k in range(8, 12)] == [3, 5, 8, 10]
    assert [bounds.power_k_max(k) for k in range(7, 10)] == [4, 6, 8]


def test_bounds_chain_and_exceed_best_known() -> None:
    payload = bounds.certificate_payload()
    t539 = payload["games"]["DAILY_539"]["upper_bounds"]
    power = payload["games"]["POWER_LOTTO"]["upper_bounds"]
    assert [row["ticket_count"] for row in t539] == [8, 9, 10]
    assert [row["ticket_count"] for row in power] == [7, 8, 9]
    for row in [*t539, *power]:
        assert row["gap_outcomes"] >= 0
    assert t539[0]["upper_bound_outcomes"] == 444_844
    assert power[0]["upper_bound_outcomes"] == 16_326_202


def test_optimum_outside_proven_range_raises() -> None:
    with pytest.raises(ValueError, match="proven for"):
        bounds.disjoint_optimum(bounds.T539, 8)
    with pytest.raises(ValueError, match="proven for"):
        bounds.disjoint_optimum(bounds.POWER, 7)


def test_certificate_checks_and_detects_tampering(tmp_path: Path) -> None:
    assert bounds.check_certificate() == []
    stored = json.loads(bounds.CERTIFICATE_PATH.read_text(encoding="utf-8"))
    stored["payload"]["games"]["DAILY_539"]["proven_optima"][0]["optimum_outcomes"] += 1
    path = tmp_path / "certificate.json"
    path.write_text(json.dumps(stored), encoding="utf-8")
    problems = bounds.check_certificate(path)
    assert "payload_sha256 does not match the payload" in problems
    assert "games differs from a fresh recomputation" in problems


def test_main_check(capsys: pytest.CaptureFixture[str]) -> None:
    assert bounds.main(["--check"]) == 0
    out = capsys.readouterr().out
    assert "DAILY_539: optimum proven for K<=7 (K=7: 68.4745%)" in out
    assert out.strip().endswith("OK")
