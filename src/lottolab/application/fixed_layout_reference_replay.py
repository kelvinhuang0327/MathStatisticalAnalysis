"""Replay bindings for fixed known-layout reference portfolios.

These strategies return one stored portfolio on every target. They do not
inspect draw history, train, randomize, or warm up. Their names and IDs mark
them as references so their replay rates are not presented as predictions.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from lottolab.application.historical_replay_adapters import (
    NativeReplayStrategyImplementation,
    ReplayStrategyBinding,
    binding_from_implementation,
)
from lottolab.application.other_lottery_layout_search import (
    BestKnown,
    best_known_power,
    best_known_t539,
)
from lottolab.application.t539_best_layout import Ticket as T539Ticket
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior
from lottolab.strategies.adapters.base import BetAdapterExecution, CausalDrawRow
from lottolab.strategies.adapters.powerlotto_wave1 import P638Ticket

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_STRATEGY_VERSION = "FIXED_BEST_KNOWN_LAYOUT_R1"
_T539_TICKET_COUNTS = (6, 8, 9)
_POWER_TICKET_COUNTS = tuple(range(6, 13))


@dataclass(frozen=True, slots=True)
class FixedT539LayoutReference:
    strategy_id: str
    strategy_name: str
    strategy_version: str
    native_ticket_count: int
    tickets: tuple[T539Ticket, ...]
    min_history: int = 0

    def get_bets_with_emission(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[BetAdapterExecution, ...]:
        del history
        if lottery_type is not LotteryType.DAILY_539:
            raise ValueError("fixed 539 layout reference requires DAILY_539")
        return tuple(
            BetAdapterExecution(
                emitted_main_numbers=ticket,
                legal_main_numbers=ticket,
                special_number=None,
            )
            for ticket in self.tickets
        )


@dataclass(frozen=True, slots=True)
class FixedPowerLayoutReference:
    strategy_id: str
    strategy_name: str
    strategy_version: str
    native_ticket_count: int
    tickets: tuple[P638Ticket, ...]
    min_history: int = 0

    def get_bets_with_emission(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[BetAdapterExecution, ...]:
        del history
        if lottery_type is not LotteryType.POWER_LOTTO:
            raise ValueError("fixed Power Lotto layout reference requires POWER_LOTTO")
        return tuple(
            BetAdapterExecution(
                emitted_main_numbers=numbers,
                legal_main_numbers=numbers,
                special_number=power_number,
            )
            for numbers, power_number in self.tickets
        )


def _source_hashes(lottery_type: LotteryType) -> dict[str, str]:
    sources = ["src/lottolab/application/fixed_layout_reference_replay.py"]
    if lottery_type is LotteryType.DAILY_539:
        sources.extend(
            (
                "src/lottolab/application/other_lottery_layout_search.py",
                "src/lottolab/application/t539_best_layout.py",
            )
        )
    elif lottery_type is LotteryType.POWER_LOTTO:
        sources.extend(
            (
                "src/lottolab/application/other_lottery_layout_search.py",
                "src/lottolab/application/power_lotto_best_layout.py",
            )
        )
    else:
        raise ValueError(f"unsupported fixed layout reference lottery: {lottery_type}")
    return {
        relative: hashlib.sha256((_PROJECT_ROOT / relative).read_bytes()).hexdigest()
        for relative in sources
    }


def _fingerprint(
    lottery_type: LotteryType,
    strategy_id: str,
    ticket_count: int,
    tickets: object,
) -> str:
    payload = {
        "contract": "FIXED_BEST_KNOWN_LAYOUT_REFERENCE_V1",
        "lottery_type": lottery_type.value,
        "strategy_id": strategy_id,
        "strategy_version": _STRATEGY_VERSION,
        "native_ticket_count": ticket_count,
        "tickets": tickets,
        "behavior": ReplayBehavior.DETERMINISTIC.value,
        "source_sha256": _source_hashes(lottery_type),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _best_t539_layout(ticket_count: int) -> BestKnown[T539Ticket]:
    result = best_known_t539(ticket_count)
    if result is None:
        raise ValueError(f"no known 539 reference layout for {ticket_count} tickets")
    return result


def _best_power_layout(ticket_count: int) -> BestKnown[P638Ticket]:
    result = best_known_power(ticket_count)
    if result is None:
        raise ValueError(f"no known Power Lotto reference layout for {ticket_count} tickets")
    return result


def fixed_best_known_layout_reference_bindings(
    lottery_type: LotteryType,
) -> tuple[ReplayStrategyBinding, ...]:
    """Return one fixed reference binding for every requested supported ticket count."""

    bindings: list[ReplayStrategyBinding] = []
    if lottery_type is LotteryType.DAILY_539:
        for ticket_count in _T539_TICKET_COUNTS:
            layout = _best_t539_layout(ticket_count).tickets
            strategy_id = f"research_t539_fixed_best_known_layout_k{ticket_count}_r1"
            implementation = FixedT539LayoutReference(
                strategy_id=strategy_id,
                strategy_name=f"每日539 固定已知最佳版面參考 K{ticket_count} 非預測",
                strategy_version=_STRATEGY_VERSION,
                native_ticket_count=ticket_count,
                tickets=layout,
            )
            bindings.append(
                binding_from_implementation(
                    cast(NativeReplayStrategyImplementation, implementation),
                    behavior=ReplayBehavior.DETERMINISTIC,
                    fingerprint=_fingerprint(
                        lottery_type,
                        strategy_id,
                        ticket_count,
                        [list(ticket) for ticket in layout],
                    ),
                )
            )
    elif lottery_type is LotteryType.POWER_LOTTO:
        for ticket_count in _POWER_TICKET_COUNTS:
            layout = tuple(
                (tuple(sorted(numbers)), power_number)
                for numbers, power_number in _best_power_layout(ticket_count).tickets
            )
            strategy_id = f"research_power_fixed_best_known_layout_k{ticket_count}_r1"
            implementation = FixedPowerLayoutReference(
                strategy_id=strategy_id,
                strategy_name=f"威力彩 固定已知最佳版面參考 K{ticket_count} 非預測",
                strategy_version=_STRATEGY_VERSION,
                native_ticket_count=ticket_count,
                tickets=layout,
            )
            bindings.append(
                binding_from_implementation(
                    cast(NativeReplayStrategyImplementation, implementation),
                    behavior=ReplayBehavior.DETERMINISTIC,
                    fingerprint=_fingerprint(
                        lottery_type,
                        strategy_id,
                        ticket_count,
                        [[list(numbers), power_number] for numbers, power_number in layout],
                    ),
                )
            )
    return tuple(bindings)


__all__ = ["fixed_best_known_layout_reference_bindings"]
