"""Decision table rows, pinned Big Lotto values and certified ceilings."""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    best_known_layout,
    exact_win_probability,
)
from lottolab.application.biglotto_searched_layouts_r3 import (
    BIG_LOTTO_LAYOUTS_R3,
)
from lottolab.application.biglotto_searched_layouts_r3 import (
    current_best_big_lotto as current_best_big_lotto_r3,
)
from lottolab.application.biglotto_searched_layouts_r4 import (
    BIG_LOTTO_LAYOUTS_R4,
    current_best_big_lotto,
)
from lottolab.application.layout_decision_table import (
    BIG_LOTTO_BEST_OUTCOMES,
    DECISION_TICKET_COUNTS,
    layout_decision_table,
)
from lottolab.application.layout_win_probability import (
    CERTIFIED_OTHER_CEILINGS,
    LOTTERIES,
    layout_win_probability,
)
from lottolab.application.other_lottery_layout_search import best_known_power
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.power_lotto_searched_layouts_r2 import (
    POWER_LAYOUTS_R2,
    current_best_power,
)
from lottolab.application.power_lotto_searched_layouts_r3 import POWER_LAYOUTS_R3
from lottolab.application.power_lotto_searched_layouts_r5 import POWER_LAYOUTS_R5
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.application.t539_searched_layouts_r4 import (
    SEARCHED_T539_LAYOUTS_R4,
    current_best_t539,
)
from lottolab.research.b649_k1_k8_global_optimality import OFFICIAL_ANY_PRIZE_DENOMINATOR
from lottolab.research.p638_k10_k20_layout_search_r2 import quota_bound
from lottolab.research.t539_k11_k20_certificate import upper_bound

DOCS = Path(__file__).resolve().parents[2] / "docs/research"
DAILY_CEILINGS = "../certificates/t539-k11-k20-density-ceilings.json"
SHAPES = {"BIG_LOTTO": (6, 49, None), "DAILY_539": (5, 39, None), "POWER_LOTTO": (6, 38, 8)}


def _report(name: str) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads((DOCS / name).read_text(encoding="utf-8")))


@pytest.mark.parametrize("lottery", LOTTERIES)
def test_every_ticket_count_has_a_complete_row(lottery: str) -> None:
    rows = layout_decision_table(lottery)  # type: ignore[arg-type]
    assert list(DECISION_TICKET_COUNTS) == list(range(1, 26))
    expected_counts = range(1, 55) if lottery == "BIG_LOTTO" else DECISION_TICKET_COUNTS
    assert [row.ticket_count for row in rows] == list(expected_counts)
    size, highest, special_max = SHAPES[lottery]
    previous = Fraction(0)
    for row in rows:
        assert len(row.tickets) == len(set(row.tickets)) == row.ticket_count
        for ticket in row.tickets:
            assert len(ticket.main_numbers) == len(set(ticket.main_numbers)) == size
            assert all(1 <= number <= highest for number in ticket.main_numbers)
            if special_max is None:
                assert ticket.special_number is None
            else:
                assert ticket.special_number is not None
                assert 1 <= ticket.special_number <= special_max
        assert row.best_known >= previous
        assert row.structural_gain == row.best_known - row.random
        assert row.structural_gain == 0 if row.ticket_count == 1 else row.structural_gain > 0
        if row.ceiling is None:
            assert row.ceiling_kind is None and row.gap is None
        else:
            assert row.gap is not None and row.gap >= 0
            assert (row.gap == 0) == (row.ceiling_kind == "PROVEN_OPTIMUM")
        previous = row.best_known


def test_539_and_power_rows_score_their_own_tickets() -> None:
    for row in layout_decision_table("DAILY_539"):
        tickets = tuple(ticket.main_numbers for ticket in row.tickets)
        assert exact_t539_success_probability(tickets) == row.best_known
    for row in layout_decision_table("POWER_LOTTO"):
        pairs = [(ticket.main_numbers, ticket.special_number or 0) for ticket in row.tickets]
        assert exact_power_success(pairs) == row.best_known


def test_539_r4_rows_use_exact_current_best_and_stay_under_their_ceilings() -> None:
    rows = {row.ticket_count: row for row in layout_decision_table("DAILY_539")}
    assert set(SEARCHED_T539_LAYOUTS_R4) == set(range(11, 21))
    for ticket_count in range(11, 21):
        row = rows[ticket_count]
        current = current_best_t539(ticket_count)
        assert current is not None
        assert row.best_known == current.probability
        assert row.best_known == exact_t539_success_probability(
            tuple(ticket.main_numbers for ticket in row.tickets)
        )
        if row.ceiling is not None:
            assert row.ceiling >= row.best_known


@pytest.mark.parametrize("ticket_count", range(1, 21))
def test_pinned_big_lotto_values_match_the_catalog(ticket_count: int) -> None:
    choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
    assert choice is not None
    source, outcomes = BIG_LOTTO_BEST_OUTCOMES[ticket_count]
    assert choice.source == source
    assert choice.probability == Fraction(outcomes, OFFICIAL_ANY_PRIZE_DENOMINATOR)
    row = layout_decision_table("BIG_LOTTO")[ticket_count - 1]
    assert tuple(ticket.main_numbers for ticket in row.tickets) == choice.tickets


def test_big_lotto_extended_rows_use_current_best_layouts() -> None:
    rows = {row.ticket_count: row for row in layout_decision_table("BIG_LOTTO")}
    comparisons = _report("../certificates/biglotto-k21-k54-exact-search-r4.json")["comparisons"]
    assert set(BIG_LOTTO_BEST_OUTCOMES) == set(range(1, 55))
    assert set(comparisons) == {str(k) for k in range(21, 55)}
    for ticket_count in range(21, 55):
        baseline = current_best_big_lotto_r3(ticket_count)
        comparison = comparisons[str(ticket_count)]
        assert baseline is not None
        assert baseline.probability == Fraction(comparison["baseline_probability"])
        current = current_best_big_lotto(ticket_count)
        assert current is not None
        assert current.probability == Fraction(comparison["new_probability"])
        assert current.probability >= baseline.probability
        row = rows[ticket_count]
        source, outcomes = BIG_LOTTO_BEST_OUTCOMES[ticket_count]
        assert current.source == source
        assert current.probability == Fraction(outcomes, OFFICIAL_ANY_PRIZE_DENOMINATOR)
        assert row.best_known == current.probability
        assert row.source == current.source
        assert tuple(ticket.main_numbers for ticket in row.tickets) == current.tickets
        assert row.ceiling is None or row.best_known <= row.ceiling


def test_big_lotto_r4_layouts_match_exact_search_certificate() -> None:
    report = _report("../certificates/biglotto-k21-k54-exact-search-r4.json")
    comparisons = report["comparisons"]
    layouts = report["layouts"]
    assert set(comparisons) == {str(ticket_count) for ticket_count in range(21, 55)}
    assert set(layouts) == {str(ticket_count) for ticket_count in BIG_LOTTO_LAYOUTS_R4}
    previous_probability = Fraction(0)
    trial_minimum_percent = {
        22: Decimal("55.9590"),
        23: Decimal("57.8477"),
        26: Decimal("63.0135"),
        33: Decimal("73.2301"),
        35: Decimal("75.5657"),
        38: Decimal("78.9709"),
        40: Decimal("81.1150"),
        44: Decimal("84.7428"),
        48: Decimal("87.9972"),
        54: Decimal("91.8762"),
    }
    for ticket_count in range(21, 55):
        comparison = comparisons[str(ticket_count)]
        baseline = current_best_big_lotto_r3(ticket_count)
        current = current_best_big_lotto(ticket_count)
        assert baseline is not None and current is not None
        new_probability = Fraction(comparison["new_probability"])
        assert new_probability == current.probability
        assert new_probability >= baseline.probability
        assert new_probability >= previous_probability
        previous_probability = new_probability
        assert comparison["repo_exact_losing_sets"] == comparison["new_losing_sets"]
        assert comparison["c_exact_losing_sets"] == comparison["new_losing_sets"]
        if ticket_count in trial_minimum_percent:
            displayed_percent = (
                Decimal(new_probability.numerator * 100) / Decimal(new_probability.denominator)
            ).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            assert displayed_percent >= trial_minimum_percent[ticket_count]
        candidate = BIG_LOTTO_LAYOUTS_R4.get(ticket_count)
        if new_probability > baseline.probability:
            assert candidate is not None
            tickets, probability = candidate
            record = layouts[str(ticket_count)]
            assert tickets == tuple(tuple(ticket) for ticket in record["tickets"])
            assert probability == Fraction(record["probability"]) == new_probability
            assert exact_win_probability(tickets, OFFICIAL_ANY_PRIZE) == new_probability
        else:
            assert candidate is None


def test_big_lotto_r3_layouts_match_their_exact_certificates() -> None:
    certificate_path = (
        Path(__file__).resolve().parents[2]
        / "docs/certificates/biglotto-k21-k54-anneal-layouts.json"
    )
    certificate = json.loads(certificate_path.read_text(encoding="utf-8"))
    assert set(certificate["layouts"]) == {str(k) for k in BIG_LOTTO_LAYOUTS_R3}
    for ticket_count, (tickets, probability) in BIG_LOTTO_LAYOUTS_R3.items():
        report = certificate["layouts"][str(ticket_count)]
        assert tickets == tuple(tuple(ticket) for ticket in report["tickets"])
        assert probability == Fraction(report["probability"])
        assert probability == exact_win_probability(tickets, OFFICIAL_ANY_PRIZE)
        assert report["seven_set_losing_outcomes"] == 85_900_584 - int(probability * 85_900_584)
        assert report["losing_outcomes"] == OFFICIAL_ANY_PRIZE_DENOMINATOR - int(
            probability * OFFICIAL_ANY_PRIZE_DENOMINATOR
        )


def test_power_k11_k20_layouts_are_the_merged_r2_search_results() -> None:
    results = {row["K"]: row for row in _report("p638-k10-k20-layout-search-r2.json")["results"]}
    assert set(POWER_LAYOUTS_R2) == set(range(11, 21))
    for ticket_count, (tickets, probability) in POWER_LAYOUTS_R2.items():
        row = results[ticket_count]
        assert row["status"] == "IMPROVED"
        recorded = tuple((tuple(item["zone1"]), item["zone2"]) for item in row["tickets"])
        assert tickets == recorded
        assert probability == Fraction(row["p_layout"]) == exact_power_success(tickets)
        best = layout_win_probability("POWER_LOTTO", ticket_count).best_known
        current = current_best_power(ticket_count)
        assert best is not None and current is not None
        assert best == current.probability >= probability


def test_power_r3_layouts_match_the_anneal_certificate() -> None:
    report = _report("matrix-native-results/p638-k10-k20-anneal-search-r3.json")
    rows = {row["K"]: row for row in report["results"]}
    assert set(POWER_LAYOUTS_R3) == set(report["improved_k"])
    for ticket_count, (tickets, probability) in POWER_LAYOUTS_R3.items():
        row = rows[ticket_count]
        assert row["status"] == "IMPROVED"
        assert row["proven_optimal"] is False
        recorded = tuple((tuple(item["zone1"]), item["zone2"]) for item in row["tickets"])
        assert tickets == recorded
        assert probability == Fraction(row["probability"]) == exact_power_success(tickets)
        superseded = POWER_LAYOUTS_R5.get(ticket_count)  # PWS2 search
        expected = probability if superseded is None else superseded[1]
        assert layout_win_probability("POWER_LOTTO", ticket_count).best_known == expected
        assert expected >= probability


def test_registered_reference_layouts_do_not_change() -> None:
    # The registered fixed K6-K12 reference strategies replay best_known_power's tickets.
    k11, k12 = best_known_power(11), best_known_power(12)
    assert k11 is not None and k11.probability == Fraction(459875, 525844)
    assert k12 is not None and k12.probability == Fraction(1804955, 2007768)
    assert best_known_power(13) is None
    for ticket_count in range(1, 11):
        assert current_best_power(ticket_count) == best_known_power(ticket_count)


def test_new_ceilings_match_the_certificates_and_their_derivations() -> None:
    daily = {row["k"]: row for row in _report(DAILY_CEILINGS)["results"]}
    power = {row["K"]: row for row in _report("p638-k10-k20-layout-search-r2.json")["results"]}
    k11 = _report("../certificates/t539-k11-optimality.json")
    assert Fraction(k11["optimum_probability"]) < Fraction(daily[11]["upper_bound_exact"])
    expected_k11 = (Fraction(k11["optimum_probability"]), "PROVEN_OPTIMUM")
    assert CERTIFIED_OTHER_CEILINGS.get(("DAILY_539", 11)) == expected_k11
    for ticket_count in range(12, 21):
        bound = Fraction(daily[ticket_count]["upper_bound_exact"])
        assert bound <= Fraction(upper_bound(ticket_count)[0], 575_757)
        expected = (bound, "UPPER_BOUND")
        assert CERTIFIED_OTHER_CEILINGS.get(("DAILY_539", ticket_count)) == expected
    zones = {
        row["ticket_count"]: Fraction(row["upper_bound_probability"])
        for row in _report("matrix-native-results/p638-k10-k15-zone-ceilings-r1.json")["results"]
    }
    for ticket_count in range(10, 21):
        bound = Fraction(power[ticket_count]["proven_upper_bound"])
        assert bound == quota_bound(ticket_count)
        if ticket_count in zones:  # K10-K15 are tightened by the zone ceilings
            assert zones[ticket_count] < bound
            bound = zones[ticket_count]
        expected = None if bound == 1 else (bound, "UPPER_BOUND")
        assert CERTIFIED_OTHER_CEILINGS.get(("POWER_LOTTO", ticket_count)) == expected


def test_unknown_lottery_is_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported lottery"):
        layout_decision_table("KENO")  # type: ignore[arg-type]


def test_big_lotto_table_does_not_enumerate_best_layouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lottolab.application import layout_win_probability as probability_module

    def fail_if_enumerated(ticket_count: int) -> object:
        raise AssertionError(f"unexpected best-layout enumeration for {ticket_count} tickets")

    monkeypatch.setattr(probability_module, "current_best_big_lotto", fail_if_enumerated)
    assert len(layout_decision_table("BIG_LOTTO")) == 54
