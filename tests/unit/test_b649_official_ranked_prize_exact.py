"""Independent prize-table oracles for the formal ranking event."""

import itertools
import random
from fractions import Fraction

import pytest

from lottolab.application.replay_official_ranking import (
    iid_period_probability,
    single_ticket_probability,
)
from lottolab.domain.lottery_rules import (
    BigLottoPrizeTier,
    BigLottoPrizeTierId,
    resolve_big_lotto_prize_tier,
)
from lottolab.research.b649_official_any_prize_exact import (
    evaluate_portfolio as evaluate_any_prize_portfolio,
)
from lottolab.research.b649_official_any_prize_exact import (
    independent_random_official_any_prize,
)
from lottolab.research.b649_official_ranked_prize_exact import (
    ExactRankedPrizeProbability,
    all_main_draw_masks,
    evaluate_portfolio,
    evaluate_single_ticket_closed_form,
    independent_random_official_ranked_prize,
    official_ranked_prize,
)


def _is_ranked_win(main_hits: int, special_hit: bool) -> bool:
    tier = resolve_big_lotto_prize_tier(main_hits, special_hit)
    return isinstance(tier, BigLottoPrizeTier) and tier.tier_id != BigLottoPrizeTierId.GENERAL


@pytest.mark.parametrize("pool", [11, 12, 13])
def test_ranked_outcomes_against_prize_table(pool: int) -> None:
    tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 7))
    expected = 0
    for draw in itertools.combinations(range(1, pool + 1), 6):
        for special in set(range(1, pool + 1)) - set(draw):
            expected += any(
                _is_ranked_win(len(set(ticket) & set(draw)), special in ticket)
                for ticket in tickets
            )
    result = evaluate_portfolio(tickets, pool_size=pool)
    any_prize = evaluate_any_prize_portfolio(tickets, pool_size=pool)
    assert result.official_ranked_prize_outcome_count == expected
    assert result.official_ranked_prize <= any_prize.official_any_prize


def test_303_portfolios_against_enumerated_outcomes() -> None:
    rng = random.Random(20261209)
    cases: list[tuple[int, list[tuple[int, ...]]]] = []
    for pool in (11, 12, 13):
        tickets = list(itertools.combinations(range(1, pool + 1), 6))
        for count in (1, 2, 3, 5, 8):
            cases.extend((pool, rng.sample(tickets, count)) for _ in range(20))
    cases.extend(
        [
            (12, [(1, 2, 3, 4, 5, 6)] * 3),
            (12, [(1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12)]),
            (13, [(1, 2, 3, 4, 5, n) for n in range(6, 14)]),
        ]
    )
    winning = {
        (hits, special_hit): _is_ranked_win(hits, special_hit)
        for hits in range(7)
        for special_hit in (False, True)
        if hits + int(special_hit) <= 6
    }
    draws = {pool: all_main_draw_masks(pool, 6) for pool in (11, 12, 13)}
    assert len(cases) == 303
    equal = 0
    unequal = 0
    for pool, portfolio in cases:
        ticket_sets = [set(ticket) for ticket in portfolio]
        expected = 0
        for draw in itertools.combinations(range(1, pool + 1), 6):
            drawn = set(draw)
            hits = [len(ticket & drawn) for ticket in ticket_sets]
            for special in set(range(1, pool + 1)) - drawn:
                expected += any(
                    winning[hit, special in ticket]
                    for hit, ticket in zip(hits, ticket_sets, strict=True)
                )
        result = evaluate_portfolio(portfolio, pool_size=pool, draws=draws[pool])
        any_prize = evaluate_any_prize_portfolio(portfolio, pool_size=pool, draws=draws[pool])
        if result.official_ranked_prize_outcome_count == expected:
            equal += 1
        else:
            unequal += 1
        assert result.official_ranked_prize <= any_prize.official_any_prize
    assert equal == 303
    assert unequal == 0


def test_three_real_single_tickets_match_ranked_closed_form() -> None:
    expected = Fraction(3629, 249711)
    assert evaluate_single_ticket_closed_form() == expected
    # The formal ranking counts 普獎 too, so it uses the any-prize value.
    assert single_ticket_probability("BIG_LOTTO") == Fraction(7729, 249711)
    draws = all_main_draw_masks(49, 6)
    for ticket in (
        (1, 2, 3, 4, 5, 6),
        (7, 13, 19, 25, 31, 49),
        (44, 45, 46, 47, 48, 49),
    ):
        result = evaluate_portfolio([ticket], draws=draws)
        any_prize = evaluate_any_prize_portfolio([ticket], draws=draws)
        assert result.official_ranked_prize == expected
        assert result.official_ranked_prize <= any_prize.official_any_prize


def test_two_non_overlapping_tickets_match_independent_oracle() -> None:
    portfolio = ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12))
    result = evaluate_portfolio(portfolio)
    expected = Fraction(2184433, 75163011)
    assert result.official_ranked_prize == expected
    assert official_ranked_prize(portfolio) == expected
    assert result.official_ranked_prize <= evaluate_any_prize_portfolio(
        portfolio
    ).official_any_prize


@pytest.mark.parametrize("count", range(1, 21))
def test_ranking_baseline_is_the_any_prize_independent_random(count: int) -> None:
    ranking_baseline = iid_period_probability("BIG_LOTTO", count)
    assert ranking_baseline is not None
    assert independent_random_official_any_prize(count) == ranking_baseline
    assert independent_random_official_ranked_prize(count) < ranking_baseline


@pytest.mark.parametrize("count", [0, -1, True, 1.5])
def test_ranked_baseline_rejects_invalid_ticket_count(count: object) -> None:
    with pytest.raises(ValueError):
        independent_random_official_ranked_prize(count)  # type: ignore[arg-type]


def test_ranked_probability_result_uses_exact_outcome_denominator() -> None:
    result = ExactRankedPrizeProbability(10, 5, 7)
    assert result.official_ranked_prize == Fraction(7, 50)
