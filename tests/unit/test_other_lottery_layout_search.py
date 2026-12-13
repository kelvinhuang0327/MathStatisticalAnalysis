"""P10: disjoint layouts, local search and best-known table for 539 / Power Lotto."""

from __future__ import annotations

import json
from fractions import Fraction

import pytest
from tools import msa_other_lottery_layout_search as tool

from lottolab.application.layout_win_probability import layout_win_probability
from lottolab.application.other_lottery_layout_search import (
    best_known_power,
    best_known_t539,
    disjoint_power,
    disjoint_t539,
    search_power,
    search_t539,
)
from lottolab.application.other_lottery_searched_layouts import (
    SEARCHED_POWER_LAYOUTS,
    SEARCHED_T539_LAYOUTS,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability

T539_SINGLE = exact_t539_success_probability([(1, 2, 3, 4, 5)])
POWER_SINGLE = exact_power_success([((1, 2, 3, 4, 5, 6), 1)])


def _random(single: Fraction, ticket_count: int) -> Fraction:
    return 1 - (1 - single) ** ticket_count


@pytest.mark.parametrize(
    ("ticket_count", "expected", "percent"),
    [
        (3, Fraction(62521, 191919), "32.58"),
        (5, Fraction(99035, 191919), "51.60"),
        (7, Fraction(56321, 82251), "68.47"),
    ],
)
def test_disjoint_539_matches_known_probabilities(
    ticket_count: int, expected: Fraction, percent: str
) -> None:
    probability = exact_t539_success_probability(disjoint_t539(ticket_count))
    assert probability == expected
    assert f"{float(probability) * 100:.2f}" == percent


def test_disjoint_layouts_are_disjoint_and_bounded() -> None:
    tickets = disjoint_t539(7)
    assert len({number for ticket in tickets for number in ticket}) == 35
    power = disjoint_power(6)
    assert len({number for numbers, _zone in power for number in numbers}) == 36
    assert {zone for _numbers, zone in power} == set(range(1, 7))
    with pytest.raises(ValueError):
        disjoint_t539(8)
    with pytest.raises(ValueError):
        disjoint_power(7)


@pytest.mark.parametrize("ticket_count", sorted(SEARCHED_T539_LAYOUTS))
def test_searched_539_layout_probability_is_exact_and_beats_baselines(ticket_count: int) -> None:
    tickets, recorded = SEARCHED_T539_LAYOUTS[ticket_count]
    assert len(tickets) == len({frozenset(ticket) for ticket in tickets}) == ticket_count
    for ticket in tickets:
        assert len(ticket) == len(set(ticket)) == 5
        assert all(1 <= number <= 39 for number in ticket)
    assert exact_t539_success_probability(tickets) == recorded
    assert layout_win_probability("DAILY_539", ticket_count).best_known == recorded
    assert recorded > _random(T539_SINGLE, ticket_count)
    assert recorded >= exact_t539_success_probability(disjoint_t539(7))


@pytest.mark.parametrize("ticket_count", sorted(SEARCHED_POWER_LAYOUTS))
def test_searched_power_layout_probability_is_exact_and_beats_baselines(
    ticket_count: int,
) -> None:
    tickets, recorded = SEARCHED_POWER_LAYOUTS[ticket_count]
    assert len(tickets) == ticket_count
    for numbers, zone in tickets:
        assert len(numbers) == len(set(numbers)) == 6
        assert all(1 <= number <= 38 for number in numbers)
        assert 1 <= zone <= 8
    assert exact_power_success(tickets) == recorded
    assert recorded > _random(POWER_SINGLE, ticket_count)
    assert recorded >= exact_power_success(disjoint_power(6))


def test_539_k9_improves_on_the_previous_layout() -> None:
    tickets, recorded = SEARCHED_T539_LAYOUTS[9]
    assert len(tickets) == len(set(tickets)) == 9
    assert exact_t539_success_probability(tickets) == recorded == Fraction(150244, 191919)
    assert recorded > Fraction(50080, 63973)


def test_power_k9_improves_on_the_previous_layout() -> None:
    tickets, recorded = SEARCHED_POWER_LAYOUTS[9]
    assert len(tickets) == len(set(tickets)) == 9
    assert exact_power_success(tickets) == recorded == Fraction(1292633, 1577532)
    assert recorded > Fraction(6031381, 7361816)
    assert layout_win_probability("POWER_LOTTO", 9).best_known == recorded


def test_best_known_tables_rise_with_ticket_count_and_beat_random() -> None:
    assert set(SEARCHED_T539_LAYOUTS) == set(range(8, 21))
    previous = Fraction(0)
    for ticket_count in range(1, max(SEARCHED_T539_LAYOUTS) + 1):
        best = best_known_t539(ticket_count)
        assert best is not None
        assert best.probability > previous
        assert best.probability >= _random(T539_SINGLE, ticket_count)
        previous = best.probability
    previous = Fraction(0)
    for ticket_count in range(1, 13):
        best = best_known_power(ticket_count)
        if best is None:
            continue
        assert best.probability >= previous
        assert best.probability >= _random(POWER_SINGLE, ticket_count)
        previous = best.probability


def test_best_known_prefers_disjoint_up_to_seven_then_search_or_stored() -> None:
    sources: list[str] = []
    for ticket_count in (1, 6, 8, 10):
        best = best_known_t539(ticket_count)
        assert best is not None
        sources.append(best.source)
    assert sources == ["disjoint", "disjoint", "search", "stored"]
    power_eight = best_known_power(8)
    assert power_eight is not None and power_eight.source == "search"


def test_local_search_only_accepts_improvements_and_is_reproducible() -> None:
    first = search_t539(3, seed=1, max_evaluations=400)
    again = search_t539(3, seed=1, max_evaluations=400)
    assert first == again
    assert first.probability >= first.start_probability
    assert exact_t539_success_probability(first.tickets) == first.probability
    power = search_power(2, seed=1, max_evaluations=120)
    assert power.probability >= power.start_probability
    assert exact_power_success(power.tickets) == power.probability


def test_tool_best_known_rows_and_search_output(capsys: pytest.CaptureFixture[str]) -> None:
    rows = tool.best_known_rows("DAILY_539", 8)
    assert [row["ticket_count"] for row in rows] == list(range(1, 9))
    assert rows[6]["best_known_percent"] == 68.4745
    assert all(float(str(row["gain_points"])) >= 0 for row in rows)
    argv = ["--lottery", "DAILY_539", "--tickets", "2", "--seeds", "1", "--max-evaluations", "50"]
    assert tool.main(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ticket_count"] == 2
    assert tool.main(["--lottery", "POWER_LOTTO"]) == 2
