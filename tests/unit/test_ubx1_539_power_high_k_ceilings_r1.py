from __future__ import annotations

import copy
import json
from fractions import Fraction
from functools import cache
from math import comb
from typing import Any

import pytest
from tools import msa_check_ubx1_high_k_ceilings as independent

from lottolab.research.ubx1_539_power_high_k_ceilings_r1 import (
    COUNTS,
    DESTINATION,
    OUTCOMES,
    check_certificate,
)


def _stored() -> dict[str, Any]:
    return json.loads(DESTINATION.read_text(encoding="utf-8"))


@cache
def _draws() -> dict[str, independent.Masks]:
    return {"DAILY_539": independent.all_draws(39, 5), "POWER_LOTTO": independent.all_draws(38, 6)}


def test_certificate_recomputes_from_the_stored_layouts() -> None:
    assert check_certificate() == []


def test_certificate_covers_the_requested_counts_without_draw_data() -> None:
    stored = _stored()
    assert stored["draw_data_used"] is False
    assert stored["outcomes"] == OUTCOMES
    keys = [(row["lottery"], row["ticket_count"]) for row in stored["results"]]
    assert keys == [(lottery, k) for lottery, counts in COUNTS.items() for k in counts]


def test_best_known_never_exceeds_the_ceiling() -> None:
    for row in _stored()["results"]:
        best = Fraction(row["best_known_probability"])
        ceiling = Fraction(row["ceiling_probability"])
        assert best <= ceiling <= 1
        if row["ceiling_status"] != "not_finished_time_limit":
            assert row["method_cpu_seconds"] <= _stored()["cpu_budget_seconds_per_k"]


def test_539_k23_k24_optimum_is_attained() -> None:
    rows = {(r["lottery"], r["ticket_count"]): r for r in _stored()["results"]}
    for k in (23, 24):
        row = rows["DAILY_539", k]
        assert row["ceiling_status"] == "optimum_attained"
        assert independent.losing_539(_draws()["DAILY_539"], row["tickets"]) == 0


@pytest.mark.parametrize("index", range(13))
def test_independent_verifier_accepts_every_row(index: int) -> None:
    row = _stored()["results"][index]
    assert independent.check_row(row, _draws()) == []


def test_independent_verifier_rejects_a_tampered_row() -> None:
    row = copy.deepcopy(_stored()["results"][4])
    row["losing_outcomes_floor"] = row["best_known_losing_outcomes"] + 1
    assert "best known above ceiling" in independent.check_row(row, _draws())
    row = copy.deepcopy(_stored()["results"][0])
    row["tickets"][0][0] = 2 if row["tickets"][0][0] != 2 else 3
    assert "tickets" in independent.check_row(row, _draws())


def test_brute_force_counts_agree_on_a_small_layout() -> None:
    tickets_539 = [[1, 2, 3, 4, 5]]
    lost = independent.losing_539(_draws()["DAILY_539"], tickets_539)
    won = sum(comb(5, j) * comb(34, 5 - j) for j in range(2, 6))
    assert lost == OUTCOMES["DAILY_539"] - won
