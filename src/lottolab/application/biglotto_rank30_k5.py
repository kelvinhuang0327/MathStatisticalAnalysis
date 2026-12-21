"""Unoverlapped K5 layouts using the fused ranking's first thirty numbers."""

from __future__ import annotations

from typing import ClassVar, Literal

from lottolab.application.biglotto_best_layout import Tickets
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

type Allocation = Literal["consecutive", "serpentine"]
RANKED_NUMBER_COUNT = 30
TICKET_COUNT = 5
NUMBERS_PER_TICKET = 6


def tickets_from_ranked_numbers(
    ranked_numbers: tuple[int, ...], allocation: Allocation
) -> Tickets:
    """Partition exactly thirty ranked values into five disjoint six-number tickets."""

    if (
        len(ranked_numbers) != RANKED_NUMBER_COUNT
        or len(set(ranked_numbers)) != RANKED_NUMBER_COUNT
        or any(type(number) is not int or not 1 <= number <= 49 for number in ranked_numbers)
    ):
        raise ValueError("expected thirty distinct integer numbers in 1..49")
    if allocation not in {"consecutive", "serpentine"}:
        raise ValueError("unknown rank-30 allocation")

    tickets: list[list[int]] = [[] for _ in range(TICKET_COUNT)]
    if allocation == "consecutive":
        for ticket_index in range(TICKET_COUNT):
            start = ticket_index * NUMBERS_PER_TICKET
            tickets[ticket_index].extend(
                ranked_numbers[start : start + NUMBERS_PER_TICKET]
            )
    else:
        for round_index in range(NUMBERS_PER_TICKET):
            start = round_index * TICKET_COUNT
            numbers = ranked_numbers[start : start + TICKET_COUNT]
            ticket_order = (
                range(TICKET_COUNT)
                if round_index % 2 == 0
                else range(TICKET_COUNT - 1, -1, -1)
            )
            for ticket_index, number in zip(ticket_order, numbers, strict=True):
                tickets[ticket_index].append(number)

    result = tuple(tuple(sorted(ticket)) for ticket in tickets)
    if any(len(ticket) != NUMBERS_PER_TICKET for ticket in result):
        raise ValueError("each rank-30 ticket must contain six numbers")
    if len({number for ticket in result for number in ticket}) != RANKED_NUMBER_COUNT:
        raise ValueError("rank-30 allocation must not overlap tickets")
    return result


def _issue(value: str) -> int:
    if type(value) is not str or not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise InvalidOutput("expected positive decimal issue")
    return int(value)


class Rank30K5(TargetAwarePortfolioBetAdapter):
    """Target-aware fused-ranking K5 allocation with a frozen rank partition."""

    strategy_id = "research_cwmc_rank30_consecutive_k5_r3"
    strategy_name = "大樂透 K5 融合排名前30號連續分組"
    strategy_version = "CWMC_RANK30_V1"
    native_ticket_count = TICKET_COUNT
    min_history = ranker.MINIMUM_HISTORY
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)
    allocation: ClassVar[Allocation] = "consecutive"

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
            raise RejectPrediction("rank-30 K5 requires a target issue")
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
        return tickets_from_ranked_numbers(ordered, self.allocation)


class Rank30SerpentineK5(Rank30K5):
    """Distribute each consecutive block of five ranks across ticket positions."""

    strategy_id = "research_cwmc_rank30_serpentine_k5_r3"
    strategy_name = "大樂透 K5 融合排名前30號蛇形分組"
    allocation: ClassVar[Allocation] = "serpentine"


__all__ = [
    "Rank30K5",
    "Rank30SerpentineK5",
    "tickets_from_ranked_numbers",
]
