"""Keep the first two fused-rank K5 tickets and interleave the ranked tail."""

from __future__ import annotations

from typing import ClassVar

from lottolab.application.biglotto_best_layout import Tickets
from lottolab.application.biglotto_rank30_k5 import (
    NUMBERS_PER_TICKET,
    RANKED_NUMBER_COUNT,
    TICKET_COUNT,
    tickets_from_ranked_numbers,
)
from lottolab.domain.draws import LotteryType
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as ranker,
)
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InvalidOutput,
    RejectPrediction,
    TargetAwarePortfolioBetAdapter,
)

TAIL_TICKET_COUNT = TICKET_COUNT - 2
TAIL_START_INDEX = 2 * NUMBERS_PER_TICKET


def tickets_from_interleaved_ranked_tail(ranked_numbers: tuple[int, ...]) -> Tickets:
    """Preserve ranks 1-12 and distribute ranks 13-30 round-robin across tails."""

    consecutive = tickets_from_ranked_numbers(ranked_numbers, "consecutive")
    tail = ranked_numbers[TAIL_START_INDEX:]
    interleaved = tuple(
        tuple(sorted(tail[offset::TAIL_TICKET_COUNT]))
        for offset in range(TAIL_TICKET_COUNT)
    )
    tickets = (*consecutive[:2], *interleaved)
    if (
        len(tickets) != TICKET_COUNT
        or any(len(ticket) != NUMBERS_PER_TICKET for ticket in tickets)
        or len({number for ticket in tickets for number in ticket}) != RANKED_NUMBER_COUNT
    ):
        raise ValueError("interleaved rank-30 allocation must be five disjoint K5 tickets")
    return tickets


def _issue(value: str) -> int:
    if type(value) is not str or not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise InvalidOutput("expected positive decimal issue")
    return int(value)


class InterleavedRank30TailK5(TargetAwarePortfolioBetAdapter):
    """Rank 30 numbers causally, then keep the first two tickets fixed."""

    strategy_id = "research_cwmc_rank30_interleaved_tail_k5_r6"
    strategy_name = "大樂透 K5 融合排名固定前兩注交錯後三注"
    strategy_version = "CWMC_RANK30_INTERLEAVED_TAIL_V1"
    native_ticket_count = TICKET_COUNT
    min_history = ranker.MINIMUM_HISTORY
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)

    def __init__(self, target: int | None = None) -> None:
        self._target = target

    def get_bets_for_target(
        self, history: object, lottery_type: LotteryType, target_draw_id: str
    ) -> Tickets:
        return type(self)(_issue(target_draw_id)).get_bets(history, lottery_type)

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> Tickets:
        del lottery_type
        if self._target is None:
            raise RejectPrediction("interleaved rank-30 K5 requires a target issue")
        previous_issue = 0
        previous_date = ""
        for row in history:
            issue = _issue(row.draw)
            if not previous_issue < issue < self._target or row.date <= previous_date:
                raise InvalidOutput("history must be chronological and strictly prior")
            previous_issue, previous_date = issue, row.date

        prior_numbers = tuple(row.numbers for row in history[-self.min_history :])
        ordered = ranker.calculate_fused_number_ranking(
            prior_numbers, len(prior_numbers)
        ).ORDERED_NUMBERS[:RANKED_NUMBER_COUNT]
        return tickets_from_interleaved_ranked_tail(ordered)


__all__ = ["InterleavedRank30TailK5", "tickets_from_interleaved_ranked_tail"]
