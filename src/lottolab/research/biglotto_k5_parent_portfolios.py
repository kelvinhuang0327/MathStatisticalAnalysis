"""Shared pure portfolio math for Big Lotto K5 application and replay adapters."""

from __future__ import annotations

from collections import Counter
from functools import cache
from itertools import combinations, pairwise
from math import comb
from typing import Literal

import numpy as np
import numpy.typing as npt

from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as ranker,
)

type Ticket = tuple[int, ...]
type Tickets = tuple[Ticket, ...]
type NumberHistory = tuple[Ticket, ...]
type Counts = npt.NDArray[np.int64]
type BooleanMatrix = npt.NDArray[np.bool_]
type Allocation = Literal["consecutive", "serpentine"]
type SupplementMode = Literal["ascending", "ranked"]

POOL_WIDTHS = (10, 12, 14, 15)
TICKET_COUNT = 5
NUMBERS_PER_TICKET = 6
RANKED_NUMBER_COUNT = 30
FIRST_POOL_COUNT = 10
FIXED_DISJOINT_K5: Tickets = (
    (20, 21, 22, 23, 24, 25),
    (26, 27, 28, 29, 30, 31),
    (32, 33, 34, 35, 36, 37),
    (38, 39, 40, 41, 42, 43),
    (44, 45, 46, 47, 48, 49),
)


@cache
def state_masks(width: int, old: bool) -> tuple[int, ...]:
    draw_size = 6 if old else 7
    return tuple(
        sum(1 << position for position in chosen)
        for size in range(min(width, draw_size) + 1)
        for chosen in combinations(range(width), size)
    )


@cache
def state_indexes(width: int, old: bool) -> dict[int, int]:
    return {mask: index for index, mask in enumerate(state_masks(width, old))}


@cache
def ticket_indices(width: int) -> tuple[tuple[int, ...], ...]:
    return tuple(combinations(range(width), NUMBERS_PER_TICKET))


@cache
def coverage(width: int, old: bool) -> BooleanMatrix:
    states = np.asarray(state_masks(width, old), dtype=np.uint16)
    tickets = np.asarray(
        [sum(1 << position for position in ticket) for ticket in ticket_indices(width)],
        dtype=np.uint16,
    )
    matrix = np.bitwise_count(np.bitwise_and(tickets[:, None], states[None, :])) >= 3
    matrix.flags.writeable = False
    return matrix


@cache
def fair_counts(width: int, old: bool) -> Counts:
    draw_size = 6 if old else 7
    outside = 49 - width
    counts = np.asarray(
        [
            comb(outside, draw_size - mask.bit_count())
            if 0 <= draw_size - mask.bit_count() <= outside
            else 0
            for mask in state_masks(width, old)
        ],
        dtype=np.int64,
    )
    counts.flags.writeable = False
    return counts


def conditional_counts(history: NumberHistory, ranked: tuple[int, ...], old: bool) -> Counts:
    """Encode the same 50:50 fair and conditional mass mixture used by K5 coverage."""
    width = len(ranked)
    if len(history) != ranker.MINIMUM_HISTORY or not 6 <= width <= 15:
        raise ValueError("expected 751 draws and a pool width in 6..15")
    bits = {number: 1 << index for index, number in enumerate(ranked)}
    indexes = state_indexes(width, old)
    empirical = np.zeros(len(indexes), dtype=np.int64)
    anchor = frozenset(history[-1])
    for previous, successor in pairwise(history):
        transition_weight = len(anchor.intersection(previous))
        if transition_weight == 0:
            continue
        state = sum(bits.get(number, 0) for number in successor)
        if old:
            empirical[indexes[state]] += transition_weight
        else:
            pool_specials = tuple(bit for bit in bits.values() if not state & bit)
            empirical[indexes[state]] += transition_weight * (43 - len(pool_specials))
            for bit in pool_specials:
                empirical[indexes[state | bit]] += transition_weight
    fair = fair_counts(width, old)
    conditional_total = int(empirical.sum())
    fair_total = comb(49, 6 if old else 7)
    if conditional_total == 0:
        return fair.copy()
    return fair * conditional_total + empirical * fair_total


def greedy_indices(mass: Counts, width: int, old: bool) -> tuple[int, ...]:
    if len(mass) != len(state_masks(width, old)):
        raise ValueError("mass does not match the pool and draw size")
    remaining = mass.copy()
    matrix = coverage(width, old)
    selected: list[int] = []
    for _ in range(TICKET_COUNT):
        gains = matrix @ remaining
        gains[selected] = -1
        best = int(gains.argmax())
        selected.append(best)
        remaining[matrix[best]] = 0
    return tuple(selected)


@cache
def ranked_numbers(history: NumberHistory, width: int) -> tuple[int, ...]:
    if len(history) < ranker.MINIMUM_HISTORY or not 1 <= width <= 49:
        raise ValueError("need 751 draws and a ranking width in 1..49")
    recent = history[-ranker.MINIMUM_HISTORY :]
    return ranker.calculate_fused_number_ranking(recent, len(recent)).ORDERED_NUMBERS[:width]


def tickets_from_ranked_indices(
    ranked: tuple[int, ...], indices: tuple[int, ...], width: int
) -> Tickets:
    return tuple(
        tuple(sorted(ranked[position] for position in ticket_indices(width)[index]))
        for index in indices
    )


def weighted_pool10_tickets(history: NumberHistory, old: bool) -> Tickets:
    ranked = ranked_numbers(history, FIRST_POOL_COUNT)
    recent = history[-ranker.MINIMUM_HISTORY :]
    selected = greedy_indices(conditional_counts(recent, ranked, old), FIRST_POOL_COUNT, old)
    return tickets_from_ranked_indices(ranked, selected, FIRST_POOL_COUNT)


def wide_pool_portfolio(
    history: NumberHistory, width: int, *, weighted: bool, old: bool
) -> Tickets:
    ranked = ranked_numbers(history, width)
    mass = (
        conditional_counts(history[-ranker.MINIMUM_HISTORY :], ranked, old)
        if weighted
        else fair_counts(width, old)
    )
    return tickets_from_ranked_indices(ranked, greedy_indices(mass, width, old), width)


def weighted_first_ten_from_history(history: NumberHistory, old: bool) -> tuple[int, ...]:
    tickets = weighted_pool10_tickets(history, old)
    frequencies: Counter[int] = Counter(number for ticket in tickets for number in ticket)
    first_seen: dict[int, tuple[int, int]] = {}
    for ticket_index, ticket in enumerate(tickets):
        for number_index, number in enumerate(ticket):
            first_seen.setdefault(number, (ticket_index, number_index))
    return tuple(
        sorted(
            frequencies,
            key=lambda number: (-frequencies[number], *first_seen[number], number),
        )
    )


def combine_first_ten(weighted: tuple[int, ...], ranked: tuple[int, ...]) -> tuple[int, ...]:
    if (
        len(weighted) != FIRST_POOL_COUNT
        or len(set(weighted)) != FIRST_POOL_COUNT
        or len(ranked) < FIRST_POOL_COUNT
        or len(set(ranked[:FIRST_POOL_COUNT])) != FIRST_POOL_COUNT
        or set(weighted) != set(ranked[:FIRST_POOL_COUNT])
        or any(type(number) is not int or not 1 <= number <= 49 for number in weighted)
        or any(
            type(number) is not int or not 1 <= number <= 49
            for number in ranked[:FIRST_POOL_COUNT]
        )
    ):
        raise ValueError("weighted and fused top ten must contain the same ten distinct numbers")
    weighted_rank = {number: index for index, number in enumerate(weighted, start=1)}
    fused_rank = {number: index for index, number in enumerate(ranked[:FIRST_POOL_COUNT], start=1)}
    return tuple(
        sorted(
            weighted_rank,
            key=lambda number: (
                weighted_rank[number] + fused_rank[number],
                fused_rank[number],
                number,
            ),
        )
    )


def tickets_from_components(
    first_ten: tuple[int, ...], supplemental_twenty: tuple[int, ...]
) -> Tickets:
    if len(first_ten) != FIRST_POOL_COUNT or len(set(first_ten)) != FIRST_POOL_COUNT or any(
        type(number) is not int or not 1 <= number <= 49 for number in first_ten
    ):
        raise ValueError("first ten must contain ten distinct valid numbers")
    if len(supplemental_twenty) != 20 or len(set(supplemental_twenty)) != 20 or any(
        type(number) is not int or not 1 <= number <= 49 for number in supplemental_twenty
    ):
        raise ValueError("supplemental pool must contain twenty distinct valid numbers")
    if len(set((*first_ten, *supplemental_twenty))) != RANKED_NUMBER_COUNT:
        raise ValueError("expected disjoint ten-number and twenty-number pools")
    combined = (*first_ten, *supplemental_twenty)
    return tuple(
        tuple(sorted(combined[start : start + NUMBERS_PER_TICKET]))
        for start in range(0, RANKED_NUMBER_COUNT, NUMBERS_PER_TICKET)
    )


def consensus_portfolios(
    history: NumberHistory, old: bool
) -> dict[SupplementMode, Tickets]:
    ranked = ranked_numbers(history, 49)
    first_ten = combine_first_ten(
        weighted_first_ten_from_history(history[-ranker.MINIMUM_HISTORY :], old), ranked
    )
    first_set = set(first_ten)
    ascending = tuple(number for number in range(1, 50) if number not in first_set)[:20]
    fused_tail = ranked[FIRST_POOL_COUNT:RANKED_NUMBER_COUNT]
    return {
        "ascending": tickets_from_components(first_ten, ascending),
        "ranked": tickets_from_components(first_ten, fused_tail),
    }


def consensus_ranked_parent(history: NumberHistory, old: bool) -> Tickets:
    """Return the frozen Borda parent using fused ranks eleven through thirty."""
    return consensus_portfolios(history, old)["ranked"]


def tickets_from_ranked_numbers(
    ordered: tuple[int, ...], allocation: Allocation
) -> Tickets:
    if (
        len(ordered) != RANKED_NUMBER_COUNT
        or len(set(ordered)) != RANKED_NUMBER_COUNT
        or any(type(number) is not int or not 1 <= number <= 49 for number in ordered)
    ):
        raise ValueError("expected thirty distinct integer numbers in 1..49")
    if allocation not in {"consecutive", "serpentine"}:
        raise ValueError("unknown rank-30 allocation")
    tickets: list[list[int]] = [[] for _ in range(TICKET_COUNT)]
    if allocation == "consecutive":
        for ticket_index in range(TICKET_COUNT):
            start = ticket_index * NUMBERS_PER_TICKET
            tickets[ticket_index].extend(ordered[start : start + NUMBERS_PER_TICKET])
    else:
        for round_index in range(NUMBERS_PER_TICKET):
            start = round_index * TICKET_COUNT
            values = ordered[start : start + TICKET_COUNT]
            ticket_order = (
                range(TICKET_COUNT)
                if round_index % 2 == 0
                else range(TICKET_COUNT - 1, -1, -1)
            )
            for ticket_index, number in zip(ticket_order, values, strict=True):
                tickets[ticket_index].append(number)
    result = tuple(tuple(sorted(ticket)) for ticket in tickets)
    if any(len(ticket) != NUMBERS_PER_TICKET for ticket in result):
        raise ValueError("each rank-30 ticket must contain six numbers")
    if len({number for ticket in result for number in ticket}) != RANKED_NUMBER_COUNT:
        raise ValueError("rank-30 allocation must not overlap tickets")
    return result


def rank30_portfolio(history: NumberHistory) -> Tickets:
    return tickets_from_ranked_numbers(ranked_numbers(history, RANKED_NUMBER_COUNT), "consecutive")


def fixed_disjoint_portfolio() -> Tickets:
    return FIXED_DISJOINT_K5


__all__ = [
    "FIXED_DISJOINT_K5",
    "POOL_WIDTHS",
    "combine_first_ten",
    "conditional_counts",
    "consensus_portfolios",
    "consensus_ranked_parent",
    "fair_counts",
    "fixed_disjoint_portfolio",
    "greedy_indices",
    "rank30_portfolio",
    "ranked_numbers",
    "ticket_indices",
    "tickets_from_components",
    "tickets_from_ranked_indices",
    "tickets_from_ranked_numbers",
    "weighted_first_ten_from_history",
    "weighted_pool10_tickets",
    "wide_pool_portfolio",
]
