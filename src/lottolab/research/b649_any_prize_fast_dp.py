"""Fast exact OFFICIAL_ANY_PRIZE coverage for Big Lotto by dynamic programming.

An OFFICIAL_ANY_PRIZE outcome is a main draw plus a special; whether a ticket
wins depends only on the seven-number set ``D`` they form (a ticket wins when it
holds at least three members of ``D``), and each seven-set is seven outcomes.
So the portfolio loses on exactly the seven-sets that meet every ticket in at
most two numbers.

This module counts those losing seven-sets without enumerating them. It walks
the 49 numbers once and keeps, for every choice of numbers so far, how many of
them each ticket holds (0, 1 or 2, a base-3 digit per ticket) and how many
numbers were chosen (0..7). A number joins only if every ticket holding it is
still below the threshold. The table has ``8 * 3**K`` cells, so K=11 runs in
well under a second and K=13 in a few seconds, against minutes for a full
enumeration.

The same table supports a cheap one-number swap score: build it once for a
ticket with one number removed, undo one other number's step, and redo that
step with the ticket included. :func:`swap_scores` uses this to score every
replacement of one number of one ticket. The module is generic over pool,
ticket size, outcome size and threshold so tests can compare it with brute
force on small lotteries.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass
from math import comb
from typing import Final

import numpy as np
import numpy.typing as npt

type Ticket = tuple[int, ...]
type Table = npt.NDArray[np.int64]
type Mask = npt.NDArray[np.bool_]

MAX_TICKETS: Final = 14


@dataclass(frozen=True, slots=True)
class Lottery:
    """Tickets of ``ticket_size`` from ``1..pool``; an outcome is an
    ``outcome_size``-subset; a ticket wins when it holds ``threshold`` of it;
    ``outcomes_per_set`` outcomes share each subset."""

    pool: int
    ticket_size: int
    outcome_size: int
    threshold: int
    outcomes_per_set: int = 1

    @property
    def outcome_count(self) -> int:
        return comb(self.pool, self.outcome_size) * self.outcomes_per_set


# Main draw of 6 plus the special form a 7-set; each 7-set is 7 outcomes.
BIG_LOTTO: Final = Lottery(pool=49, ticket_size=6, outcome_size=7, threshold=3, outcomes_per_set=7)


class _Space:
    """Digit layout for ``ticket_count`` tickets (base ``threshold``)."""

    def __init__(self, lottery: Lottery, ticket_count: int) -> None:
        if not 1 <= ticket_count <= MAX_TICKETS:
            raise ValueError(f"ticket_count must be 1..{MAX_TICKETS}")
        self.lottery = lottery
        self.base = lottery.threshold
        self.size = self.base**ticket_count
        codes = np.arange(self.size, dtype=np.int64)
        self.digits = np.empty((ticket_count, self.size), dtype=np.int8)
        for index in range(ticket_count):
            self.digits[index] = (codes // self.base**index) % self.base
        self._cache: dict[tuple[int, ...], tuple[Mask, npt.NDArray[np.int64], int]] = {}

    def step(self, signature: tuple[int, ...]) -> tuple[Mask, npt.NDArray[np.int64], int]:
        """Codes where every listed ticket is below threshold, and the shift."""
        cached = self._cache.get(signature)
        if cached is not None:
            return cached
        if signature:
            valid = np.all(self.digits[list(signature)] < self.base - 1, axis=0)
        else:
            valid = np.ones(self.size, dtype=np.bool_)
        delta = sum(self.base**index for index in signature)
        sources = np.flatnonzero(valid)
        result = (valid, sources, delta)
        self._cache[signature] = result
        return result


def _signatures(lottery: Lottery, tickets: Sequence[Sequence[int]]) -> list[tuple[int, ...]]:
    holders: list[list[int]] = [[] for _ in range(lottery.pool + 1)]
    for index, ticket in enumerate(tickets):
        if len(set(ticket)) != lottery.ticket_size:
            raise ValueError(f"ticket {index} must have {lottery.ticket_size} distinct numbers")
        for number in ticket:
            if not 1 <= number <= lottery.pool:
                raise ValueError(f"number {number} is outside 1..{lottery.pool}")
            holders[number].append(index)
    return [tuple(holders[number]) for number in range(1, lottery.pool + 1)]


def _forward(table: Table, space: _Space, signature: tuple[int, ...]) -> None:
    _, sources, delta = space.step(signature)
    table[1:, sources + delta] += table[:-1, sources]


def _backward(table: Table, space: _Space, signature: tuple[int, ...]) -> Table:
    """Return the table before ``signature``'s number was added."""
    _, sources, delta = space.step(signature)
    old = table.copy()
    for layer in range(1, table.shape[0]):
        old[layer, sources + delta] -= old[layer - 1, sources]
    return old


def _build(space: _Space, signatures: Sequence[tuple[int, ...]]) -> Table:
    table = np.zeros((space.lottery.outcome_size + 1, space.size), dtype=np.int64)
    table[0, 0] = 1
    for signature in signatures:
        _forward(table, space, signature)
    return table


def losing_sets(tickets: Sequence[Sequence[int]], lottery: Lottery = BIG_LOTTO) -> int:
    """Outcome subsets that meet every ticket in fewer than ``threshold`` numbers."""
    space = _Space(lottery, len(tickets))
    table = _build(space, _signatures(lottery, tickets))
    return int(table[lottery.outcome_size].sum())


def covered_outcomes(tickets: Sequence[Sequence[int]], lottery: Lottery = BIG_LOTTO) -> int:
    """Outcomes on which at least one ticket wins."""
    losing = losing_sets(tickets, lottery)
    return (comb(lottery.pool, lottery.outcome_size) - losing) * lottery.outcomes_per_set


def _losing_after_reassign(
    table: Table, space: _Space, before: tuple[int, ...], after: tuple[int, ...]
) -> int:
    """Losing subsets once one number's step changes from ``before`` to ``after``.

    Only the layers below the top are undone, one row at a time: the top layer's
    sum follows from ``sum(table[top]) = sum(without[top]) + sum(without[top-1]
    over codes valid for before)``.
    """
    top = table.shape[0] - 1
    _, sources, delta = space.step(before)
    previous = table[0].copy()
    for layer in range(1, top):
        current = table[layer].copy()
        current[sources + delta] -= previous[sources]
        previous = current
    valid_before, _, _ = space.step(before)
    valid_after, _, _ = space.step(after)
    return (
        int(table[top].sum()) - int(previous[valid_before].sum()) + int(previous[valid_after].sum())
    )


def _swap_scores_from_table(
    table: Table,
    space: _Space,
    signatures: Sequence[tuple[int, ...]],
    tickets: Sequence[Sequence[int]],
    ticket_index: int,
    removed: int,
) -> dict[int, int]:
    lottery = space.lottery
    target = tuple(tickets[ticket_index])
    if removed not in target:
        raise ValueError(f"{removed} is not in ticket {ticket_index}")
    kept = {number for number in target if number != removed}
    removed_signature = signatures[removed - 1]
    reduced_signature = tuple(i for i in removed_signature if i != ticket_index)
    reduced = _backward(table, space, removed_signature)
    _forward(reduced, space, reduced_signature)
    total = comb(lottery.pool, lottery.outcome_size)
    scores: dict[int, int] = {}
    for number in range(1, lottery.pool + 1):
        if number in kept:
            continue
        before = reduced_signature if number == removed else signatures[number - 1]
        after = tuple(sorted((*before, ticket_index)))
        losing = _losing_after_reassign(reduced, space, before, after)
        scores[number] = (total - losing) * lottery.outcomes_per_set
    return scores


def swap_scores(
    tickets: Sequence[Sequence[int]], ticket_index: int, removed: int, lottery: Lottery = BIG_LOTTO
) -> dict[int, int]:
    """Covered outcomes after replacing ``removed`` in one ticket by each number.

    Keys are every number not already in that ticket; ``removed`` itself maps to
    the current coverage.
    """
    space = _Space(lottery, len(tickets))
    signatures = _signatures(lottery, tickets)
    table = _build(space, signatures)
    return _swap_scores_from_table(table, space, signatures, tickets, ticket_index, removed)


@dataclass(frozen=True, slots=True)
class ClimbResult:
    tickets: tuple[Ticket, ...]
    covered: int
    start_covered: int
    moves: int


def swap_climb(
    tickets: Sequence[Sequence[int]],
    lottery: Lottery = BIG_LOTTO,
    *,
    max_moves: int | None = None,
) -> ClimbResult:
    """Best-improvement hill climb over one-number swaps.

    Each round scores every (ticket, number, replacement) and applies the best
    strict improvement; ties go to the lowest ticket, removed number and new
    number, so the result is deterministic. Stops at a local optimum.
    """
    current = [tuple(sorted(ticket)) for ticket in tickets]
    covered = covered_outcomes(current, lottery)
    start = covered
    moves = 0
    space = _Space(lottery, len(current))
    while max_moves is None or moves < max_moves:
        best: tuple[int, int, int, int] | None = None
        signatures = _signatures(lottery, current)
        table = _build(space, signatures)
        for index, ticket in enumerate(current):
            for removed in ticket:
                scores = _swap_scores_from_table(table, space, signatures, current, index, removed)
                for number, score in sorted(scores.items()):
                    if score > covered and (best is None or score > best[0]):
                        best = (score, index, removed, number)
        if best is None:
            break
        covered, index, removed, number = best
        current[index] = tuple(sorted({*current[index]} - {removed} | {number}))
        moves += 1
    return ClimbResult(tuple(sorted(current)), covered, start, moves)


def kick_search(
    tickets: Sequence[Sequence[int]],
    lottery: Lottery = BIG_LOTTO,
    *,
    kicks: int,
    seed: int = 0,
    kick_size: int = 2,
) -> ClimbResult:
    """Iterated local search: climb, then repeatedly apply ``kick_size`` random
    one-number swaps and climb again, keeping the result only if it is better.

    Deterministic for a given seed. ``moves`` counts accepted kicks.
    """
    rng = random.Random(seed)
    best = swap_climb(tickets, lottery)
    start = best.start_covered
    accepted = 0
    for _ in range(kicks):
        trial = [list(ticket) for ticket in best.tickets]
        for _ in range(kick_size):
            ticket = trial[rng.randrange(len(trial))]
            unused = [n for n in range(1, lottery.pool + 1) if n not in ticket]
            ticket[rng.randrange(len(ticket))] = rng.choice(unused)
        result = swap_climb(trial, lottery)
        if result.covered > best.covered:
            best = result
            accepted += 1
    return ClimbResult(best.tickets, best.covered, start, accepted)
