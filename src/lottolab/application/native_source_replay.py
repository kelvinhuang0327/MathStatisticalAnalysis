"""Causal standard replay bindings for preserved native source producers."""

from __future__ import annotations

import hashlib
import importlib
import inspect
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from typing import Any, cast

from lottolab.application.historical_replay_adapters import ReplayStrategyBinding
from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.application.legacy_history_native_portfolios import LegacyHistoryDraw
from lottolab.application.strategy_preserving_20_ticket import Ticket
from lottolab.application.use_cases.historical_replay_controller import ReplayTypedClosure
from lottolab.domain.historical_replay import (
    ReplayBehavior,
    ReplayDraw,
    ReplayStrategy,
    ReplayTicket,
)

_MANIFEST = "l8a1_native_source_manifest_v1.json"
_MANIFEST_SHA256 = "4c8037b2dfe5834e05c8d8ac3d8d9b2c2a072952b13953f16c25b250ebc1897a"


@dataclass(frozen=True, slots=True)
class NativeSourceSpec:
    strategy_id: str
    strategy_version: str
    source_path: str
    module: str
    minimum_history: int
    max_ticket_count: int
    source_sha256: str


@lru_cache(maxsize=1)
def native_source_specs() -> tuple[NativeSourceSpec, ...]:
    raw = files("lottolab.strategies.data").joinpath(_MANIFEST).read_bytes()
    if hashlib.sha256(raw).hexdigest() != _MANIFEST_SHA256:
        raise ValueError("native source manifest checksum mismatch")
    return tuple(NativeSourceSpec(**row) for row in cast(list[dict[str, Any]], json.loads(raw)))


@lru_cache(maxsize=32)
def _runtime(module_name: str) -> tuple[Callable[..., Any], Callable[..., Any], type[Exception]]:
    module = importlib.import_module(f"lottolab.application.{module_name}")
    local = {
        key: value
        for key, value in vars(module).items()
        if getattr(value, "__module__", None) == module.__name__
    }
    requests = [
        value for key, value in local.items() if key.endswith("Request") and inspect.isclass(value)
    ]
    generators = [
        value
        for key, value in local.items()
        if key.startswith("generate_") and key.endswith("_portfolio") and callable(value)
    ]
    errors = [
        value
        for key, value in local.items()
        if key.endswith("SourceError") and inspect.isclass(value) and issubclass(value, Exception)
    ]
    if len(requests) != 1 or len(generators) != 1 or len(errors) != 1:
        raise ValueError(f"invalid source producer interface: {module_name}")
    return (
        cast(Callable[..., Any], requests[0]),
        cast(Callable[..., Any], generators[0]),
        errors[0],
    )


def _produce(
    spec: NativeSourceSpec, history: tuple[ReplayDraw, ...], target: ReplayDraw
) -> tuple[tuple[int, ...], ...]:
    if int(target.draw_number) > selection_upper_bound("BIG_LOTTO"):
        raise ReplayTypedClosure("TARGET_AFTER_SELECTION_BOUNDARY")
    if any(
        draw.sort_key >= target.sort_key or int(draw.draw_number) >= int(target.draw_number)
        for draw in history
    ):
        raise ValueError("CAUSAL_CUTOFF_VIOLATION")
    return _produce_checked(spec, history, target.draw_number)


@lru_cache(maxsize=1)
def _produce_checked(
    spec: NativeSourceSpec, history: tuple[ReplayDraw, ...], target_number: str
) -> tuple[tuple[int, ...], ...]:
    request_type, generate, source_error = _runtime(spec.module)
    module = importlib.import_module(f"lottolab.application.{spec.module}")
    source_hashes: list[object] = []
    for name, value in vars(module).items():
        if name.startswith("SOURCE_SHA256_BY_") and isinstance(value, Mapping):
            mapping = cast(Mapping[str, object], value)
            if spec.source_path in mapping:
                source_hashes.append(mapping[spec.source_path])
    if source_hashes != [spec.source_sha256]:
        raise ValueError("native source identity mismatch")
    source_history = tuple(
        LegacyHistoryDraw(draw.draw_number, cast(Ticket, draw.main_numbers)) for draw in history
    )
    request = request_type(
        legacy_method_id=spec.source_path,
        target_draw_number=target_number,
        history=source_history,
    )
    try:
        result = generate(request)
    except source_error as exc:
        if str(exc) in {
            "FROZEN_SOURCE_NATIVE_TICKET_COUNT_CHANGED",
            "FROZEN_SUPPORT_CONFIGURATION_LAYOUT_MISMATCH",
        }:
            raise
        raise ReplayTypedClosure(f"SOURCE_UNAVAILABLE: {exc}") from exc
    tickets = cast(tuple[tuple[int, ...], ...], result.tickets)
    if type(tickets) is not tuple or not tickets or len(tickets) > spec.max_ticket_count:
        raise ValueError("SOURCE_NATIVE_TICKET_COUNT_OUTSIDE_AUDITED_BOUND")
    return tickets


@dataclass(frozen=True, slots=True)
class NativeSourceReplay:
    spec: NativeSourceSpec

    @property
    def strategy_id(self) -> str:
        return self.spec.strategy_id

    def expected_native_ticket_count(
        self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> int:
        try:
            return len(_produce(self.spec, history, target))
        except ReplayTypedClosure:
            return strategy.native_ticket_count

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        return tuple(
            ReplayTicket(position, numbers)
            for position, numbers in enumerate(_produce(self.spec, history, target), start=1)
        )


def native_source_bindings() -> tuple[ReplayStrategyBinding, ...]:
    return tuple(
        ReplayStrategyBinding(
            ReplayStrategy(
                strategy_id=spec.strategy_id,
                strategy_name=spec.source_path,
                strategy_version=spec.strategy_version,
                behavior=ReplayBehavior.DETERMINISTIC,
                native_ticket_count=spec.max_ticket_count,
                min_history=spec.minimum_history,
            ),
            NativeSourceReplay(spec),
        )
        for spec in native_source_specs()
    )
