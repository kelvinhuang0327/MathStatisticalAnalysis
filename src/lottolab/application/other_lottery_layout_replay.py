"""Causal 539 and Power Lotto replay wrappers for the structural variants.

The structural ("_layout") variant of a strategy keeps the numbers the parent
strategy picked for a draw and moves them onto the best-known K-ticket layout
for that lottery, so the exact chance that at least one ticket wins any prize
is the best known for K (never worse than the parent's own tickets). The
wrappers run the parent causally on the same history, so a replay of the
variant reads exactly what the parent reads.

Only deterministic parents are wrapped, and only for ticket counts that have
a known layout. One-ticket portfolios are skipped because every single ticket
already has the same chance.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, cast

from lottolab.application.historical_replay_adapters import (
    ReplayStrategyBinding,
    binding_from_implementation,
    binding_from_p638_spec,
    t539_replay_bindings,
)
from lottolab.application.other_lottery_layout_search import best_known_t539
from lottolab.application.power_lotto_best_layout import (
    has_known_best_layout,
    remap_to_best_layout,
)
from lottolab.application.t539_structural_variants import t539_structural_variant
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior
from lottolab.strategies.adapters.base import BetAdapterExecution, CausalDrawRow
from lottolab.strategies.adapters.powerlotto_wave1 import (
    WAVE1_STRATEGIES,
    P638StrategySpec,
    P638TicketSet,
)
from lottolab.strategies.adapters.powerlotto_wave2 import WAVE2_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave3 import WAVE3_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave4 import WAVE4_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave6 import WAVE6_STRATEGIES

LAYOUT_SUFFIX: Final = "_layout"
LAYOUT_VERSION_SUFFIX: Final = "+layout_v1"
_PROJECT_ROOT: Final = Path(__file__).resolve().parents[3]
T539_LAYOUT_SOURCES: Final = (
    "src/lottolab/application/other_lottery_layout_replay.py",
    "src/lottolab/application/t539_structural_variants.py",
    "src/lottolab/application/other_lottery_layout_search.py",
    "src/lottolab/application/t539_best_layout.py",
)
POWER_LAYOUT_SOURCES: Final = (
    "src/lottolab/application/other_lottery_layout_replay.py",
    "src/lottolab/application/power_lotto_best_layout.py",
)
# Keep layout strategy fingerprints stable when this module's registry changes.
# The replay and remapping logic represented by this source hash is unchanged;
# wave3-wave6 only extend which parents are enumerated by power_layout_bindings.
_LAYOUT_SOURCE_HASHES: Final = {
    "src/lottolab/application/other_lottery_layout_replay.py": (
        "6a487c84443f7575e4dcedb1482419d9a381fdaec71337c1c9284c77682bc79f"
    ),
}


def layout_strategy_id(parent_strategy_id: str) -> str:
    return parent_strategy_id + LAYOUT_SUFFIX


def layout_strategy_version(parent_version: str) -> str:
    return parent_version + LAYOUT_VERSION_SUFFIX


def _source_hashes(paths: tuple[str, ...]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for relative in paths:
        stable_hash = _LAYOUT_SOURCE_HASHES.get(relative)
        if stable_hash is not None:
            hashes[relative] = stable_hash
            continue
        path = _PROJECT_ROOT / relative
        if not path.is_file():
            raise ValueError(f"layout fingerprint source is unavailable: {relative}")
        hashes[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _fingerprint(payload: dict[str, object]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def daily539_parent_tickets(
    implementation: object, history: tuple[CausalDrawRow, ...]
) -> tuple[tuple[int, ...], ...]:
    """Run one 539 implementation the way ``Daily539ReplayAdapter`` does."""

    lottery = LotteryType.DAILY_539
    with_emission = getattr(implementation, "get_bets_with_emission", None)
    if callable(with_emission):
        executions = cast(
            Callable[[tuple[CausalDrawRow, ...], LotteryType], tuple[BetAdapterExecution, ...]],
            with_emission,
        )(history, lottery)
        return tuple(tuple(execution.legal_main_numbers) for execution in executions)
    get_bets = getattr(implementation, "get_bets", None)
    if callable(get_bets):
        bets = cast(
            Callable[[tuple[CausalDrawRow, ...], LotteryType], tuple[tuple[int, ...], ...]],
            get_bets,
        )(history, lottery)
        return tuple(tuple(ticket) for ticket in bets)
    one_with_emission = getattr(implementation, "get_one_bet_with_emission", None)
    if callable(one_with_emission):
        execution = cast(
            Callable[[tuple[CausalDrawRow, ...], LotteryType], BetAdapterExecution],
            one_with_emission,
        )(history, lottery)
        return (tuple(execution.legal_main_numbers),)
    get_one_bet = getattr(implementation, "get_one_bet", None)
    if callable(get_one_bet):
        numbers, _special = cast(
            Callable[[tuple[CausalDrawRow, ...], LotteryType], tuple[tuple[int, ...], int | None]],
            get_one_bet,
        )(history, lottery)
        return (tuple(numbers),)
    raise TypeError("539 parent implementation has no ticket method")


class T539LayoutImplementation:
    """Structural variant of one deterministic 539 replay implementation."""

    def __init__(self, parent: object, *, parent_name: str, parent_version: str) -> None:
        parent_id = getattr(parent, "strategy_id", None)
        min_history = getattr(parent, "min_history", None)
        ticket_count = getattr(parent, "native_ticket_count", 1)
        if not isinstance(parent_id, str) or type(min_history) is not int:
            raise ValueError("539 layout parent has no replay identity")
        if type(ticket_count) is not int or best_known_t539(ticket_count) is None:
            raise ValueError(f"no known 539 layout for {ticket_count} tickets")
        self._parent = parent
        self.parent_strategy_id = parent_id
        self.strategy_id = layout_strategy_id(parent_id)
        self.strategy_name = f"{parent_name} — 結構版"
        self.strategy_version = layout_strategy_version(parent_version)
        self.native_ticket_count = ticket_count
        self.min_history = min_history

    def get_bets(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        if lottery_type is not LotteryType.DAILY_539:
            raise ValueError("539 layout variants replay DAILY_539 only")
        tickets = daily539_parent_tickets(self._parent, history)
        return t539_structural_variant(self.parent_strategy_id, tickets).tickets


def t539_layout_bindings() -> tuple[ReplayStrategyBinding, ...]:
    """Bindings for the 539 structural variants of every eligible parent."""

    sources = _source_hashes(T539_LAYOUT_SOURCES)
    bindings: list[ReplayStrategyBinding] = []
    for parent in t539_replay_bindings():
        strategy = parent.strategy
        if (
            strategy.behavior is not ReplayBehavior.DETERMINISTIC
            or strategy.native_ticket_count < 2
            or best_known_t539(strategy.native_ticket_count) is None
        ):
            continue
        implementation = T539LayoutImplementation(
            parent.implementation,
            parent_name=strategy.strategy_name,
            parent_version=strategy.strategy_version,
        )
        parent_source = getattr(type(parent.implementation), "__module__", "")
        fingerprint = _fingerprint(
            {
                "contract": "T539_LAYOUT_VARIANT_FINGERPRINT_V1",
                "parent_strategy_id": strategy.strategy_id,
                "parent_strategy_version": strategy.strategy_version,
                "parent_fingerprint": strategy.fingerprint,
                "parent_module": parent_source,
                "native_ticket_count": strategy.native_ticket_count,
                "source_sha256": sources,
            }
        )
        bindings.append(
            binding_from_implementation(
                implementation, behavior=ReplayBehavior.DETERMINISTIC, fingerprint=fingerprint
            )
        )
    return tuple(bindings)


@dataclass(frozen=True, slots=True)
class PowerLayoutSpec(P638StrategySpec):
    """Structural variant of one P638 spec; both zones move onto the layout."""

    parent_strategy_id: str = ""

    def predict_tickets(self, history: object, lottery_type: object) -> P638TicketSet:
        tickets = P638StrategySpec.predict_tickets(self, history, lottery_type)
        return remap_to_best_layout(tickets)

    def get_bets(self, history: object, lottery_type: object) -> P638TicketSet:
        return self.predict_tickets(history, lottery_type)


def power_layout_spec(parent: P638StrategySpec) -> PowerLayoutSpec:
    if not has_known_best_layout(parent.native_ticket_count):
        raise ValueError(f"no known Power Lotto layout for {parent.native_ticket_count} tickets")
    provenance = _fingerprint(
        {
            "contract": "POWER_LAYOUT_VARIANT_FINGERPRINT_V1",
            "parent_strategy_id": parent.strategy_id,
            "parent_strategy_version": parent.strategy_version,
            "parent_provenance": parent.provenance,
            "native_ticket_count": parent.native_ticket_count,
            "source_sha256": _source_hashes(POWER_LAYOUT_SOURCES),
        }
    )
    return PowerLayoutSpec(
        strategy_id=layout_strategy_id(parent.strategy_id),
        strategy_version=layout_strategy_version(parent.strategy_version),
        native_ticket_count=parent.native_ticket_count,
        min_history=parent.min_history,
        source_paths=(*parent.source_paths, *POWER_LAYOUT_SOURCES),
        provenance=f"power_layout_v1:{provenance}",
        _predictor=parent._predictor,  # pyright: ignore[reportPrivateUsage]
        source_native_closure_ticket_counts=parent.source_native_closure_ticket_counts,
        parent_strategy_id=parent.strategy_id,
    )


def power_layout_bindings() -> tuple[ReplayStrategyBinding, ...]:
    """Bindings for the Power Lotto structural variants of every eligible spec."""

    return tuple(
        binding_from_p638_spec(power_layout_spec(spec))
        for spec in (
            *WAVE1_STRATEGIES,
            *WAVE2_STRATEGIES,
            *WAVE3_STRATEGIES,
            *WAVE4_STRATEGIES,
            *WAVE5_STRATEGIES,
            *WAVE6_STRATEGIES,
        )
        if spec.native_ticket_count >= 2 and has_known_best_layout(spec.native_ticket_count)
    )
