"""Walk-forward optimization of the first two disjoint Big Lotto K5 tickets."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations, pairwise
from typing import Protocol, cast

from lottolab.application.biglotto_best_layout import validate_big_lotto_tickets
from lottolab.application.biglotto_selection_layout import BigLottoSelectionLayout
from lottolab.application.biglotto_wide_marginal_coverage import WeightedPool10K5
from lottolab.application.historical_replay_adapters import binding_from_implementation
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw, ReplayTicket

MIN_HISTORY = 751
TICKET_COUNT = 5
FRONT_TICKET_COUNT = 2
FRONT_POOL_SIZE = 12
NUMBERS_PER_TICKET = 6
BOUNDARY = 103000081
PARENT_ID = "research_cwmc_weighted_pool10_k5_r2_layout"


class _ParentLayout(Protocol):
    strategy_id: str
    strategy_version: str
    min_history: int

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]: ...


@dataclass(frozen=True, slots=True)
class PartitionChoice:
    """The training-selected front pair and its historical uncovered count."""

    tickets: tuple[tuple[int, ...], tuple[int, ...]]
    covered_training_periods: int
    parent_covered_training_periods: int
    candidate_count: int
    selected_parent: bool


def _checked_tickets(
    tickets: object, *, expected_count: int, label: str
) -> tuple[tuple[int, ...], ...]:
    if not isinstance(tickets, (tuple, list)):
        raise ValueError(f"{label} must contain exactly {expected_count} tickets")
    raw_tickets = cast(Sequence[object], tickets)
    if len(raw_tickets) != expected_count:
        raise ValueError(f"{label} must contain exactly {expected_count} tickets")
    normalized: list[tuple[int, ...]] = []
    for raw_ticket in raw_tickets:
        if not isinstance(raw_ticket, (tuple, list)):
            raise ValueError(f"{label} tickets must be number sequences")
        raw_numbers = cast(Sequence[object], raw_ticket)
        if any(type(number) is not int for number in raw_numbers):
            raise ValueError(f"{label} tickets must contain integer numbers")
        normalized.append(tuple(cast(int, number) for number in raw_numbers))
    result = tuple(normalized)
    validate_big_lotto_tickets(result)
    return result


def _ticket_wins_mask(
    ticket: tuple[int, ...],
    main_occurrences: dict[int, int],
    special_occurrences: dict[int, int],
    current_rule_mask: int,
    all_draws_mask: int,
) -> int:
    """Build an exact any-prize bitset using each historical draw's own rule."""
    at_least_two = 0
    at_least_three = 0
    for first, second in combinations(ticket, 2):
        at_least_two |= main_occurrences[first] & main_occurrences[second]
    for first, second, third in combinations(ticket, 3):
        at_least_three |= (
            main_occurrences[first]
            & main_occurrences[second]
            & main_occurrences[third]
        )

    exact_two = at_least_two & ~at_least_three & all_draws_mask
    special_hit_mask = 0
    for number in ticket:
        special_hit_mask |= special_occurrences[number]
    return at_least_three | (exact_two & special_hit_mask & current_rule_mask)


def choose_front_two_partition(
    history: tuple[ReplayDraw, ...],
    target: ReplayDraw,
    parent_tickets: tuple[ReplayTicket, ...],
) -> PartitionChoice:
    """Select one of all 462 complementary partitions using prior draws only."""
    if target.lottery_type is not LotteryType.BIG_LOTTO:
        raise ValueError("target must be a Big Lotto draw")
    if len(history) != MIN_HISTORY:
        raise ValueError(f"exactly {MIN_HISTORY} prior draws are required")
    if any(
        draw.lottery_type is not LotteryType.BIG_LOTTO
        or draw.sort_key >= target.sort_key
        for draw in history
    ):
        raise ValueError("history must contain only earlier Big Lotto draws")
    if any(
        previous.sort_key >= current.sort_key
        for previous, current in pairwise(history)
    ):
        raise ValueError("history must be chronologically ordered")
    if any(draw.special_number is None for draw in history):
        raise ValueError("historical special numbers must be complete")

    parent = _checked_tickets(
        tuple(ticket.main_numbers for ticket in parent_tickets),
        expected_count=TICKET_COUNT,
        label="parent portfolio",
    )
    if tuple(ticket.ticket_position for ticket in parent_tickets) != tuple(
        range(1, TICKET_COUNT + 1)
    ) or any(ticket.special_number is not None for ticket in parent_tickets):
        raise ValueError("parent tickets must be ordered main-number-only K5 tickets")
    pool = tuple(sorted(number for ticket in parent[:2] for number in ticket))
    if len(pool) != FRONT_POOL_SIZE or len(set(pool)) != FRONT_POOL_SIZE:
        raise ValueError("parent front pair must contain twelve distinct numbers")
    if any(
        set(pool).intersection(ticket) for ticket in parent[FRONT_TICKET_COUNT:]
    ):
        raise ValueError("parent front pair must be disjoint from its last three tickets")
    if len({number for ticket in parent for number in ticket}) != 30:
        raise ValueError("parent portfolio must contain thirty disjoint numbers")

    portfolio_numbers = tuple(
        sorted({number for ticket in parent for number in ticket})
    )
    main_occurrences = {number: 0 for number in portfolio_numbers}
    special_occurrences = {number: 0 for number in portfolio_numbers}
    current_rule_mask = 0
    for index, draw in enumerate(history):
        draw_bit = 1 << index
        drawn = set(draw.main_numbers)
        for number in portfolio_numbers:
            if number in drawn:
                main_occurrences[number] |= draw_bit
            if number == draw.special_number:
                special_occurrences[number] |= draw_bit
        if int(draw.draw_number) >= BOUNDARY:
            current_rule_mask |= draw_bit

    all_draws_mask = (1 << len(history)) - 1
    fixed_last_three_mask = 0
    for ticket in parent[FRONT_TICKET_COUNT:]:
        fixed_last_three_mask |= _ticket_wins_mask(
            ticket,
            main_occurrences,
            special_occurrences,
            current_rule_mask,
            all_draws_mask,
        )
    available_mask = all_draws_mask & ~fixed_last_three_mask

    parent_first, parent_second = parent[0], parent[1]
    normalized_parent_pair = (
        (parent_first, parent_second)
        if parent_first < parent_second
        else (parent_second, parent_first)
    )
    smallest, *other_numbers = pool
    candidates: list[tuple[tuple[int, ...], tuple[int, ...]]] = []
    for selected in combinations(other_numbers, NUMBERS_PER_TICKET - 1):
        first_ticket = tuple(sorted((smallest, *selected)))
        second_ticket = tuple(number for number in pool if number not in first_ticket)
        candidates.append((first_ticket, second_ticket))
    if len(candidates) != 462:
        raise AssertionError("the front pair must have exactly 462 partitions")

    scores: list[int] = []
    for first_ticket, second_ticket in candidates:
        covered = _ticket_wins_mask(
            first_ticket,
            main_occurrences,
            special_occurrences,
            current_rule_mask,
            all_draws_mask,
        ) | _ticket_wins_mask(
            second_ticket,
            main_occurrences,
            special_occurrences,
            current_rule_mask,
            all_draws_mask,
        )
        scores.append((covered & available_mask).bit_count())

    parent_index = candidates.index(normalized_parent_pair)
    parent_score = scores[parent_index]
    best_score = max(scores)
    if parent_score == best_score:
        best_index = parent_index
    else:
        best_index = next(index for index, score in enumerate(scores) if score == best_score)
    return PartitionChoice(
        tickets=candidates[best_index],
        covered_training_periods=scores[best_index],
        parent_covered_training_periods=parent_score,
        candidate_count=len(candidates),
        selected_parent=best_index == parent_index,
    )


class FrontTwoPartitionK5:
    """Keep the weighted-pool-10 layout's last three tickets and optimize two."""

    strategy_id = "research_cwmc_weighted_pool10_front12_partition_k5_r4"
    strategy_name = "大樂透 K5 加權10結構版前兩注462種歷史最優分配"
    strategy_version = "CWMC_FRONT12_PARTITION_V1"
    native_ticket_count = TICKET_COUNT
    min_history = MIN_HISTORY

    def __init__(self) -> None:
        parent_binding = binding_from_implementation(WeightedPool10K5())
        self._parent = cast(_ParentLayout, BigLottoSelectionLayout(parent_binding))
        if self._parent.strategy_id != PARENT_ID:
            raise ValueError("parent implementation has a different strategy ID")
        self.min_history = self._parent.min_history

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        if len(history) < self.min_history:
            raise ValueError(f"at least {self.min_history} prior draws are required")
        if target.lottery_type is not LotteryType.BIG_LOTTO or any(
            draw.lottery_type is not LotteryType.BIG_LOTTO
            or draw.sort_key >= target.sort_key
            for draw in history
        ):
            raise ValueError("history must contain only strictly earlier Big Lotto draws")
        if any(previous.sort_key >= current.sort_key for previous, current in pairwise(history)):
            raise ValueError("history must be chronologically ordered")
        training_history = history[-self.min_history :]
        parent_tickets = self._parent.get_replay_tickets(training_history, target)
        choice = choose_front_two_partition(training_history, target, parent_tickets)
        tickets = (*choice.tickets, *(ticket.main_numbers for ticket in parent_tickets[2:]))
        return tuple(
            ReplayTicket(ticket_position=index, main_numbers=numbers)
            for index, numbers in enumerate(tickets, start=1)
        )


__all__ = [
    "BOUNDARY",
    "MIN_HISTORY",
    "PARENT_ID",
    "FrontTwoPartitionK5",
    "PartitionChoice",
    "choose_front_two_partition",
]
