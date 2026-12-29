"""Causal K5 Borda portfolio with one strict-improvement ranked-tail swap."""

from __future__ import annotations

from itertools import pairwise
from typing import ClassVar, cast

import numpy as np

from lottolab.application.biglotto_best_layout import Tickets
from lottolab.application.biglotto_consensus_k5 import combine_first_ten
from lottolab.application.biglotto_cross_k5 import tickets_from_components, weighted_first_ten
from lottolab.domain.draws import LotteryType
from lottolab.domain.era_scorer import BOUNDARY
from lottolab.domain.historical_replay import ReplayDraw, ReplayTicket
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as ranker,
)
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    RejectPrediction,
    TargetAwarePortfolioBetAdapter,
)

MIN_HISTORY = 751
REMOVED_RANKS = tuple(range(21, 31))
INCOMING_RANKS = tuple(range(31, 36))
_TICKET_COUNT = 5


def _ticket_mask(numbers: tuple[int, ...]) -> int:
    return sum(1 << (number - 1) for number in numbers)


def _draw_mask(numbers: tuple[int, ...]) -> int:
    return sum(1 << (number - 1) for number in numbers)


def _ticket_successes(ticket_masks: np.ndarray, history: tuple[ReplayDraw, ...]) -> np.ndarray:
    draw_masks = np.fromiter(
        (_draw_mask(draw.main_numbers) for draw in history),
        dtype=np.uint64,
        count=len(history),
    )
    special_masks = np.fromiter(
        (
            0 if draw.special_number is None else 1 << (draw.special_number - 1)
            for draw in history
        ),
        dtype=np.uint64,
        count=len(history),
    )
    current_rule = np.fromiter(
        (int(draw.draw_number) >= BOUNDARY for draw in history),
        dtype=np.bool_,
        count=len(history),
    )
    hits = np.bitwise_count(np.bitwise_and(ticket_masks[:, None], draw_masks[None, :]))
    special_hits = np.bitwise_and(ticket_masks[:, None], special_masks[None, :]) != 0
    return (hits >= 3) | ((hits >= 2) & special_hits & current_rule[None, :])


def _select_portfolio(history: tuple[ReplayDraw, ...], target: ReplayDraw) -> Tickets:
    """Build the Borda baseline and select a strict-improvement one-number swap."""
    if len(history) < MIN_HISTORY:
        raise ValueError(f"need {MIN_HISTORY} earlier draws; got {len(history)}")
    if target.lottery_type is not LotteryType.BIG_LOTTO:
        raise ValueError("target must be a Big Lotto draw")
    if any(
        draw.lottery_type is not LotteryType.BIG_LOTTO or draw.sort_key >= target.sort_key
        for draw in history
    ):
        raise ValueError("history must contain only strictly earlier Big Lotto draws")
    if any(first.sort_key >= second.sort_key for first, second in pairwise(history)):
        raise ValueError("history must be strictly chronological")

    recent = history[-MIN_HISTORY:]
    if any(
        draw.special_number is None
        or type(draw.special_number) is not int
        or not 1 <= draw.special_number <= 49
        or draw.special_number in draw.main_numbers
        for draw in recent
    ):
        raise ValueError("all 751 training draws need a valid historical special number")

    causal_rows = tuple(
        CausalDrawRow(
            draw=draw.draw_number,
            date=draw.draw_date.isoformat(),
            numbers=draw.main_numbers,
        )
        for draw in recent
    )
    ranked = ranker.calculate_fused_number_ranking(
        tuple(draw.main_numbers for draw in recent), len(recent)
    ).ORDERED_NUMBERS
    first_ten = combine_first_ten(
        weighted_first_ten(causal_rows, target.draw_number), ranked
    )
    baseline = tickets_from_components(first_ten, ranked[10:30])
    if len(baseline) != _TICKET_COUNT:
        raise ValueError("Borda baseline must contain five tickets")

    ticket_masks = tuple(_ticket_mask(ticket) for ticket in baseline)
    baseline_wins = _ticket_successes(
        np.asarray(ticket_masks, dtype=np.uint64), recent
    )
    baseline_portfolio_wins = np.any(baseline_wins, axis=0)
    baseline_score = int(np.count_nonzero(baseline_portfolio_wins))

    best_score = baseline_score
    best_portfolio = baseline
    candidate_masks: list[int] = []
    candidate_slots: list[int] = []
    candidate_portfolios: list[Tickets] = []
    for removed_rank in REMOVED_RANKS:
        removed_number = ranked[removed_rank - 1]
        matching_slots = tuple(
            index for index, ticket in enumerate(baseline) if removed_number in ticket
        )
        if len(matching_slots) != 1 or matching_slots[0] < 3:
            raise ValueError("ranks 21-30 must each occur once in Borda tickets four or five")
        slot = matching_slots[0]
        for incoming_rank in INCOMING_RANKS:
            incoming_number = ranked[incoming_rank - 1]
            changed_ticket = tuple(
                sorted(
                    incoming_number if number == removed_number else number
                    for number in baseline[slot]
                )
            )
            portfolio = (*baseline[:slot], changed_ticket, *baseline[slot + 1 :])
            if len({number for ticket in portfolio for number in ticket}) != 30:
                raise ValueError("ranked-tail replacement must keep all 30 numbers disjoint")
            candidate_masks.append(_ticket_mask(changed_ticket))
            candidate_slots.append(slot)
            candidate_portfolios.append(portfolio)

    candidate_successes = _ticket_successes(
        np.asarray(candidate_masks, dtype=np.uint64), recent
    )
    unaffected_successes: dict[int, np.ndarray] = {
        slot: np.any(np.delete(baseline_wins, slot, axis=0), axis=0)
        for slot in set(candidate_slots)
    }
    for index, (slot, candidate_wins) in enumerate(
        zip(candidate_slots, candidate_successes, strict=True)
    ):
        score = int(np.count_nonzero(unaffected_successes[slot] | candidate_wins))
        if score > best_score:
            best_score = score
            best_portfolio = candidate_portfolios[index]
    return cast(Tickets, best_portfolio)


class FusedTailSingleReplacementK5(TargetAwarePortfolioBetAdapter):
    """Borda top-ten K5 with a prior-751-draw ranked-tail replacement search."""

    strategy_id = "research_cwmc_borda_ranked_tail_single_replacement_k5_r1"
    strategy_name = "大樂透 K5 Borda 排名尾段單號替換"
    strategy_version = "CWMC_BORDA_RANKED_TAIL_SINGLE_REPLACEMENT_V1"
    native_ticket_count = _TICKET_COUNT
    min_history = MIN_HISTORY
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        tickets = _select_portfolio(history, target)
        return tuple(
            ReplayTicket(ticket_position=index, main_numbers=ticket)
            for index, ticket in enumerate(tickets, start=1)
        )

    def get_bets_for_target(
        self, history: object, lottery_type: LotteryType, target_draw_id: str
    ) -> Tickets:
        del history, lottery_type, target_draw_id
        raise RejectPrediction(
            "ranked-tail replacement requires the replay API's historical special numbers"
        )

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> Tickets:
        del history, lottery_type
        raise RejectPrediction(
            "ranked-tail replacement requires the replay API's historical special numbers"
        )


__all__ = ["FusedTailSingleReplacementK5"]
