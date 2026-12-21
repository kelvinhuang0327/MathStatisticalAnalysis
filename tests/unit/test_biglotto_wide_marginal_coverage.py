"""Exact coverage tests for candidate pools wider than the original ten numbers."""

from collections import Counter
from fractions import Fraction
from itertools import combinations, pairwise
from math import comb
from random import Random

import pytest

from lottolab.application.biglotto_marginal_coverage import (
    MarginalCoverageK5,
    UniformCoverageK5,
)
from lottolab.application.biglotto_wide_marginal_coverage import (
    POOL_WIDTHS,
    FixedDisjointK5,
    UniformPool10K5,
    UniformPool12K5,
    UniformPool14K5,
    UniformPool15K5,
    WeightedPool10K5,
    WeightedPool12K5,
    WeightedPool14K5,
    WeightedPool15K5,
    WidePoolCoverageK5,
    conditional_counts,
    fair_counts,
)
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as pool_ranker,
)

pytestmark = pytest.mark.synthetic


def _history() -> tuple[tuple[int, ...], ...]:
    rng = Random(921)
    return tuple(tuple(sorted(rng.sample(range(1, 50), 6))) for _ in range(751))


@pytest.mark.parametrize("width", POOL_WIDTHS)
@pytest.mark.parametrize("old", [True, False])
def test_fair_projected_masses_sum_to_all_big_lotto_outcomes(width: int, old: bool) -> None:
    mass = fair_counts(width, old)
    size = 6 if old else 7
    assert int(mass.sum()) == comb(49, size)
    draw_size = 6 if old else 7
    assert len(mass) == sum(comb(width, size) for size in range(draw_size + 1))
    assert all(weight >= 0 for weight in mass)


@pytest.mark.parametrize("old", [True, False])
def test_wide_conditional_mass_matches_explicit_special_enumeration(old: bool) -> None:
    history = _history()
    ranked = tuple(range(1, 13))
    actual = conditional_counts(history, ranked, old)
    empirical: Counter[int] = Counter()
    anchor = set(history[-1])
    for previous, successor in pairwise(history):
        weight = len(anchor.intersection(previous))
        for special in set(range(1, 50)).difference(successor):
            outcome = set(successor) if old else {*successor, special}
            state = sum(
                1 << position
                for position, number in enumerate(ranked)
                if number in outcome
            )
            empirical[state] += weight
    total = empirical.total()
    draw_size = 6 if old else 7
    state_masks = tuple(
        sum(1 << position for position in chosen)
        for subset_size in range(min(12, draw_size) + 1)
        for chosen in combinations(range(12), subset_size)
    )
    state_indexes = {mask: index for index, mask in enumerate(state_masks)}
    for state, index in state_indexes.items():
        fair = Fraction(comb(37, draw_size - state.bit_count()), comb(49, draw_size))
        assert Fraction(int(actual[index]), int(actual.sum())) == (
            fair + Fraction(empirical[state], total)
        ) / 2


@pytest.mark.parametrize("old", [True, False])
def test_pool_ten_reproduces_first_study_weighted_and_uniform_tickets(old: bool) -> None:
    history = _history()
    assert WeightedPool10K5().select(history, old) == MarginalCoverageK5().select(
        history, old
    )
    assert UniformPool10K5().select(history, old) == UniformCoverageK5().select(
        history, old
    )


@pytest.mark.parametrize(
    ("weighted", "uniform", "width"),
    [
        (WeightedPool12K5, UniformPool12K5, 12),
        (WeightedPool14K5, UniformPool14K5, 14),
        (WeightedPool15K5, UniformPool15K5, 15),
    ],
)
@pytest.mark.parametrize("old", [True, False])
def test_each_pool_width_uses_five_unique_tickets_inside_the_same_ranked_prefix(
    weighted: type[WidePoolCoverageK5],
    uniform: type[WidePoolCoverageK5],
    width: int,
    old: bool,
) -> None:
    history = _history()
    ranked = set(
        pool_ranker.calculate_fused_number_ranking(history, len(history)).ORDERED_NUMBERS[:width]
    )
    for adapter in (weighted, uniform):
        tickets = adapter().select(history, old)
        assert len(tickets) == len(set(tickets)) == 5
        assert all(len(ticket) == 6 and set(ticket) <= set(ranked) for ticket in tickets)
    assert FixedDisjointK5().select(history, old) == FixedDisjointK5().select(history, not old)
