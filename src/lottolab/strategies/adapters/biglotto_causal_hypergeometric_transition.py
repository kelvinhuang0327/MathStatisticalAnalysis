"""Native, causal adapters for the fixed Hypergeometric Transition method."""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from contextvars import ContextVar
from fractions import Fraction
from itertools import pairwise
from typing import ClassVar

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InsufficientHistory,
    InvalidOutput,
    TargetAwarePortfolioBetAdapter,
)

_POPULATION = 49
_DRAW_SIZE = 6
_METHOD_VERSION = "CAUSAL_HYPERGEOMETRIC_TRANSITION_V2_EXPANDING"
_CONTROL = "NUMBER2_CAUSAL_MATCHED_DISJOINT_CONTROL_V1"
_P0 = tuple(Fraction(math.comb(6, m) * math.comb(43, 6 - m), math.comb(49, 6)) for m in range(7))
_TARGET_DRAW_ID: ContextVar[str | None] = ContextVar("hypergeometric_target", default=None)


def _validate_causal_cutoff(history: tuple[CausalDrawRow, ...], target: str) -> None:
    if not target or not target.isascii() or not target.isdecimal():
        raise InvalidOutput("target draw id must be ASCII decimal text")
    target_number = int(target)
    previous_number: int | None = None
    previous_date: str | None = None
    for index, row in enumerate(history):
        if not row.draw.isascii() or not row.draw.isdecimal():
            raise InvalidOutput(f"history row {index} draw id must be ASCII decimal text")
        draw_number = int(row.draw)
        if previous_number is not None and draw_number <= previous_number:
            raise InvalidOutput("history draw ids must increase strictly")
        if previous_date is not None and row.date < previous_date:
            raise InvalidOutput("history dates must be nondecreasing")
        previous_number = draw_number
        previous_date = row.date
    if previous_number is None:
        raise InsufficientHistory("Hypergeometric Transition needs at least one prior draw")
    if target_number <= previous_number:
        raise InvalidOutput("target draw id must follow the history cutoff")


def _tickets(order: list[int], count: int) -> tuple[tuple[int, ...], ...]:
    return tuple(
        tuple(sorted(order[offset::count][:_DRAW_SIZE]))
        for offset in range(count)
    )


def _generate(
    history: tuple[CausalDrawRow, ...], target: str, count: int
) -> tuple[tuple[tuple[int, ...], ...], tuple[tuple[int, ...], ...]]:
    counts = Counter(
        len(set(previous.numbers) & set(current.numbers))
        for previous, current in pairwise(history)
    )
    transition_count = len(history) - 1
    probabilities = tuple(
        (counts[m] + 100 * _P0[m]) / (transition_count + 100) for m in range(7)
    )
    expected_overlap = sum(
        (m * probabilities[m] for m in range(7)), Fraction()
    )
    previous_numbers = set(history[-1].numbers)
    scores = {
        number: expected_overlap / 6
        if number in previous_numbers
        else (6 - expected_overlap) / 43
        for number in range(1, _POPULATION + 1)
    }

    def tie(number: int) -> tuple[bytes, int]:
        token = hashlib.sha256(f"{_CONTROL}|{target}|{number}".encode()).digest()
        return token, number

    model_order = sorted(scores, key=lambda number: (-scores[number], *tie(number)))
    control_order = sorted(scores, key=tie)
    return _tickets(model_order, count), _tickets(control_order, count)


class _HypergeometricTransitionAdapter(TargetAwarePortfolioBetAdapter):
    strategy_id: ClassVar[str]
    strategy_name: ClassVar[str]
    native_ticket_count: ClassVar[int]
    structure_control: ClassVar[bool] = False
    strategy_version: ClassVar[str] = _METHOD_VERSION
    min_history: ClassVar[int] = 1
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)

    def get_bets_for_target(
        self, history: object, lottery_type: LotteryType, target_draw_id: str
    ) -> tuple[tuple[int, ...], ...]:
        token = _TARGET_DRAW_ID.set(target_draw_id)
        try:
            return self.get_bets(history, lottery_type)
        finally:
            _TARGET_DRAW_ID.reset(token)

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        if lottery_type is not LotteryType.BIG_LOTTO:
            raise ValueError("Hypergeometric Transition supports BIG_LOTTO only")
        target = _TARGET_DRAW_ID.get()
        if target is None:
            raise ValueError("an exact target draw ID is required")
        _validate_causal_cutoff(history, target)
        model_tickets, control_tickets = _generate(history, target, self.native_ticket_count)
        return control_tickets if self.structure_control else model_tickets


class BigLottoHypergeometricTransitionK2Adapter(_HypergeometricTransitionAdapter):
    strategy_id = "research_causal_hypergeometric_transition_k2"
    strategy_name = "大樂透 Hypergeometric Transition K2"
    native_ticket_count = 2


class BigLottoHypergeometricTransitionK3Adapter(_HypergeometricTransitionAdapter):
    strategy_id = "research_causal_hypergeometric_transition_k3"
    strategy_name = "大樂透 Hypergeometric Transition K3"
    native_ticket_count = 3


class BigLottoHypergeometricStructureK2Adapter(BigLottoHypergeometricTransitionK2Adapter):
    strategy_id = "research_causal_hypergeometric_transition_structure_k2"
    strategy_name = "大樂透 Hypergeometric 結構版 K2"
    structure_control = True


class BigLottoHypergeometricStructureK3Adapter(BigLottoHypergeometricTransitionK3Adapter):
    strategy_id = "research_causal_hypergeometric_transition_structure_k3"
    strategy_name = "大樂透 Hypergeometric 結構版 K3"
    structure_control = True


__all__ = [
    "BigLottoHypergeometricStructureK2Adapter",
    "BigLottoHypergeometricStructureK3Adapter",
    "BigLottoHypergeometricTransitionK2Adapter",
    "BigLottoHypergeometricTransitionK3Adapter",
]
