"""Source-order faithful BIG_LOTTO engine ports and adapter variants.

The parent adapters keep their frozen behavior.  This module adds
``source_order_v1`` siblings whose engine calls preserve the original unified
engine's history-order checks, including its string comparison for draw
identifiers.  A sibling runs the parent's own code against a private copy of
the module globals it reaches, so every call path to an engine port is covered
without editing, or monkeypatching, any parent module.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from types import CellType, FunctionType
from typing import Any, Final, cast

from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.application.legacy_frozen_unified_core import (
    LegacyHistoryDraw,
    frozen_frequency_ticket,
    frozen_zone_balance_ticket,
)
from lottolab.application.legacy_source_native_portfolios_wave26 import (
    LegacySourceNativeWave26Request,
    generate_legacy_source_native_wave26_portfolio,
)
from lottolab.application.native_source_replay import (
    NativeSourceReplay,
    NativeSourceSpec,
    _runtime,
)
from lottolab.application.strategy_preserving_20_ticket import Ticket
from lottolab.application.use_cases.historical_replay_controller import ReplayTypedClosure
from lottolab.domain.historical_replay import ReplayDraw, ReplayStrategy, ReplayTicket
from lottolab.strategies.adapters.base import (
    BetAdapter,
    CausalDrawRow,
    InvalidOutput,
    PortfolioBetAdapter,
)
from lottolab.strategies.adapters.biglotto_unified_portfolio_successors import (
    _full_markov_ranking,
)
from lottolab.strategies.adapters.biglotto_wave3 import (
    _MAX_NUM,
    _MIN_NUM,
    _PICK,
    _markov_order1,
    _markov_order2,
    _markov_order3,
    _numpy_argsort,
    _ticket,
    _unified_frequency_ticket,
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


_ENGINE_REPLACEMENTS: Final[dict[object, object]] = {
    _unified_markov_ticket: unified_markov_ticket_source_order_v1,
    _unified_frequency_ticket: unified_frequency_ticket_source_order_v1,
    _unified_zone_balance_ticket: unified_zone_balance_ticket_source_order_v1,
    frozen_frequency_ticket: frozen_frequency_ticket_source_order_v1,
    frozen_zone_balance_ticket: frozen_zone_balance_ticket_source_order_v1,
    _full_markov_ranking: _full_markov_ranking_source_order_v1,
}

# Parents whose whole portfolio differs from the original at some draw.
SOURCE_ORDER_V1_PARENT_IDS: tuple[str, ...] = (
    "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor",
    "biglotto__test_4bet_dcb__3c7e3e661ad8__rank_successor",
    "biglotto__test_cluster_cover__5b43959e7c55__rank_successor",
    "biglotto__test_ecp__c9d5ac6decdd__rank_successor",
    "legacy_biglotto__auto_optimizer_alpha__7eaa9572e384",
    "legacy_biglotto__backtest_radical_strategy__e54cc0812bc6",
    "legacy_biglotto__biglotto_2bet_final__7eaedb330a07",
    "legacy_biglotto__biglotto_2bet_optimizer__898ac9e38876",
    "legacy_biglotto__biglotto_2bet_optimizer_v2__783226366ac3",
    "legacy_biglotto__biglotto_3bet_optimizer__2835d6cb20c5",
    "legacy_biglotto__biglotto_tme_optimizer__62c6cb676bad",
    "legacy_biglotto__hpsb_optimizer__cf5cd7d971e8",
    "legacy_biglotto__predict_biglotto_115000007_2bets__3dc7842c0511",
    "legacy_biglotto__predict_biglotto_7bets__778d3a46678e",
    "legacy_biglotto__predict_biglotto_radical__1f1c6e060b19",
    "legacy_biglotto__research_variant_history__149648f9fffc",
    "legacy_biglotto__test_4bet_dcb__3c7e3e661ad8",
    "legacy_biglotto__test_asm__d39a233a4c75",
    "legacy_biglotto__test_cag__7ca5343dfedd",
    "legacy_biglotto__test_cluster_cover__5b43959e7c55",
    "legacy_biglotto__test_dcb__c3299c25ca59",
    "legacy_biglotto__test_dm_dms_biglotto__bad71858012d",
    "legacy_biglotto__test_dms__b63442289bd5",
    "legacy_biglotto__test_dms_biglotto__10e39919c3a1",
    "legacy_biglotto__test_ecp__c9d5ac6decdd",
    "legacy_biglotto__test_pce__9c0cf22b4217",
    "legacy_biglotto__test_pce__9c0cf22b4217__disjoint_repair_v1",
    "legacy_biglotto__test_zdp__e80cc7e95453",
    "legacy_biglotto__verify_gemini_2bet_claim__d5ca233aa776",
    "legacy_biglotto__verify_gemini_3bet_claim__05734b9e2afe",
)

# These original scripts hand the database's newest-first rows straight to their
# methods and kill filter, while the parent adapter hands its port oldest-first
# rows.  The deviation, Bayesian, and frequency methods do not reorder, so the
# sibling must pass newest-first too.
_NEWEST_FIRST_SCRIPT_PARENT_IDS: Final = frozenset(
    {
        "biglotto__3bet_optimizer__2835d6cb20c5__rank_successor",
        "legacy_biglotto__biglotto_2bet_final__7eaedb330a07",
        "legacy_biglotto__biglotto_2bet_optimizer__898ac9e38876",
        "legacy_biglotto__biglotto_2bet_optimizer_v2__783226366ac3",
        "legacy_biglotto__biglotto_3bet_optimizer__2835d6cb20c5",
        "legacy_biglotto__predict_biglotto_115000007_2bets__3dc7842c0511",
        "legacy_biglotto__verify_gemini_2bet_claim__d5ca233aa776",
        "legacy_biglotto__verify_gemini_3bet_claim__05734b9e2afe",
    }
)


class _SourceOrderBinder:
    """Copy lottolab functions so that their engine calls use source order."""

    def __init__(self) -> None:
        self._globals: dict[int, dict[str, Any]] = {}
        self._functions: dict[FunctionType, FunctionType] = {}

    def value(self, value: object) -> object:
        """Rebind one global, default, or closure value; keep it when unchanged."""

        if isinstance(value, FunctionType):
            return self.function(value)
        if isinstance(value, tuple):
            items = cast("tuple[object, ...]", value)
            rebound_tuple: tuple[object, ...] = tuple(self.value(item) for item in items)
            if all(new is old for new, old in zip(rebound_tuple, items, strict=True)):
                return cast(object, value)
            return cast(object, rebound_tuple)
        if isinstance(value, list):
            items = cast("list[object]", value)
            rebound_list: list[object] = [self.value(item) for item in items]
            if all(new is old for new, old in zip(rebound_list, items, strict=True)):
                return cast(object, value)
            return cast(object, rebound_list)
        if type(value) is dict:
            mapping = cast("dict[object, object]", value)
            copied = {self.value(key): self.value(item) for key, item in mapping.items()}
            if all(
                new_key is key and copied[new_key] is item
                for new_key, (key, item) in zip(copied, mapping.items(), strict=True)
            ):
                return mapping
            return copied
        return value

    def function(self, function: FunctionType) -> FunctionType:
        replacement = _ENGINE_REPLACEMENTS.get(function)
        if replacement is not None:
            return cast(FunctionType, replacement)
        module = function.__module__ or ""
        if not module.startswith("lottolab.") or module == __name__:
            return function
        known = self._functions.get(function)
        if known is not None:
            return known
        closure = function.__closure__
        if closure is not None:
            cells = tuple(CellType(self.value(cell.cell_contents)) for cell in closure)
            if any(
                new.cell_contents is not old.cell_contents
                for new, old in zip(cells, closure, strict=True)
            ):
                closure = cells
        copied = FunctionType(
            function.__code__,
            self._module_globals(function.__globals__),
            function.__name__,
            function.__defaults__,
            closure,
        )
        self._functions[function] = copied
        copied.__kwdefaults__ = function.__kwdefaults__
        copied.__annotations__ = function.__annotations__
        copied.__dict__.update(function.__dict__)
        return copied

    def _module_globals(self, original: dict[str, Any]) -> dict[str, Any]:
        known = self._globals.get(id(original))
        if known is not None:
            return known
        copied = dict(original)
        self._globals[id(original)] = copied
        for name, value in original.items():
            if not name.startswith("__"):
                copied[name] = self.value(value)
        return copied


def _source_order_wave26_authority(
    method_id: str,
    target_draw_number: str,
    history: tuple[CausalDrawRow, ...],
) -> tuple[tuple[int, ...], ...]:
    """Same translation as the production Wave26 authority, with source order.

    The production authority imports its generator inside the function body,
    which a copied set of globals cannot reach.
    """

    generate = _SourceOrderBinder().function(
        cast(FunctionType, generate_legacy_source_native_wave26_portfolio)
    )
    return generate(
        LegacySourceNativeWave26Request(
            legacy_method_id=method_id,
            target_draw_number=target_draw_number,
            history=tuple(
                LegacyHistoryDraw(draw_number=row.draw, numbers=cast(Ticket, row.numbers))
                for row in history
            ),
        )
    ).tickets


@dataclass(frozen=True, slots=True)
class NativeSourceOrderV1Replay:
    """Causal native-source replay with only the frozen engine calls revised."""

    spec: NativeSourceSpec
    request_type: type[Any]
    generate: Callable[[Any], Any]
    source_error: type[Exception]
    newest_first: bool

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
        if self.newest_first:
            source_history = source_history[::-1]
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

    spec = replace(parent.spec, strategy_id=strategy_id, strategy_version=strategy_version)
    request_type, generator, source_error = _runtime(spec.module)
    return NativeSourceOrderV1Replay(
        spec=spec,
        request_type=cast(type[Any], request_type),
        generate=_SourceOrderBinder().function(cast(FunctionType, generator)),
        source_error=source_error,
        newest_first=parent.spec.strategy_id in _NEWEST_FIRST_SCRIPT_PARENT_IDS,
    )


def _close_invalid_source_output(method: FunctionType) -> Callable[..., Any]:
    """Report the original method's own invalid output as a closure, not a failure."""

    def predict(self: object, *args: Any, **kwargs: Any) -> Any:
        try:
            return method(self, *args, **kwargs)
        except ValueError as exc:
            if str(exc) != "FROZEN_UNIFIED_INVALID_TICKET":
                raise
            raise ReplayTypedClosure(
                "ORIGINAL_SOURCE_INVALID_OUTPUT: FROZEN_UNIFIED_INVALID_TICKET"
            ) from exc
        except InvalidOutput as exc:
            if not str(exc).endswith("frozen donor emitted fewer than six legal candidates"):
                raise
            raise ReplayTypedClosure(f"ORIGINAL_SOURCE_INVALID_OUTPUT: {exc}") from exc

    return predict


def _pass_newest_first(method: FunctionType) -> FunctionType:
    """Run one prediction method on the rows in the original script's order."""

    def predict(
        self: object, history: tuple[CausalDrawRow, ...], lottery_type: object
    ) -> object:
        return method(self, tuple(reversed(history)), lottery_type)

    return cast(FunctionType, predict)


def _source_order_copy(
    parent: BetAdapter | PortfolioBetAdapter,
    binder: _SourceOrderBinder,
    identity_attributes: dict[str, object],
) -> BetAdapter | PortfolioBetAdapter:
    """Build a sibling instance whose methods and wrapped adapters use source order."""

    parent_type = type(parent)
    attributes: dict[str, object] = {}
    for owner in parent_type.__mro__:
        if owner.__module__ in {"builtins", "abc", BetAdapter.__module__}:
            continue
        for name, member in vars(owner).items():
            if name.startswith("__") or name in attributes:
                continue
            if isinstance(member, FunctionType):
                attributes[name] = binder.function(member)
            elif isinstance(member, staticmethod):
                function = cast("staticmethod[..., object]", member).__func__
                attributes[name] = staticmethod(binder.function(cast(FunctionType, function)))
    newest_first = getattr(parent, "strategy_id", None) in _NEWEST_FIRST_SCRIPT_PARENT_IDS
    for name in ("_predict_all", "_predict"):
        method = attributes.get(name)
        if isinstance(method, FunctionType):
            if newest_first:
                method = _pass_newest_first(method)
            attributes[name] = _close_invalid_source_output(method)
    attributes.update(identity_attributes)
    attributes["__module__"] = __name__
    attributes["__doc__"] = f"Source-order v1 sibling of {parent_type.__name__}."
    sibling_type = type(f"{parent_type.__name__}SourceOrderV1", (parent_type,), attributes)
    sibling = cast("BetAdapter | PortfolioBetAdapter", object.__new__(sibling_type))
    for name, value in vars(parent).items():
        if isinstance(value, (BetAdapter, PortfolioBetAdapter)):
            vars(sibling)[name] = _source_order_copy(value, binder, {})
        elif name == "_wave26_authority":
            vars(sibling)[name] = _source_order_wave26_authority
        else:
            vars(sibling)[name] = binder.value(value)
    vars(sibling).update(identity_attributes)
    return sibling


def source_order_v1_adapter(
    parent: BetAdapter | PortfolioBetAdapter,
    *,
    strategy_id: str,
) -> BetAdapter | PortfolioBetAdapter:
    """Create the ``source_order_v1`` sibling of one bound adapter instance."""

    return _source_order_copy(
        parent,
        _SourceOrderBinder(),
        {
            "strategy_id": strategy_id,
            "strategy_name": f"{parent.strategy_name} / 原始期序修正版",
            "strategy_version": f"{parent.strategy_version}+source_order_v1",
        },
    )


__all__ = [
    "SOURCE_ORDER_V1_PARENT_IDS",
    "NativeSourceOrderV1Replay",
    "frozen_frequency_ticket_source_order_v1",
    "frozen_zone_balance_ticket_source_order_v1",
    "source_order_v1_adapter",
    "source_order_v1_native_replay",
    "unified_frequency_ticket_source_order_v1",
    "unified_markov_ticket_source_order_v1",
    "unified_zone_balance_ticket_source_order_v1",
]
