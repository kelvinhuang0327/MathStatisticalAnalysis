"""Fixed equal-weight consensus of two Big Lotto K5 top-ten rankings."""

from __future__ import annotations

from typing import ClassVar, Literal

from lottolab.application.biglotto_best_layout import Tickets
from lottolab.application.biglotto_cross_k5 import (
    tickets_from_components,
    weighted_first_ten,
)
from lottolab.domain.draws import LotteryType
from lottolab.research import (
    biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1 as ranker,
)
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InsufficientHistory,
    InvalidOutput,
    RejectPrediction,
    TargetAwarePortfolioBetAdapter,
)

type SupplementMode = Literal["ascending", "ranked"]

MINIMUM_HISTORY = ranker.MINIMUM_HISTORY
FIRST_POOL_COUNT = 10
RANKED_NUMBER_COUNT = 30
TICKET_COUNT = 5


def _issue(value: str) -> int:
    if type(value) is not str or not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise InvalidOutput("expected positive decimal issue")
    return int(value)


def combine_first_ten(
    weighted: tuple[int, ...], ranked: tuple[int, ...]
) -> tuple[int, ...]:
    """Combine the shared ten-number set by fixed equal-weight Borda ranks."""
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


def _ranked_numbers(history: tuple[CausalDrawRow, ...], target_draw_id: str) -> tuple[int, ...]:
    target = _issue(target_draw_id)
    if len(history) < MINIMUM_HISTORY:
        raise InsufficientHistory(
            f"need at least {MINIMUM_HISTORY} earlier draws; got {len(history)}"
        )
    previous_issue = 0
    previous_date = ""
    for row in history:
        issue = _issue(row.draw)
        if not previous_issue < issue < target or row.date <= previous_date:
            raise InvalidOutput("history must be chronological and strictly prior")
        previous_issue, previous_date = issue, row.date

    recent = history[-MINIMUM_HISTORY:]
    ordered = ranker.calculate_fused_number_ranking(
        tuple(row.numbers for row in recent), len(recent)
    ).ORDERED_NUMBERS
    if (
        len(ordered) != 49
        or len(set(ordered)) != 49
        or any(type(number) is not int or not 1 <= number <= 49 for number in ordered)
    ):
        raise ValueError("fused ranking did not return each Big Lotto number exactly once")
    return ordered


def consensus_first_ten(
    history: tuple[CausalDrawRow, ...], target_draw_id: str
) -> tuple[int, ...]:
    """Return the frozen Borda order for the weighted and fused top-ten set."""
    target = _issue(target_draw_id)
    ranked = _ranked_numbers(history, str(target))
    weighted = weighted_first_ten(history, str(target))
    return combine_first_ten(weighted, ranked)


def consensus_portfolio(
    history: tuple[CausalDrawRow, ...], target_draw_id: str, supplement: SupplementMode
) -> Tickets:
    """Build one five-ticket layout with the consensus top ten and a fixed supplement."""
    if supplement not in {"ascending", "ranked"}:
        raise ValueError("unknown supplemental pool mode")
    return consensus_portfolios(history, target_draw_id)[supplement]


def consensus_portfolios(
    history: tuple[CausalDrawRow, ...], target_draw_id: str
) -> dict[SupplementMode, Tickets]:
    """Build both frozen supplements from one causal fused-ranking calculation."""
    target = _issue(target_draw_id)
    ranked = _ranked_numbers(history, str(target))
    first_ten = combine_first_ten(
        weighted_first_ten(history, str(target)), ranked
    )
    first_set = set(first_ten)
    ascending = tuple(number for number in range(1, 50) if number not in first_set)[:20]
    fused_tail = tuple(ranked[FIRST_POOL_COUNT:RANKED_NUMBER_COUNT])
    return {
        "ascending": tickets_from_components(first_ten, ascending),
        "ranked": tickets_from_components(first_ten, fused_tail),
    }


class _ConsensusK5(TargetAwarePortfolioBetAdapter):
    native_ticket_count = TICKET_COUNT
    min_history = MINIMUM_HISTORY
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)
    supplement: ClassVar[SupplementMode]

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
            raise RejectPrediction("consensus K5 requires an exact target issue")
        return consensus_portfolio(history, str(self._target), self.supplement)


class ConsensusAscendingSupplementK5(_ConsensusK5):
    """Equal-weight Borda top ten followed by ascending remaining numbers."""

    strategy_id = "research_cwmc_consensus_borda10_ascending_k5_r6"
    strategy_name = "大樂透 K5 加權與融合名次等權前十加小號補號"
    strategy_version = "CWMC_CONSENSUS_V1"
    supplement: ClassVar[SupplementMode] = "ascending"


class ConsensusRankedSupplementK5(_ConsensusK5):
    """Equal-weight Borda top ten followed by fused ranks eleven to thirty."""

    strategy_id = "research_cwmc_consensus_borda10_ranked_k5_r6"
    strategy_name = "大樂透 K5 加權與融合名次等權前十加排名補號"
    strategy_version = "CWMC_CONSENSUS_V1"
    supplement: ClassVar[SupplementMode] = "ranked"


__all__ = [
    "ConsensusAscendingSupplementK5",
    "ConsensusRankedSupplementK5",
    "combine_first_ten",
    "consensus_first_ten",
    "consensus_portfolio",
    "consensus_portfolios",
]
