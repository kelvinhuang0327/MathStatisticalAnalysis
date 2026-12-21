"""Independent checks of the projected K5 probability model and greedy choices."""

from collections import Counter
from fractions import Fraction
from itertools import combinations, pairwise
from math import comb
from random import Random

import pytest

from lottolab.application.biglotto_marginal_coverage import (
    LowOverlapK5,
    MarginalCoverageK5,
    UniformCoverageK5,
    conditional_counts,
    fair_counts,
    greedy_indices,
)
from lottolab.application.replay_official_ranking import exact_portfolio_probability
from lottolab.domain.draws import LotteryType
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as pool,
)
from lottolab.strategies.adapters.base import CausalDrawRow, InvalidOutput, RejectPrediction

pytestmark = pytest.mark.synthetic


def _history() -> tuple[tuple[int, ...], ...]:
    rng = Random(97)
    return tuple(tuple(sorted(rng.sample(range(1, 50), 6))) for _ in range(751))


@pytest.mark.parametrize("old", [True, False])
def test_conditional_mass_matches_explicit_special_enumeration(old: bool) -> None:
    history = _history()
    ranked = (12, 3, 8, 4, 27, 44, 14, 11, 46, 34)
    actual = conditional_counts(history, ranked, old)
    empirical: Counter[int] = Counter()
    for previous, successor in pairwise(history):
        weight = len(set(previous) & set(history[-1]))
        for special in set(range(1, 50)).difference(successor):
            outcome = set(successor) if old else {*successor, special}
            state = sum(2**i for i, number in enumerate(ranked) if number in outcome)
            empirical[state] += weight
    total = empirical.total()
    size = 6 if old else 7
    for state, count in enumerate(actual.tolist()):
        hits = state.bit_count()
        # Probability of this particular included/excluded pattern among ten.
        fair = Fraction(comb(49 - 10, size - hits), comb(49, size)) if hits <= size else 0
        assert (
            Fraction(int(count), int(actual.sum()))
            == (fair + Fraction(empirical[state], total)) / 2
        )


@pytest.mark.parametrize("old", [True, False])
def test_every_greedy_step_maximizes_new_mass_and_breaks_ties_by_rank(old: bool) -> None:
    ranked = tuple(range(1, 11))
    mass = conditional_counts(_history(), ranked, old)
    choices = greedy_indices(mass)
    tickets = list(combinations(ranked, 6))
    remaining = {
        frozenset(i for i in ranked if state & (1 << (i - 1))): int(weight)
        for state, weight in enumerate(mass.tolist())
        if weight and state.bit_count() >= 3
    }
    assert len(set(choices)) == len(choices) == 5
    for index in choices:
        gains = [
            sum(w for draw, w in remaining.items() if len(draw.intersection(t)) >= 3)
            for t in tickets
        ]
        assert index == gains.index(max(gains))
        remaining = {
            draw: w for draw, w in remaining.items() if len(draw.intersection(tickets[index])) < 3
        }
    assert greedy_indices(fair_counts(old))[0] == 0


@pytest.mark.parametrize("old", [True, False])
def test_projected_coverage_agrees_with_full_official_enumeration(old: bool) -> None:
    ranked = tuple(range(1, 11))
    candidates = list(combinations(ranked, 6))
    chosen = tuple(candidates[i] for i in greedy_indices(fair_counts(old)))
    win_count = 0
    for state, count in enumerate(fair_counts(old).tolist()):
        draw = {i for i in ranked if state & (1 << (i - 1))}
        if any(len(draw.intersection(ticket)) >= 3 for ticket in chosen):
            win_count += int(count)
    assert Fraction(win_count, comb(49, 6 if old else 7)) == exact_portfolio_probability(
        chosen, rule_o=old
    )


def test_shared_pool_and_low_overlap_control_use_the_existing_candidate_order() -> None:
    history = _history()
    candidates = pool.produce_source_ticket_universe(history, len(history))
    assert LowOverlapK5().select(history, False) == (
        pool.produce_b649_conditional_cooccurrence_multiticket_low_overlap_v1_k5(
            history, len(history)
        )
    )
    for strategy in (MarginalCoverageK5(), UniformCoverageK5()):
        assert set(strategy.select(history, False)) <= set(candidates)


def test_no_matching_predecessor_and_invalid_cutoff() -> None:
    history = ((1, 2, 3, 4, 5, 6),) * 750 + ((11, 12, 13, 14, 15, 16),)
    strategy = MarginalCoverageK5()
    assert strategy.select(history, False) == UniformCoverageK5().select(history, False)
    rows = tuple(
        CausalDrawRow(str(101000001 + i), f"{i:04}", draw) for i, draw in enumerate(history)
    )
    with pytest.raises(InvalidOutput, match="strictly prior"):
        strategy.get_bets_for_target(rows, LotteryType.BIG_LOTTO, rows[-1].draw)
    with pytest.raises(RejectPrediction, match="target issue"):
        strategy.get_bets(rows, LotteryType.BIG_LOTTO)
