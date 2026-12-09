"""Independent prize-table oracles for the formal ranking event."""

import itertools
import random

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
    ExactPortfolioProbability,
    all_main_draw_masks,
    evaluate_portfolio,
    independent_random_official_ranked_prize,
)


def test_legacy_four_field_result_has_unknown_ranked_count() -> None:
    result = ExactPortfolioProbability(10, 5, 2, 13)
    assert result.official_ranked_prize_outcome_count is None
    with pytest.raises(ValueError, match="not supplied"):
        _ = result.official_ranked_prize


@pytest.mark.parametrize("pool", [11, 12, 13])
def test_ranked_outcomes_against_prize_table(pool: int) -> None:
    tickets = ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 7))
    expected = 0
    for draw in itertools.combinations(range(1, pool + 1), 6):
        for special in set(range(1, pool + 1)) - set(draw):
            for ticket in tickets:
                tier = resolve_big_lotto_prize_tier(len(set(ticket) & set(draw)), special in ticket)
                if (
                    isinstance(tier, BigLottoPrizeTier)
                    and tier.tier_id != BigLottoPrizeTierId.GENERAL
                ):
                    expected += 1
                    break
    result = evaluate_portfolio(tickets, pool_size=pool)
    assert result.official_ranked_prize_outcome_count == expected
    assert result.official_ranked_prize <= result.official_any_prize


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
    winning: dict[tuple[int, bool], bool] = {}
    for hits in range(7):
        for special_hit in (False, True):
            if hits + int(special_hit) <= 6:
                tier = resolve_big_lotto_prize_tier(hits, special_hit)
                winning[hits, special_hit] = (
                    isinstance(tier, BigLottoPrizeTier)
                    and tier.tier_id != BigLottoPrizeTierId.GENERAL
                )
    draws = {pool: all_main_draw_masks(pool, 6) for pool in (11, 12, 13)}
    assert len(cases) == 303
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
        assert result.official_ranked_prize_outcome_count == expected
        assert result.official_ranked_prize <= result.official_any_prize


def test_three_real_single_tickets_match_official_ranking() -> None:
    draws = all_main_draw_masks(49, 6)
    for ticket in ((1, 2, 3, 4, 5, 6), (7, 13, 19, 25, 31, 49), (44, 45, 46, 47, 48, 49)):
        result = evaluate_portfolio([ticket], draws=draws)
        assert result.official_ranked_prize == single_ticket_probability("BIG_LOTTO")
        assert result.official_ranked_prize <= result.official_any_prize


@pytest.mark.parametrize("count", range(1, 21))
def test_ranked_independent_random_matches_ranking(count: int) -> None:
    assert independent_random_official_ranked_prize(count) == iid_period_probability(
        "BIG_LOTTO", count
    )


@pytest.mark.parametrize("count", [0, -1, True, 1.5])
def test_ranked_baseline_rejects_invalid_ticket_count(count: int) -> None:
    with pytest.raises(ValueError):
        independent_random_official_ranked_prize(count)
