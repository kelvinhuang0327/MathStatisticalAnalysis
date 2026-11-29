"""Causal weighted-subset K2/K3 portfolio candidates for BIG_LOTTO.

The base portfolio contract has no target-draw argument, so its standard
``get_bets`` call fails closed. Callers with the exact public target ID can use
``get_bets_for_target``; it keeps the research method's target-scoped hash and
checks that the target follows the supplied causal history.
"""

from __future__ import annotations

import hashlib
from contextvars import ContextVar
from typing import ClassVar

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InsufficientHistory,
    InvalidOutput,
    RejectPrediction,
    TargetAwarePortfolioBetAdapter,
)

_METHOD_ID = "CAUSAL_WEIGHTED_SUBSET_ODDS_V1"
_METHOD_VERSION = "1.0.0"
_STRATEGY_VERSION = f"{_METHOD_ID}_{_METHOD_VERSION}"
_HASH_DOMAIN = "NUMBER2_CAUSAL_MATCHED_DISJOINT_CONTROL_V1"
_TICKET_SIZE = 6
_NUMBER_MIN = 1
_NUMBER_MAX = 49
_ALPHA = 6
_BETA = 43
_WARMUP_COUNT = 878
COHORT_COUNT = 1317
COHORT_DRAW_IDS_SHA256 = "f8b81e607bcba83c8854176106baab504a0e357738d8e42bba27c02a11d15bc9"
COHORT_INPUT_SHA256 = "5317b0f0e84f78643a64680ce3ca4c71bf68687c927fa6725efe9be643775bb6"
WEIGHTED_SUBSET_IDS = frozenset(
    {"research_causal_weighted_subset_odds_k2", "research_causal_weighted_subset_odds_k3"}
)
_TARGET_DRAW_ID: ContextVar[str | None] = ContextVar(
    "causal_weighted_subset_target_draw_id", default=None
)


def _parse_draw_id(draw_id: object, strategy_id: str, *, role: str) -> int:
    if type(draw_id) is not str or not draw_id or not draw_id.isascii() or not draw_id.isdecimal():
        raise InvalidOutput(f"{strategy_id}: {role} draw id must be ASCII decimal text")
    return int(draw_id)


def _validate_causal_cutoff(
    history: tuple[CausalDrawRow, ...], strategy_id: str, target_draw_id: str
) -> None:
    target_number = _parse_draw_id(target_draw_id, strategy_id, role="target")
    previous_number: int | None = None
    previous_date: str | None = None
    for index, row in enumerate(history):
        draw_number = _parse_draw_id(row.draw, strategy_id, role=f"history row {index}")
        if previous_number is not None and draw_number <= previous_number:
            raise InvalidOutput(f"{strategy_id}: history draw ids must increase strictly")
        if previous_date is not None and row.date < previous_date:
            raise InvalidOutput(f"{strategy_id}: history dates must be nondecreasing")
        previous_number = draw_number
        previous_date = row.date
    if previous_number is None:
        raise InsufficientHistory(f"{strategy_id}: needs {_WARMUP_COUNT} draws, got 0")
    if target_number <= previous_number:
        raise InvalidOutput(f"{strategy_id}: target draw id must follow the history cutoff")


class _CausalWeightedSubsetOddsAdapter(TargetAwarePortfolioBetAdapter):
    """Shared, stateless implementation for one fixed portfolio size."""

    strategy_name: ClassVar[str]
    strategy_id: ClassVar[str]
    strategy_version: ClassVar[str] = _STRATEGY_VERSION
    method_id: ClassVar[str] = _METHOD_ID
    method_version: ClassVar[str] = _METHOD_VERSION
    min_history: ClassVar[int] = _WARMUP_COUNT
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)
    native_ticket_count: ClassVar[int]

    def get_bets_for_target(
        self,
        history: object,
        lottery_type: LotteryType,
        target_draw_id: str,
    ) -> tuple[tuple[int, ...], ...]:
        """Emit a portfolio for an explicit target immediately after ``history``."""

        _parse_draw_id(target_draw_id, self.strategy_id, role="target")
        token = _TARGET_DRAW_ID.set(target_draw_id)
        try:
            return self.get_bets(history, lottery_type)
        finally:
            _TARGET_DRAW_ID.reset(token)

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        target_draw_id = _TARGET_DRAW_ID.get()
        if target_draw_id is None:
            raise RejectPrediction(
                f"{self.strategy_id}: exact target_draw_id is required; "
                "the PortfolioBetAdapter base interface does not provide it"
            )
        _validate_causal_cutoff(history, self.strategy_id, target_draw_id)

        counts = [0] * _NUMBER_MAX
        for row in history:
            for number in row.numbers:
                counts[number - 1] += 1

        history_count = len(history)
        weights = tuple((count + _ALPHA) / (history_count - count + _BETA) for count in counts)
        target_hashes = {
            number: hashlib.sha256(
                f"{_HASH_DOMAIN}|{target_draw_id}|{number}".encode("ascii")
            ).digest()
            for number in range(_NUMBER_MIN, _NUMBER_MAX + 1)
        }
        ordered_numbers = sorted(
            range(_NUMBER_MIN, _NUMBER_MAX + 1),
            key=lambda number: (
                -weights[number - 1],
                target_hashes[number],
                number,
            ),
        )
        tickets = tuple(
            tuple(
                sorted(
                    ordered_numbers[
                        offset : _TICKET_SIZE * self.native_ticket_count : self.native_ticket_count
                    ]
                )
            )
            for offset in range(self.native_ticket_count)
        )
        if (
            len(tickets) != self.native_ticket_count
            or any(len(ticket) != _TICKET_SIZE for ticket in tickets)
            or len({number for ticket in tickets for number in ticket})
            != _TICKET_SIZE * self.native_ticket_count
        ):
            raise InvalidOutput(f"{self.strategy_id}: generated portfolio is not disjoint")
        return tickets


class BigLottoCausalWeightedSubsetOddsK2Adapter(_CausalWeightedSubsetOddsAdapter):
    """Two disjoint 6/49 tickets from the fixed causal weighted-subset rule."""

    strategy_id: ClassVar[str] = "research_causal_weighted_subset_odds_k2"
    strategy_name = "大樂透因果加權子集賠率 K2 候選"
    strategy_version: ClassVar[str] = _STRATEGY_VERSION
    native_ticket_count: ClassVar[int] = 2


class BigLottoCausalWeightedSubsetOddsK3Adapter(_CausalWeightedSubsetOddsAdapter):
    """Three disjoint 6/49 tickets from the fixed causal weighted-subset rule."""

    strategy_id: ClassVar[str] = "research_causal_weighted_subset_odds_k3"
    strategy_name = "大樂透因果加權子集賠率 K3 候選"
    strategy_version: ClassVar[str] = _STRATEGY_VERSION
    native_ticket_count: ClassVar[int] = 3


__all__ = [
    "BigLottoCausalWeightedSubsetOddsK2Adapter",
    "BigLottoCausalWeightedSubsetOddsK3Adapter",
]
