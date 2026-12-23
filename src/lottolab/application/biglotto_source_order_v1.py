"""Source-order faithful BIG_LOTTO engine ports and adapter variants.

The v0.1 adapters keep their frozen behavior.  This module adds opt-in
``source_order_v1`` siblings that preserve the original unified engine's
history-order checks, including its string comparison for draw identifiers.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import inspect
import math
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from types import FunctionType
from typing import Any, cast

from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.application.legacy_frozen_unified_core import (
    LegacyHistoryDraw,
)
from lottolab.application.native_source_replay import NativeSourceReplay, NativeSourceSpec
from lottolab.application.strategy_preserving_20_ticket import Ticket
from lottolab.application.use_cases.historical_replay_controller import ReplayTypedClosure
from lottolab.domain.historical_replay import ReplayDraw, ReplayStrategy, ReplayTicket
from lottolab.strategies.adapters.base import CausalDrawRow, InvalidOutput
from lottolab.strategies.adapters.biglotto_wave3 import (
    _MAX_NUM,
    _MIN_NUM,
    _PICK,
    _markov_order1,
    _markov_order2,
    _markov_order3,
    _numpy_argsort,
    _ticket,
    _unified_markov_ticket,
)
from lottolab.strategies.adapters.biglotto_wave4 import _unified_zone_balance_ticket


def _source_markov_order(history: tuple[CausalDrawRow, ...]) -> tuple[CausalDrawRow, ...]:
    """Apply the original markov/zone draw-string direction check verbatim."""

    if len(history) > 1 and history[0].draw > history[-1].draw:
        return tuple(reversed(history))
    return history


def unified_markov_ticket_source_order_v1(
    history: tuple[CausalDrawRow, ...],
) -> tuple[int, ...]:
    """Match ``markov_predict`` after its original string-based order check."""

    return _unified_markov_ticket(_source_markov_order(history))


def unified_zone_balance_ticket_source_order_v1(
    history: tuple[CausalDrawRow, ...],
) -> tuple[int, ...]:
    """Match ``zone_balance_predict`` after its original string order check."""

    return _unified_zone_balance_ticket(_source_markov_order(history))


def unified_frequency_ticket_source_order_v1(
    history: tuple[CausalDrawRow, ...],
) -> tuple[int, ...]:
    """Port ``frequency_predict``'s own date-aware window selection exactly."""

    if not history:
        raise ValueError("FROZEN_FREQUENCY_REQUIRES_HISTORY")
    frequency = Counter(number for draw in history for number in draw.numbers)
    theoretical_average = len(history) * _PICK / (_MAX_NUM - _MIN_NUM + 1)
    gaps: dict[int, int] = {}
    for number in range(_MIN_NUM, _MAX_NUM + 1):
        for index, draw in enumerate(history):
            if number in draw.numbers:
                gaps[number] = index
                break
        if number not in gaps:
            gaps[number] = len(history)

    if history[0].date < history[-1].date:
        recent_history = history[-200:]
        iterable_history = reversed(recent_history)
    else:
        iterable_history = history[:200]

    weighted_counts: defaultdict[int, float] = defaultdict(float)
    total_weight = 0.0
    for age, draw in enumerate(iterable_history):
        for number in draw.numbers:
            ratio = frequency.get(number, 0) / theoretical_average if theoretical_average else 0.0
            if ratio > 1.3:
                decay_rate = 0.018
            elif ratio > 1.1:
                decay_rate = 0.013
            elif ratio < 0.7:
                decay_rate = 0.007
            elif ratio < 0.9:
                decay_rate = 0.009
            else:
                decay_rate = 0.01
            weight = math.exp(-decay_rate * age)
            weighted_counts[number] += weight
            total_weight += weight

    maximum_gap = max(gaps.values()) if gaps else 1
    average_weight = total_weight / (_MAX_NUM - _MIN_NUM + 1)
    scores = {
        number: (
            0.4
            * (
                weighted_counts.get(number, 0.0) / average_weight
                if total_weight > 0
                else 0.0
            )
            + 0.6 * (gaps.get(number, 0) / maximum_gap if maximum_gap > 0 else 0.0)
        )
        for number in range(_MIN_NUM, _MAX_NUM + 1)
    }
    ranked = sorted(scores, key=lambda number: scores[number], reverse=True)
    return _ticket(ranked[:_PICK])


def frozen_frequency_ticket_source_order_v1(
    history: tuple[LegacyHistoryDraw, ...],
) -> tuple[int, ...]:
    """Apply the original frequency method's newest-window semantics to core rows."""

    if not history:
        raise ValueError("FROZEN_FREQUENCY_REQUIRES_HISTORY")
    rows = tuple(
        CausalDrawRow(
            draw=draw.draw_number,
            date=f"{int(draw.draw_number):012d}",
            numbers=draw.numbers,
        )
        for draw in history
    )
    return unified_frequency_ticket_source_order_v1(rows)


def frozen_zone_balance_ticket_source_order_v1(
    history: tuple[LegacyHistoryDraw, ...],
) -> tuple[int, ...]:
    """Port the dynamic source zone method for the frozen-core adapter shape."""

    rows = tuple(
        CausalDrawRow(
            draw=draw.draw_number,
            date=f"{int(draw.draw_number):012d}",
            numbers=draw.numbers,
        )
        for draw in history
    )
    return unified_zone_balance_ticket_source_order_v1(rows)


def _full_markov_ranking_source_order_v1(
    history: tuple[CausalDrawRow, ...],
) -> list[int]:
    """Return the full markov ranking using the source's draw-order check."""

    history = _source_markov_order(history)
    draws = tuple(draw.numbers for draw in history)
    if len(draws) < 50:
        probabilities = _markov_order1(draws)
    elif len(draws) < 150:
        probabilities = _markov_order2(draws)
    else:
        probabilities = _markov_order3(draws)
    for number in draws[-1]:
        probabilities[number] *= 0.3
    probabilities[0] = -1.0
    ranked = list(reversed(_numpy_argsort(probabilities)))
    return [number for number in ranked if _MIN_NUM <= number <= _MAX_NUM]


_SOURCE_ORDER_GLOBALS: dict[str, object] = {
    "_unified_markov_ticket": unified_markov_ticket_source_order_v1,
    "_unified_frequency_ticket": unified_frequency_ticket_source_order_v1,
    "_unified_zone_balance_ticket": unified_zone_balance_ticket_source_order_v1,
    "frozen_frequency_ticket": frozen_frequency_ticket_source_order_v1,
    "frozen_zone_balance_ticket": frozen_zone_balance_ticket_source_order_v1,
    "_full_markov_ranking": _full_markov_ranking_source_order_v1,
}

SOURCE_ORDER_V1_PARENT_IDS = (
    "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor",
    "legacy_biglotto__auto_optimizer_alpha__7eaa9572e384",
    "legacy_biglotto__backtest_radical_strategy__e54cc0812bc6",
    "legacy_biglotto__biglotto_3bet_optimizer__2835d6cb20c5",
    "legacy_biglotto__biglotto_tme_optimizer__62c6cb676bad",
    "legacy_biglotto__predict_biglotto_115000007_2bets__3dc7842c0511",
    "legacy_biglotto__predict_biglotto_7bets__778d3a46678e",
    "legacy_biglotto__predict_biglotto_radical__1f1c6e060b19",
    "legacy_biglotto__research_variant_history__149648f9fffc",
    "legacy_biglotto__test_4bet_dcb__3c7e3e661ad8",
    "legacy_biglotto__test_asm__d39a233a4c75",
    "legacy_biglotto__test_cag__7ca5343dfedd",
    "legacy_biglotto__test_cluster_cover__5b43959e7c55",
    "legacy_biglotto__test_dcb__c3299c25ca59",
    "legacy_biglotto__test_ecp__c9d5ac6decdd",
    "legacy_biglotto__test_zdp__e80cc7e95453",
)


def _clone_method_with_source_globals(method: FunctionType) -> FunctionType:
    """Clone one adapter method with source-order globals and local helpers."""

    original_globals = method.__globals__
    cloned_globals: dict[str, Any] = dict(original_globals)
    for name, value in tuple(original_globals.items()):
        if inspect.isfunction(value) and value.__globals__ is original_globals:
            cloned = FunctionType(
                value.__code__,
                cloned_globals,
                value.__name__,
                value.__defaults__,
                value.__closure__,
            )
            cloned.__kwdefaults__ = value.__kwdefaults__
            cloned.__annotations__ = value.__annotations__
            cloned.__dict__.update(value.__dict__)
            cloned_globals[name] = cloned
    cloned_globals.update(
        {
            name: replacement
            for name, replacement in _SOURCE_ORDER_GLOBALS.items()
            if name in original_globals
        }
    )
    cloned_method = FunctionType(
        method.__code__,
        cloned_globals,
        method.__name__,
        method.__defaults__,
        method.__closure__,
    )
    cloned_method.__kwdefaults__ = method.__kwdefaults__
    cloned_method.__annotations__ = method.__annotations__
    cloned_method.__dict__.update(method.__dict__)
    return cloned_method


@dataclass(frozen=True, slots=True)
class NativeSourceOrderV1Replay:
    """Causal native-source replay with only the frozen engine calls revised."""

    spec: NativeSourceSpec
    request_type: type[Any]
    generate: Callable[[Any], Any]
    source_error: type[Exception]

    @property
    def strategy_id(self) -> str:
        return self.spec.strategy_id

    @property
    def strategy_name(self) -> str:
        return self.spec.source_path

    @property
    def strategy_version(self) -> str:
        return self.spec.strategy_version

    @property
    def min_history(self) -> int:
        return self.spec.minimum_history

    @property
    def native_ticket_count(self) -> int:
        return self.spec.max_ticket_count

    def _produce(
        self,
        history: tuple[ReplayDraw, ...],
        target: ReplayDraw,
    ) -> tuple[tuple[int, ...], ...]:
        if int(target.draw_number) > selection_upper_bound("BIG_LOTTO"):
            raise ReplayTypedClosure("TARGET_AFTER_SELECTION_BOUNDARY")
        if any(
            draw.sort_key >= target.sort_key
            or int(draw.draw_number) >= int(target.draw_number)
            for draw in history
        ):
            raise ValueError("CAUSAL_CUTOFF_VIOLATION")
        source_history = tuple(
            LegacyHistoryDraw(draw.draw_number, cast(Ticket, draw.main_numbers))
            for draw in history
        )
        request = self.request_type(
            legacy_method_id=self.spec.source_path,
            target_draw_number=target.draw_number,
            history=source_history,
        )
        try:
            result = self.generate(request)
        except self.source_error as exc:
            if str(exc) in {
                "FROZEN_SOURCE_NATIVE_TICKET_COUNT_CHANGED",
                "FROZEN_SUPPORT_CONFIGURATION_LAYOUT_MISMATCH",
            }:
                raise
            raise ReplayTypedClosure(f"SOURCE_UNAVAILABLE: {exc}") from exc
        tickets_value = result.tickets
        tickets = cast(tuple[tuple[int, ...], ...], tickets_value)
        if type(tickets) is not tuple or not tickets or len(tickets) > self.spec.max_ticket_count:
            raise ValueError("SOURCE_NATIVE_TICKET_COUNT_OUTSIDE_AUDITED_BOUND")
        return tickets

    def expected_native_ticket_count(
        self,
        strategy: ReplayStrategy,
        history: tuple[ReplayDraw, ...],
        target: ReplayDraw,
    ) -> int:
        try:
            return len(self._produce(history, target))
        except ReplayTypedClosure:
            return strategy.native_ticket_count

    def get_replay_tickets(
        self,
        history: tuple[ReplayDraw, ...],
        target: ReplayDraw,
    ) -> tuple[ReplayTicket, ...]:
        return tuple(
            ReplayTicket(position, cast(Ticket, numbers))
            for position, numbers in enumerate(self._produce(history, target), start=1)
        )


def source_order_v1_native_replay(
    parent: NativeSourceReplay,
    *,
    strategy_id: str,
    strategy_version: str,
) -> NativeSourceOrderV1Replay:
    """Create a source-native successor with corrected frozen engine calls."""

    from lottolab.application.native_source_replay import _runtime

    spec = replace(parent.spec, strategy_id=strategy_id, strategy_version=strategy_version)
    request_type, generator, source_error = _runtime(spec.module)
    return NativeSourceOrderV1Replay(
        spec=spec,
        request_type=cast(type[Any], request_type),
        generate=_clone_method_with_source_globals(generator),
        source_error=source_error,
    )


def source_order_v1_adapter_type(
    parent_type: type[object],
    *,
    strategy_id: str,
    strategy_name: str,
    strategy_version: str,
    parent_variant_types: dict[str, type[object]],
) -> type[object]:
    """Create an immutable sibling adapter whose helper calls use source order."""

    method_name = "_predict_all"
    predict_method = getattr(parent_type, method_name, None)
    if not isinstance(predict_method, FunctionType):
        method_name = "_predict"
        predict_method = getattr(parent_type, method_name, None)
    if not isinstance(predict_method, FunctionType):
        raise TypeError(f"{parent_type.__name__} has no concrete prediction method")
    cloned_method = _clone_method_with_source_globals(predict_method)

    def predict_with_source_invalid_closure(
        self: object, *args: Any, **kwargs: Any
    ) -> Any:
        try:
            return cloned_method(self, *args, **kwargs)
        except ValueError as exc:
            if str(exc) != "FROZEN_UNIFIED_INVALID_TICKET":
                raise
            raise ReplayTypedClosure(
                "ORIGINAL_SOURCE_INVALID_OUTPUT: FROZEN_UNIFIED_INVALID_TICKET"
            ) from exc
        except InvalidOutput as exc:
            if not str(exc).endswith(
                "frozen donor emitted fewer than six legal candidates"
            ):
                raise
            raise ReplayTypedClosure(
                f"ORIGINAL_SOURCE_INVALID_OUTPUT: {exc}"
            ) from exc

    attributes: dict[str, object] = {
        "__module__": __name__,
        "__doc__": f"Source-order v1 sibling of {parent_type.__name__}.",
        "strategy_id": strategy_id,
        "strategy_name": strategy_name,
        "strategy_version": strategy_version,
        method_name: predict_with_source_invalid_closure,
    }
    parent_strategy_id = getattr(parent_type, "parent_strategy_id", None)
    if isinstance(parent_strategy_id, str):
        variant_parent_id = f"{parent_strategy_id}__source_order_v1"
        parent_variant = parent_variant_types.get(variant_parent_id)
        if parent_variant is None:
            raise ValueError(f"source-order parent is unavailable: {variant_parent_id}")
        attributes["parent_strategy_id"] = variant_parent_id
        attributes["parent_adapter_type"] = parent_variant
    return type(
        f"{parent_type.__name__}SourceOrderV1",
        (parent_type,),
        attributes,
    )


__all__ = [
    "SOURCE_ORDER_V1_PARENT_IDS",
    "frozen_frequency_ticket_source_order_v1",
    "frozen_zone_balance_ticket_source_order_v1",
    "source_order_v1_adapter_type",
    "unified_frequency_ticket_source_order_v1",
    "unified_markov_ticket_source_order_v1",
    "unified_zone_balance_ticket_source_order_v1",
]
