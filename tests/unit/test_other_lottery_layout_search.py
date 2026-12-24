"""P10: disjoint layouts, local search and best-known table for 539 / Power Lotto."""

from __future__ import annotations

import json
from fractions import Fraction
from typing import cast

import pytest
from tools import msa_other_lottery_layout_search as tool

from lottolab.application.layout_win_probability import (
    LayoutLottery,
    LayoutWinProbability,
    layout_win_probability,
)
from lottolab.application.other_lottery_layout_search import (
    BestKnown,
    PowerTicket,
    SearchResult,
    T539Ticket,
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
from lottolab.application.t539_searched_layouts_r4 import current_best_t539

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
    frozen = best_known_t539(ticket_count)
    current = current_best_t539(ticket_count)
    assert frozen is not None and frozen.probability == recorded
    assert current is not None and current.probability >= recorded
    assert layout_win_probability("DAILY_539", ticket_count).best_known == current.probability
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
    current_rows = tool.best_known_rows("DAILY_539", 20)
    current_20 = current_best_t539(20)
    assert current_20 is not None
    assert current_rows[-1]["best_known_percent"] == round(
        float(current_20.probability) * 100, 4
    )
    argv = ["--lottery", "DAILY_539", "--tickets", "2", "--seeds", "1", "--max-evaluations", "50"]
    assert tool.main(argv) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ticket_count"] == 2
    assert payload["stop_reason"] == "PROVEN_OPTIMUM"
    assert payload["seeds_completed"] == 0
    assert payload["evaluations"] == 0
    assert tool.main(["--lottery", "POWER_LOTTO"]) == 2


@pytest.mark.parametrize(
    ("lottery", "ticket_count", "search_name"),
    [
        ("DAILY_539", 7, "search_t539"),
        ("POWER_LOTTO", 6, "search_power"),
    ],
)
def test_existing_proven_layouts_skip_search_and_return_exact_tickets(
    lottery: LayoutLottery,
    ticket_count: int,
    search_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[object, object]] = []

    def search_spy(*args: object, **kwargs: object) -> None:
        calls.append((args, kwargs))
        pytest.fail(f"{search_name} must not run for an exactly proven optimum")

    monkeypatch.setattr(tool, search_name, search_spy)
    result = tool.run(lottery, ticket_count, seeds=4, max_evaluations=50)
    assert calls == []
    assert result["stop_reason"] == "PROVEN_OPTIMUM"
    assert result["seeds"] == result["seeds_requested"] == 4
    assert result["seeds_completed"] == result["evaluations"] == 0
    if lottery == "DAILY_539":
        best = best_known_t539(ticket_count)
        assert best is not None
        assert result["tickets"] == [list(ticket) for ticket in best.tickets]
        exact_probability = exact_t539_success_probability(best.tickets)
    else:
        best = best_known_power(ticket_count)
        assert best is not None
        assert result["tickets"] == [
            [list(numbers), zone] for numbers, zone in best.tickets
        ]
        exact_probability = exact_power_success(best.tickets)
    assert Fraction(str(result["probability"])) == exact_probability


@pytest.mark.parametrize("ticket_count", [8, 9, 10])
@pytest.mark.parametrize("lottery", ["DAILY_539", "POWER_LOTTO"])
def test_synthetic_proven_optimum_counts_use_generic_shortcut(
    lottery: LayoutLottery, ticket_count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def proof_lookup(_lottery: LayoutLottery, _count: int) -> LayoutWinProbability:
        return proof

    if lottery == "DAILY_539":
        tickets_539: tuple[T539Ticket, ...] = tuple(
            (1, 2, 3, 4, 5) for _ in range(ticket_count)
        )
        exact_probability = exact_t539_success_probability(tickets_539)
        proof = LayoutWinProbability(
            lottery=lottery,
            ticket_count=ticket_count,
            best_known=exact_probability,
            best_known_source="synthetic",
            ceiling=exact_probability,
            ceiling_kind="PROVEN_OPTIMUM",
        )

        def known_539(_count: int) -> BestKnown[T539Ticket]:
            return BestKnown(tickets_539, exact_probability, "synthetic")

        def search_spy(*args: object, **kwargs: object) -> None:
            pytest.fail("synthetic exact proof should bypass hill climb")

        monkeypatch.setattr(tool, "best_known_t539", known_539)
        monkeypatch.setattr(tool, "search_t539", search_spy)
    else:
        tickets_power: tuple[PowerTicket, ...] = tuple(
            ((1, 2, 3, 4, 5, 6), 1) for _ in range(ticket_count)
        )
        exact_probability = exact_power_success(tickets_power)
        proof = LayoutWinProbability(
            lottery=lottery,
            ticket_count=ticket_count,
            best_known=exact_probability,
            best_known_source="synthetic",
            ceiling=exact_probability,
            ceiling_kind="PROVEN_OPTIMUM",
        )

        def known_power(_count: int) -> BestKnown[PowerTicket]:
            return BestKnown(tickets_power, exact_probability, "synthetic")

        def search_spy(*args: object, **kwargs: object) -> None:
            pytest.fail("synthetic exact proof should bypass hill climb")

        monkeypatch.setattr(tool, "best_known_power", known_power)
        monkeypatch.setattr(tool, "search_power", search_spy)

    monkeypatch.setattr(tool, "layout_win_probability", proof_lookup)
    result = tool.run(lottery, ticket_count, seeds=3, max_evaluations=25)
    assert result["stop_reason"] == "PROVEN_OPTIMUM"
    assert result["seeds_completed"] == 0
    assert result["evaluations"] == 0
    assert result["probability"] == (
        f"{exact_probability.numerator}/{exact_probability.denominator}"
    )


def test_power_k10_with_upper_bound_runs_each_requested_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proof = layout_win_probability("POWER_LOTTO", 10)
    assert proof.ceiling_kind == "UPPER_BOUND"
    assert proof.best_known is not None and proof.ceiling is not None
    assert proof.best_known < proof.ceiling
    calls: list[int] = []
    tickets = tuple(((1, 2, 3, 4, 5, 6), 1) for _ in range(10))
    probability = exact_power_success(tickets)

    def search_spy(
        ticket_count: int, *, seed: int, max_evaluations: int
    ) -> SearchResult[PowerTicket]:
        calls.append(seed)
        assert ticket_count == 10
        assert max_evaluations == 17
        return SearchResult(tickets, probability, probability, 5)

    monkeypatch.setattr(tool, "search_power", search_spy)
    result = tool.run("POWER_LOTTO", 10, seeds=2, max_evaluations=17)
    assert calls == [0, 1]
    assert result["stop_reason"] == "SEARCH_COMPLETED"
    assert result["seeds_completed"] == 2
    assert result["evaluations"] == 10


def test_equal_rounded_percent_with_positive_exact_gap_still_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    best = best_known_t539(7)
    assert best is not None
    exact_probability = exact_t539_success_probability(best.tickets)
    ceiling = exact_probability + Fraction(1, 1_000_000_000)
    proof = LayoutWinProbability(
        lottery="DAILY_539",
        ticket_count=7,
        best_known=exact_probability,
        best_known_source="synthetic",
        ceiling=ceiling,
        ceiling_kind="PROVEN_OPTIMUM",
    )
    assert round(float(exact_probability) * 100, 4) == round(float(ceiling) * 100, 4)
    def proof_lookup(_lottery: LayoutLottery, _count: int) -> LayoutWinProbability:
        return proof

    monkeypatch.setattr(tool, "layout_win_probability", proof_lookup)
    calls: list[int] = []

    def search_spy(
        ticket_count: int, *, seed: int, max_evaluations: int
    ) -> SearchResult[T539Ticket]:
        calls.append(seed)
        assert ticket_count == 7 and max_evaluations == 11
        return SearchResult(best.tickets, exact_probability, exact_probability, 9)

    monkeypatch.setattr(tool, "search_t539", search_spy)
    result = tool.run("DAILY_539", 7, seeds=1, max_evaluations=11)
    assert calls == [0]
    assert result["stop_reason"] == "SEARCH_COMPLETED"
    assert result["seeds_completed"] == 1
    assert result["evaluations"] == 9


def test_missing_proof_or_layout_does_not_skip_search(monkeypatch: pytest.MonkeyPatch) -> None:
    proof = LayoutWinProbability(
        lottery="DAILY_539",
        ticket_count=8,
        best_known=None,
        best_known_source=None,
        ceiling=None,
        ceiling_kind=None,
    )
    def proof_lookup(_lottery: LayoutLottery, _count: int) -> LayoutWinProbability:
        return proof

    def no_known_layout(_count: int) -> None:
        return None

    monkeypatch.setattr(tool, "layout_win_probability", proof_lookup)
    monkeypatch.setattr(tool, "best_known_t539", no_known_layout)
    calls: list[int] = []

    def search_spy(
        ticket_count: int, *, seed: int, max_evaluations: int
    ) -> SearchResult[T539Ticket]:
        calls.append(seed)
        assert ticket_count == 8 and max_evaluations == 13
        tickets: tuple[T539Ticket, ...] = ((1, 2, 3, 4, 5),) * 8
        return SearchResult(tickets, Fraction(0), Fraction(0), 4)

    monkeypatch.setattr(tool, "search_t539", search_spy)
    result = tool.run("DAILY_539", 8, seeds=1, max_evaluations=13)
    assert calls == [0]
    assert result["stop_reason"] == "SEARCH_COMPLETED"
    assert result["seeds_completed"] == 1
    assert result["evaluations"] == 4


def test_empty_certified_ticket_group_is_an_error_not_an_optimum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    score = Fraction(1, 2)
    proof = LayoutWinProbability(
        lottery="DAILY_539",
        ticket_count=2,
        best_known=score,
        best_known_source="synthetic",
        ceiling=score,
        ceiling_kind="PROVEN_OPTIMUM",
    )
    def proof_lookup(_lottery: LayoutLottery, _count: int) -> LayoutWinProbability:
        return proof

    def empty_layout(_count: int) -> BestKnown[T539Ticket]:
        return BestKnown[T539Ticket]((), score, "broken")

    monkeypatch.setattr(tool, "layout_win_probability", proof_lookup)
    monkeypatch.setattr(tool, "best_known_t539", empty_layout)
    with pytest.raises(ValueError, match="best-known layout has 0 tickets"):
        tool.run("DAILY_539", 2, seeds=1, max_evaluations=10)


def test_invalid_certified_ticket_face_is_an_error_not_an_optimum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed = Fraction(1, 2)
    proof = LayoutWinProbability(
        lottery="DAILY_539",
        ticket_count=1,
        best_known=claimed,
        best_known_source="synthetic",
        ceiling=claimed,
        ceiling_kind="PROVEN_OPTIMUM",
    )
    def proof_lookup(_lottery: LayoutLottery, _count: int) -> LayoutWinProbability:
        return proof

    invalid_ticket: T539Ticket = cast(T539Ticket, (1, 2, 3))

    def invalid_layout(_count: int) -> BestKnown[T539Ticket]:
        return BestKnown((invalid_ticket,), claimed, "broken")

    monkeypatch.setattr(tool, "layout_win_probability", proof_lookup)
    monkeypatch.setattr(
        tool,
        "best_known_t539",
        invalid_layout,
    )
    with pytest.raises(ValueError, match="invalid best-known ticket layout"):
        tool.run("DAILY_539", 1, seeds=1, max_evaluations=10)


def test_recomputed_probability_mismatch_is_an_explicit_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticket: T539Ticket = (1, 2, 3, 4, 5)
    actual = exact_t539_success_probability((ticket,))
    claimed = actual + Fraction(1, 1_000_000)
    proof = LayoutWinProbability(
        lottery="DAILY_539",
        ticket_count=1,
        best_known=claimed,
        best_known_source="synthetic",
        ceiling=claimed,
        ceiling_kind="PROVEN_OPTIMUM",
    )

    def proof_lookup(_lottery: LayoutLottery, _count: int) -> LayoutWinProbability:
        return proof

    def mismatched_layout(_count: int) -> BestKnown[T539Ticket]:
        return BestKnown((ticket,), claimed, "broken")

    monkeypatch.setattr(tool, "layout_win_probability", proof_lookup)
    monkeypatch.setattr(tool, "best_known_t539", mismatched_layout)
    with pytest.raises(ValueError, match="recomputed exact probability"):
        tool.run("DAILY_539", 1, seeds=1, max_evaluations=10)
