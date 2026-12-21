from itertools import combinations
from math import comb

import numpy as np
import pytest

from lottolab.application.biglotto_best_layout import Tickets
from lottolab.application.biglotto_swap_k5 import (
    ExchangePoolK5,
    ExchangeUniformPool14K5,
    ExchangeWeightedPool14K5,
    exact_ticket_gain_scores,
    one_ticket_exchange_indices,
)
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow

pytestmark = pytest.mark.synthetic


def _states(width: int, old: bool) -> tuple[int, ...]:
    draw_size = 6 if old else 7
    return tuple(
        sum(1 << position for position in chosen)
        for size in range(min(width, draw_size) + 1)
        for chosen in combinations(range(width), size)
    )


def _coverage(width: int, old: bool) -> np.ndarray:
    states = _states(width, old)
    tickets = tuple(combinations(range(width), 6))
    return np.asarray(
        [
            [(ticket_mask & state).bit_count() >= 3 for state in states]
            for ticket_mask in (
                sum(1 << position for position in ticket) for ticket in tickets
            )
        ],
        dtype=bool,
    )


@pytest.mark.parametrize("old", [True, False])
def test_one_exchange_matches_exhaustive_portfolio_enumeration(old: bool) -> None:
    width = 8
    rng = np.random.default_rng(417 if old else 418)
    mass = rng.integers(0, 1000, size=len(_states(width, old)), dtype=np.int64)
    cover = _coverage(width, old)
    selected = tuple(rng.choice(len(cover), size=5, replace=False).tolist())
    actual = one_ticket_exchange_indices(mass, width, old, selected)

    current_cover = np.any(cover[np.asarray(selected)], axis=0)
    current_score = sum(int(value) for value in mass[current_cover])
    candidates: list[tuple[int, int, int, tuple[int, ...]]] = []
    for slot in range(5):
        kept = selected[:slot] + selected[slot + 1 :]
        for candidate in range(len(cover)):
            if candidate in kept:
                continue
            chosen = (*selected[:slot], candidate, *selected[slot + 1 :])
            union = np.any(cover[np.asarray(chosen)], axis=0)
            score = sum(int(value) for value in mass[union])
            candidates.append((score, slot, candidate, chosen))

    best_score = max(row[0] for row in candidates)
    best = min(
        (row for row in candidates if row[0] == best_score),
        key=lambda row: (row[1], row[2]),
    )
    expected = best[3] if best_score > current_score else selected
    assert actual == expected


@pytest.mark.parametrize("old", [True, False])
def test_incremental_ticket_scores_match_direct_marginal(old: bool) -> None:
    width = 8
    rng = np.random.default_rng(73 if old else 74)
    mass = rng.integers(0, 100, size=len(_states(width, old)), dtype=np.int64)
    covered = rng.integers(0, 2, size=len(mass)).astype(bool)
    uncovered = np.where(covered, 0, mass)
    scores = exact_ticket_gain_scores(uncovered, width, old)
    tickets = tuple(combinations(range(width), 6))
    states = _states(width, old)
    for ticket_index, ticket in enumerate(tickets):
        ticket_mask = sum(1 << position for position in ticket)
        exact = sum(
            int(value)
            for state, value in zip(states, uncovered, strict=True)
            if (state & ticket_mask).bit_count() >= 3
        )
        assert int(scores[ticket_index]) == exact


@pytest.mark.parametrize(
    "hit_count,expected",
    [(0, 0), (1, 0), (2, 0), (3, 1), (4, 1), (5, 1), (6, 1)],
)
def test_inclusion_exclusion_is_exact_for_each_ticket_hit_count(
    hit_count: int, expected: int
) -> None:
    score = sum(
        ((-1) ** (size - 3)) * comb(size - 1, 2) * comb(hit_count, size)
        for size in (3, 4, 5, 6)
    )
    assert score == expected


@pytest.mark.parametrize(
    "strategy,target",
    [
        (ExchangeWeightedPool14K5(), "103000080"),
        (ExchangeUniformPool14K5(), "103000081"),
    ],
)
def test_target_adapter_emits_legal_causal_tickets(
    strategy: ExchangePoolK5, target: str
) -> None:
    rng = np.random.default_rng(803)
    history = tuple(
        tuple(sorted(rng.choice(np.arange(1, 50), 6, replace=False).tolist()))
        for _ in range(751)
    )
    rows = tuple(
        CausalDrawRow(str(102000001 + index), f"{index:04}", draw)
        for index, draw in enumerate(history)
    )
    tickets: Tickets = strategy.get_bets_for_target(
        rows, LotteryType.BIG_LOTTO, target
    )
    assert tickets == strategy.get_bets_for_target(rows, LotteryType.BIG_LOTTO, target)
    assert len(tickets) == len(set(tickets)) == 5
    assert all(len(ticket) == len(set(ticket)) == 6 for ticket in tickets)
