from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from random import Random

import pytest

from lottolab.application import big_lotto_bitparallel_probability as bitparallel
from lottolab.research.b649_official_any_prize_engine import (
    ExactPortfolioProbability,
    evaluate_portfolio_reference,
)


def _probabilities(
    result: ExactPortfolioProbability,
) -> tuple[Fraction, Fraction]:
    return result.m3_plus, result.official_any_prize


def test_concurrent_first_calls_share_complete_tables() -> None:
    portfolio = ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12))
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = tuple(pool.map(bitparallel.evaluate_big_lotto_bitparallel, [portfolio] * 6))
    assert all(result == results[0] for result in results)
    assert results[0].main_draw_count == 13_983_816


@pytest.mark.parametrize(
    "portfolio",
    [
        ((1, 2, 3, 4, 5, 6),),
        ((1, 2, 3, 4, 5, 6), (4, 5, 6, 7, 8, 9)),
        ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12), (1, 7, 13, 19, 25, 31)),
        ((1, 2, 3, 4, 5, 6), (1, 2, 3, 4, 5, 6)),
    ],
)
def test_bitparallel_matches_independent_full_draw_reference(
    portfolio: tuple[tuple[int, ...], ...],
) -> None:
    actual = bitparallel.evaluate_big_lotto_bitparallel(portfolio)
    expected = evaluate_portfolio_reference(portfolio)
    assert _probabilities(actual) == _probabilities(expected)


def test_bitparallel_supports_ticket_counts_across_word_boundaries() -> None:
    random = Random(80421)
    tickets = tuple(
        tuple(sorted(random.sample(range(1, 50), 6))) for _ in range(360)
    )
    results = [
        bitparallel.evaluate_big_lotto_bitparallel(tickets[:count])
        for count in (1, 2, 63, 64, 65, 128, 360)
    ]
    assert all(
        results[index].m3_plus <= results[index + 1].m3_plus
        and results[index].official_any_prize <= results[index + 1].official_any_prize
        for index in range(len(results) - 1)
    )
    assert results[-1].m3_plus >= results[0].m3_plus


