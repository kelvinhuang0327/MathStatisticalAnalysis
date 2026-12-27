"""Replay selection-only extracts of pinned legacy ticket ledgers.

Extracts are created outside experiment execution and contain no target after
115000011. Runtime never opens the original mixed selection/holdout resources.

A separate backfill resource holds tickets the pinned sources produced for
targets the extracts leave empty, and the history each source needs before its
first ticket. The extracts themselves are never rewritten.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from typing import Any, Final, cast

from lottolab.application.historical_replay_adapters import ReplayStrategyBinding
from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.application.use_cases.historical_replay_controller import ReplayTypedClosure
from lottolab.domain.historical_replay import (
    ReplayBehavior,
    ReplayDraw,
    ReplayStrategy,
    ReplayTicket,
)
from lottolab.strategies.adapters.base import InsufficientHistory

_SELECTION_END = 115000011
_MANIFEST = "l8a1_selection_manifest_v1.json"
_MANIFEST_SHA256 = "97a7a5378ddf40761f35a4d4ff17f1ac3154d73804c20dda7faebb19ce6ca233"
_HISTORY_INDEX = "l8a1_selection_source_grid_native_portfolios_wave46.json.gz"
_HISTORY_INDEX_SHA256 = "3ccf37e94c38a15f52448287d3deab85052ae254e6803597a1511a877a0021e2"
BACKFILL_RESOURCE = "l8a10_selection_backfill_v1.json.gz"
_BACKFILL_SHA256 = "6b87299efe98a53a93cae1a79e2a54ec89efccee8510cccff5bd0770a410c202"

# Ledger identities whose frozen source is not causal.  Their extracts stay
# packaged and unchanged, but they are never bound for replay.
CAUSALITY_REJECTED: Final = {
    "legacy_biglotto__backtest_diversified_3bet__03acff1d1bf7": (
        "CAUSALITY_NOT_PROVEN: tools/backtest_diversified_3bet.py seeds its generator once "
        "per run (lines 45-47) and takes its first target from the length of the whole "
        "dataset (lines 57-58), so a ticket changes with the number of draws after its target."
    ),
    "legacy_biglotto__test_5bet_optimization__987f6c374c09": (
        "CAUSALITY_NOT_PROVEN: tools/test_5bet_optimization.py seeds once per run (line 83) "
        "and takes its targets from the length of the whole dataset (lines 86-90), so a "
        "ticket changes with the number of draws after its target."
    ),
}


@dataclass(frozen=True, slots=True)
class LedgerSpec:
    strategy_id: str
    strategy_version: str
    source_path: str
    resource: str
    resource_sha256: str
    source_ledger_sha256: str
    ticket_count: int
    history_tail: int


@lru_cache(maxsize=1)
def ledger_specs() -> tuple[LedgerSpec, ...]:
    raw = files("lottolab.strategies.data").joinpath(_MANIFEST).read_bytes()
    if hashlib.sha256(raw).hexdigest() != _MANIFEST_SHA256:
        raise ValueError("selection ledger manifest checksum mismatch")
    values = cast(list[dict[str, Any]], json.loads(raw))
    return tuple(LedgerSpec(**value) for value in values)


@lru_cache(maxsize=32)
def _load_selection(resource: str, digest: str) -> dict[str, Any]:
    # Fail before reading the resource if the configured selection window narrows.
    if selection_upper_bound("BIG_LOTTO") < _SELECTION_END:
        raise ValueError("selection ledger exceeds the configured selection boundary")
    raw = files("lottolab.strategies.data").joinpath(resource).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("selection ledger checksum mismatch")
    result = cast(dict[str, Any], json.loads(gzip.decompress(raw)))
    if result.get("selection_end") != str(_SELECTION_END):
        raise ValueError("selection ledger boundary mismatch")
    if any(int(target) > _SELECTION_END for target in result["targets"]):
        raise ValueError("selection ledger contains a restricted target")
    return result


@lru_cache(maxsize=1)
def _load_backfill() -> dict[str, Any]:
    if selection_upper_bound("BIG_LOTTO") < _SELECTION_END:
        raise ValueError("selection backfill exceeds the configured selection boundary")
    raw = files("lottolab.strategies.data").joinpath(BACKFILL_RESOURCE).read_bytes()
    if hashlib.sha256(raw).hexdigest() != _BACKFILL_SHA256:
        raise ValueError("selection backfill checksum mismatch")
    result = cast(dict[str, Any], json.loads(gzip.decompress(raw)))
    if result.get("selection_end") != str(_SELECTION_END):
        raise ValueError("selection backfill boundary mismatch")
    strategies = cast(dict[str, dict[str, Any]], result["strategies"])
    if any(int(t) > _SELECTION_END for entry in strategies.values() for t in entry["targets"]):
        raise ValueError("selection backfill contains a restricted target")
    return strategies


@dataclass(frozen=True, slots=True)
class SelectionLedgerReplay:
    spec: LedgerSpec

    @property
    def strategy_id(self) -> str:
        return self.spec.strategy_id

    def _portfolio(self, target: ReplayDraw) -> tuple[object, str] | None:
        boundary = selection_upper_bound("BIG_LOTTO")
        if boundary < _SELECTION_END:
            raise ValueError("selection ledger exceeds the configured selection boundary")
        if int(target.draw_number) > _SELECTION_END:
            raise ReplayTypedClosure("TARGET_AFTER_SELECTION_BOUNDARY")
        ledger = _load_selection(self.spec.resource, self.spec.resource_sha256)
        if target.draw_number in ledger["targets"]:
            index = ledger["targets"].index(target.draw_number)
            tickets = ledger["tickets"][self.spec.source_path][index]
            if tickets is not None:
                return tickets, cast(str, ledger["contexts"][index])
        added = self._backfill().get("targets", {}).get(target.draw_number)
        if added is None:
            return None
        return added["tickets"], cast(str, added["context"])

    def _backfill(self) -> dict[str, Any]:
        return _load_backfill().get(self.spec.source_path, {})

    def expected_native_ticket_count(
        self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> int:
        try:
            portfolio = self._portfolio(target)
        except ReplayTypedClosure:
            return strategy.native_ticket_count
        if portfolio is None:
            return strategy.native_ticket_count
        return len(cast(list[Any], portfolio[0]))

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        if any(draw.sort_key >= target.sort_key for draw in history):
            raise ValueError("CAUSAL_CUTOFF_VIOLATION")
        portfolio = self._portfolio(target)
        # Wave 46 lists every target of the original frozen dataset, beginning
        # with its second draw. The current official database contains extra
        # historical draws; they were not inputs to the frozen source runtime.
        index = _load_selection(_HISTORY_INDEX, _HISTORY_INDEX_SHA256)
        source_ids = frozenset(index["targets"]) | {"96000001"}
        source_history = tuple(draw for draw in history if draw.draw_number in source_ids)
        if portfolio is None:
            minimum = cast(int, self._backfill().get("minimum_history", 0))
            if len(source_history) < minimum:
                raise InsufficientHistory(f"SOURCE_REQUIRES_{minimum}_GOT_{len(source_history)}")
            raise ReplayTypedClosure("TARGET_OUTSIDE_AVAILABLE_SELECTION_LEDGER")
        raw_tickets, expected_context = portfolio
        context = (
            source_history[-self.spec.history_tail :] if self.spec.history_tail else source_history
        )
        normalized_context = json.loads(json.dumps([list(draw.main_numbers) for draw in context]))
        digest = hashlib.sha256(
            json.dumps(normalized_context, separators=(",", ":")).encode()
        ).hexdigest()
        if digest != expected_context:
            raise ValueError("FROZEN_SOURCE_CONTEXT_IDENTITY_MISMATCH")
        return tuple(
            ReplayTicket(index, tuple(numbers))
            for index, numbers in enumerate(cast(list[list[int]], raw_tickets), start=1)
        )


def selection_ledger_bindings() -> tuple[ReplayStrategyBinding, ...]:
    bindings: list[ReplayStrategyBinding] = []
    for spec in ledger_specs():
        if spec.strategy_id in CAUSALITY_REJECTED:
            continue
        implementation = SelectionLedgerReplay(spec)
        # These existing catalog identities had no strategy fingerprint. Keep
        # that identity stable; the worker execution identity pins this module,
        # the manifest and every selection resource, and account provenance pins
        # the resource digest for each strategy.
        strategy = ReplayStrategy(
            strategy_id=spec.strategy_id,
            strategy_name=spec.source_path,
            strategy_version=spec.strategy_version,
            behavior=ReplayBehavior.DETERMINISTIC,
            native_ticket_count=spec.ticket_count,
            min_history=0,
        )
        bindings.append(ReplayStrategyBinding(strategy, implementation))
    return tuple(bindings)
