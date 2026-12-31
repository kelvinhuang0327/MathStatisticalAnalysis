"""Power layouts that use exactly their corrected parent's numbers."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from lottolab.application.historical_replay_adapters import (
    ReplayStrategyBinding,
    binding_from_p638_spec,
)
from lottolab.application.spr4_preserve_numbers_layout import preserve_source_numbers
from lottolab.strategies.adapters.powerlotto_wave1 import P638StrategySpec, P638TicketSet

_ROOT = Path(__file__).resolve().parents[3]
_SOURCES = (
    "src/lottolab/application/spr4_power_layout.py",
    "src/lottolab/application/spr4_preserve_numbers_layout.py",
    "src/lottolab/strategies/adapters/spr4_preserve_numbers_layout.py",
    "src/lottolab/application/historical_replay_adapters.py",
    "src/lottolab/strategies/adapters/powerlotto_spr4_source_parity.py",
    "src/lottolab/strategies/adapters/powerlotto_spr4_orthogonal.py",
    "src/lottolab/strategies/adapters/cross_lottery_spr4_mwsc.py",
    "src/lottolab/strategies/adapters/powerlotto_biglotto_core.py",
    "src/lottolab/strategies/adapters/powerlotto_wave1.py",
    "src/lottolab/strategies/adapters/powerlotto_wave2.py",
    "src/lottolab/strategies/adapters/biglotto_quad_strike.py",
    "src/lottolab/strategies/powerlotto_second_zone.py",
)


@dataclass(frozen=True, slots=True)
class Spr4PowerLayout(P638StrategySpec):
    parent_strategy_id: str = ""

    def predict_tickets(self, history: object, lottery_type: object) -> P638TicketSet:
        parent = P638StrategySpec.predict_tickets(self, history, lottery_type)
        first_zone = preserve_source_numbers(tuple(numbers for numbers, _ in parent))
        return tuple(
            (numbers, old[1]) for numbers, old in zip(first_zone, parent, strict=True)
        )

    def get_bets(self, history: object, lottery_type: object) -> P638TicketSet:
        return self.predict_tickets(history, lottery_type)


def spr4_power_layout_spec(parent: P638StrategySpec) -> Spr4PowerLayout:
    return Spr4PowerLayout(
        strategy_id=parent.strategy_id + "_layout",
        strategy_version=parent.strategy_version + "+layout_v1",
        native_ticket_count=parent.native_ticket_count,
        min_history=parent.min_history,
        source_paths=(*parent.source_paths, *_SOURCES[:2]),
        provenance="spr4-preserve-numbers-layout:" + parent.provenance,
        _predictor=parent._predictor,
        source_native_closure_ticket_counts=parent.source_native_closure_ticket_counts,
        parent_strategy_id=parent.strategy_id,
    )


def spr4_power_binding(spec: P638StrategySpec) -> ReplayStrategyBinding:
    sources = {path: hashlib.sha256((_ROOT / path).read_bytes()).hexdigest() for path in _SOURCES}
    payload = {
        "contract": "SPR4_POWER_REPLAY_V1",
        "strategy_id": spec.strategy_id,
        "version": spec.strategy_version,
        "ticket_count": spec.native_ticket_count,
        "min_history": spec.min_history,
        "provenance": spec.provenance,
        "sources": sources,
    }
    fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return binding_from_p638_spec(spec, fingerprint=fingerprint)
