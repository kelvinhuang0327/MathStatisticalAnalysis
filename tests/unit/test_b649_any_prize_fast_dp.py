from __future__ import annotations

import itertools
import random
from collections.abc import Sequence
from math import comb

import pytest

from lottolab.research.b649_any_prize_fast_dp import (
    BIG_LOTTO,
    Lottery,
    covered_outcomes,
    kick_search,
    losing_sets,
    swap_climb,
    swap_scores,
)
from lottolab.research.b649_k1_k8_global_optimality import (
    OFFICIAL_ANY_PRIZE_DENOMINATOR,
    OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES,
)

SMALL = (
    Lottery(pool=10, ticket_size=4, outcome_size=5, threshold=2),
    Lottery(pool=11, ticket_size=4, outcome_size=4, threshold=3),
    Lottery(pool=12, ticket_size=5, outcome_size=6, threshold=3, outcomes_per_set=6),
)


def _brute_force(lottery: Lottery, tickets: Sequence[Sequence[int]]) -> int:
    sets = [frozenset(ticket) for ticket in tickets]
    won = sum(
        any(len(ticket & set(outcome)) >= lottery.threshold for ticket in sets)
        for outcome in itertools.combinations(range(1, lottery.pool + 1), lottery.outcome_size)
    )
    return won * lottery.outcomes_per_set


def _random_tickets(lottery: Lottery, count: int, rng: random.Random) -> list[tuple[int, ...]]:
    pool = range(1, lottery.pool + 1)
    return [tuple(sorted(rng.sample(pool, lottery.ticket_size))) for _ in range(count)]


@pytest.mark.parametrize("lottery", SMALL)
def test_matches_brute_force_on_small_lotteries(lottery: Lottery) -> None:
    rng = random.Random(7)
    for count in range(1, 6):
        for _ in range(4):
            tickets = _random_tickets(lottery, count, rng)
            assert covered_outcomes(tickets, lottery) == _brute_force(lottery, tickets)


@pytest.mark.parametrize("lottery", SMALL)
def test_swap_scores_match_full_recomputation(lottery: Lottery) -> None:
    rng = random.Random(11)
    tickets = _random_tickets(lottery, 4, rng)
    removed = tickets[2][1]
    scores = swap_scores(tickets, 2, removed, lottery)
    kept = [number for number in tickets[2] if number != removed]
    assert set(scores) == set(range(1, lottery.pool + 1)) - set(kept)
    for number, score in scores.items():
        swapped = list(tickets)
        swapped[2] = tuple(sorted((*kept, number)))
        assert score == _brute_force(lottery, swapped)


def test_big_lotto_single_and_disjoint_pair() -> None:
    assert BIG_LOTTO.outcome_count == OFFICIAL_ANY_PRIZE_DENOMINATOR
    one = covered_outcomes([(1, 2, 3, 4, 5, 6)])
    assert one == OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES
    two = covered_outcomes([(1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12)])
    assert two == 2 * OFFICIAL_ANY_PRIZE_SINGLE_OUTCOMES - 107_800


def test_big_lotto_k10_and_k11_catalog_coverage() -> None:
    from lottolab.application.biglotto_layout_catalog import (
        OFFICIAL_ANY_PRIZE,
        best_known_layout,
    )

    for ticket_count, expected in ((10, 176_345_645), (11, 191_308_831)):
        choice = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
        assert choice is not None
        assert covered_outcomes(choice.tickets) == expected
        assert choice.probability * OFFICIAL_ANY_PRIZE_DENOMINATOR == expected


def test_losing_sets_of_no_overlap_reaching_threshold() -> None:
    lottery = Lottery(pool=8, ticket_size=2, outcome_size=3, threshold=3)
    assert losing_sets([(1, 2)], lottery) == comb(8, 3)


@pytest.mark.parametrize(
    ("tickets", "message"),
    [
        ([(1, 1, 2, 3, 4, 5)], "distinct"),
        ([(0, 1, 2, 3, 4, 5)], "outside"),
        ([], "ticket_count"),
    ],
)
def test_rejects_bad_tickets(tickets: list[tuple[int, ...]], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        covered_outcomes(tickets)


def test_swap_rejects_number_not_in_ticket() -> None:
    with pytest.raises(ValueError, match="not in ticket"):
        swap_scores([(1, 2, 3, 4, 5, 6)], 0, 7)


def _brute_optimum(lottery: Lottery, count: int) -> int:
    tickets = list(itertools.combinations(range(1, lottery.pool + 1), lottery.ticket_size))
    return max(_brute_force(lottery, combo) for combo in itertools.combinations(tickets, count))


def test_swap_climb_improves_to_a_local_optimum() -> None:
    lottery = Lottery(pool=9, ticket_size=3, outcome_size=4, threshold=2)
    start = [(1, 2, 3), (1, 2, 4), (1, 2, 5)]
    result = swap_climb(start, lottery)
    assert result.start_covered == _brute_force(lottery, start)
    assert result.covered == _brute_force(lottery, result.tickets)
    assert result.covered > result.start_covered
    assert result.moves >= 1
    for index, ticket in enumerate(result.tickets):
        for removed in ticket:
            assert max(swap_scores(result.tickets, index, removed, lottery).values()) <= (
                result.covered
            )
    assert result.covered <= _brute_optimum(lottery, 3)


def test_kick_search_is_deterministic_and_never_worse() -> None:
    lottery = Lottery(pool=9, ticket_size=3, outcome_size=4, threshold=2)
    start = [(1, 2, 3), (1, 2, 4), (1, 2, 5)]
    first = kick_search(start, lottery, kicks=5, seed=3)
    second = kick_search(start, lottery, kicks=5, seed=3)
    assert first == second
    assert first.covered >= swap_climb(start, lottery).covered
    assert first.covered == _brute_force(lottery, first.tickets)


def test_swap_climb_respects_max_moves() -> None:
    lottery = Lottery(pool=9, ticket_size=3, outcome_size=4, threshold=2)
    result = swap_climb([(1, 2, 3), (1, 2, 4), (1, 2, 5)], lottery, max_moves=1)
    assert result.moves == 1
